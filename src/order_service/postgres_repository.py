"""PostgreSQL transactional repository for production deployments (e.g. Render).

Uses psycopg v3 with explicit READ COMMITTED transactions, row-level locks
(SELECT ... FOR UPDATE in deterministic sorted product_id order), conditional
atomic stock updates, and DB-level CHECK/UNIQUE constraints.
"""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Optional, TypeVar

from .errors import (
    IdempotencyKeyConflictError,
    InsufficientStockError,
    InvalidStateTransitionError,
    OrderNotCancellableError,
    OrderNotFoundError,
    ProductNotFoundError,
    ValidationError,
)
from .models import (
    CancelOrderResult,
    CreateOrderResult,
    Order,
    OrderItem,
    Product,
)

T = TypeVar("T")


def normalize_postgres_url(url: str) -> str:
    """Normalize legacy postgres:// URLs to postgresql:// for psycopg v3."""
    trimmed = url.strip()
    if trimmed.startswith("postgres://"):
        return "postgresql://" + trimmed[len("postgres://"):]
    return trimmed


def _fmt_ts(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return str(value)


def _row_to_product(row: dict[str, Any]) -> Product:
    return Product(
        id=str(row["id"]),
        name=str(row["name"]),
        currency=str(row["currency"]).strip(),
        price_cents=int(row["price_cents"]),
        available_qty=int(row["available_qty"]),
        reserved_qty=int(row["reserved_qty"]),
        version=int(row["version"]),
        created_at=_fmt_ts(row["created_at"]) or "",
        updated_at=_fmt_ts(row["updated_at"]) or "",
    )


def _import_psycopg() -> tuple[Any, Any, Any]:
    try:
        import psycopg
        from psycopg import errors as pg_errors
        from psycopg.rows import dict_row
    except ImportError as exc:
        raise RuntimeError(
            "PostgreSQL backend requires 'psycopg[binary]'. "
            "Install it with: pip install -r requirements.txt"
        ) from exc
    return psycopg, pg_errors, dict_row


class PostgresRepository:
    """PostgreSQL persistence adapter matching SQLiteRepository's contract."""

    def __init__(
        self,
        database_url: str,
        *,
        connect_timeout_s: int = 10,
        max_retries: int = 3,
    ) -> None:
        self.database_url = normalize_postgres_url(database_url)
        self.connect_timeout_s = int(connect_timeout_s)
        self.max_retries = int(max_retries)
        self._psycopg, self._pg_errors, self._dict_row = _import_psycopg()

    def _open_connection(self) -> Any:
        return self._psycopg.connect(
            self.database_url,
            connect_timeout=self.connect_timeout_s,
            row_factory=self._dict_row,
            autocommit=False,
        )

    @contextmanager
    def _read_conn(self) -> Iterator[Any]:
        conn = self._open_connection()
        try:
            yield conn
        finally:
            conn.close()

    def _run_tx(self, fn: Callable[[Any], T]) -> T:
        conn = self._open_connection()
        try:
            with conn.transaction():
                return fn(conn)
        finally:
            conn.close()

    def health_check(self) -> dict[str, Any]:
        with self._read_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
                cur.execute("SELECT COUNT(*) AS cnt FROM products")
                product_count = int(cur.fetchone()["cnt"])
                cur.execute("SELECT COUNT(*) AS cnt FROM orders")
                order_count = int(cur.fetchone()["cnt"])
                cur.execute("SELECT filename FROM schema_migrations ORDER BY filename")
                migrations = [str(r["filename"]) for r in cur.fetchall()]
                cur.execute("SHOW server_version")
                server_version = str(cur.fetchone()["server_version"])
        return {
            "backend": "postgresql",
            "server_version": server_version,
            "product_count": product_count,
            "order_count": order_count,
            "migrations_applied": migrations,
        }

    def list_products(self) -> list[Product]:
        with self._read_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM products ORDER BY id ASC")
                return [_row_to_product(r) for r in cur.fetchall()]

    def get_product(self, product_id: str) -> Optional[Product]:
        with self._read_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM products WHERE id = %s", (product_id,))
                row = cur.fetchone()
        return _row_to_product(row) if row else None

    def get_product_ledger(self, product_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._read_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM products WHERE id = %s", (product_id,))
                if cur.fetchone() is None:
                    raise ProductNotFoundError(f"Product '{product_id}' was not found.")
                cur.execute(
                    """
                    SELECT id, product_id, order_id, delta_available, delta_reserved, reason, created_at
                    FROM inventory_ledger
                    WHERE product_id = %s
                    ORDER BY id DESC
                    LIMIT %s
                    """,
                    (product_id, limit),
                )
                rows = cur.fetchall()
        return [
            {
                "id": int(r["id"]),
                "product_id": str(r["product_id"]),
                "order_id": str(r["order_id"]) if r["order_id"] is not None else None,
                "delta_available": int(r["delta_available"]),
                "delta_reserved": int(r["delta_reserved"]),
                "reason": str(r["reason"]),
                "created_at": _fmt_ts(r["created_at"]) or "",
            }
            for r in rows
        ]

    def restock_product(self, product_id: str, quantity: int) -> Product:
        def _op(conn: Any) -> Product:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE products
                    SET available_qty = available_qty + %s,
                        version       = version + 1,
                        updated_at    = NOW()
                    WHERE id = %s
                    RETURNING *
                    """,
                    (quantity, product_id),
                )
                row = cur.fetchone()
                if row is None:
                    raise ProductNotFoundError(f"Product '{product_id}' was not found.")
                cur.execute(
                    """
                    INSERT INTO inventory_ledger (
                        product_id, order_id, delta_available, delta_reserved, reason
                    ) VALUES (%s, NULL, %s, 0, 'MANUAL_RESTOCK')
                    """,
                    (product_id, quantity),
                )
                return _row_to_product(row)

        return self._run_tx(_op)

    def _fetch_order_locked(self, cur: Any, order_id: str) -> Optional[Order]:
        cur.execute("SELECT * FROM orders WHERE id = %s", (order_id,))
        order_row = cur.fetchone()
        if order_row is None:
            return None
        cur.execute(
            """
            SELECT product_id, product_name, unit_price_cents, quantity, line_total_cents
            FROM order_items
            WHERE order_id = %s
            ORDER BY product_id ASC
            """,
            (order_id,),
        )
        items = tuple(
            OrderItem(
                product_id=str(r["product_id"]),
                product_name=str(r["product_name"]),
                unit_price_cents=int(r["unit_price_cents"]),
                quantity=int(r["quantity"]),
                line_total_cents=int(r["line_total_cents"]),
            )
            for r in cur.fetchall()
        )
        return Order(
            id=str(order_row["id"]),
            customer_id=order_row["customer_id"],
            status=str(order_row["status"]),
            currency=str(order_row["currency"]).strip(),
            total_cents=int(order_row["total_cents"]),
            idempotency_key=str(order_row["idempotency_key"]),
            items=items,
            created_at=_fmt_ts(order_row["created_at"]) or "",
            updated_at=_fmt_ts(order_row["updated_at"]) or "",
            cancelled_at=_fmt_ts(order_row["cancelled_at"]),
            fulfilled_at=_fmt_ts(order_row["fulfilled_at"]),
            cancellation_reason=order_row["cancellation_reason"],
        )

    def get_order(self, order_id: str) -> Optional[Order]:
        with self._read_conn() as conn:
            with conn.cursor() as cur:
                return self._fetch_order_locked(cur, order_id)

    def list_orders(
        self,
        *,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> list[Order]:
        with self._read_conn() as conn:
            with conn.cursor() as cur:
                if status is not None:
                    cur.execute(
                        """
                        SELECT id FROM orders
                        WHERE status = %s
                        ORDER BY created_at DESC, id DESC
                        LIMIT %s
                        """,
                        (status, limit),
                    )
                else:
                    cur.execute(
                        """
                        SELECT id FROM orders
                        ORDER BY created_at DESC, id DESC
                        LIMIT %s
                        """,
                        (limit,),
                    )
                order_ids = [str(r["id"]) for r in cur.fetchall()]
                orders: list[Order] = []
                for oid in order_ids:
                    order = self._fetch_order_locked(cur, oid)
                    if order is not None:
                        orders.append(order)
                return orders

    def create_order_atomic(
        self,
        *,
        idempotency_key: str,
        request_hash: str,
        items: list[tuple[str, int]],
        customer_id: Optional[str],
    ) -> CreateOrderResult:
        sorted_items = sorted(items, key=lambda pair: pair[0])

        def _check_existing(cur: Any) -> Optional[CreateOrderResult]:
            cur.execute(
                """
                SELECT key, request_hash, response_json
                FROM idempotency_keys
                WHERE key = %s
                """,
                (idempotency_key,),
            )
            existing = cur.fetchone()
            if existing is None:
                return None
            if str(existing["request_hash"]).strip() != request_hash:
                raise IdempotencyKeyConflictError(
                    f"Idempotency-Key '{idempotency_key}' was already used with a "
                    "different request payload."
                )
            raw_resp = existing["response_json"]
            stored_payload = json.loads(raw_resp) if isinstance(raw_resp, str) else dict(raw_resp)
            stored_payload["idempotent_replay"] = True
            return CreateOrderResult(payload=stored_payload, status_code=200, replayed=True)

        def _op(conn: Any) -> CreateOrderResult:
            with conn.cursor() as cur:
                replay = _check_existing(cur)
                if replay is not None:
                    return replay

                product_ids = [pid for pid, _ in sorted_items]
                # Lock product rows in ascending product_id order to prevent deadlocks.
                cur.execute(
                    "SELECT * FROM products WHERE id = ANY(%s) ORDER BY id ASC FOR UPDATE",
                    (product_ids,),
                )
                products_by_id = {str(r["id"]): r for r in cur.fetchall()}

                missing = [pid for pid in product_ids if pid not in products_by_id]
                if missing:
                    raise ProductNotFoundError(
                        "One or more requested products do not exist.",
                        details={"unknown_product_ids": missing},
                    )

                currencies = {str(products_by_id[pid]["currency"]).strip() for pid in product_ids}
                if len(currencies) > 1:
                    raise ValidationError(
                        "All items in a single order must share the same currency.",
                        code="MIXED_CURRENCIES",
                    )
                currency = next(iter(currencies))

                shortfalls: list[dict[str, Any]] = []
                order_items: list[OrderItem] = []
                total_cents = 0

                for pid, qty in sorted_items:
                    cur.execute(
                        """
                        UPDATE products
                        SET available_qty = available_qty - %s,
                            reserved_qty  = reserved_qty  + %s,
                            version       = version + 1,
                            updated_at    = NOW()
                        WHERE id = %s AND available_qty >= %s
                        RETURNING name, price_cents
                        """,
                        (qty, qty, pid, qty),
                    )
                    updated = cur.fetchone()
                    if updated is None:
                        shortfalls.append(
                            {
                                "product_id": pid,
                                "requested_qty": qty,
                                "available_qty": int(products_by_id[pid]["available_qty"]),
                            }
                        )
                        continue

                    unit_price = int(updated["price_cents"])
                    line_total = unit_price * qty
                    total_cents += line_total
                    order_items.append(
                        OrderItem(
                            product_id=pid,
                            product_name=str(updated["name"]),
                            unit_price_cents=unit_price,
                            quantity=qty,
                            line_total_cents=line_total,
                        )
                    )

                if shortfalls:
                    raise InsufficientStockError(
                        "Insufficient stock for one or more requested items. "
                        "No inventory was reserved.",
                        details={"shortfalls": shortfalls},
                    )

                order_id = str(uuid.uuid4())
                cur.execute(
                    """
                    INSERT INTO orders (
                        id, customer_id, status, currency, total_cents, idempotency_key
                    ) VALUES (%s, %s, 'CONFIRMED', %s, %s, %s)
                    RETURNING created_at, updated_at
                    """,
                    (order_id, customer_id, currency, total_cents, idempotency_key),
                )
                ts_row = cur.fetchone()
                created_at = _fmt_ts(ts_row["created_at"]) or ""
                updated_at = _fmt_ts(ts_row["updated_at"]) or ""

                for item in order_items:
                    cur.execute(
                        """
                        INSERT INTO order_items (
                            order_id, product_id, product_name, unit_price_cents,
                            quantity, line_total_cents
                        ) VALUES (%s, %s, %s, %s, %s, %s)
                        """,
                        (
                            order_id,
                            item.product_id,
                            item.product_name,
                            item.unit_price_cents,
                            item.quantity,
                            item.line_total_cents,
                        ),
                    )
                    cur.execute(
                        """
                        INSERT INTO inventory_ledger (
                            product_id, order_id, delta_available, delta_reserved, reason
                        ) VALUES (%s, %s, %s, %s, 'ORDER_RESERVED')
                        """,
                        (item.product_id, order_id, -item.quantity, item.quantity),
                    )

                order = Order(
                    id=order_id,
                    customer_id=customer_id,
                    status="CONFIRMED",
                    currency=currency,
                    total_cents=total_cents,
                    idempotency_key=idempotency_key,
                    items=tuple(order_items),
                    created_at=created_at,
                    updated_at=updated_at,
                )
                payload = {"order": order.to_dict(), "idempotent_replay": False}
                cur.execute(
                    """
                    INSERT INTO idempotency_keys (
                        key, request_hash, order_id, status_code, response_json
                    ) VALUES (%s, %s, %s, 201, %s::jsonb)
                    """,
                    (
                        idempotency_key,
                        request_hash,
                        order_id,
                        json.dumps(payload, separators=(",", ":")),
                    ),
                )
                return CreateOrderResult(payload=payload, status_code=201, replayed=False)

        for attempt in range(self.max_retries):
            try:
                return self._run_tx(_op)
            except self._pg_errors.UniqueViolation:
                # Concurrent identical idempotency key won the race; re-read committed outcome.
                if attempt + 1 >= self.max_retries:
                    raise
                continue
        raise RuntimeError("Exceeded retry limit during order creation.")

    def _restore_order_stock_locked(self, cur: Any, order_id: str) -> None:
        cur.execute(
            """
            SELECT product_id, quantity
            FROM order_items
            WHERE order_id = %s
            ORDER BY product_id ASC
            """,
            (order_id,),
        )
        items = cur.fetchall()
        for row in items:
            pid = str(row["product_id"])
            qty = int(row["quantity"])
            cur.execute(
                """
                UPDATE products
                SET available_qty = available_qty + %s,
                    reserved_qty  = reserved_qty  - %s,
                    version       = version + 1,
                    updated_at    = NOW()
                WHERE id = %s AND reserved_qty >= %s
                """,
                (qty, qty, pid, qty),
            )
            if cur.rowcount != 1:
                raise RuntimeError(
                    f"Inventory invariant violation while restoring {qty} of '{pid}' "
                    f"for order '{order_id}'."
                )
            cur.execute(
                """
                INSERT INTO inventory_ledger (
                    product_id, order_id, delta_available, delta_reserved, reason
                ) VALUES (%s, %s, %s, %s, 'ORDER_CANCELLED')
                """,
                (pid, order_id, qty, -qty),
            )

    def cancel_order(
        self,
        order_id: str,
        *,
        reason: Optional[str] = None,
        strict_transition: bool = False,
    ) -> CancelOrderResult:
        def _op(conn: Any) -> CancelOrderResult:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE orders
                    SET status              = 'CANCELLED',
                        updated_at          = NOW(),
                        cancelled_at        = NOW(),
                        cancellation_reason = %s
                    WHERE id = %s AND status = 'CONFIRMED'
                    RETURNING id
                    """,
                    (reason, order_id),
                )
                if cur.fetchone() is not None:
                    self._restore_order_stock_locked(cur, order_id)
                    order = self._fetch_order_locked(cur, order_id)
                    assert order is not None
                    return CancelOrderResult(
                        order=order, stock_restored=True, already_cancelled=False
                    )

                existing = self._fetch_order_locked(cur, order_id)
                if existing is None:
                    raise OrderNotFoundError(f"Order '{order_id}' was not found.")
                if existing.status == "CANCELLED":
                    if strict_transition:
                        raise InvalidStateTransitionError(
                            f"Order '{order_id}' is already CANCELLED."
                        )
                    return CancelOrderResult(
                        order=existing, stock_restored=False, already_cancelled=True
                    )
                raise OrderNotCancellableError(
                    f"Order '{order_id}' is in status '{existing.status}' and cannot be cancelled."
                )

        return self._run_tx(_op)

    def fulfill_order(self, order_id: str) -> Order:
        def _op(conn: Any) -> Order:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE orders
                    SET status       = 'FULFILLED',
                        updated_at   = NOW(),
                        fulfilled_at = NOW()
                    WHERE id = %s AND status = 'CONFIRMED'
                    RETURNING id
                    """,
                    (order_id,),
                )
                if cur.fetchone() is None:
                    existing = self._fetch_order_locked(cur, order_id)
                    if existing is None:
                        raise OrderNotFoundError(f"Order '{order_id}' was not found.")
                    raise InvalidStateTransitionError(
                        f"Cannot transition order '{order_id}' from '{existing.status}' to 'FULFILLED'."
                    )

                cur.execute(
                    """
                    SELECT product_id, quantity
                    FROM order_items
                    WHERE order_id = %s
                    ORDER BY product_id ASC
                    """,
                    (order_id,),
                )
                for row in cur.fetchall():
                    pid = str(row["product_id"])
                    qty = int(row["quantity"])
                    cur.execute(
                        """
                        UPDATE products
                        SET reserved_qty = reserved_qty - %s,
                            version      = version + 1,
                            updated_at   = NOW()
                        WHERE id = %s AND reserved_qty >= %s
                        """,
                        (qty, pid, qty),
                    )
                    if cur.rowcount != 1:
                        raise RuntimeError(
                            f"Inventory invariant violation while fulfilling {qty} of '{pid}' "
                            f"for order '{order_id}'."
                        )
                    cur.execute(
                        """
                        INSERT INTO inventory_ledger (
                            product_id, order_id, delta_available, delta_reserved, reason
                        ) VALUES (%s, %s, 0, %s, 'ORDER_FULFILLED')
                        """,
                        (pid, order_id, -qty),
                    )

                order = self._fetch_order_locked(cur, order_id)
                assert order is not None
                return order

        return self._run_tx(_op)
