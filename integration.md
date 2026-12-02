# Service integration

| Service | Owns | Integration |
| --- | --- | --- |
| User (`8000`) | Accounts, roles, JWT signing | Registration outbox publishes `user.registered` to RabbitMQ; internal contact lookup for Order Service with `ORDER_CONTACT_SERVICE_KEY` |
| Supplier (`8001`) | Catalogue, campus locations, opening hours | Order Service fetches supplier details using the caller's JWT |
| Credit (`8002`) | Available/reserved balances, reservations, immutable ledger | Consumes `user.registered` and order events from RabbitMQ; replies with `credit.*` events |
| Order (`8003`) | Errands, assignments, history, credit jobs | Runs the order saga over RabbitMQ: worker publishes credit jobs, consumer applies `credit.*` replies; expires unaccepted orders and auto-confirms delivered ones |
| FAQ (`8004`) | FAQ chunks, local embeddings, support request metadata | Public Help panel; calls Anthropic directly with retrieved FAQ evidence |

Each service has its own PostgreSQL database. Services use HTTP contracts and
shared IDs; they do not read each other's tables. Only User Service receives the
private JWT key. Other APIs verify its tokens locally with the public key.
Role switching returns a fresh `access_token` alongside the updated user profile;
the frontend replaces its token so Order Service sees the new role immediately.

Login returns a 15-minute access token (JWT) and a 7-day refresh token (an
opaque random string; User Service stores only its SHA-256 hash).
`POST /api/v1/users/refresh` exchanges a refresh token for a new pair and
revokes the old one (rotation); it re-reads the user's role and status, so
admin changes reach the other services at the next refresh (within 15 minutes).
`POST /api/v1/users/logout` revokes the refresh token. Suspending or disabling
an account revokes all its refresh tokens. The frontend refreshes on a 401 and
retries once; if that fails it returns to the login screen.

## Registration and initial credits

User Service commits the user and registration event in one transaction.
`user-outbox-publisher` publishes it to the RabbitMQ topic exchange
`campusrun.events` with routing key `user.registered`. `credit-consumer` binds
`credit.signup.queue` to that key, deduplicates by `event_id` and initializes
one account, with 20 credits by default. Events that can never succeed are
dead-lettered to `credit.signup.dlq`. `/credits/me/initialize` is an authenticated recovery
path and cannot allocate a second balance. Registration does not block on Credit.

## Creating an errand

The frontend lists real suppliers from Supplier Service and sends a selected
supplier ID, request details, acceptance deadline, reward and `Idempotency-Key`
to `POST /api/v1/orders`. The requester is taken from the JWT. Order Service
checks the supplier's activity/opening status and records a pickup snapshot.
It atomically saves a `RESERVING` order, history entry and `RESERVE` job.

## The order saga

An order's credits span two services and two databases, so they move as a
**choreographed saga**: a sequence of local transactions linked by events on
the `campusrun.events` topic exchange, with compensating actions instead of a
distributed rollback.

`order_saga_steps` holds one row per credit operation. It is written in the same
transaction as the order change that needs it, so it also acts as Order
Service's transactional outbox, but a row completes only when Credit replies.
`order-saga-publisher` publishes due steps; `credit-consumer` applies them in Credit's
database and replies; `order-consumer` applies the reply to the order.

| Order step | Event (Order → Credit) | Credit's local transaction | Reply (Credit → Order) | Order result |
| --- | --- | --- | --- | --- |
| Created (`RESERVING`) | `order.created` | Reserve the reward | `credit.reserved` / `credit.reservation_failed` | `OPEN` / `REJECTED` |
| Cancelled (`CANCELLING`) | `order.cancelled` | **Release** (compensation) | `credit.released` | `CANCELLED` |
| Expired (`EXPIRING`) | `order.expired` | **Release** (compensation) | `credit.released` | `EXPIRED` |
| Receipt confirmed (`COMPLETING`) | `order.receipt_confirmed` | Transfer to the courier | `credit.transferred` | `COMPLETED` |

Event body, published with the job ID as `event_id`:

```json
{"event_id": "<job id>", "type": "order.created", "version": 1, "occurred_at": "...",
 "data": {"order_id": "...", "job_id": "...", "requester_user_id": "...",
          "courier_user_id": null, "credit_amount": 1}}
```

If a reservation succeeds after the deadline, the order moves to `EXPIRING`
and its compensating `order.expired` is published without the order ever
becoming available for acceptance.

**Reliability.** Every step is at-least-once and idempotent:
- A job waits `CREDIT_REPLY_TIMEOUT_SECONDS` (30) for its reply, then is
  republished with the same event ID. Credit applies each operation once per
  order (stable keys `order:<id>:<operation>`) and remembers rejections, so a
  duplicate gets the same reply and moves no credits.
- Credit acknowledges an event only after its transaction commits and its reply
  is confirmed by RabbitMQ. Order ignores replies for finished jobs.
- If Credit cannot apply an event yet (for example, the account is not
  initialized), it replies `credit.failed`; Order keeps the job pending and
  republishes it with backoff.
- Order never completes a job on a reply whose reservation does not match the
  order's requester, amount and courier: it flags the order instead.
- Malformed events and replies go to `credit.orders.dlq` / `order.credit.dlq`.
- While RabbitMQ is down, steps wait in the table; expiry and auto-confirmation
  keep running.
- A database trigger (`LISTEN/NOTIFY`) wakes `order-saga-publisher` as soon as a
  step is committed; it publishes up to 50 steps per transaction and runs as two
  replicas.

## Delivery, cancellation and expiry

The courier accepts, picks up and marks delivery through Order Service. The
requester confirms receipt, or the worker auto-confirms after the configured
window (24 hours by default). Order Service then queues a `TRANSFER` using the
persisted requester, assigned courier and reward; the frontend supplies no
recipient or transfer amount. After `credit.transferred`, the order is `COMPLETED`.

Canceling an unassigned open order queues `RELEASE`; automatic expiry does the
same for unaccepted orders. Only `credit.released` finalizes `CANCELLED` or
`EXPIRED`. Row locks prevent acceptance from racing cancellation or expiry.

## Order safeguards

Couriers may hold only one `ACCEPTED`/`PICKED_UP` order, enforced by a partial
unique index. An assigned courier can return an `ACCEPTED` errand to `OPEN`
without changing its original acceptance deadline or reserved credit.

Order participants may read each other's display name and preferred contact via
`GET /api/v1/orders/{id}/contact` only during `ACCEPTED`/`PICKED_UP`/`DELIVERED`.
Order Service uses `ORDER_CONTACT_SERVICE_KEY` for User Service's internal
lookup. No service can change credit balances over HTTP: credits move only
through the saga's events.

After `CREDIT_JOB_MAX_ATTEMPTS` publications without success (default 10), the
credit job stops with `failed_at` and the order exposes `credit_error`
(`NO_CREDIT_REPLY`, the last `credit.failed` code, or `RESERVATION_MISMATCH`).
Admins resolve the cause and retry from the dashboard; the retry republishes the
same event, which Credit applies at most once. Apply
`order-service/migrations/001_review_fixes.sql` before upgrading an existing
Order database.

## Frontend and containers

The frontend calls only user-authorized routes and reads balances/ledger directly
from Credit Service. It never holds service keys or calls reservation mutations.
Orders are persisted by the server. Order states and balances refresh immediately
after actions, every second while credit actions are pending, and every five
seconds otherwise while signed in. Pending states are displayed until workers
finish; the UI does not claim completion before credit acknowledgement.

Compose starts all five APIs/databases, RabbitMQ (management UI on port
15672), `user-outbox-publisher`, `credit-consumer`, `order-saga-publisher`,
`order-scheduler` and `order-consumer`. Vite routes `/api/v1/orders` to Order, `/api/v1/credits` to Credit,
supplier routes to Supplier, `/api/v1/faq` to FAQ, and user routes to User.
See [startup](startup.md).
Create the root `.env` from `.env.example` (service keys and database passwords)
and generate the User Service JWT keys before starting; existing account/order
data lives in persistent named volumes. Each database is reachable only on its
owner's private network.

For a manual walkthrough, register two accounts, create a one-credit request
from an open supplier, accept/deliver it as the second account, then confirm as
the requester. With a 20-credit initial allocation and no other activity, expect
requester `19 available / 1 reserved` after reservation, then `19 / 0` and courier
`21 / 0` after confirmation is processed. A canceled/expired one-credit request
returns its held credit to the requester. Pending states can take a worker poll
plus a frontend refresh to resolve.

## General FAQ support

The Help panel also works before login. It sends only the current question to
FAQ Service; no JWT or personal order/credit data is supplied. The service owns
its pgvector database and embeds both FAQ chunks and incoming questions locally.
Only the question and retrieved FAQ evidence are sent to Anthropic for an answer.
HTML comments and the authoring README are excluded from indexing. Startup
indexes changed documents; later changes can be indexed explicitly without a
restart. Missing/stale indexes and provider failures produce a temporary-support
message without blocking the core application. See [FAQ setup](faq-service/README.md).
