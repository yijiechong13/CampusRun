"""Consume domain events for Credit Service from RabbitMQ.

Run independently: python -m app.consumer.

Topology (declared here, idempotently, at startup):

    campusrun.events --user.registered--------------------> credit.signup.queue
    campusrun.events --order.created / order.cancelled /
                       order.expired / order.receipt_confirmed --> credit.orders.queue
    each queue --dead-letter--> campusrun.dlx --> credit.signup.dlq / credit.orders.dlq

Order events are the Credit side of the order saga. Each one is applied in a
local transaction and answered with a reply event that Order Service consumes:

    order.created            -> reserve  -> credit.reserved | credit.reservation_failed
    order.cancelled/expired  -> release  -> credit.released   (the compensating action)
    order.receipt_confirmed  -> transfer -> credit.transferred
    anything not possible yet or inconsistent        -> credit.failed (Order retries later)

Failure handling:
- Malformed events can never succeed: they go straight to the dead-letter queue.
- Database outages are not the message's fault: the consumer holds the
  message and retries with backoff until the database is back.
- Any other error is requeued; after `MAX_DELIVERIES` attempts RabbitMQ
  dead-letters it (quorum queue delivery limit).

A message is acknowledged only after its transaction commits and its reply is
confirmed by the broker. A crash in between redelivers it; every operation is
idempotent (deduplicated registrations, per-order reservations, remembered
rejections), so the redelivery commits nothing new and resends the same reply.
"""
import json
import logging
import os
import time
from datetime import datetime, timezone
from uuid import uuid4

import pika
from pika.exceptions import AMQPError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, OperationalError

from .allocation import EventConflictError, consume_registration
from .credit_queries import (
    DuplicateReservationError,
    InsufficientCredits,
    ReservationNotFoundError,
    ReservationStateError,
    UserError,
    release_reservation,
    reserve_credits,
    transfer_reservation,
)
from .database import create_database_engine
from .schema import credit_reservations, reservation_rejections

logger = logging.getLogger(__name__)

EXCHANGE = "campusrun.events"
DEAD_LETTER_EXCHANGE = "campusrun.dlx"
MAX_DELIVERIES = int(os.getenv("CREDIT_CONSUMER_MAX_DELIVERIES", "5"))
PREFETCH = 10

USER_REGISTERED = "user.registered"
ORDER_CREATED = "order.created"
ORDER_CANCELLED = "order.cancelled"
ORDER_EXPIRED = "order.expired"
ORDER_RECEIPT_CONFIRMED = "order.receipt_confirmed"

# queue name -> (routing keys it is bound to, dead-letter key)
QUEUES = {
    "credit.signup.queue": ((USER_REGISTERED,), "credit.signup"),
    "credit.orders.queue": ((ORDER_CREATED, ORDER_CANCELLED, ORDER_EXPIRED,
                             ORDER_RECEIPT_CONFIRMED), "credit.orders"),
}

# Errors meaning "not possible right now or inconsistent": reported back so
# Order Service retries with backoff and, eventually, flags the order for an admin.
RETRYABLE_DOMAIN_ERRORS = (UserError, ReservationNotFoundError, ReservationStateError,
                           DuplicateReservationError)


class PoisonMessage(ValueError):
    """The message can never be processed; dead-letter it."""


def _envelope(body: bytes, expected_types: tuple[str, ...]) -> tuple[str, dict]:
    try:
        envelope = json.loads(body)
        event_id, data = envelope["event_id"], envelope["data"]
        event_type, version = envelope["type"], envelope["version"]
    except (ValueError, KeyError, TypeError) as error:
        raise PoisonMessage(f"malformed envelope: {type(error).__name__}") from error
    if event_type not in expected_types or version != 1:
        raise PoisonMessage(f"unsupported event {event_type!r} v{version!r}")
    if not isinstance(event_id, str) or not 0 < len(event_id) <= 100 or not isinstance(data, dict):
        raise PoisonMessage("invalid event_id or data")
    return event_id, data


def _text(data: dict, name: str, *, optional: bool = False) -> str | None:
    value = data.get(name)
    if value is None and optional:
        return None
    if not isinstance(value, str) or not 0 < len(value) <= 100:
        raise PoisonMessage(f"invalid {name}")
    return value


def new_event(event_type: str, data: dict) -> dict:
    return {"event_id": str(uuid4()), "type": event_type, "version": 1,
            "occurred_at": datetime.now(timezone.utc).isoformat(), "data": data}


# --- registration ----------------------------------------------------------

def parse_registration(body: bytes) -> tuple[str, str]:
    event_id, data = _envelope(body, (USER_REGISTERED,))
    return event_id, _text(data, "user_id")


def handle_registration(connection, body: bytes) -> list:
    event_id, user_id = parse_registration(body)
    try:
        consume_registration(connection, event_id, user_id)
    except EventConflictError as error:
        raise PoisonMessage(str(error)) from error
    return []


# --- order saga ------------------------------------------------------------

OPERATIONS = {
    ORDER_CREATED: "RESERVE",
    ORDER_CANCELLED: "RELEASE",
    ORDER_EXPIRED: "RELEASE",
    ORDER_RECEIPT_CONFIRMED: "TRANSFER",
}


def parse_order_event(body: bytes) -> dict:
    _, data = _envelope(body, tuple(OPERATIONS))
    amount = data.get("credit_amount")
    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        raise PoisonMessage("invalid credit_amount")
    return {
        "order_id": _text(data, "order_id"),
        "job_id": _text(data, "job_id"),
        "requester_user_id": _text(data, "requester_user_id"),
        "courier_user_id": _text(data, "courier_user_id", optional=True),
        "credit_amount": amount,
    }


def _reservation_snapshot(row: dict) -> dict:
    return {key: row[key] for key in
            ("order_id", "requester_user_id", "courier_user_id", "amount", "status")}


def _reserve(connection, order: dict) -> tuple[str, dict]:
    order_id = order["order_id"]
    existing = connection.execute(select(credit_reservations).where(
        credit_reservations.c.order_id == order_id)).mappings().one_or_none()
    if existing is None:
        # A rejection is remembered so a redelivery answers the same way even
        # if the requester's balance has changed since.
        rejected = connection.execute(select(reservation_rejections).where(
            reservation_rejections.c.order_id == order_id)).mappings().one_or_none()
        if rejected is not None:
            return "credit.reservation_failed", {"error_code": rejected["error_code"]}
    try:
        with connection.begin_nested():
            reservation = reserve_credits(
                connection, order_id=order_id, requester_user_id=order["requester_user_id"],
                amount=order["credit_amount"], idempotency_key=f"order:{order_id}:reserve")
    except InsufficientCredits:
        connection.execute(insert(reservation_rejections).values(
            order_id=order_id, error_code="INSUFFICIENT_CREDITS")
            .on_conflict_do_nothing(index_elements=["order_id"]))
        return "credit.reservation_failed", {"error_code": "INSUFFICIENT_CREDITS"}
    return "credit.reserved", {"reservation": _reservation_snapshot(reservation)}


def _release(connection, order: dict) -> tuple[str, dict]:
    reservation = release_reservation(
        connection, order_id=order["order_id"], requester_user_id=order["requester_user_id"],
        idempotency_key=f"order:{order['order_id']}:release")
    return "credit.released", {"reservation": _reservation_snapshot(reservation)}


def _transfer(connection, order: dict) -> tuple[str, dict]:
    if order["courier_user_id"] is None:
        raise PoisonMessage("transfer requires courier_user_id")
    reservation = transfer_reservation(
        connection, order_id=order["order_id"], requester_user_id=order["requester_user_id"],
        courier_user_id=order["courier_user_id"],
        idempotency_key=f"order:{order['order_id']}:transfer")
    return "credit.transferred", {"reservation": _reservation_snapshot(reservation)}


APPLY = {"RESERVE": _reserve, "RELEASE": _release, "TRANSFER": _transfer}


def handle_order_event(connection, routing_key: str, body: bytes) -> list:
    order = parse_order_event(body)
    operation = OPERATIONS[routing_key]
    base = {"order_id": order["order_id"], "job_id": order["job_id"], "operation": operation}
    try:
        with connection.begin_nested():
            reply_type, payload = APPLY[operation](connection, order)
    except RETRYABLE_DOMAIN_ERRORS as error:
        logger.warning("order event not applied order=%s operation=%s error=%s",
                       order["order_id"], operation, type(error).__name__)
        reply_type, payload = "credit.failed", {"error_code": type(error).__name__}
    return [(reply_type, new_event(reply_type, {**base, **payload}))]


# --- dispatch --------------------------------------------------------------

def handle(engine, routing_key: str, body: bytes) -> list:
    """Apply one event in its own transaction and return the replies to publish."""
    with engine.begin() as connection:
        if routing_key == USER_REGISTERED:
            return handle_registration(connection, body)
        if routing_key in OPERATIONS:
            return handle_order_event(connection, routing_key, body)
    raise PoisonMessage(f"no handler for routing key {routing_key!r}")


def declare_topology(channel) -> None:
    channel.exchange_declare(EXCHANGE, exchange_type="topic", durable=True)
    channel.exchange_declare(DEAD_LETTER_EXCHANGE, exchange_type="topic", durable=True)
    for queue, (keys, dead_letter_key) in QUEUES.items():
        dlq = queue.removesuffix(".queue") + ".dlq"
        channel.queue_declare(dlq, durable=True, arguments={"x-queue-type": "quorum"})
        channel.queue_bind(dlq, DEAD_LETTER_EXCHANGE, routing_key=dead_letter_key)
        channel.queue_declare(queue, durable=True, arguments={
            # Quorum queues are replicated and count redeliveries per message.
            "x-queue-type": "quorum",
            "x-delivery-limit": MAX_DELIVERIES,
            "x-dead-letter-exchange": DEAD_LETTER_EXCHANGE,
            "x-dead-letter-routing-key": dead_letter_key,
        })
        for key in keys:
            channel.queue_bind(queue, EXCHANGE, routing_key=key)


def publish(channel, routing_key: str, envelope: dict) -> None:
    channel.basic_publish(
        exchange=EXCHANGE, routing_key=routing_key, body=json.dumps(envelope).encode(),
        properties=pika.BasicProperties(
            content_type="application/json", delivery_mode=pika.DeliveryMode.Persistent,
            message_id=envelope["event_id"], type=envelope["type"]),
        mandatory=True)


def is_database_outage(error: Exception) -> bool:
    return isinstance(error, OperationalError) or (
        isinstance(error, DBAPIError) and error.connection_invalidated)


def make_callback(engine, reply_channel):
    def on_message(channel, method, properties, body):
        message_id = properties.message_id
        delay = 1
        while True:
            try:
                replies = handle(engine, method.routing_key, body)
                for reply_key, envelope in replies:
                    # Confirmed before the ack: a crash here redelivers the
                    # event, which is idempotent and produces the same reply.
                    publish(reply_channel, reply_key, envelope)
            except PoisonMessage as error:
                logger.error("dead-lettering message=%s key=%s reason=%s",
                             message_id, method.routing_key, error)
                channel.basic_nack(method.delivery_tag, requeue=False)
                return
            except AMQPError:
                raise  # Connection problem: reconnect; the message is redelivered.
            except Exception as error:  # noqa: BLE001 - classified below
                if is_database_outage(error):
                    logger.warning("database unavailable; holding message=%s for %ss",
                                   message_id, delay)
                    # connection.sleep keeps heartbeats flowing while we wait.
                    channel.connection.sleep(delay)
                    delay = min(delay * 2, 30)
                    continue
                logger.exception("handler failed message=%s; requeueing", message_id)
                channel.basic_nack(method.delivery_tag, requeue=True)
                return
            channel.basic_ack(method.delivery_tag)
            logger.info("consumed message=%s key=%s replies=%s", message_id,
                        method.routing_key, [key for key, _ in replies])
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
                reply_channel = connection.channel()
                reply_channel.confirm_delivery()
                channel.basic_qos(prefetch_count=PREFETCH)
                callback = make_callback(engine, reply_channel)
                for queue in QUEUES:
                    channel.basic_consume(queue, callback)
                logger.info("consuming %s", ", ".join(QUEUES))
                channel.start_consuming()
            except AMQPError as error:
                # Unacknowledged messages return to the queue when the
                # connection drops; they are redelivered after reconnecting.
                logger.warning("RabbitMQ unavailable (%s); reconnecting", type(error).__name__)
                time.sleep(2)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
