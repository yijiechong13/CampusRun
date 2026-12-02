"""Response models for the credit endpoints."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


LedgerEntryType = Literal[
    "INITIAL_ALLOCATION",
    "CREDIT_RESERVED",
    "CREDIT_RELEASED",
    "CREDIT_TRANSFERRED_IN",
    "CREDIT_TRANSFERRED_OUT",
]


class CreditBalanceResponse(BaseModel):
    user_id: str
    available_balance: int
    reserved_balance: int
    created_at: datetime | None = None
    updated_at: datetime | None = None


class LedgerEntryResponse(BaseModel):
    id: str
    user_id: str
    order_id: str | None = None
    type: LedgerEntryType
    amount: int
    available_balance_after: int
    reserved_balance_after: int
    reservation_id: str | None = None
    idempotency_key: str | None = None
    created_at: datetime


class LedgerPageResponse(BaseModel):
    items: list[LedgerEntryResponse]
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)
    total: int = Field(ge=0)
    total_pages: int = Field(ge=0)
