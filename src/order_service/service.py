"""Application service layer orchestrating validation and repository transactions."""

from __future__ import annotations

from typing import Any, Optional

from .errors import (
    InvalidStateTransitionError,
    OrderNotFoundError,
    ProductNotFoundError,
    ValidationError,
)
from .models import (
    VALID_ORDER_STATUSES,
    CancelOrderResult,
    CreateOrderResult,
    Order,
    Product,
    compute_order_request_hash,
    validate_customer_id,
    validate_idempotency_key,
    validate_order_id,
    validate_order_items,
    validate_positive_int,
    validate_product_id,
)


class OrderInventoryService:
    def __init__(self, repository: Any) -> None:
        self.repo = repository

    def health(self) -> dict[str, Any]:
        info = self.repo.health_check()
        return {"status": "ok", "service": "order-inventory-service", **info}

    def list_products(self) -> list[Product]:
        return self.repo.list_products()

    def get_product(self, product_id: str) -> Product:
        pid = validate_product_id(product_id)
        product = self.repo.get_product(pid)
        if product is None:
            raise ProductNotFoundError(f"Product '{pid}' was not found.")
        return product

    def check_availability(self, product_id: str, quantity: int = 1) -> dict[str, Any]:
        pid = validate_product_id(product_id)
        qty = validate_positive_int(quantity, "quantity")
        product = self.repo.get_product(pid)
        if product is None:
            raise ProductNotFoundError(f"Product '{pid}' was not found.")
        available = product.available_qty >= qty
        return {
            "product_id": product.id,
            "name": product.name,
            "currency": product.currency,
            "price_cents": product.price_cents,
            "price": product.to_dict()["price"],
            "available_qty": product.available_qty,
            "reserved_qty": product.reserved_qty,
            "requested_qty": qty,
            "available": available,
            "shortfall": 0 if available else (qty - product.available_qty),
        }

    def restock_product(self, product_id: str, body: dict[str, Any]) -> Product:
        pid = validate_product_id(product_id)
        unknown = set(body.keys()) - {"quantity"}
        if unknown:
            raise ValidationError(
                f"Unsupported fields for restock: {sorted(unknown)}.",
                code="INVALID_REQUEST",
            )
        qty = validate_positive_int(body.get("quantity"), "quantity")
        return self.repo.restock_product(pid, qty)

    def get_product_ledger(self, product_id: str, limit: int = 100) -> list[dict[str, Any]]:
        pid = validate_product_id(product_id)
        return self.repo.get_product_ledger(pid, limit=limit)

    def create_order(
        self,
        *,
        body: dict[str, Any],
        idempotency_key: Optional[str],
    ) -> CreateOrderResult:
        key = validate_idempotency_key(idempotency_key)
        unknown = set(body.keys()) - {"items", "customer_id"}
        if unknown:
            raise ValidationError(
                f"Unsupported fields for order creation: {sorted(unknown)}.",
                code="INVALID_REQUEST",
            )
        items = validate_order_items(body.get("items"))
        customer_id = validate_customer_id(body.get("customer_id"))
        req_hash = compute_order_request_hash(items, customer_id)

        return self.repo.create_order_atomic(
            idempotency_key=key,
            request_hash=req_hash,
            items=items,
            customer_id=customer_id,
        )

    def get_order(self, order_id: str) -> Order:
        oid = validate_order_id(order_id)
        order = self.repo.get_order(oid)
        if order is None:
            raise OrderNotFoundError(f"Order '{oid}' was not found.")
        return order

    def list_orders(
        self, *, status: Optional[str] = None, limit: int = 50
    ) -> list[Order]:
        norm_status: Optional[str] = None
        if status is not None and status.strip() != "":
            norm_status = status.strip().upper()
            if norm_status not in VALID_ORDER_STATUSES:
                raise ValidationError(
                    f"Invalid status filter '{status}'. Allowed: {', '.join(VALID_ORDER_STATUSES)}.",
                    code="INVALID_STATUS",
                )
        return self.repo.list_orders(status=norm_status, limit=limit)

    @staticmethod
    def _validate_reason(raw_reason: Any) -> Optional[str]:
        if raw_reason is None:
            return None
        if not isinstance(raw_reason, str):
            raise ValidationError("reason must be a string.", code="INVALID_REASON")
        trimmed = raw_reason.strip()
        if len(trimmed) > 500:
            raise ValidationError(
                "reason must be at most 500 characters.", code="INVALID_REASON"
            )
        return trimmed or None

    def cancel_order(self, order_id: str, body: Optional[dict[str, Any]] = None) -> CancelOrderResult:
        oid = validate_order_id(order_id)
        reason: Optional[str] = None
        if body:
            unknown = set(body.keys()) - {"reason"}
            if unknown:
                raise ValidationError(
                    f"Unsupported fields for cancellation: {sorted(unknown)}.",
                    code="INVALID_REQUEST",
                )
            reason = self._validate_reason(body.get("reason"))
        return self.repo.cancel_order(oid, reason=reason, strict_transition=False)

    def transition_order_status(self, order_id: str, body: dict[str, Any]) -> Order:
        oid = validate_order_id(order_id)
        unknown = set(body.keys()) - {"status", "reason"}
        if unknown:
            raise ValidationError(
                f"Unsupported fields for status transition: {sorted(unknown)}.",
                code="INVALID_REQUEST",
            )
        raw_status = body.get("status")
        if not isinstance(raw_status, str):
            raise ValidationError("status must be a string.", code="INVALID_STATUS")
        target = raw_status.strip().upper()
        if target not in VALID_ORDER_STATUSES:
            raise ValidationError(
                f"Unsupported order status '{raw_status}'. Allowed: {', '.join(VALID_ORDER_STATUSES)}.",
                code="INVALID_STATUS",
            )
        if target == "CANCELLED":
            reason = self._validate_reason(body.get("reason"))
            result = self.repo.cancel_order(oid, reason=reason, strict_transition=True)
            return result.order
        if target == "FULFILLED":
            return self.repo.fulfill_order(oid)
        # CONFIRMED is only an initial creation state; re-opening is never allowed.
        order = self.repo.get_order(oid)
        if order is None:
            raise OrderNotFoundError(f"Order '{oid}' was not found.")
        raise InvalidStateTransitionError(
            f"Cannot transition order '{oid}' from '{order.status}' to 'CONFIRMED'."
        )
