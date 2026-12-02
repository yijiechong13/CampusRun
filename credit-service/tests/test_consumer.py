import json

import pytest

from app.consumer import PoisonMessage, handle, parse_order_event, parse_registration


def envelope(event_type="user.registered", data=None, **overrides):
    body = {"event_id": "evt-1", "type": event_type, "version": 1,
            "occurred_at": "2026-12-01T00:00:00Z",
            "data": {"user_id": "user-1"} if data is None else data}
    body.update(overrides)
    return json.dumps(body).encode()


ORDER = {"order_id": "order-1", "job_id": "job-1", "requester_user_id": "requester",
         "courier_user_id": None, "credit_amount": 1}


def test_parses_registration_event():
    assert parse_registration(envelope()) == ("evt-1", "user-1")


@pytest.mark.parametrize("body", [
    b"not json",
    b"[]",
    envelope(data={}),
    envelope(event_type="order.created"),
    envelope(version=2),
    envelope(event_id=""),
    envelope(data={"user_id": 42}),
])
def test_rejects_registrations_that_can_never_succeed(body):
    with pytest.raises(PoisonMessage):
        parse_registration(body)


def test_parses_order_event():
    assert parse_order_event(envelope("order.created", ORDER)) == ORDER


@pytest.mark.parametrize("data", [
    {**ORDER, "credit_amount": 0},
    {**ORDER, "credit_amount": True},
    {**ORDER, "credit_amount": "1"},
    {key: value for key, value in ORDER.items() if key != "requester_user_id"},
    {**ORDER, "job_id": ""},
])
def test_rejects_order_events_that_can_never_succeed(data):
    with pytest.raises(PoisonMessage):
        parse_order_event(envelope("order.created", data))


def test_unknown_routing_key_is_poison():
    class Engine:
        def begin(self):
            from contextlib import nullcontext
            return nullcontext(None)

    with pytest.raises(PoisonMessage):
        handle(Engine(), "order.shipped", envelope("order.shipped", ORDER))
