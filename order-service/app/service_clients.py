"""Small HTTP clients for Supplier snapshots and User contact lookups."""

import json
from datetime import datetime
from http.client import HTTPException as HTTPProtocolError
from typing import NamedTuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
from uuid import UUID

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, Field, StrictBool

from .api_schemas import ContactResponse, RequiredText


def _request_json(url: str, headers: dict, payload: dict | None = None):
    body = json.dumps(payload).encode() if payload is not None else None
    request = Request(url, data=body, headers={"Content-Type": "application/json", **headers})
    with urlopen(request, timeout=5) as response:
        return json.load(response)


class _Place(BaseModel):
    name: RequiredText
    parent_name: str | None = None


class _Supplier(BaseModel):
    id: UUID
    name: RequiredText = Field(max_length=200)
    place: _Place
    floor: str | None = None
    location_description: str | None = None
    pickup_instructions: str | None = None
    is_active: StrictBool
    is_open_now: StrictBool
    # End of the current shift; null when the supplier never closes.
    closes_at: AwareDatetime | None = None


class SupplierSnapshot(NamedTuple):
    name: str
    pickup_location: str
    closes_at: datetime | None


def supplier_snapshot(base_url: str, supplier_id: str, token: str) -> SupplierSnapshot:
    """Validate supplier identity/availability and snapshot server-owned pickup details.

    closes_at is not stored on the order; create_order uses it once to keep the
    acceptance deadline before the store shuts.
    """
    try:
        supplier_id = str(UUID(supplier_id))
    except ValueError:
        raise HTTPException(422, "supplier_id must be a UUID.") from None
    try:
        supplier = _Supplier.model_validate(_request_json(
            f"{base_url.rstrip('/')}/api/v1/suppliers/{supplier_id}",
            {"Authorization": token},
        ))
        if str(supplier.id) != supplier_id:
            raise ValueError("Supplier identity mismatch")
    except HTTPError as error:
        code = error.code if error.code in (401, 403, 404, 422) else 502
        raise HTTPException(code, "Supplier lookup was rejected.") from None
    except (URLError, TimeoutError, OSError, HTTPProtocolError):
        raise HTTPException(503, "Supplier Service is unavailable.") from None
    except (ValueError, UnicodeError):
        raise HTTPException(502, "Supplier Service returned invalid details.") from None
    if not supplier.is_active or not supplier.is_open_now:
        raise HTTPException(409, "Supplier is inactive or currently closed.")
    location = ", ".join(part.strip() for part in (
        supplier.place.parent_name, supplier.place.name, supplier.floor,
        supplier.location_description, supplier.pickup_instructions,
    ) if part and part.strip())
    return SupplierSnapshot(supplier.name, location, supplier.closes_at)


def user_contact(base_url: str, user_id: str, service_key: str) -> ContactResponse:
    try:
        return ContactResponse.model_validate(_request_json(
            f"{base_url.rstrip('/')}/api/v1/internal/users/{quote(user_id, safe='')}/contact",
            {"X-Service-Key": service_key}))
    except HTTPError:
        raise HTTPException(502, "Contact lookup was rejected.") from None
    except (URLError, TimeoutError, OSError, HTTPProtocolError):
        raise HTTPException(503, "User Service is unavailable.") from None
    except (ValueError, UnicodeError):
        raise HTTPException(502, "User Service returned invalid contact details.") from None
