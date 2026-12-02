"""Deduplicate registration events and grant the allocation atomically."""
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from .credit_queries import ensure_account
from .schema import processed_events


class EventConflictError(ValueError):
    """An event ID was reused for a different user: never retry it."""


def consume_registration(connection, event_id: str, user_id: str):
    created = connection.execute(
        insert(processed_events).values(event_id=event_id, user_id=user_id)
        .on_conflict_do_nothing(index_elements=["event_id"])
        .returning(processed_events.c.event_id)
    ).scalar_one_or_none()
    if created is None:
        existing = connection.execute(select(processed_events).where(
            processed_events.c.event_id == event_id)).mappings().one()
        if existing["user_id"] != user_id:
            raise EventConflictError("Event ID was already used for a different user.")
    # Account and deduplication marker commit together. Different event IDs for
    # the same user still cannot grant another allocation.
    account = ensure_account(connection, user_id)
    return {"duplicate": created is None, "user_id": account["user_id"]}
