"""Domain models, validation rules, and canonical request hashing."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from .errors import MissingIdempotencyKeyError, ValidationError

PRODUCT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ORDER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
IDEMPOTENCY_KEY_RE = re.compile(r"^[\x21-\x7E]{1,128}$")
CUSTOMER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@:-]{0,127}$")

MAX_LINE_ITEMS = 100
MAX_QTY_PER_ITEM = 1_000_000

VALID_ORDER_STATUSES = ("CONFIRMED", "CANCELLED", "FULFILLED")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def format_price(price_cents: int) -> str:
    """Format integer minor units as an exact decimal string with 2 decimal places."""
    sign = "-" if price_cents < 0 else ""
    abs_cents = abs(price_cents)
    return f"{sign}{abs_cents // 100}.{abs_cents % 100:02d}"


def validate_product_id(value: Any) -> str:
    if not isinstance(value, str):
        raise ValidationError("product_id must be a string.", code="INVALID_PRODUCT_ID")
    trimmed = value.strip()
    if not PRODUCT_ID_RE.match(trimmed):
        raise ValidationError(
            f"Invalid product_id '{value}'. Must match {PRODUCT_ID_RE.pattern}.",
            code="INVALID_PRODUCT_ID",
        )
    return trimmed


def validate_order_id(value: Any) -> str:
    if not isinstance(value, str):
        raise ValidationError("order_id must be a string.", code="INVALID_ORDER_ID")
    trimmed = value.strip()
    if not ORDER_ID_RE.match(trimmed):
        raise ValidationError(
            f"Invalid order_id '{value}'. Must match {ORDER_ID_RE.pattern}.",
            code="INVALID_ORDER_ID",
        )
    return trimmed


def validate_idempotency_key(value: Optional[str]) -> str:
    if value is None:
        raise MissingIdempotencyKeyError(
            "Idempotency-Key header is required for order creation."
        )
    trimmed = value.strip()
    if not trimmed:
        raise MissingIdempotencyKeyError(
            "Idempotency-Key header must not be empty."
        )
    if not IDEMPOTENCY_KEY_RE.match(trimmed):
        raise ValidationError(
            "Idempotency-Key must be 1..128 printable non-whitespace ASCII characters.",
            code="INVALID_IDEMPOTENCY_KEY",
        )
    return trimmed


def validate_positive_int(value: Any, field_name: str = "quantity") -> int:
    # Reject booleans explicitly because isinstance(True, int) is True in Python.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(
            f"{field_name} must be a positive integer.",
            code="INVALID_QUANTITY",
        )
    if value <= 0 or value > MAX_QTY_PER_ITEM:
        raise ValidationError(
            f"{field_name} must be between 1 and {MAX_QTY_PER_ITEM}, got {value}.",
            code="INVALID_QUANTITY",
        )
    return value


def validate_customer_id(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError("customer_id must be a string.", code="INVALID_CUSTOMER_ID")
    trimmed = value.strip()
    if not trimmed:
        raise ValidationError("customer_id must not be blank.", code="INVALID_CUSTOMER_ID")
    if not CUSTOMER_ID_RE.match(trimmed):
        raise ValidationError(
            f"Invalid customer_id '{value}'.",
            code="INVALID_CUSTOMER_ID",
        )
    return trimmed


def validate_order_items(raw_items: Any) -> list[tuple[str, int]]:
    """Validate order items and aggregate duplicate product_id entries deterministically.

    Returns a list of (product_id, total_quantity) sorted by product_id ASC.
    Sorting guarantees deterministic lock acquisition order across transactions
    and order-independent idempotency request hashing.
    """
    if not isinstance(raw_items, list) or len(raw_items) == 0:
        raise ValidationError(
            "items must be a non-empty array of {product_id, quantity} objects.",
            code="INVALID_ITEMS",
        )
    if len(raw_items) > MAX_LINE_ITEMS:
        raise ValidationError(
            f"Order cannot contain more than {MAX_LINE_ITEMS} line items.",
            code="INVALID_ITEMS",
        )

    totals: dict[str, int] = {}
    for idx, entry in enumerate(raw_items):
        if not isinstance(entry, dict):
            raise ValidationError(
                f"items[{idx}] must be an object with product_id and quantity.",
                code="INVALID_ITEMS",
            )
        unknown_keys = set(entry.keys()) - {"product_id", "quantity"}
        if unknown_keys:
            raise ValidationError(
                f"items[{idx}] contains unsupported fields: {sorted(unknown_keys)}.",
                code="INVALID_ITEMS",
            )
        pid = validate_product_id(entry.get("product_id"))
        qty = validate_positive_int(entry.get("quantity"), f"items[{idx}].quantity")
        new_total = totals.get(pid, 0) + qty
        if new_total > MAX_QTY_PER_ITEM:
            raise ValidationError(
                f"Combined quantity for product '{pid}' exceeds {MAX_QTY_PER_ITEM}.",
                code="INVALID_QUANTITY",
            )
        totals[pid] = new_total

    return sorted(totals.items(), key=lambda pair: pair[0])


def compute_order_request_hash(
    items: list[tuple[str, int]],
    customer_id: Optional[str],
) -> str:
    """Compute a deterministic SHA-256 digest of a normalized order creation request."""
    canonical = {
        "customer_id": customer_id,
        "items": [{"product_id": pid, "quantity": qty} for pid, qty in sorted(items)],
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class Product:
    id: str
    name: str
    currency: str
    price_cents: int
    available_qty: int
    reserved_qty: int
    version: int
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "currency": self.currency,
            "price_cents": self.price_cents,
            "price": format_price(self.price_cents),
            "available_qty": self.available_qty,
            "reserved_qty": self.reserved_qty,
            "in_stock": self.available_qty > 0,
            "version": self.version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class OrderItem:
    product_id: str
    product_name: str
    unit_price_cents: int
    quantity: int
    line_total_cents: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "product_id": self.product_id,
            "product_name": self.product_name,
            "unit_price_cents": self.unit_price_cents,
            "unit_price": format_price(self.unit_price_cents),
            "quantity": self.quantity,
            "line_total_cents": self.line_total_cents,
            "line_total": format_price(self.line_total_cents),
        }


@dataclass(frozen=True)
class Order:
    id: str
    customer_id: Optional[str]
    status: str
    currency: str
    total_cents: int
    idempotency_key: str
    items: tuple[OrderItem, ...]
    created_at: str
    updated_at: str
    cancelled_at: Optional[str] = None
    fulfilled_at: Optional[str] = None
    cancellation_reason: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "customer_id": self.customer_id,
            "status": self.status,
            "currency": self.currency,
            "total_cents": self.total_cents,
            "total": format_price(self.total_cents),
            "idempotency_key": self.idempotency_key,
            "items": [item.to_dict() for item in self.items],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "cancelled_at": self.cancelled_at,
            "fulfilled_at": self.fulfilled_at,
            "cancellation_reason": self.cancellation_reason,
        }


@dataclass(frozen=True)
class CreateOrderResult:
    payload: dict[str, Any]
    status_code: int
    replayed: bool


@dataclass(frozen=True)
class CancelOrderResult:
    order: Order
    stock_restored: bool
    already_cancelled: bool
