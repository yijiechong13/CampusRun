"""Publish committed registration events from the transactional outbox to RabbitMQ.

Run independently: python -m app.outbox_publisher.

The outbox row is written in the same transaction as the user, so an event
exists if and only if the user does. This worker relays those rows to the
`campusrun.events` topic exchange. User Service does not know who consumes
them: subscribers bind their own queues.

Delivery is at-least-once. A row is marked delivered only after RabbitMQ
confirms the message; a crash between the confirm and the update republishes
it, so consumers deduplicate by `event_id`.
"""
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import pika
from pika.exceptions import AMQPError, NackError, UnroutableError
from sqlalchemy import or_, select, update
from sqlalchemy.exc import SQLAlchemyError

from .database import Database, user_outbox

logger = logging.getLogger(__name__)

EXCHANGE = "campusrun.events"
USER_REGISTERED = "user.registered"


def registration_envelope(row) -> dict:
    """The versioned event body every consumer receives."""
    return {
        "event_id": row["event_id"],
        "type": USER_REGISTERED,
        "version": 1,
        "occurred_at": row["occurred_at"],
        "data": {"user_id": row["user_id"]},
    }


def open_channel(url: str):
    connection = pika.BlockingConnection(pika.URLParameters(url))
    channel = connection.channel()
    # Declaring is idempotent; publishers own the exchange they publish to.
    channel.exchange_declare(EXCHANGE, exchange_type="topic", durable=True)
    # Publisher confirms: basic_publish returns only after the broker has
    # accepted (and, for durable queues, persisted) the message.
    channel.confirm_delivery()
    return connection, channel


def publish(channel, routing_key: str, envelope: dict) -> None:
    channel.basic_publish(
        exchange=EXCHANGE,
        routing_key=routing_key,
        body=json.dumps(envelope).encode(),
        properties=pika.BasicProperties(
            content_type="application/json",
            delivery_mode=pika.DeliveryMode.Persistent,
            message_id=envelope["event_id"],
            type=envelope["type"],
        ),
        # Unroutable (no queue bound yet) raises instead of silently dropping,
        # so the row stays in the outbox and is retried.
        mandatory=True,
    )


def publish_batch(database, channel, limit: int = 20) -> int:
    published = 0
    for _ in range(limit):
        now = datetime.now(timezone.utc)
        with database.engine.begin() as connection:
            # Keep the row locked until the broker confirms, so parallel
            # publishers never send the same row at the same time.
            row = connection.execute(
                select(user_outbox).where(
                    user_outbox.c.delivered_at.is_(None),
                    or_(user_outbox.c.next_attempt_at.is_(None),
                        user_outbox.c.next_attempt_at <= now.isoformat()),
                ).order_by(user_outbox.c.occurred_at, user_outbox.c.event_id)
                .limit(1).with_for_update(skip_locked=True)
            ).mappings().one_or_none()
            if row is None:
                break
            attempts = row["attempts"] + 1
            try:
                publish(channel, USER_REGISTERED, registration_envelope(row))
            except (UnroutableError, NackError) as error:
                # The broker is up but refused the message: back off this row.
                logger.warning("publish refused event=%s attempt=%s error=%s",
                               row["event_id"], attempts, type(error).__name__)
                changes = {"attempts": attempts, "next_attempt_at": (
                    now + timedelta(seconds=min(300, 2 ** min(attempts, 8)))).isoformat()}
            else:
                changes = {"attempts": attempts, "delivered_at": now.isoformat()}
                published += 1
                logger.info("published event=%s key=%s attempt=%s",
                            row["event_id"], USER_REGISTERED, attempts)
            connection.execute(update(user_outbox).where(
                user_outbox.c.event_id == row["event_id"]).values(**changes))
    return published


def main():
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("pika").setLevel(logging.WARNING)
    database = Database(os.environ["DATABASE_URL"])
    url = os.environ["RABBITMQ_URL"]
    connection = channel = None
    try:
        while True:
            try:
                if connection is None or connection.is_closed:
                    connection, channel = open_channel(url)
                    logger.info("connected to RabbitMQ")
                publish_batch(database, channel)
                connection.sleep(1)  # Services heartbeats while idle.
            except AMQPError as error:
                # Connection-level failure: the open transaction rolled back,
                # so the row is untouched and will be sent after reconnecting.
                logger.warning("RabbitMQ unavailable (%s); retrying", type(error).__name__)
                connection = None
                time.sleep(2)
            except SQLAlchemyError:
                logger.warning("Outbox database unavailable; retrying")
                time.sleep(1)
    finally:
        if connection is not None and connection.is_open:
            connection.close()
        database.close()


if __name__ == "__main__":
    main()
