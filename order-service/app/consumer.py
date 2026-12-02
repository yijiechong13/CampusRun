"""Apply Credit Service replies to the order saga: python -m app.consumer.

Topology (declared here, idempotently, at startup):

    campusrun.events --credit.reserved / credit.reservation_failed /
                       credit.released / credit.transferred / credit.failed--> order.credit.queue
    order.credit.queue --dead-letter--> campusrun.dlx --order.credit--> order.credit.dlq

    credit.reserved            -> RESERVING  -> OPEN (or EXPIRING if the deadline passed,
                                                 which queues a compensating RELEASE)
    credit.reservation_failed  -> RESERVING  -> REJECTED
    credit.released            -> CANCELLING -> CANCELLED, EXPIRING -> EXPIRED
    credit.transferred         -> COMPLETING -> COMPLETED
    credit.failed              -> job stays pending; the worker republishes after a backoff

Replies are idempotent: one for an already finished job is acknowledged and
ignored. Malformed replies, replies for unknown jobs and replies whose
reservation does not match the order are never applied.
"""
import json
import logging
import os
import time

import pika
from pika.exceptions import AMQPError
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError, OperationalError

from . import order_queries as queries
from .database import create_database_engine
from .schema import order_saga_steps, orders

logger = logging.getLogger(__name__)

EXCHANGE = "campusrun.events"
DEAD_LETTER_EXCHANGE = "campusrun.dlx"
QUEUE = "order.credit.queue"
DLQ = "order.credit.dlq"
DLQ_KEY = "order.credit"
MAX_DELIVERIES = int(os.getenv("ORDER_CONSUMER_MAX_DELIVERIES", "5"))
PREFETCH = 10

# reply -> (operation it answers, reservation status it must report)
SUCCESS = {
    "credit.reserved": ("RESERVE", "RESERVED"),
    "credit.released": ("RELEASE", "RELEASED"),
    "credit.transferred": ("TRANSFER", "TRANSFERRED"),
}
REPLIES = (*SUCCESS, "credit.reservation_failed", "credit.failed")


class PoisonMessage(ValueError):
    """The message can never be applied; dead-letter it."""


def _text(data: dict, name: str) -> str:
    value = data.get(name)
    if not isinstance(value, str) or not 0 < len(value) <= 100:
        raise PoisonMessage(f"invalid {name}")
    return value


def parse_reply(routing_key: str, body: bytes) -> dict:
    try:
        envelope = json.loads(body)
        event_type, version, data = envelope["type"], envelope["version"], envelope["data"]
    except (ValueError, KeyError, TypeError) as error:
        raise PoisonMessage(f"malformed envelope: {type(error).__name__}") from error
    if event_type != routing_key or event_type not in REPLIES or version != 1:
        raise PoisonMessage(f"unsupported reply {event_type!r} v{version!r}")
    if not isinstance(data, dict):
        raise PoisonMessage("invalid data")
    reply = {"type": event_type, "job_id": _text(data, "job_id"),
             "order_id": _text(data, "order_id"), "operation": _text(data, "operation")}
    if event_type in SUCCESS:
        if not isinstance(data.get("reservation"), dict):
            raise PoisonMessage("missing reservation")
        reply["reservation"] = data["reservation"]
    else:
        reply["error_code"] = _text(data, "error_code")
    return reply


def reservation_matches(reservation: dict, job: dict, status: str) -> bool:
    return (reservation.get("order_id") == job["order_id"]
            and reservation.get("requester_user_id") == job["requester_user_id"]
            and reservation.get("amount") == job["credit_amount"]
            and reservation.get("status") == status
            and (job["operation"] != "TRANSFER"
                 or reservation.get("courier_user_id") == job["courier_user_id"]))


def apply_reply(connection, reply: dict) -> str:
    """Apply one reply in the caller's transaction and say what happened."""
    job = connection.execute(
        select(order_saga_steps, orders.c.requester_user_id, orders.c.courier_user_id,
               orders.c.credit_amount, orders.c.status.label("order_status"))
        .join(orders, orders.c.id == order_saga_steps.c.order_id)
        .where(order_saga_steps.c.id == reply["job_id"])
    ).mappings().one_or_none()
    if job is None or job["order_id"] != reply["order_id"] or job["operation"] != reply["operation"]:
        raise PoisonMessage("reply does not match a credit job")
    # Lock the order, then re-read the job, matching the worker and API lock order.
    connection.execute(select(orders.c.id).where(orders.c.id == job["order_id"]).with_for_update())
    job = {**job, **connection.execute(
        select(order_saga_steps).where(order_saga_steps.c.id == job["id"])).mappings().one()}
    if job["completed_at"] is not None:
        return "duplicate"
    if job["failed_at"] is not None:
        return "awaiting admin retry"
    now = connection.execute(select(func.clock_timestamp())).scalar_one()

    if reply["type"] == "credit.failed":
        queries.record_credit_failure(connection, job["id"], error_code=reply["error_code"], now=now)
        return "will retry"
    if reply["type"] == "credit.reservation_failed":
        if job["operation"] != "RESERVE":
            raise PoisonMessage("reservation_failed answers a RESERVE job only")
        queries.reject_order_reservation(connection, job["id"], rejected_at=now,
                                         error_code=reply["error_code"])
        return "rejected"
    operation, status = SUCCESS[reply["type"]]
    if operation != job["operation"]:
        raise PoisonMessage("reply type does not match the job operation")
    if not reservation_matches(reply["reservation"], job, status):
        # Never complete an order on a reservation that is not its own.
        queries.fail_credit_job(connection, job, now=now, error_code="RESERVATION_MISMATCH")
        return "mismatch flagged"
    try:
        updated = queries.complete_credit_job(connection, job["id"], completed_at=now)
    except queries.OrderStateError:
        return "stale"
    return updated["status"]


def handle(engine, routing_key: str, body: bytes) -> str:
    reply = parse_reply(routing_key, body)
    with engine.begin() as connection:
        return apply_reply(connection, reply)


def declare_topology(channel) -> None:
    channel.exchange_declare(EXCHANGE, exchange_type="topic", durable=True)
    channel.exchange_declare(DEAD_LETTER_EXCHANGE, exchange_type="topic", durable=True)
    channel.queue_declare(DLQ, durable=True, arguments={"x-queue-type": "quorum"})
    channel.queue_bind(DLQ, DEAD_LETTER_EXCHANGE, routing_key=DLQ_KEY)
    channel.queue_declare(QUEUE, durable=True, arguments={
        "x-queue-type": "quorum",
        "x-delivery-limit": MAX_DELIVERIES,
        "x-dead-letter-exchange": DEAD_LETTER_EXCHANGE,
        "x-dead-letter-routing-key": DLQ_KEY,
    })
    for key in REPLIES:
        channel.queue_bind(QUEUE, EXCHANGE, routing_key=key)


def is_database_outage(error: Exception) -> bool:
    return isinstance(error, OperationalError) or (
        isinstance(error, DBAPIError) and error.connection_invalidated)


def make_callback(engine):
    def on_message(channel, method, properties, body):
        message_id = properties.message_id
        delay = 1
        while True:
            try:
                outcome = handle(engine, method.routing_key, body)
            except PoisonMessage as error:
                logger.error("dead-lettering message=%s key=%s reason=%s",
                             message_id, method.routing_key, error)
                channel.basic_nack(method.delivery_tag, requeue=False)
                return
            except Exception as error:  # noqa: BLE001 - classified below
                if is_database_outage(error):
                    logger.warning("database unavailable; holding message=%s for %ss",
                                   message_id, delay)
                    channel.connection.sleep(delay)
                    delay = min(delay * 2, 30)
                    continue
                logger.exception("handler failed message=%s; requeueing", message_id)
                channel.basic_nack(method.delivery_tag, requeue=True)
                return
            channel.basic_ack(method.delivery_tag)
            logger.info("applied message=%s key=%s outcome=%s", message_id,
                        method.routing_key, outcome)
            return
    return on_message


def main():
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("pika").setLevel(logging.WARNING)
    engine = create_database_engine()
    parameters = pika.URLParameters(os.environ["RABBITMQ_URL"])
    try:
        while True:
            try:
                connection = pika.BlockingConnection(parameters)
                channel = connection.channel()
                declare_topology(channel)
                channel.basic_qos(prefetch_count=PREFETCH)
                channel.basic_consume(QUEUE, make_callback(engine))
                logger.info("consuming %s", QUEUE)
                channel.start_consuming()
            except AMQPError as error:
                logger.warning("RabbitMQ unavailable (%s); reconnecting", type(error).__name__)
                time.sleep(2)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
