"""Domain exceptions mapped cleanly to HTTP error responses."""

from __future__ import annotations

from typing import Any, Optional


class ServiceError(Exception):
    """Base domain error with structured API error metadata."""

    http_status: int = 500
    code: str = "INTERNAL_ERROR"

    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        http_status: Optional[int] = None,
        details: Optional[Any] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if http_status is not None:
            self.http_status = http_status
        self.details = details

    def to_payload(self) -> dict[str, Any]:
        err: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
        }
        if self.details is not None:
            err["details"] = self.details
        return {"error": err}


class ValidationError(ServiceError):
    http_status = 400
    code = "INVALID_REQUEST"


class MissingIdempotencyKeyError(ValidationError):
    code = "MISSING_IDEMPOTENCY_KEY"


class ProductNotFoundError(ServiceError):
    http_status = 404
    code = "PRODUCT_NOT_FOUND"


class OrderNotFoundError(ServiceError):
    http_status = 404
    code = "ORDER_NOT_FOUND"


class InsufficientStockError(ServiceError):
    http_status = 409
    code = "INSUFFICIENT_STOCK"


class IdempotencyKeyConflictError(ServiceError):
    http_status = 409
    code = "IDEMPOTENCY_KEY_CONFLICT"


class InvalidStateTransitionError(ServiceError):
    http_status = 409
    code = "INVALID_STATE_TRANSITION"


class OrderNotCancellableError(InvalidStateTransitionError):
    code = "ORDER_NOT_CANCELLABLE"


class DatabaseBusyError(ServiceError):
    http_status = 503
    code = "DATABASE_BUSY"


class MigrationError(RuntimeError):
    """Raised when applying or verifying database migrations fails."""
