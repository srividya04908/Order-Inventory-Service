"""Transactional SQLite repository implementing inventory safety and idempotency."""

from __future__ import annotations

import json
import random
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, TypeVar

from .errors import (
    DatabaseBusyError,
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
    utc_now_iso,
)

T = TypeVar("T")


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _row_to_product(row: sqlite3.Row) -> Product:
    return Product(
        id=row["id"],
        name=row["name"],
        currency=row["currency"],
        price_cents=int(row["price_cents"]),
        available_qty=int(row["available_qty"]),
        reserved_qty=int(row["reserved_qty"]),
        version=int(row["version"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class SQLiteRepository:
    """SQLite persistence layer using WAL mode and explicit BEGIN IMMEDIATE transactions.

    Each public method opens a short-lived connection with autocommit disabled
    (isolation_level=None) so concurrent threads never share an uncommitted transaction.
    All inventory writes use conditional atomic SQL updates backed by CHECK constraints
    (available_qty >= 0, reserved_qty >= 0).
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        busy_timeout_ms: int = 5000,
        max_retries: int = 5,
    ) -> None:
        self.db_path = str(db_path)
        self.busy_timeout_ms = int(busy_timeout_ms)
        self.max_retries = int(max_retries)
        # Configure WAL mode once up front instead of on every connection open,
        # avoiding unnecessary schema write-lock contention under burst reads/writes.
        if self.db_path != ":memory:" and Path(self.db_path).exists():
            conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=self.busy_timeout_ms / 1000.0)
            try:
                conn.execute("PRAGMA journal_mode = WAL")
            finally:
                conn.close()

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.db_path,
            isolation_level=None,
            timeout=self.busy_timeout_ms / 1000.0,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
        return conn

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._open_connection()
        try:
            yield conn
        finally:
            conn.close()

    def _run_write_tx(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Execute fn inside a BEGIN IMMEDIATE transaction with bounded busy retries."""
        attempt = 0
        while True:
            conn = self._open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                result = fn(conn)
                conn.execute("COMMIT")
                return result
            except sqlite3.OperationalError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                if _is_busy_error(exc) and attempt < self.max_retries:
                    attempt += 1
                    delay = (0.01 * (2 ** (attempt - 1))) + random.uniform(0.0, 0.015)
                    time.sleep(delay)
                    continue
                if _is_busy_error(exc):
                    raise DatabaseBusyError(
                        "Database remained busy after retrying transaction."
                    ) from exc
                raise
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def health_check(self) -> dict[str, Any]:
        with self._read_conn() as conn:
            conn.execute("SELECT 1").fetchone()
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            product_count = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
            order_count = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            migrations = [
                row[0]
                for row in conn.execute(
                    "SELECT filename FROM schema_migrations ORDER BY filename"
                ).fetchall()
            ]
        return {
            "backend": "sqlite",
            "db_path": self.db_path,
            "journal_mode": journal_mode,
            "product_count": int(product_count),
            "order_count": int(order_count),
            "migrations_applied": migrations,
        }

    def list_products(self) -> list[Product]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM products ORDER BY id ASC"
            ).fetchall()
        return [_row_to_product(row) for row in rows]

    def get_product(self, product_id: str) -> Optional[Product]:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM products WHERE id = ?", (product_id,)
            ).fetchone()
        return _row_to_product(row) if row else None

    def get_product_ledger(self, product_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._read_conn() as conn:
            prod = conn.execute(
                "SELECT id FROM products WHERE id = ?", (product_id,)
            ).fetchone()
            if prod is None:
                raise ProductNotFoundError(f"Product '{product_id}' was not found.")
            rows = conn.execute(
                """
                SELECT id, product_id, order_id, delta_available, delta_reserved, reason, created_at
                FROM inventory_ledger
                WHERE product_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (product_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def restock_product(self, product_id: str, quantity: int) -> Product:
        def _op(conn: sqlite3.Connection) -> Product:
            now = utc_now_iso()
            cur = conn.execute(
                """
                UPDATE products
                SET available_qty = available_qty + ?,
                    version       = version + 1,
                    updated_at    = ?
                WHERE id = ?
                """,
                (quantity, now, product_id),
            )
            if cur.rowcount != 1:
                raise ProductNotFoundError(f"Product '{product_id}' was not found.")
            conn.execute(
                """
                INSERT INTO inventory_ledger (
                    product_id, order_id, delta_available, delta_reserved, reason, created_at
                ) VALUES (?, NULL, ?, 0, 'MANUAL_RESTOCK', ?)
                """,
                (product_id, quantity, now),
            )
            row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
            return _row_to_product(row)

        return self._run_write_tx(_op)

    def _fetch_order_locked(self, conn: sqlite3.Connection, order_id: str) -> Optional[Order]:
        order_row = conn.execute(
            "SELECT * FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        if order_row is None:
            return None
        item_rows = conn.execute(
            """
            SELECT product_id, product_name, unit_price_cents, quantity, line_total_cents
            FROM order_items
            WHERE order_id = ?
            ORDER BY product_id ASC
            """,
            (order_id,),
        ).fetchall()
        items = tuple(
            OrderItem(
                product_id=r["product_id"],
                product_name=r["product_name"],
                unit_price_cents=int(r["unit_price_cents"]),
                quantity=int(r["quantity"]),
                line_total_cents=int(r["line_total_cents"]),
            )
            for r in item_rows
        )
        return Order(
            id=order_row["id"],
            customer_id=order_row["customer_id"],
            status=order_row["status"],
            currency=order_row["currency"],
            total_cents=int(order_row["total_cents"]),
            idempotency_key=order_row["idempotency_key"],
            items=items,
            created_at=order_row["created_at"],
            updated_at=order_row["updated_at"],
            cancelled_at=order_row["cancelled_at"],
            fulfilled_at=order_row["fulfilled_at"],
            cancellation_reason=order_row["cancellation_reason"],
        )

    def get_order(self, order_id: str) -> Optional[Order]:
        with self._read_conn() as conn:
            return self._fetch_order_locked(conn, order_id)

    def list_orders(
        self,
        *,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> list[Order]:
        with self._read_conn() as conn:
            if status is not None:
                rows = conn.execute(
                    """
                    SELECT id FROM orders
                    WHERE status = ?
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id FROM orders
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            orders: list[Order] = []
            for row in rows:
                order = self._fetch_order_locked(conn, row["id"])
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
        """Atomically check idempotency, reserve all items, and persist the order.

        Guarantees:
        - Repeated requests with the same idempotency_key and matching request_hash
          return the stored original response without creating a second order or
          deducting stock again.
        - Reusing idempotency_key with a different request_hash raises
          IdempotencyKeyConflictError (409).
        - If any item is unknown (404) or lacks sufficient stock (409), the entire
          transaction rolls back with zero partial reservations.
        """
        sorted_items = sorted(items, key=lambda pair: pair[0])

        def _op(conn: sqlite3.Connection) -> CreateOrderResult:
            # 1. Check committed idempotency record inside the write transaction.
            existing = conn.execute(
                """
                SELECT key, request_hash, order_id, status_code, response_json
                FROM idempotency_keys
                WHERE key = ?
                """,
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                if existing["request_hash"] != request_hash:
                    raise IdempotencyKeyConflictError(
                        f"Idempotency-Key '{idempotency_key}' was already used with a "
                        "different request payload."
                    )
                stored_payload = json.loads(existing["response_json"])
                stored_payload["idempotent_replay"] = True
                return CreateOrderResult(
                    payload=stored_payload,
                    status_code=200,
                    replayed=True,
                )

            # 2. Load all requested products in deterministic sorted product_id order.
            placeholders = ",".join("?" for _ in sorted_items)
            product_ids = [pid for pid, _ in sorted_items]
            rows = conn.execute(
                f"SELECT * FROM products WHERE id IN ({placeholders}) ORDER BY id ASC",
                product_ids,
            ).fetchall()
            products_by_id = {row["id"]: row for row in rows}

            missing = [pid for pid in product_ids if pid not in products_by_id]
            if missing:
                raise ProductNotFoundError(
                    "One or more requested products do not exist.",
                    details={"unknown_product_ids": missing},
                )

            currencies = {products_by_id[pid]["currency"] for pid in product_ids}
            if len(currencies) > 1:
                raise ValidationError(
                    "All items in a single order must share the same currency.",
                    code="MIXED_CURRENCIES",
                )
            currency = next(iter(currencies))

            # 3. Perform conditional atomic stock updates for every requested item.
            now = utc_now_iso()
            shortfalls: list[dict[str, Any]] = []
            order_items: list[OrderItem] = []
            total_cents = 0

            for pid, qty in sorted_items:
                cur = conn.execute(
                    """
                    UPDATE products
                    SET available_qty = available_qty - ?,
                        reserved_qty  = reserved_qty  + ?,
                        version       = version + 1,
                        updated_at    = ?
                    WHERE id = ? AND available_qty >= ?
                    """,
                    (qty, qty, now, pid, qty),
                )
                if cur.rowcount != 1:
                    avail_now = int(products_by_id[pid]["available_qty"])
                    shortfalls.append(
                        {
                            "product_id": pid,
                            "requested_qty": qty,
                            "available_qty": avail_now,
                        }
                    )
                    continue

                prod = products_by_id[pid]
                unit_price = int(prod["price_cents"])
                line_total = unit_price * qty
                total_cents += line_total
                order_items.append(
                    OrderItem(
                        product_id=pid,
                        product_name=prod["name"],
                        unit_price_cents=unit_price,
                        quantity=qty,
                        line_total_cents=line_total,
                    )
                )

            if shortfalls:
                # Raising aborts and rolls back any earlier item deductions in this tx.
                raise InsufficientStockError(
                    "Insufficient stock for one or more requested items. "
                    "No inventory was reserved.",
                    details={"shortfalls": shortfalls},
                )

            # 4. Persist order, order_items, inventory ledger entries, and idempotency record.
            order_id = str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO orders (
                    id, customer_id, status, currency, total_cents, idempotency_key,
                    created_at, updated_at, cancelled_at, fulfilled_at, cancellation_reason
                ) VALUES (?, ?, 'CONFIRMED', ?, ?, ?, ?, ?, NULL, NULL, NULL)
                """,
                (order_id, customer_id, currency, total_cents, idempotency_key, now, now),
            )

            for item in order_items:
                conn.execute(
                    """
                    INSERT INTO order_items (
                        order_id, product_id, product_name, unit_price_cents,
                        quantity, line_total_cents
                    ) VALUES (?, ?, ?, ?, ?, ?)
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
                conn.execute(
                    """
                    INSERT INTO inventory_ledger (
                        product_id, order_id, delta_available, delta_reserved, reason, created_at
                    ) VALUES (?, ?, ?, ?, 'ORDER_RESERVED', ?)
                    """,
                    (item.product_id, order_id, -item.quantity, item.quantity, now),
                )

            order = Order(
                id=order_id,
                customer_id=customer_id,
                status="CONFIRMED",
                currency=currency,
                total_cents=total_cents,
                idempotency_key=idempotency_key,
                items=tuple(order_items),
                created_at=now,
                updated_at=now,
            )
            payload = {"order": order.to_dict(), "idempotent_replay": False}
            conn.execute(
                """
                INSERT INTO idempotency_keys (
                    key, request_hash, order_id, status_code, response_json, created_at
                ) VALUES (?, ?, ?, 201, ?, ?)
                """,
                (
                    idempotency_key,
                    request_hash,
                    order_id,
                    json.dumps(payload, separators=(",", ":")),
                    now,
                ),
            )
            return CreateOrderResult(payload=payload, status_code=201, replayed=False)

        return self._run_write_tx(_op)

    def _restore_order_stock_locked(
        self, conn: sqlite3.Connection, order_id: str, now: str
    ) -> None:
        item_rows = conn.execute(
            """
            SELECT product_id, quantity
            FROM order_items
            WHERE order_id = ?
            ORDER BY product_id ASC
            """,
            (order_id,),
        ).fetchall()
        for row in item_rows:
            pid = row["product_id"]
            qty = int(row["quantity"])
            cur = conn.execute(
                """
                UPDATE products
                SET available_qty = available_qty + ?,
                    reserved_qty  = reserved_qty  - ?,
                    version       = version + 1,
                    updated_at    = ?
                WHERE id = ? AND reserved_qty >= ?
                """,
                (qty, qty, now, pid, qty),
            )
            if cur.rowcount != 1:
                raise RuntimeError(
                    f"Inventory invariant violation while restoring {qty} of '{pid}' "
                    f"for order '{order_id}'."
                )
            conn.execute(
                """
                INSERT INTO inventory_ledger (
                    product_id, order_id, delta_available, delta_reserved, reason, created_at
                ) VALUES (?, ?, ?, ?, 'ORDER_CANCELLED', ?)
                """,
                (pid, order_id, qty, -qty, now),
            )

    def cancel_order(
        self,
        order_id: str,
        *,
        reason: Optional[str] = None,
        strict_transition: bool = False,
    ) -> CancelOrderResult:
        """Cancel a CONFIRMED order and restore reserved stock exactly once.

        When strict_transition is False (POST /cancel), repeating cancellation on an
        already-CANCELLED order returns stock_restored=False, already_cancelled=True
        without modifying stock. When strict_transition is True (PATCH /status),
        any non-CONFIRMED order raises InvalidStateTransitionError (409).
        """
        def _op(conn: sqlite3.Connection) -> CancelOrderResult:
            now = utc_now_iso()
            # Conditional state transition acts as the exact-once guard for stock restoration.
            cur = conn.execute(
                """
                UPDATE orders
                SET status              = 'CANCELLED',
                    updated_at          = ?,
                    cancelled_at        = ?,
                    cancellation_reason = ?
                WHERE id = ? AND status = 'CONFIRMED'
                """,
                (now, now, reason, order_id),
            )
            if cur.rowcount == 1:
                self._restore_order_stock_locked(conn, order_id, now)
                order = self._fetch_order_locked(conn, order_id)
                assert order is not None
                return CancelOrderResult(
                    order=order, stock_restored=True, already_cancelled=False
                )

            existing = self._fetch_order_locked(conn, order_id)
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

        return self._run_write_tx(_op)

    def fulfill_order(self, order_id: str) -> Order:
        """Transition a CONFIRMED order to FULFILLED and decrement reserved_qty."""
        def _op(conn: sqlite3.Connection) -> Order:
            now = utc_now_iso()
            cur = conn.execute(
                """
                UPDATE orders
                SET status       = 'FULFILLED',
                    updated_at   = ?,
                    fulfilled_at = ?
                WHERE id = ? AND status = 'CONFIRMED'
                """,
                (now, now, order_id),
            )
            if cur.rowcount != 1:
                existing = self._fetch_order_locked(conn, order_id)
                if existing is None:
                    raise OrderNotFoundError(f"Order '{order_id}' was not found.")
                raise InvalidStateTransitionError(
                    f"Cannot transition order '{order_id}' from '{existing.status}' to 'FULFILLED'."
                )

            item_rows = conn.execute(
                """
                SELECT product_id, quantity
                FROM order_items
                WHERE order_id = ?
                ORDER BY product_id ASC
                """,
                (order_id,),
            ).fetchall()
            for row in item_rows:
                pid = row["product_id"]
                qty = int(row["quantity"])
                upd = conn.execute(
                    """
                    UPDATE products
                    SET reserved_qty = reserved_qty - ?,
                        version      = version + 1,
                        updated_at   = ?
                    WHERE id = ? AND reserved_qty >= ?
                    """,
                    (qty, now, pid, qty),
                )
                if upd.rowcount != 1:
                    raise RuntimeError(
                        f"Inventory invariant violation while fulfilling {qty} of '{pid}' "
                        f"for order '{order_id}'."
                    )
                conn.execute(
                    """
                    INSERT INTO inventory_ledger (
                        product_id, order_id, delta_available, delta_reserved, reason, created_at
                    ) VALUES (?, ?, 0, ?, 'ORDER_FULFILLED', ?)
                    """,
                    (pid, order_id, -qty, now),
                )

            order = self._fetch_order_locked(conn, order_id)
            assert order is not None
            return order

        return self._run_write_tx(_op)
