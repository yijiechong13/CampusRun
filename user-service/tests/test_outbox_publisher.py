import json

from pika.exceptions import UnroutableError

from app.database import Database, user_outbox
from app.outbox_publisher import EXCHANGE, USER_REGISTERED, publish_batch


class FakeChannel:
    def __init__(self, fail=None):
        self.published, self.fail = [], fail

    def basic_publish(self, exchange, routing_key, body, properties, mandatory):
        if self.fail:
            raise self.fail
        self.published.append((exchange, routing_key, json.loads(body), properties, mandatory))


def make_database(tmp_path):
    database = Database(f"sqlite:///{tmp_path / 'users.db'}")
    database.initialize()
    database.create_user({
        "id": "user-1", "email": "a@u.nus.edu", "password_hash": "x", "display_name": "A",
        "auth_role": "USER", "active_role_mode": "REQUESTER", "account_status": "ACTIVE",
        "created_at": "2026-12-01T00:00:00Z",
    })
    return database


def outbox_row(database):
    with database.engine.connect() as connection:
        return connection.execute(user_outbox.select()).mappings().one()


def test_publishes_versioned_event_and_marks_row_delivered(tmp_path):
    database = make_database(tmp_path)
    channel = FakeChannel()

    assert publish_batch(database, channel) == 1

    exchange, key, body, properties, mandatory = channel.published[0]
    assert (exchange, key, mandatory) == (EXCHANGE, USER_REGISTERED, True)
    assert body["type"] == "user.registered" and body["version"] == 1
    assert body["data"] == {"user_id": "user-1"}
    assert properties.message_id == body["event_id"]
    assert outbox_row(database)["delivered_at"] is not None
    assert publish_batch(database, channel) == 0  # Not sent twice.


def test_unroutable_event_stays_in_outbox_with_backoff(tmp_path):
    database = make_database(tmp_path)

    assert publish_batch(database, FakeChannel(fail=UnroutableError([]))) == 0

    row = outbox_row(database)
    assert row["delivered_at"] is None
    assert row["attempts"] == 1 and row["next_attempt_at"] is not None
