"""Concurrency and race-condition tests against a live HTTP server and real SQLite WAL DB."""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from order_service.config import Config
from order_service.server import create_server

SQLITE_MIGRATIONS = ROOT / "migrations" / "sqlite"


def http_json(
    base_url: str,
    method: str,
    path: str,
    *,
    body: Optional[dict[str, Any]] = None,
    headers: Optional[dict[str, str]] = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers: dict[str, str] = {}
    if body is not None:
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(
        f"{base_url}{path}", data=data, headers=req_headers, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        try:
            return err.code, json.loads(err.read().decode("utf-8"))
        finally:
            err.close()


class TestConcurrencyRaces(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="order_svc_race_"))
        self.db_path = self.tmpdir / "race.db"
        self.config = Config(
            host="127.0.0.1",
            port=0,
            db_path=str(self.db_path),
            migrations_dir=str(SQLITE_MIGRATIONS),
            busy_timeout_ms=10000,
        )
        self.server, _ = create_server(self.config)
        port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _assert_inventory_invariants(self) -> None:
        """Verify DB-level invariants across products, orders, order_items, and ledger."""
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            products = conn.execute("SELECT * FROM products").fetchall()
            for p in products:
                self.assertGreaterEqual(p["available_qty"], 0, f"Negative available for {p['id']}")
                self.assertGreaterEqual(p["reserved_qty"], 0, f"Negative reserved for {p['id']}")

                active_reserved = conn.execute(
                    """
                    SELECT COALESCE(SUM(oi.quantity), 0)
                    FROM order_items oi
                    JOIN orders o ON o.id = oi.order_id
                    WHERE oi.product_id = ? AND o.status = 'CONFIRMED'
                    """,
                    (p["id"],),
                ).fetchone()[0]
                self.assertEqual(
                    p["reserved_qty"],
                    active_reserved,
                    f"reserved_qty mismatch for {p['id']}",
                )

                ledger_avail = conn.execute(
                    "SELECT COALESCE(SUM(delta_available), 0) FROM inventory_ledger WHERE product_id = ?",
                    (p["id"],),
                ).fetchone()[0]
                ledger_res = conn.execute(
                    "SELECT COALESCE(SUM(delta_reserved), 0) FROM inventory_ledger WHERE product_id = ?",
                    (p["id"],),
                ).fetchone()[0]
                self.assertEqual(p["available_qty"], ledger_avail)
                self.assertEqual(p["reserved_qty"], ledger_res)
        finally:
            conn.close()

    def test_last_item_race_only_one_order_succeeds(self) -> None:
        # PROD-004 starts with available_qty = 1.
        buyers = 20
        barrier = threading.Barrier(buyers)

        def buy(i: int) -> tuple[int, dict[str, Any]]:
            barrier.wait(timeout=10)
            return http_json(
                self.base_url,
                "POST",
                "/api/v1/orders",
                body={"items": [{"product_id": "PROD-004", "quantity": 1}]},
                headers={"Idempotency-Key": f"last-item-buyer-{i}"},
            )

        with ThreadPoolExecutor(max_workers=buyers) as pool:
            results = list(pool.map(buy, range(buyers)))

        successes = [r for r in results if r[0] == 201]
        conflicts = [r for r in results if r[0] == 409 and r[1]["error"]["code"] == "INSUFFICIENT_STOCK"]

        self.assertEqual(len(successes), 1, f"Expected 1 winner, got {len(successes)}")
        self.assertEqual(len(conflicts), buyers - 1, f"Expected {buyers - 1} conflicts, got {results}")

        _, p4 = http_json(self.base_url, "GET", "/api/v1/products/PROD-004")
        self.assertEqual(p4["product"]["available_qty"], 0)
        self.assertEqual(p4["product"]["reserved_qty"], 1)

        _, orders = http_json(self.base_url, "GET", "/api/v1/orders")
        self.assertEqual(orders["count"], 1)
        self._assert_inventory_invariants()

    def test_concurrent_duplicate_idempotency_key_creates_single_order(self) -> None:
        attempts = 12
        barrier = threading.Barrier(attempts)

        def send_retry(_: int) -> tuple[int, dict[str, Any]]:
            barrier.wait(timeout=10)
            return http_json(
                self.base_url,
                "POST",
                "/api/v1/orders",
                body={
                    "customer_id": "burst-cust",
                    "items": [{"product_id": "PROD-001", "quantity": 2}],
                },
                headers={"Idempotency-Key": "burst-same-key"},
            )

        with ThreadPoolExecutor(max_workers=attempts) as pool:
            results = list(pool.map(send_retry, range(attempts)))

        created = [r for r in results if r[0] == 201]
        replayed = [r for r in results if r[0] == 200 and r[1]["idempotent_replay"] is True]
        self.assertEqual(len(created), 1)
        self.assertEqual(len(replayed), attempts - 1)

        order_ids = {r[1]["order"]["id"] for r in results}
        self.assertEqual(len(order_ids), 1)

        _, p1 = http_json(self.base_url, "GET", "/api/v1/products/PROD-001")
        self.assertEqual(p1["product"]["available_qty"], 8)
        self.assertEqual(p1["product"]["reserved_qty"], 2)
        self._assert_inventory_invariants()

    def test_concurrent_cancellation_restores_stock_exactly_once(self) -> None:
        status, created = http_json(
            self.base_url,
            "POST",
            "/api/v1/orders",
            body={"items": [{"product_id": "PROD-002", "quantity": 3}]},
            headers={"Idempotency-Key": "cancel-race-order"},
        )
        self.assertEqual(status, 201)
        order_id = created["order"]["id"]

        attempts = 12
        barrier = threading.Barrier(attempts)

        def cancel(_: int) -> tuple[int, dict[str, Any]]:
            barrier.wait(timeout=10)
            return http_json(
                self.base_url, "POST", f"/api/v1/orders/{order_id}/cancel"
            )

        with ThreadPoolExecutor(max_workers=attempts) as pool:
            results = list(pool.map(cancel, range(attempts)))

        self.assertTrue(all(r[0] == 200 for r in results))
        restored = [r for r in results if r[1]["stock_restored"] is True]
        already = [r for r in results if r[1]["already_cancelled"] is True]
        self.assertEqual(len(restored), 1)
        self.assertEqual(len(already), attempts - 1)

        _, p2 = http_json(self.base_url, "GET", "/api/v1/products/PROD-002")
        self.assertEqual(p2["product"]["available_qty"], 5)
        self.assertEqual(p2["product"]["reserved_qty"], 0)
        self._assert_inventory_invariants()

    def test_concurrent_multi_item_reverse_order_has_no_partial_reservations(self) -> None:
        # PROD-002 has 5; PROD-001 has 10. With 12 concurrent orders of (1x PROD-001, 1x PROD-002)
        # submitted in alternating item order, exactly 5 must succeed and 7 must roll back cleanly.
        workers = 12
        barrier = threading.Barrier(workers)

        def buy_pair(i: int) -> tuple[int, dict[str, Any]]:
            items = (
                [{"product_id": "PROD-001", "quantity": 1}, {"product_id": "PROD-002", "quantity": 1}]
                if i % 2 == 0
                else [{"product_id": "PROD-002", "quantity": 1}, {"product_id": "PROD-001", "quantity": 1}]
            )
            barrier.wait(timeout=10)
            return http_json(
                self.base_url,
                "POST",
                "/api/v1/orders",
                body={"items": items},
                headers={"Idempotency-Key": f"pair-race-{i}"},
            )

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(buy_pair, range(workers)))

        successes = [r for r in results if r[0] == 201]
        conflicts = [r for r in results if r[0] == 409]
        self.assertEqual(len(successes), 5)
        self.assertEqual(len(conflicts), 7)

        _, p1 = http_json(self.base_url, "GET", "/api/v1/products/PROD-001")
        _, p2 = http_json(self.base_url, "GET", "/api/v1/products/PROD-002")
        self.assertEqual(p1["product"]["available_qty"], 5)
        self.assertEqual(p1["product"]["reserved_qty"], 5)
        self.assertEqual(p2["product"]["available_qty"], 0)
        self.assertEqual(p2["product"]["reserved_qty"], 5)
        self._assert_inventory_invariants()


if __name__ == "__main__":
    unittest.main()
