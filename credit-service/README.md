# Credit Service

Owns credit balances, order reservations and the credit ledger. Credits move
only in response to events on RabbitMQ (registrations and the order saga);
there is no HTTP route that changes a balance, and users can only read their
own balance and history. How registration and orders reach this service is in the
[integration guide](../integration.md); setup is in the
[startup guide](../startup.md).

## API

Swagger: <http://localhost:8002/docs>

**Authentication.** User routes need a User Service access token
(`Authorization: Bearer <token>`), verified locally with the public key; the
token's `account_status` must be `ACTIVE`. Registrations and order credit
operations arrive over RabbitMQ; see [Event consumer](#event-consumer).

| Method | Path | Who | Purpose |
| --- | --- | --- | --- |
| GET | `/api/v1/credits/me` | user | Own available and reserved balance |
| POST | `/api/v1/credits/me/initialize` | user | Create the caller's account with the initial credits if it does not exist yet; repeat calls return the existing account |
| GET | `/api/v1/credits/me/ledger` | user | Own ledger entries (`page`, `page_size` ≤ 100) |
| GET | `/health` | anyone | Checks the database |

**Repeated events are safe.**

- A registration event with a known `event_id` is acknowledged and grants nothing.
- Reserving again for the same order, requester and amount returns the existing reservation; a rejected reservation is remembered and rejected again.
- Releasing an already released reservation, or transferring again to the same courier, changes nothing.

## Event consumer

`python -m app.consumer` (the `credit-consumer` container) declares its own
queues and bindings at startup, then consumes:

| Queue | Bound to `campusrun.events` with | Effect | Reply |
| --- | --- | --- | --- |
| `credit.signup.queue` | `user.registered` | Create the account with `INITIAL_CREDITS` | — |
| `credit.orders.queue` | `order.created` | Reserve the reward | `credit.reserved` or `credit.reservation_failed` |
| | `order.cancelled`, `order.expired` | Release the reservation (saga compensation) | `credit.released` |
| | `order.receipt_confirmed` | Transfer to the courier | `credit.transferred` |

Registration body: `{"event_id", "type": "user.registered", "version": 1, "occurred_at", "data": {"user_id"}}`.
Order event bodies are in the [order saga](../integration.md#the-order-saga).

If an order event cannot be applied yet or is inconsistent (no account yet,
missing reservation, wrong state), the reply is `credit.failed` with an
`error_code`, and Order Service retries later.

A message is acknowledged only after its transaction commits and its reply is
confirmed by RabbitMQ; registration redeliveries are deduplicated through
`processed_events`. Malformed events go straight to `credit.signup.dlq` or
`credit.orders.dlq` (via `campusrun.dlx`). During a database outage
the consumer holds the message and retries with backoff. Other errors are
requeued and dead-lettered after `CREDIT_CONSUMER_MAX_DELIVERIES` attempts.

## Errors

Errors use `{"detail": "..."}`.

| Status | When |
| --- | --- |
| 401 | Missing, invalid or expired token, or an inactive account ("Please log in with an active account.") |
| 404 | No credit account yet ("Credit account has not been initialized.") |
| 409 | A database constraint violation |
| 422 | Invalid parameters |
| 503 | Database unavailable |

## Data model

```text
        ┌──────────────────────────┐
        │  credit_accounts         │
        │    user_id               │
        │    available_balance     │
        │    reserved_balance      │
        └─────────────┬────────────┘
                      │ user_id
        ┌─────────────▼────────────┐
        │  credit_ledger_entries   │
        │    user_id               │
        │    order_id              │
        │    reservation_id        │
        └─────────────▲────────────┘
                      │ reservation_id
        ┌─────────────┴────────────┐
        │  credit_reservations     │
        │    order_id              │
        │    requester_user_id     │
        │    courier_user_id       │
        └──────────────────────────┘
```

| Table | Columns | Notes |
| --- | --- | --- |
| `credit_accounts` | `user_id`, `available_balance`, `reserved_balance`, `created_at`, `updated_at` | One per user. Both balances have `CHECK >= 0`. |
| `credit_reservations` | `id`, `order_id`, `requester_user_id`, `courier_user_id`, `amount`, `status`, `created_at`, `updated_at` | `order_id` is unique. `status` is `RESERVED`, `RELEASED` or `TRANSFERRED`. `amount > 0`; the courier cannot be the requester. |
| `credit_ledger_entries` | `id`, `user_id`, `order_id`, `type`, `amount`, `available_balance_after`, `reserved_balance_after`, `reservation_id`, `idempotency_key`, `created_at` | Append-only history. `idempotency_key` is unique. Types: `INITIAL_ALLOCATION`, `CREDIT_RESERVED`, `CREDIT_RELEASED`, `CREDIT_TRANSFERRED_IN`, `CREDIT_TRANSFERRED_OUT`. Balances after each entry are `>= 0`. |
| `processed_events` | `event_id`, `user_id`, `processed_at` | Registration events already handled. |
| `reservation_rejections` | `order_id`, `error_code`, `rejected_at` | Reservations refused for insufficient credits, so a redelivered `order.created` gets the same answer. |

Each operation updates the balances, the reservation and the ledger in one
transaction, with row locks on the accounts involved:

| Operation | Balances | Reservation | Ledger entries |
| --- | --- | --- | --- |
| Initial allocation | new account: `available = INITIAL_CREDITS` | — | `INITIAL_ALLOCATION` |
| Reserve | requester: `available − amount`, `reserved + amount` | created as `RESERVED` | `CREDIT_RESERVED` |
| Release | requester: `available + amount`, `reserved − amount` | `RESERVED → RELEASED` | `CREDIT_RELEASED` |
| Transfer | requester: `reserved − amount`; courier: `available + amount` | `RESERVED → TRANSFERRED` | `CREDIT_TRANSFERRED_OUT` (requester), `CREDIT_TRANSFERRED_IN` (courier) |

## Configuration

| Variable | Purpose | Default |
| --- | --- | --- |
| `DATABASE_URL` | PostgreSQL connection | required |
| `JWT_PUBLIC_KEY_PATH` (or `JWT_PUBLIC_KEY`) | User Service public key | required |
| `RABBITMQ_URL` | Broker connection for `app.consumer` | required for the consumer |
| `CREDIT_CONSUMER_MAX_DELIVERIES` | Attempts before an unexpected failure is dead-lettered | `5` |
| `INITIAL_CREDITS` | Credits granted to each new account | `20` |
