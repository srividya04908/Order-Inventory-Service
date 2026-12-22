"""Framework-free REST API routing and HTTP request/response handling."""

from __future__ import annotations

import json
import logging
import re
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlparse

from .errors import ServiceError, ValidationError
from .service import OrderInventoryService

logger = logging.getLogger("order_service.api")
_WEB_INDEX_PATH = Path(__file__).resolve().parents[2] / "web" / "index.html"

_PRODUCT_PATH_RE = re.compile(r"^/api/v1/products/([^/]+)$")
_PRODUCT_AVAIL_RE = re.compile(r"^/api/v1/products/([^/]+)/availability$")
_PRODUCT_RESTOCK_RE = re.compile(r"^/api/v1/products/([^/]+)/restock$")
_PRODUCT_LEDGER_RE = re.compile(r"^/api/v1/products/([^/]+)/ledger$")
_ORDER_PATH_RE = re.compile(r"^/api/v1/orders/([^/]+)$")
_ORDER_CANCEL_RE = re.compile(r"^/api/v1/orders/([^/]+)/cancel$")
_ORDER_STATUS_RE = re.compile(r"^/api/v1/orders/([^/]+)/status$")


def _parse_int_query_param(
    query: dict[str, list[str]],
    name: str,
    default: int,
    *,
    min_value: int = 1,
    max_value: int = 1_000_000,
) -> int:
    values = query.get(name)
    if not values:
        return default
    if len(values) > 1:
        raise ValidationError(
            f"Query parameter '{name}' must not be repeated.",
            code="INVALID_QUERY_PARAMETER",
        )
    raw = values[0].strip()
    if not raw or not re.match(r"^-?[0-9]+$", raw):
        raise ValidationError(
            f"Query parameter '{name}' must be an integer, got '{values[0]}'.",
            code="INVALID_QUANTITY" if name == "quantity" else "INVALID_QUERY_PARAMETER",
        )
    parsed = int(raw)
    if parsed < min_value or parsed > max_value:
        raise ValidationError(
            f"Query parameter '{name}' must be between {min_value} and {max_value}, got {parsed}.",
            code="INVALID_QUANTITY" if name == "quantity" else "INVALID_QUERY_PARAMETER",
        )
    return parsed


def _reject_unknown_query_params(
    query: dict[str, list[str]], allowed: set[str]
) -> None:
    unknown = set(query.keys()) - allowed
    if unknown:
        raise ValidationError(
            f"Unknown query parameter(s): {sorted(unknown)}. "
            f"Allowed: {sorted(allowed) if allowed else 'none'}.",
            code="UNKNOWN_PARAMETER",
        )


def dispatch_request(
    service: OrderInventoryService,
    *,
    method: str,
    target: str,
    headers: dict[str, str],
    body_bytes: bytes,
) -> tuple[int, dict[str, Any], dict[str, str]]:
    """Pure HTTP dispatcher returning (status_code, json_payload, extra_headers).

    Keeping this function decoupled from sockets makes routing easy to unit test
    while full HTTP integration tests exercise ThreadingHTTPServer directly.
    """
    parsed = urlparse(target)
    path = parsed.path
    query = parse_qs(parsed.query, keep_blank_values=True)

    # Normalize header lookups case-insensitively.
    norm_headers = {k.lower(): v for k, v in headers.items()}

    def parse_json_object(*, allow_empty: bool = False) -> dict[str, Any]:
        if not body_bytes or not body_bytes.strip():
            if allow_empty:
                return {}
            raise ValidationError("Request body must be a JSON object.", code="INVALID_JSON")
        try:
            decoded = json.loads(body_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError(
                f"Malformed JSON body: {exc}",
                code="INVALID_JSON",
            ) from exc
        if not isinstance(decoded, dict):
            raise ValidationError(
                "Request body must be a JSON object.",
                code="INVALID_JSON",
            )
        return decoded

    def method_not_allowed(allowed: list[str]) -> tuple[int, dict[str, Any], dict[str, str]]:
        allow_hdr = ", ".join(allowed)
        return (
            405,
            {
                "error": {
                    "code": "METHOD_NOT_ALLOWED",
                    "message": f"HTTP method '{method}' is not allowed for '{path}'. Allowed: {allow_hdr}.",
                }
            },
            {"Allow": allow_hdr},
        )

    try:
        # GET /health
        if path == "/health":
            if method != "GET":
                return method_not_allowed(["GET"])
            _reject_unknown_query_params(query, set())
            return 200, service.health(), {}

        # GET /api/v1/products
        if path == "/api/v1/products":
            if method != "GET":
                return method_not_allowed(["GET"])
            _reject_unknown_query_params(query, set())
            products = service.list_products()
            return 200, {"products": [p.to_dict() for p in products], "count": len(products)}, {}

        # GET /api/v1/products/{id}/availability
        m = _PRODUCT_AVAIL_RE.match(path)
        if m:
            if method != "GET":
                return method_not_allowed(["GET"])
            _reject_unknown_query_params(query, {"quantity"})
            product_id = unquote(m.group(1))
            qty = _parse_int_query_param(query, "quantity", 1, min_value=1, max_value=1_000_000)
            return 200, service.check_availability(product_id, qty), {}

        # POST /api/v1/products/{id}/restock
        m = _PRODUCT_RESTOCK_RE.match(path)
        if m:
            if method != "POST":
                return method_not_allowed(["POST"])
            _reject_unknown_query_params(query, set())
            product_id = unquote(m.group(1))
            product = service.restock_product(product_id, parse_json_object())
            return 200, {"product": product.to_dict()}, {}

        # GET /api/v1/products/{id}/ledger
        m = _PRODUCT_LEDGER_RE.match(path)
        if m:
            if method != "GET":
                return method_not_allowed(["GET"])
            _reject_unknown_query_params(query, {"limit"})
            product_id = unquote(m.group(1))
            limit = _parse_int_query_param(query, "limit", 100, min_value=1, max_value=500)
            entries = service.get_product_ledger(product_id, limit=limit)
            return 200, {"product_id": product_id, "entries": entries, "count": len(entries)}, {}

        # GET /api/v1/products/{id}
        m = _PRODUCT_PATH_RE.match(path)
        if m:
            if method != "GET":
                return method_not_allowed(["GET"])
            _reject_unknown_query_params(query, set())
            product_id = unquote(m.group(1))
            product = service.get_product(product_id)
            return 200, {"product": product.to_dict()}, {}

        # POST /api/v1/orders | GET /api/v1/orders
        if path == "/api/v1/orders":
            if method == "POST":
                _reject_unknown_query_params(query, set())
                idem_key = norm_headers.get("idempotency-key")
                result = service.create_order(
                    body=parse_json_object(),
                    idempotency_key=idem_key,
                )
                extra_headers = {"Idempotent-Replay": "true" if result.replayed else "false"}
                return result.status_code, result.payload, extra_headers
            if method == "GET":
                _reject_unknown_query_params(query, {"status", "limit"})
                raw_status = query.get("status", [None])[0]
                limit = _parse_int_query_param(query, "limit", 50, min_value=1, max_value=200)
                orders = service.list_orders(status=raw_status, limit=limit)
                return 200, {"orders": [o.to_dict() for o in orders], "count": len(orders)}, {}
            return method_not_allowed(["GET", "POST"])

        # POST /api/v1/orders/{id}/cancel
        m = _ORDER_CANCEL_RE.match(path)
        if m:
            if method != "POST":
                return method_not_allowed(["POST"])
            _reject_unknown_query_params(query, set())
            order_id = unquote(m.group(1))
            cancel_res = service.cancel_order(order_id, parse_json_object(allow_empty=True))
            return (
                200,
                {
                    "order": cancel_res.order.to_dict(),
                    "stock_restored": cancel_res.stock_restored,
                    "already_cancelled": cancel_res.already_cancelled,
                },
                {},
            )

        # PATCH /api/v1/orders/{id}/status
        m = _ORDER_STATUS_RE.match(path)
        if m:
            if method != "PATCH":
                return method_not_allowed(["PATCH"])
            _reject_unknown_query_params(query, set())
            order_id = unquote(m.group(1))
            order = service.transition_order_status(order_id, parse_json_object())
            return 200, {"order": order.to_dict()}, {}

        # GET /api/v1/orders/{id}
        m = _ORDER_PATH_RE.match(path)
        if m:
            if method != "GET":
                return method_not_allowed(["GET"])
            _reject_unknown_query_params(query, set())
            order_id = unquote(m.group(1))
            order = service.get_order(order_id)
            return 200, {"order": order.to_dict()}, {}

        return (
            404,
            {
                "error": {
                    "code": "NOT_FOUND",
                    "message": f"Route '{path}' was not found.",
                }
            },
            {},
        )
    except ServiceError as exc:
        return exc.http_status, exc.to_payload(), {}
    except Exception:
        logger.exception("Unhandled error handling %s %s", method, target)
        return (
            500,
            {
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "An unexpected internal error occurred.",
                }
            },
            {},
        )


def make_handler_class(
    service: OrderInventoryService,
    *,
    max_body_bytes: int = 1024 * 1024,
) -> type[BaseHTTPRequestHandler]:
    """Build a BaseHTTPRequestHandler subclass bound to the given service instance."""

    class OrderInventoryHTTPHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send_json(
            self,
            status_code: int,
            payload: dict[str, Any],
            extra_headers: Optional[dict[str, str]] = None,
        ) -> None:
            raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _read_body(self) -> Optional[bytes]:
            transfer_encoding = self.headers.get("Transfer-Encoding", "")
            if "chunked" in transfer_encoding.lower():
                self._send_json(
                    411,
                    {
                        "error": {
                            "code": "LENGTH_REQUIRED",
                            "message": "Chunked transfer encoding is not supported; send Content-Length.",
                        }
                    },
                )
                return None

            raw_len = self.headers.get("Content-Length")
            if raw_len is None or raw_len.strip() == "":
                return b""
            try:
                content_length = int(raw_len)
            except ValueError:
                self._send_json(
                    400,
                    {
                        "error": {
                            "code": "INVALID_CONTENT_LENGTH",
                            "message": "Content-Length header must be a non-negative integer.",
                        }
                    },
                )
                return None
            if content_length < 0:
                self._send_json(
                    400,
                    {
                        "error": {
                            "code": "INVALID_CONTENT_LENGTH",
                            "message": "Content-Length header must be non-negative.",
                        }
                    },
                )
                return None
            if content_length > max_body_bytes:
                self._send_json(
                    413,
                    {
                        "error": {
                            "code": "PAYLOAD_TOO_LARGE",
                            "message": f"Request body exceeds maximum size of {max_body_bytes} bytes.",
                        }
                    },
                )
                return None
            if content_length == 0:
                return b""
            return self.rfile.read(content_length)

        def _send_html(self, status_code: int, html_bytes: bytes) -> None:
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(html_bytes)

        def _handle(self) -> None:
            parsed_path = urlparse(self.path).path
            if parsed_path in ("/", "/index.html"):
                if self.command != "GET":
                    self._send_json(
                        405,
                        {
                            "error": {
                                "code": "METHOD_NOT_ALLOWED",
                                "message": f"HTTP method '{self.command}' is not allowed for '{parsed_path}'. Allowed: GET.",
                            }
                        },
                        {"Allow": "GET"},
                    )
                    return
                if _WEB_INDEX_PATH.is_file():
                    self._send_html(200, _WEB_INDEX_PATH.read_bytes())
                    return
            body = self._read_body()
            if body is None:
                return
            header_dict = {k: v for k, v in self.headers.items()}
            status_code, payload, extra_headers = dispatch_request(
                service,
                method=self.command,
                target=self.path,
                headers=header_dict,
                body_bytes=body,
            )
            self._send_json(status_code, payload, extra_headers)

        def do_GET(self) -> None:
            self._handle()

        def do_POST(self) -> None:
            self._handle()

        def do_PATCH(self) -> None:
            self._handle()

        def do_PUT(self) -> None:
            self._handle()

        def do_DELETE(self) -> None:
            self._handle()

        def log_message(self, format: str, *args: Any) -> None:
            logger.info("%s - %s", self.client_address[0], format % args)

    return OrderInventoryHTTPHandler
