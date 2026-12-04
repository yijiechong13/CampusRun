"""End-to-end checks of registration and the order saga against a running stack.

Run from the repository root once the stack is up and suppliers are seeded:

    python tests/e2e/saga_e2e.py

Covers: starting credits arriving over RabbitMQ, the happy path (reserve,
accept, deliver, confirm, transfer), cancellation (the compensating release)
and a rejected reservation (insufficient credits). Uses only the standard
library. Exits non-zero on the first failed check.
"""
import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

HOST = os.getenv("BASE_HOST", "127.0.0.1")
USER, CREDIT, ORDER, SUPPLIER = (f"http://{HOST}:{port}" for port in (8000, 8002, 8003, 8001))
PASSWORD = "Passw0rd!Passw0rd"
OPEN = build_opener(ProxyHandler({}))  # talk to localhost directly, ignoring any proxy


def call(method, url, token=None, body=None, headers=None):
    request = Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                      headers={"Content-Type": "application/json", **(headers or {}),
                               **({"Authorization": f"Bearer {token}"} if token else {})})
    try:
        with OPEN.open(request, timeout=10) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, json.load(error)


def wait_for(fetch, done, timeout=30):
    deadline = time.time() + timeout
    while True:
        value = fetch()
        if done(value):
            return value
        if time.time() > deadline:
            raise AssertionError(f"timed out; last value: {value}")
        time.sleep(0.5)


def new_user(name):
    email = f"{name}{uuid.uuid4().hex[:6]}@u.nus.edu"
    status, user = call("POST", f"{USER}/api/v1/users/register",
                        body={"email": email, "password": PASSWORD, "display_name": name})
    assert status == 201, user
    _, login = call("POST", f"{USER}/api/v1/users/login", body={"email": email, "password": PASSWORD})
    return {"id": user["id"], "token": login["access_token"]}


def balances(user):
    body = call("GET", f"{CREDIT}/api/v1/credits/me", user["token"])[1]
    return body.get("available_balance"), body.get("reserved_balance")


def order_status(user, order_id):
    return call("GET", f"{ORDER}/api/v1/orders/{order_id}", user["token"])[1]["status"]


def wait_status(user, order_id, *wanted):
    return wait_for(lambda: order_status(user, order_id), lambda status: status in wanted)


def create_order(user, supplier, amount=1):
    deadline = datetime.now(timezone.utc) + timedelta(hours=1)
    if supplier.get("closes_at"):  # the API needs the deadline 10 minutes before closing
        deadline = min(deadline, datetime.fromisoformat(supplier["closes_at"]) - timedelta(minutes=15))
    status, body = call("POST", f"{ORDER}/api/v1/orders", user["token"], body={
        "supplier_id": supplier["id"], "item_description": "Chicken rice",
        "delivery_location": "COM1", "credit_amount": amount, "expires_at": deadline.isoformat()},
        headers={"Idempotency-Key": str(uuid.uuid4())})
    assert status in (200, 201, 202), body
    return body["id"]


def main():
    print("-- registration: starting credits arrive via user.registered")
    requester, courier = new_user("req"), new_user("cou")
    for user in (requester, courier):
        wait_for(lambda: balances(user), lambda b: b == (20, 0))

    suppliers = call("GET", f"{SUPPLIER}/api/v1/suppliers?page_size=100", requester["token"])[1]["items"]
    open_now = [s for s in suppliers if s["is_active"] and s["is_open_now"]]
    # Prefer suppliers that never close, so the test passes at any hour.
    supplier = next((s for s in open_now if not s.get("closes_at")), None) or open_now[0]

    print("-- happy path: reserve -> accept -> deliver -> confirm -> transfer")
    order_id = create_order(requester, supplier)
    assert wait_status(requester, order_id, "OPEN", "REJECTED") == "OPEN"
    assert balances(requester) == (19, 1)
    _, switched = call("PATCH", f"{USER}/api/v1/users/{courier['id']}/role-mode", courier["token"],
                       body={"active_role_mode": "COURIER"})
    courier["token"] = switched["access_token"]
    for action in ("accept", "pickup", "deliver"):
        status, body = call("POST", f"{ORDER}/api/v1/orders/{order_id}/{action}", courier["token"])
        assert status == 200, (action, body)
    status, body = call("POST", f"{ORDER}/api/v1/orders/{order_id}/confirm", requester["token"])
    assert status in (200, 202), body
    assert wait_status(requester, order_id, "COMPLETED") == "COMPLETED"
    assert balances(requester) == (19, 0) and balances(courier) == (21, 0)

    print("-- compensation: cancelling releases the reservation")
    order_id = create_order(requester, supplier)
    assert wait_status(requester, order_id, "OPEN") == "OPEN"
    status, body = call("POST", f"{ORDER}/api/v1/orders/{order_id}/cancel", requester["token"])
    assert status in (200, 202), body
    assert wait_status(requester, order_id, "CANCELLED") == "CANCELLED"
    assert balances(requester) == (19, 0)

    print("-- insufficient credits rejects the order")
    order_id = create_order(requester, supplier, amount=500)
    assert wait_status(requester, order_id, "REJECTED") == "REJECTED"
    assert balances(requester) == (19, 0)
    print("OK: all saga checks passed")


if __name__ == "__main__":
    main()
