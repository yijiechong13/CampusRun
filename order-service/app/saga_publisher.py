"""Publish order saga steps to RabbitMQ: python -m app.saga_publisher.

`order_saga_steps` holds one row per credit operation of an order. Each row is
written in the same transaction as the order change that needs it, so the
table also acts as the transactional outbox. This process publishes due steps
as order events; Credit Service answers with credit.* replies, which
`app.consumer` applies to complete the step.

    RESERVE  -> order.created
    RELEASE  -> order.cancelled | order.expired   (compensates a reservation)
    TRANSFER -> order.receipt_confirmed

Latency and throughput:
- A database trigger sends NOTIFY when a step is committed, so the publisher
  wakes immediately instead of polling. It still checks every
  `SAGA_POLL_FALLBACK_SECONDS`, because notifications are not durable and
  timed retries create no new rows.
- Up to `SAGA_PUBLISH_BATCH_SIZE` steps are published per database transaction.
  If the process crashes mid-batch, the batch is published again; consumers
  are idempotent, so the cost is redundant messages, not wrong balances.
- Several replicas can run at once: `SKIP LOCKED` gives each its own steps.

A published step waits `CREDIT_REPLY_TIMEOUT_SECONDS` for its reply and is then
published again with the same event ID (Credit Service is idempotent). After
`CREDIT_JOB_MAX_ATTEMPTS` publications without success the step is marked
failed, the order shows `credit_error`, and an admin can retry it.
"""

import json
import logging
import os
import signal
from datetime import timedelta
from threading import Event

import pika
import psycopg
from pika.exceptions import AMQPError, NackError, UnroutableError
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from . import order_queries as queries
from .database import SAGA_STEPS_CHANNEL, create_database_engine

logger = logging.getLogger(__name__)

EXCHANGE = "campusrun.events"


def database_now(connection):
    return connection.execute(select(func.clock_timestamp())).scalar_one()


def routing_key_for(step: dict) -> str | None:
    """The order event that asks Credit Service for this step, or None if inconsistent."""
    return {
        ("RESERVE", "RESERVING"): "order.created",
        ("RELEASE", "CANCELLING"): "order.cancelled",
        ("RELEASE", "EXPIRING"): "order.expired",
        ("TRANSFER", "COMPLETING"): "order.receipt_confirmed",
    }.get((step["operation"], step["order_status"]))


def credit_event(routing_key: str, step: dict) -> dict:
    # The step ID is the event ID, so a republished step is the same event.
    return {
        "event_id": step["id"],
        "type": routing_key,
        "version": 1,
        "occurred_at": step["created_at"].isoformat(),
        "data": {
            "order_id": step["order_id"],
            "job_id": step["id"],
            "requester_user_id": step["requester_user_id"],
            "courier_user_id": step["courier_user_id"],
            "credit_amount": step["credit_amount"],
        },
    }


def dispatch_batch(engine, publish, max_attempts: int = 10,
                   reply_timeout: timedelta = timedelta(seconds=30), batch_size: int = 50) -> int:
    """Publish up to batch_size due steps in one transaction, holding their order locks.

    Returns how many steps were handled (published, rescheduled or flagged).
    """
    with engine.begin() as connection:
        steps = queries.get_pending_credit_jobs(connection, now=database_now(connection),
                                                batch_size=batch_size)
        if not steps:
            return 0
        now = database_now(connection)
        for step in steps:
            routing_key = routing_key_for(step)
            if step["attempts"] >= max_attempts or routing_key is None:
                code = "CREDIT_STATE_MISMATCH" if routing_key is None else (
                    step["last_error_code"] or "NO_CREDIT_REPLY")
                queries.fail_credit_job(connection, step, now=now, error_code=code)
                logger.error("credit needs attention step=%s order=%s error=%s",
                             step["id"], step["order_id"], code)
                continue
            try:
                publish(routing_key, credit_event(routing_key, step))
            except (UnroutableError, NackError) as error:
                # The broker is up but refused the event: retry this step later.
                code = type(error).__name__
                delay = min(300, 2 ** min(step["attempts"] + 1, 8))
                queries.reschedule_credit_job(connection, step["id"], last_error_code=code,
                                              next_attempt_at=now + timedelta(seconds=delay))
                logger.warning("publish refused step=%s order=%s error=%s",
                               step["id"], step["order_id"], code)
                continue
            queries.mark_credit_job_published(connection, step["id"],
                                              next_attempt_at=now + reply_timeout)
        logger.info("published batch size=%s", len(steps))
        return len(steps)


def dispatch_one(engine, publish, max_attempts: int = 10,
                 reply_timeout: timedelta = timedelta(seconds=30)) -> bool:
    """Publish a single due step; True if there was one."""
    return dispatch_batch(engine, publish, max_attempts, reply_timeout, batch_size=1) > 0


def connect(url: str):
    connection = pika.BlockingConnection(pika.URLParameters(url))
    channel = connection.channel()
    channel.exchange_declare(EXCHANGE, exchange_type="topic", durable=True)
    channel.confirm_delivery()

    def publish(routing_key: str, envelope: dict) -> None:
        channel.basic_publish(
            exchange=EXCHANGE, routing_key=routing_key, body=json.dumps(envelope).encode(),
            properties=pika.BasicProperties(
                content_type="application/json", delivery_mode=pika.DeliveryMode.Persistent,
                message_id=envelope["event_id"], type=envelope["type"]),
            # Unroutable (Credit's queue not bound yet) raises instead of dropping.
            mandatory=True)

    return connection, publish


def listen(engine) -> psycopg.Connection:
    """A dedicated connection that receives NOTIFY for new saga steps."""
    dsn = engine.url.set(drivername="postgresql").render_as_string(hide_password=False)
    listener = psycopg.connect(dsn, autocommit=True)
    listener.execute(f"LISTEN {SAGA_STEPS_CHANNEL}")
    return listener


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("pika").setLevel(logging.WARNING)
    engine = create_database_engine()
    url = os.environ["RABBITMQ_URL"]
    max_attempts = int(os.getenv("CREDIT_JOB_MAX_ATTEMPTS", "10"))
    reply_timeout = timedelta(seconds=float(os.getenv("CREDIT_REPLY_TIMEOUT_SECONDS", "30")))
    batch_size = int(os.getenv("SAGA_PUBLISH_BATCH_SIZE", "50"))
    fallback = float(os.getenv("SAGA_POLL_FALLBACK_SECONDS", "5"))
    if max_attempts < 1 or reply_timeout <= timedelta(0) or batch_size < 1 or fallback <= 0:
        raise ValueError("Attempts, reply timeout, batch size and fallback poll must be positive")
    stop = Event()
    for event in (signal.SIGTERM, signal.SIGINT):
        signal.signal(event, lambda *_: stop.set())
    connection = publish = listener = None
    try:
        while not stop.is_set():
            try:
                if listener is None or listener.closed:
                    listener = listen(engine)
                if connection is None or connection.is_closed:
                    connection, publish = connect(url)
                    logger.info("connected to RabbitMQ")
                handled = dispatch_batch(engine, publish, max_attempts, reply_timeout, batch_size)
                connection.process_data_events(0)  # Service heartbeats.
                if handled == 0:
                    # Sleep until a step is committed, or the fallback interval passes.
                    for _ in listener.notifies(timeout=fallback, stop_after=1):
                        pass
            except AMQPError as error:
                # The open transaction rolled back; its steps are retried after reconnecting.
                logger.warning("RabbitMQ unavailable (%s); retrying", type(error).__name__)
                connection = None
                stop.wait(1)
            except (SQLAlchemyError, psycopg.Error) as error:
                logger.warning("Saga steps unavailable; retrying error=%s", type(error).__name__)
                if listener is not None:
                    listener.close()
                listener = None
                stop.wait(1)
    finally:
        if connection is not None and connection.is_open:
            connection.close()
        if listener is not None:
            listener.close()
        engine.dispose()


if __name__ == "__main__":
    main()
