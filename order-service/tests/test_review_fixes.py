"""Run against a disposable PostgreSQL database via ORDER_TEST_DATABASE_URL."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, insert, select, text
from sqlalchemy.exc import IntegrityError

from app import order_queries as q
from app.schema import order_saga_steps, metadata, order_log, orders
import json

from pika.exceptions import UnroutableError

from app.consumer import PoisonMessage, handle
from app.saga_publisher import dispatch_batch, dispatch_one


@pytest.fixture
def engine():
    url = os.getenv("ORDER_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set ORDER_TEST_DATABASE_URL for PostgreSQL regression tests")
    admin = create_engine(url)
    schema = "test_" + uuid4().hex
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    db = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    metadata.create_all(db)
    try:
        yield db
    finally:
        db.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def seed(engine, status="OPEN", courier=None, age=0, expired=False):
    with engine.begin() as conn:
        now = conn.execute(select(func.clock_timestamp())).scalar_one()
        oid = str(uuid4())
        conn.execute(insert(orders).values(id=oid, requester_user_id="requester", courier_user_id=courier,
            supplier_id="shop", supplier_name="Shop", pickup_location="Lobby", item_description="Lunch",
            delivery_location="Library", credit_amount=1, status=status, idempotency_key=oid,
            created_at=now - timedelta(days=3), updated_at=now - timedelta(hours=age),
            expires_at=now + timedelta(hours=-1 if expired else 1)))
    return oid


def test_courier_limit_and_delivered_releases_slot(engine):
    first, second = seed(engine), seed(engine)
    with engine.begin() as conn:
        q.assign_courier(conn, first, courier_user_id="courier")
        assert q.assign_courier(conn, first, courier_user_id="courier")["status"] == "ACCEPTED"
    with pytest.raises(IntegrityError), engine.begin() as conn:
        q.assign_courier(conn, second, courier_user_id="courier")
    with engine.begin() as conn:
        q.mark_items_collected(conn, first, courier_user_id="courier")
    with pytest.raises(IntegrityError), engine.begin() as conn:
        q.assign_courier(conn, second, courier_user_id="courier")
    with engine.begin() as conn:
        q.mark_delivery_completed(conn, first, courier_user_id="courier")
        q.assign_courier(conn, second, courier_user_id="courier")


def test_concurrent_accepts_only_one_succeeds(engine):
    ids = [seed(engine), seed(engine)]
    barrier = Barrier(2)
    def accept(oid):
        try:
            with engine.begin() as conn:
                barrier.wait(timeout=5)
                q.assign_courier(conn, oid, courier_user_id="courier")
            return True
        except IntegrityError:
            return False
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(accept, ids)) == [False, True]
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(order_log)).scalar_one() == 1


@pytest.mark.parametrize("expired", [False, True])
def test_unassign_preserves_deadline_and_credits(engine, expired):
    oid = seed(engine, "ACCEPTED", "courier", expired=expired)
    with engine.begin() as conn:
        before = conn.execute(select(orders).where(orders.c.id == oid)).mappings().one()
        with pytest.raises(q.OrderAccessDeniedError):
            q.unassign_courier(conn, oid, courier_user_id="stranger")
        after = q.unassign_courier(conn, oid, courier_user_id="courier")
        assert after["status"] == "OPEN" and after["courier_user_id"] is None
        assert after["expires_at"] == before["expires_at"]
        assert conn.execute(select(func.count()).select_from(order_saga_steps)).scalar_one() == 0
        q.expire_open_orders(conn, now=conn.execute(select(func.clock_timestamp())).scalar_one())
        assert conn.execute(select(orders.c.status).where(orders.c.id == oid)).scalar_one() == ("EXPIRING" if expired else "OPEN")


def test_unassign_after_pickup_is_blocked(engine):
    oid = seed(engine, "PICKED_UP", "courier")
    with engine.begin() as conn, pytest.raises(q.OrderStateError):
        q.unassign_courier(conn, oid, courier_user_id="courier")


@pytest.mark.parametrize("status", ["OPEN", "ACCEPTED", "PICKED_UP", "DELIVERED", "COMPLETING", "COMPLETED", "CANCELLED", "EXPIRED"])
def test_contact_authorization(engine, status):
    courier = "courier" if status in {"ACCEPTED", "PICKED_UP", "DELIVERED", "COMPLETING", "COMPLETED"} else None
    oid = seed(engine, status, courier)
    with engine.begin() as conn:
        for user in ("requester", "courier", "stranger"):
            if status in {"ACCEPTED", "PICKED_UP", "DELIVERED"} and user != "stranger":
                assert q.get_contact_user_id(conn, oid, viewer_user_id=user) == ("courier" if user == "requester" else "requester")
            else:
                with pytest.raises(q.OrderAccessDeniedError):
                    q.get_contact_user_id(conn, oid, viewer_user_id=user)


def test_auto_confirmation_cutoff_idempotency_and_manual_race(engine):
    due = seed(engine, "DELIVERED", "courier", age=25)
    fresh = seed(engine, "DELIVERED", "courier", age=23)
    locked = seed(engine, "DELIVERED", "courier", age=25)
    with engine.begin() as holder:
        holder.execute(select(orders).where(orders.c.id == locked).with_for_update())
        with engine.begin() as conn:
            now = conn.execute(select(func.clock_timestamp())).scalar_one()
            q.auto_confirm_receipts(conn, now=now, window=timedelta(hours=24))
            q.auto_confirm_receipts(conn, now=now, window=timedelta(hours=24))
            assert conn.execute(select(orders.c.status).where(orders.c.id == fresh)).scalar_one() == "DELIVERED"
            assert conn.execute(select(orders.c.status).where(orders.c.id == locked)).scalar_one() == "DELIVERED"
            q.confirm_order_receipt(conn, due, requester_user_id="requester")
            assert conn.execute(select(func.count()).select_from(order_saga_steps)).scalar_one() == 1
            log = conn.execute(select(order_log)).mappings().one()
            assert log["action"] == "AUTO_CONFIRM_RECEIPT" and log["actor_user_id"] is None


class Publisher:
    """Records published events; optionally refuses them like the broker would."""
    def __init__(self, error=None):
        self.events, self.error = [], error

    def __call__(self, routing_key, envelope):
        if self.error:
            raise self.error
        self.events.append((routing_key, envelope))


def reply(event, reply_type, **data):
    job = event["data"]
    operation = {"order.created": "RESERVE", "order.cancelled": "RELEASE",
                 "order.expired": "RELEASE", "order.receipt_confirmed": "TRANSFER"}[event["type"]]
    body = {"event_id": str(uuid4()), "type": reply_type, "version": 1, "occurred_at": "2026-12-01T00:00:00Z",
            "data": {"order_id": job["order_id"], "job_id": job["job_id"], "operation": operation, **data}}
    return json.dumps(body).encode()


def reservation(event, status, courier=None):
    job = event["data"]
    return {"order_id": job["order_id"], "requester_user_id": job["requester_user_id"],
            "courier_user_id": courier, "amount": job["credit_amount"], "status": status}


def seed_reserving(engine):
    oid = seed(engine, "RESERVING")
    with engine.begin() as conn:
        now = conn.execute(select(func.clock_timestamp())).scalar_one()
        conn.execute(insert(order_saga_steps).values(order_id=oid, operation="RESERVE",
                                                next_attempt_at=now, created_at=now))
    return oid


def seed_completing(engine):
    oid = seed(engine, "DELIVERED", "courier", age=25)
    with engine.begin() as conn:
        q.auto_confirm_receipts(conn, now=conn.execute(select(func.clock_timestamp())).scalar_one(), window=timedelta(hours=24))
    return oid


def state(engine):
    with engine.connect() as conn:
        return (dict(conn.execute(select(orders)).mappings().one()),
                dict(conn.execute(select(order_saga_steps)).mappings().one()))


def test_saga_reserve_publishes_event_and_reply_opens_order(engine):
    seed_reserving(engine)
    publisher = Publisher()
    assert dispatch_one(engine, publisher)
    assert not dispatch_one(engine, publisher)  # Waiting for the reply, not republished.
    (key, event), = publisher.events
    order, job = state(engine)
    assert key == "order.created" and event["event_id"] == job["id"] == event["data"]["job_id"]
    assert job["attempts"] == 1 and job["completed_at"] is None and order["status"] == "RESERVING"

    body = reply(event, "credit.reserved", reservation=reservation(event, "RESERVED"))
    assert handle(engine, "credit.reserved", body) == "OPEN"
    assert handle(engine, "credit.reserved", body) == "duplicate"
    order, job = state(engine)
    assert order["status"] == "OPEN" and job["completed_at"] is not None


def test_saga_reservation_failure_rejects_order(engine):
    seed_reserving(engine)
    publisher = Publisher()
    dispatch_one(engine, publisher)
    event = publisher.events[0][1]
    body = reply(event, "credit.reservation_failed", error_code="INSUFFICIENT_CREDITS")
    assert handle(engine, "credit.reservation_failed", body) == "rejected"
    order, job = state(engine)
    assert order["status"] == "REJECTED" and job["last_error_code"] == "INSUFFICIENT_CREDITS"


def test_saga_credit_failure_keeps_job_pending_with_backoff(engine):
    seed_reserving(engine)
    publisher = Publisher()
    dispatch_one(engine, publisher)
    event = publisher.events[0][1]
    assert handle(engine, "credit.failed", reply(event, "credit.failed", error_code="UserError")) == "will retry"
    order, job = state(engine)
    assert order["status"] == "RESERVING" and job["completed_at"] is None and job["failed_at"] is None
    assert job["attempts"] == 1 and job["last_error_code"] == "UserError"


def test_saga_reply_with_foreign_reservation_is_flagged_not_applied(engine):
    seed_reserving(engine)
    publisher = Publisher()
    dispatch_one(engine, publisher)
    event = publisher.events[0][1]
    wrong = {**reservation(event, "RESERVED"), "requester_user_id": "someone-else"}
    assert handle(engine, "credit.reserved", reply(event, "credit.reserved", reservation=wrong)) == "mismatch flagged"
    order, job = state(engine)
    assert order["status"] == "RESERVING" and order["credit_error"] == "RESERVATION_MISMATCH" and job["failed_at"]


def test_saga_reply_for_unknown_job_is_poison(engine):
    body = json.dumps({"event_id": "e", "type": "credit.reserved", "version": 1, "data": {
        "order_id": "nope", "job_id": "nope", "operation": "RESERVE", "reservation": {}}}).encode()
    with pytest.raises(PoisonMessage):
        handle(engine, "credit.reserved", body)


def test_unroutable_publish_reschedules_job(engine):
    seed_reserving(engine)
    assert dispatch_one(engine, Publisher(UnroutableError([])))
    _, job = state(engine)
    assert job["attempts"] == 1 and job["last_error_code"] == "UnroutableError"
    assert job["next_attempt_at"] > job["created_at"]


def test_missing_reply_republishes_then_flags_and_admin_retry_completes(engine):
    oid = seed_completing(engine)
    publisher = Publisher()
    for _ in range(2):  # No reply arrives: the same event is published again.
        assert dispatch_one(engine, publisher, max_attempts=2, reply_timeout=timedelta(0))
    assert [e["event_id"] for _, e in publisher.events] == [publisher.events[0][1]["event_id"]] * 2
    assert dispatch_one(engine, publisher, max_attempts=2, reply_timeout=timedelta(0))
    order, job = state(engine)
    assert job["failed_at"] and order["credit_error"] == "NO_CREDIT_REPLY" and order["status"] == "COMPLETING"

    with engine.begin() as conn:
        q.retry_failed_credit(conn, oid, actor_user_id="admin")
    assert dispatch_one(engine, publisher, max_attempts=2)
    key, event = publisher.events[-1]
    assert key == "order.receipt_confirmed" and event["data"]["courier_user_id"] == "courier"
    body = reply(event, "credit.transferred", reservation=reservation(event, "TRANSFERRED", "courier"))
    assert handle(engine, "credit.transferred", body) == "COMPLETED"
    order, _ = state(engine)
    assert order["status"] == "COMPLETED" and order["credit_error"] is None


def test_batch_publishes_several_steps_in_one_transaction(engine):
    for _ in range(3):
        seed_reserving(engine)
    publisher = Publisher()
    assert dispatch_batch(engine, publisher, batch_size=50) == 3
    assert dispatch_batch(engine, publisher, batch_size=50) == 0  # all waiting for replies
    assert sorted(key for key, _ in publisher.events) == ["order.created"] * 3
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(order_saga_steps)
                            .where(order_saga_steps.c.attempts == 1)).scalar_one() == 3


def test_committed_step_notifies_the_publisher(engine):
    import psycopg
    from app.database import SAGA_STEPS_CHANNEL, install_saga_step_notify
    with engine.begin() as conn:
        install_saga_step_notify(conn)
    # Notification channels are database-wide, so the listener needs no schema.
    dsn = engine.url.set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(dsn, autocommit=True) as listener:
        listener.execute(f"LISTEN {SAGA_STEPS_CHANNEL}")
        seed_reserving(engine)
        notes = list(listener.notifies(timeout=5, stop_after=1))
    assert [n.channel for n in notes] == [SAGA_STEPS_CHANNEL]


def test_http_conflict_contact_and_admin_retry_permissions(engine):
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from app.auth import CurrentUser, current_user
    from app.main import create_app
    first, second = seed(engine), seed(engine)
    with engine.begin() as conn:
        q.assign_courier(conn, first, courier_user_id="courier")
    with patch("app.main.create_database_engine", return_value=engine), patch("app.main.load_jwt_public_key"):
        app = create_app()
    def caller(uid, role="USER"):
        app.dependency_overrides[current_user] = lambda: CurrentUser(
            id=uid, auth_role=role, active_role_mode="COURIER", account_status="ACTIVE")
    with TestClient(app) as client, patch.dict(os.environ, {"ORDER_CONTACT_SERVICE_KEY": "secret"}), patch("app.main.user_contact") as lookup:
        caller("courier")
        response = client.post(f"/api/v1/orders/{second}/accept")
        assert response.status_code == 409
        assert response.json()["detail"] == "Finish your current errand before accepting another one."
        lookup.return_value = {"display_name": "Name", "contact_preference": "TELEGRAM", "contact": "@name"}
        for user, other in (("requester", "courier"), ("courier", "requester")):
            caller(user)
            assert client.get(f"/api/v1/orders/{first}/contact").json() == lookup.return_value
            assert lookup.call_args.args[1] == other
        lookup.reset_mock()
        caller("stranger")
        assert client.get(f"/api/v1/orders/{first}/contact").status_code == 403
        assert client.post(f"/api/v1/orders/{first}/retry-credit").status_code == 403
        lookup.assert_not_called()
        caller("admin", "ADMIN")
        assert client.post(f"/api/v1/orders/{first}/retry-credit").status_code == 409


def test_migration_upgrades_existing_tables_and_can_be_reapplied(engine):
    from pathlib import Path
    sql = (Path(__file__).resolve().parents[1] / "migrations/001_review_fixes.sql").read_text()
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX uq_orders_active_courier"))
        conn.execute(text("ALTER TABLE orders DROP COLUMN credit_error"))
        conn.execute(text("ALTER TABLE order_saga_steps DROP COLUMN failed_at"))
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.exec_driver_sql(sql)
        conn.exec_driver_sql(sql)
        conn.execute(select(orders.c.credit_error))
        conn.execute(select(order_saga_steps.c.failed_at))
    first, second = seed(engine), seed(engine)
    with engine.begin() as conn:
        q.assign_courier(conn, first, courier_user_id="courier")
    with pytest.raises(IntegrityError), engine.begin() as conn:
        q.assign_courier(conn, second, courier_user_id="courier")
