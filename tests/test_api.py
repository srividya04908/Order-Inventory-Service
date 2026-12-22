"""End-to-end HTTP API integration tests against a live ThreadingHTTPServer + SQLite WAL."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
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
    raw_body: Optional[bytes] = None,
    headers: Optional[dict[str, str]] = None,
) -> tuple[int, dict[str, Any], dict[str, str]]:
    data: Optional[bytes] = None
    req_headers: dict[str, str] = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    elif raw_body is not None:
        data = raw_body
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)

    req = urllib.request.Request(
        f"{base_url}{path}", data=data, headers=req_headers, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, payload, resp_headers
    except urllib.error.HTTPError as err:
        try:
            payload = json.loads(err.read().decode("utf-8"))
            resp_headers = {k.lower(): v for k, v in err.headers.items()}
            return err.code, payload, resp_headers
        finally:
            err.close()


class TestOrderInventoryAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="order_svc_api_"))
        self.db_path = self.tmpdir / "api.db"
        self.config = Config(
            host="127.0.0.1",
            port=0,  # OS-assigned free port
            db_path=str(self.db_path),
            migrations_dir=str(SQLITE_MIGRATIONS),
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

    def test_root_serves_web_dashboard(self) -> None:
        with urllib.request.urlopen(f"{self.base_url}/", timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("text/html", resp.headers.get("Content-Type", ""))
            html = resp.read().decode("utf-8")
            self.assertIn("Order &amp; Inventory Service", html)

    def test_health_products_and_availability(self) -> None:
        status, body, _ = http_json(self.base_url, "GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["backend"], "sqlite")
        self.assertEqual(body["journal_mode"].lower(), "wal")
        self.assertEqual(body["product_count"], 5)

        status, body, _ = http_json(self.base_url, "GET", "/api/v1/products")
        self.assertEqual(status, 200)
        self.assertEqual(body["count"], 5)

        status, body, _ = http_json(
            self.base_url, "GET", "/api/v1/products/PROD-001/availability?quantity=4"
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["available"])
        self.assertEqual(body["shortfall"], 0)

        status, body, _ = http_json(
            self.base_url, "GET", "/api/v1/products/PROD-004/availability?quantity=3"
        )
        self.assertEqual(status, 200)
        self.assertFalse(body["available"])
        self.assertEqual(body["shortfall"], 2)

        status, body, _ = http_json(
            self.base_url, "GET", "/api/v1/products/NO-SUCH/availability"
        )
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "PRODUCT_NOT_FOUND")

        status, body, _ = http_json(
            self.base_url, "GET", "/api/v1/products/PROD-001/availability?quantity=0"
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "INVALID_QUANTITY")

    def test_create_get_and_cancel_order_restores_stock_once(self) -> None:
        status, body, hdrs = http_json(
            self.base_url,
            "POST",
            "/api/v1/orders",
            body={
                "customer_id": "cust-101",
                "items": [
                    {"product_id": "PROD-001", "quantity": 2},
                    {"product_id": "PROD-002", "quantity": 1},
                ],
            },
            headers={"Idempotency-Key": "order-key-001"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(hdrs.get("idempotent-replay"), "false")
        self.assertFalse(body["idempotent_replay"])
        order = body["order"]
        order_id = order["id"]
        self.assertEqual(order["status"], "CONFIRMED")
        self.assertEqual(order["total_cents"], 2 * 1999900 + 849900)
        self.assertEqual(order["total"], "48497.00")

        # Verify stock deducted.
        _, p1, _ = http_json(self.base_url, "GET", "/api/v1/products/PROD-001")
        self.assertEqual(p1["product"]["available_qty"], 8)
        self.assertEqual(p1["product"]["reserved_qty"], 2)

        # Verify order retrieval.
        status, got, _ = http_json(self.base_url, "GET", f"/api/v1/orders/{order_id}")
        self.assertEqual(status, 200)
        self.assertEqual(got["order"]["id"], order_id)
        self.assertEqual(len(got["order"]["items"]), 2)

        # First cancellation restores stock.
        status, c1, _ = http_json(
            self.base_url,
            "POST",
            f"/api/v1/orders/{order_id}/cancel",
            body={"reason": "Customer changed mind"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(c1["stock_restored"])
        self.assertFalse(c1["already_cancelled"])
        self.assertEqual(c1["order"]["status"], "CANCELLED")
        self.assertEqual(c1["order"]["cancellation_reason"], "Customer changed mind")

        _, p1_after, _ = http_json(self.base_url, "GET", "/api/v1/products/PROD-001")
        self.assertEqual(p1_after["product"]["available_qty"], 10)
        self.assertEqual(p1_after["product"]["reserved_qty"], 0)

        # Second cancellation is a safe no-op and does NOT restore stock again.
        status, c2, _ = http_json(
            self.base_url, "POST", f"/api/v1/orders/{order_id}/cancel"
        )
        self.assertEqual(status, 200)
        self.assertFalse(c2["stock_restored"])
        self.assertTrue(c2["already_cancelled"])

        _, p1_after_2, _ = http_json(self.base_url, "GET", "/api/v1/products/PROD-001")
        self.assertEqual(p1_after_2["product"]["available_qty"], 10)
        self.assertEqual(p1_after_2["product"]["reserved_qty"], 0)

        # Verify ledger has exactly 1 reserve and 1 cancel entry for PROD-001.
        _, ledger, _ = http_json(self.base_url, "GET", "/api/v1/products/PROD-001/ledger")
        reasons = [e["reason"] for e in ledger["entries"]]
        self.assertEqual(reasons.count("ORDER_RESERVED"), 1)
        self.assertEqual(reasons.count("ORDER_CANCELLED"), 1)

    def test_multi_item_order_fails_atomically_without_partial_reservation(self) -> None:
        # PROD-001 has 10; PROD-004 has only 1.
        status, body, _ = http_json(
            self.base_url,
            "POST",
            "/api/v1/orders",
            body={
                "items": [
                    {"product_id": "PROD-001", "quantity": 4},
                    {"product_id": "PROD-004", "quantity": 2},
                ]
            },
            headers={"Idempotency-Key": "multi-fail-key"},
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "INSUFFICIENT_STOCK")
        self.assertEqual(
            body["error"]["details"]["shortfalls"],
            [{"product_id": "PROD-004", "requested_qty": 2, "available_qty": 1}],
        )

        # Confirm PROD-001 was NOT partially reserved.
        _, p1, _ = http_json(self.base_url, "GET", "/api/v1/products/PROD-001")
        self.assertEqual(p1["product"]["available_qty"], 10)
        self.assertEqual(p1["product"]["reserved_qty"], 0)

        _, orders, _ = http_json(self.base_url, "GET", "/api/v1/orders")
        self.assertEqual(orders["count"], 0)

    def test_unknown_product_rejects_whole_order(self) -> None:
        status, body, _ = http_json(
            self.base_url,
            "POST",
            "/api/v1/orders",
            body={
                "items": [
                    {"product_id": "PROD-001", "quantity": 1},
                    {"product_id": "PROD-999", "quantity": 1},
                ]
            },
            headers={"Idempotency-Key": "unknown-prod-key"},
        )
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "PRODUCT_NOT_FOUND")
        self.assertEqual(body["error"]["details"]["unknown_product_ids"], ["PROD-999"])

        _, p1, _ = http_json(self.base_url, "GET", "/api/v1/products/PROD-001")
        self.assertEqual(p1["product"]["available_qty"], 10)

    def test_idempotency_replay_and_conflict(self) -> None:
        req_body_1 = {
            "customer_id": "cust-7",
            "items": [
                {"product_id": "PROD-002", "quantity": 2},
                {"product_id": "PROD-003", "quantity": 1},
            ],
        }
        s1, b1, h1 = http_json(
            self.base_url,
            "POST",
            "/api/v1/orders",
            body=req_body_1,
            headers={"Idempotency-Key": "idem-same-key"},
        )
        self.assertEqual(s1, 201)
        self.assertEqual(h1.get("idempotent-replay"), "false")

        # Equivalent payload with reversed item order replays original order without deducting stock.
        req_body_equiv = {
            "customer_id": "cust-7",
            "items": [
                {"product_id": "PROD-003", "quantity": 1},
                {"product_id": "PROD-002", "quantity": 2},
            ],
        }
        s2, b2, h2 = http_json(
            self.base_url,
            "POST",
            "/api/v1/orders",
            body=req_body_equiv,
            headers={"Idempotency-Key": "idem-same-key"},
        )
        self.assertEqual(s2, 200)
        self.assertEqual(h2.get("idempotent-replay"), "true")
        self.assertTrue(b2["idempotent_replay"])
        self.assertEqual(b2["order"]["id"], b1["order"]["id"])

        # Same key with a different quantity returns 409 conflict.
        s3, b3, _ = http_json(
            self.base_url,
            "POST",
            "/api/v1/orders",
            body={
                "customer_id": "cust-7",
                "items": [{"product_id": "PROD-002", "quantity": 1}],
            },
            headers={"Idempotency-Key": "idem-same-key"},
        )
        self.assertEqual(s3, 409)
        self.assertEqual(b3["error"]["code"], "IDEMPOTENCY_KEY_CONFLICT")

        # Only one order exists and stock was deducted exactly once.
        _, orders, _ = http_json(self.base_url, "GET", "/api/v1/orders")
        self.assertEqual(orders["count"], 1)
        _, p2, _ = http_json(self.base_url, "GET", "/api/v1/products/PROD-002")
        self.assertEqual(p2["product"]["available_qty"], 3)
        self.assertEqual(p2["product"]["reserved_qty"], 2)

    def test_invalid_state_transitions_and_fulfillment(self) -> None:
        _, created, _ = http_json(
            self.base_url,
            "POST",
            "/api/v1/orders",
            body={"items": [{"product_id": "PROD-001", "quantity": 2}]},
            headers={"Idempotency-Key": "state-test-1"},
        )
        order_id = created["order"]["id"]

        # Fulfill order: reserved_qty decreases, available_qty stays deducted.
        s, body, _ = http_json(
            self.base_url,
            "PATCH",
            f"/api/v1/orders/{order_id}/status",
            body={"status": "FULFILLED"},
        )
        self.assertEqual(s, 200)
        self.assertEqual(body["order"]["status"], "FULFILLED")
        _, p1, _ = http_json(self.base_url, "GET", "/api/v1/products/PROD-001")
        self.assertEqual(p1["product"]["available_qty"], 8)
        self.assertEqual(p1["product"]["reserved_qty"], 0)

        # Cannot cancel a fulfilled order; stock must NOT be restored.
        s, body, _ = http_json(
            self.base_url, "POST", f"/api/v1/orders/{order_id}/cancel"
        )
        self.assertEqual(s, 409)
        self.assertEqual(body["error"]["code"], "ORDER_NOT_CANCELLABLE")
        _, p1, _ = http_json(self.base_url, "GET", "/api/v1/products/PROD-001")
        self.assertEqual(p1["product"]["available_qty"], 8)

        # Cannot reopen a fulfilled order to CONFIRMED.
        s, body, _ = http_json(
            self.base_url,
            "PATCH",
            f"/api/v1/orders/{order_id}/status",
            body={"status": "CONFIRMED"},
        )
        self.assertEqual(s, 409)
        self.assertEqual(body["error"]["code"], "INVALID_STATE_TRANSITION")

        # Cancel a second order and verify strict PATCH rejects reopening or re-cancelling.
        _, created2, _ = http_json(
            self.base_url,
            "POST",
            "/api/v1/orders",
            body={"items": [{"product_id": "PROD-003", "quantity": 1}]},
            headers={"Idempotency-Key": "state-test-2"},
        )
        oid2 = created2["order"]["id"]
        s, _, _ = http_json(
            self.base_url,
            "PATCH",
            f"/api/v1/orders/{oid2}/status",
            body={"status": "CANCELLED"},
        )
        self.assertEqual(s, 200)
        for bad_target in ["CONFIRMED", "FULFILLED", "CANCELLED"]:
            s, err, _ = http_json(
                self.base_url,
                "PATCH",
                f"/api/v1/orders/{oid2}/status",
                body={"status": bad_target},
            )
            self.assertEqual(s, 409)
            self.assertEqual(err["error"]["code"], "INVALID_STATE_TRANSITION")

        # Unsupported status name returns 400.
        s, err, _ = http_json(
            self.base_url,
            "PATCH",
            f"/api/v1/orders/{oid2}/status",
            body={"status": "SHIPPED"},
        )
        self.assertEqual(s, 400)
        self.assertEqual(err["error"]["code"], "INVALID_STATUS")

    def test_validation_and_http_errors(self) -> None:
        # Missing Idempotency-Key.
        s, b, _ = http_json(
            self.base_url,
            "POST",
            "/api/v1/orders",
            body={"items": [{"product_id": "PROD-001", "quantity": 1}]},
        )
        self.assertEqual(s, 400)
        self.assertEqual(b["error"]["code"], "MISSING_IDEMPOTENCY_KEY")

        # Malformed JSON.
        s, b, _ = http_json(
            self.base_url,
            "POST",
            "/api/v1/orders",
            raw_body=b"{not json",
            headers={"Idempotency-Key": "bad-json"},
        )
        self.assertEqual(s, 400)
        self.assertEqual(b["error"]["code"], "INVALID_JSON")

        # Wrong method.
        s, b, hdrs = http_json(self.base_url, "DELETE", "/health")
        self.assertEqual(s, 405)
        self.assertEqual(hdrs.get("allow"), "GET")

        # Unknown query parameter.
        s, b, _ = http_json(self.base_url, "GET", "/api/v1/products?foo=bar")
        self.assertEqual(s, 400)
        self.assertEqual(b["error"]["code"], "UNKNOWN_PARAMETER")

        # Unknown route.
        s, b, _ = http_json(self.base_url, "GET", "/api/v1/nope")
        self.assertEqual(s, 404)

    def test_restock_and_restart_persistence_over_http(self) -> None:
        s, body, _ = http_json(
            self.base_url, "POST", "/api/v1/products/PROD-005/restock", body={"quantity": 7}
        )
        self.assertEqual(s, 200)
        self.assertEqual(body["product"]["available_qty"], 7)

        s, created, _ = http_json(
            self.base_url,
            "POST",
            "/api/v1/orders",
            body={"items": [{"product_id": "PROD-005", "quantity": 2}]},
            headers={"Idempotency-Key": "restart-http-key"},
        )
        self.assertEqual(s, 201)
        order_id = created["order"]["id"]

        # Shut down and restart a fresh server pointing at the same SQLite file.
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

        self.server, _ = create_server(self.config)
        port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        s, got, _ = http_json(self.base_url, "GET", f"/api/v1/orders/{order_id}")
        self.assertEqual(s, 200)
        self.assertEqual(got["order"]["status"], "CONFIRMED")

        _, p5, _ = http_json(self.base_url, "GET", "/api/v1/products/PROD-005")
        self.assertEqual(p5["product"]["available_qty"], 5)
        self.assertEqual(p5["product"]["reserved_qty"], 2)


if __name__ == "__main__":
    unittest.main()
