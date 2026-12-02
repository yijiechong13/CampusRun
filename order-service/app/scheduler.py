"""Time-based order transitions: python -m app.scheduler.

Every second, expire `OPEN` orders whose acceptance deadline has passed and
auto-confirm `DELIVERED` orders after `AUTO_CONFIRM_RECEIPT_HOURS`. Each of
these writes a saga step (RELEASE or TRANSFER) in the same transaction, which
`app.saga_publisher` then publishes. This process never talks to RabbitMQ, so
it keeps running while the broker is down.
"""

import logging
import os
import signal
from datetime import timedelta
from threading import Event

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from . import order_queries as queries
from .database import create_database_engine

logger = logging.getLogger(__name__)


def database_now(connection):
    return connection.execute(select(func.clock_timestamp())).scalar_one()


def run_once(engine, window: timedelta) -> None:
    with engine.begin() as connection:
        queries.expire_open_orders(connection, now=database_now(connection))
        queries.auto_confirm_receipts(connection, now=database_now(connection), window=window)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    engine = create_database_engine()
    window = timedelta(hours=float(os.getenv("AUTO_CONFIRM_RECEIPT_HOURS", "24")))
    if window <= timedelta(0):
        raise ValueError("Auto-confirm hours must be positive")
    stop = Event()
    for event in (signal.SIGTERM, signal.SIGINT):
        signal.signal(event, lambda *_: stop.set())
    try:
        while not stop.is_set():
            try:
                run_once(engine, window)
            except SQLAlchemyError as error:
                logger.warning("Order database unavailable; retrying error=%s", type(error).__name__)
            stop.wait(1)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
