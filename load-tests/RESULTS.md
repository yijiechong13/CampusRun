# Load test results

Results of [`lunch-rush.js`](lunch-rush.js), a k6 test of the order saga
(Order Service ⇄ RabbitMQ ⇄ Credit Service) under a simulated lunch-hour rush.

## What the test does

Each virtual user is a student (requester) who repeats:

1. Create an order → wait until the saga reserves the reward (`RESERVING → OPEN`).
2. Cancel it → wait until the compensating release finishes (`CANCELLING → CANCELLED`).
3. Pause for 1 second.

One **saga** is that full loop: two local transactions in each database and
four RabbitMQ messages (`order.created`, `credit.reserved`, `order.cancelled`,
`credit.released`). Cancelling returns the credit, so every user can keep
ordering for the whole run. The courier path (accept → deliver → transfer) uses
the same machinery and is covered by the end-to-end tests, not by this load
number.

| Setting | Value |
| --- | --- |
| Virtual users | 200 (ramp 1 min, hold 3 min, ramp down 30 s) |
| Accounts | 200 requesters, 20 starting credits each |
| Status polling by the client | every 0.5 s (the frontend polls every 1 s) |
| Command | `USERS=200 PEAK_VUS=200 RAMP=1m HOLD=3m k6 run load-tests/lunch-rush.js` |

## Environment

A **4-vCPU, 15 GB Linux cloud VM** (Docker 29.9, k6 1.3.0) running the full
Docker Compose stack **and k6 at the same time**, on 2026-12-02. During the
runs the machine was saturated (load average ≈ 20, ~7% idle; k6 alone used
~1.2 CPUs), so these numbers are a **conservative floor**, not production
capacity.

## Before and after the performance fixes

**Before:** one Order API process; one outbox publisher polling every second
and publishing one step per transaction.
**After:** 4 Order API worker processes; the saga publisher wakes on Postgres
`LISTEN/NOTIFY`, publishes up to 50 steps per transaction, and runs as 2
replicas.

| Metric (200 users) | Before | After | Change |
| --- | --- | --- | --- |
| Sagas completed | 9,130 | 10,438 | |
| **Sagas per second** | 31.0 | **35.6** | +15% |
| HTTP requests per second | 198 | 252 | +27% |
| API latency, median | 346 ms | **159 ms** | −54% |
| API latency, average | 359 ms | 230 ms | −36% |
| API latency, p95 | 753 ms | 695 ms | −8% |
| Saga reserve time, p95 | 3.03 s | 3.01 s | flat |
| Saga release time, p95 | 2.87 s | 2.69 s | −6% |
| Saga publisher CPU | ~35–39% | ~9% | |
| Unpublished steps waiting (sampled) | 92–134 | 37 | |
| Failed sagas / HTTP errors | 0 / 0% | 0 / 0% | |

Thresholds: API p95 < 500 ms and saga p95 < 3 s were **not met** in either run.
At 200 users the VM's CPUs, shared by 15 containers and k6, are the limit:
the Order API (~108% CPU) and its database (~66%) were the busiest containers.

## Saga latency without CPU contention

10 users, client polling every 50 ms, after the fixes:

| Metric | Average | Median | p95 |
| --- | --- | --- | --- |
| Reserve (create → `OPEN`) | 75 ms | 74 ms | 86 ms |
| Release (cancel → `CANCELLED`) | 64 ms | 63 ms | 72 ms |

522 sagas, 0 failed. These times include up to 50 ms of client polling, so the
saga itself is faster. Before the fixes, each step waited for the next
1-second outbox poll, so a light-load saga step took about 0.5–1 s.

## Correctness

After each run, every load-test account was checked in the Credit database:

- all accounts had exactly **20 available and 0 reserved** credits;
- every order ended `CANCELLED`, with no saga steps left pending;
- all dead-letter queues were empty.

Across 19,500+ sagas there were **no lost and no duplicated credit operations**.

## Reproducing

1. Start the stack and seed suppliers (see [startup.md](../startup.md)).
2. Install k6 (`brew install k6` on macOS).
3. Run the command above. A supplier must be open for at least 30 more minutes;
   the script prefers suppliers that never close.

Numbers from a machine where k6 runs separately from the stack (for example,
after a Kubernetes deployment) can be added as another column.
