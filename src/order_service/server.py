"""Threaded HTTP server and CLI entrypoint."""

from __future__ import annotations

import argparse
import logging
import sys
from http.server import ThreadingHTTPServer
from typing import Any, Optional

from .api import make_handler_class
from .config import Config
from .migrations import run_migrations, run_postgres_migrations
from .postgres_repository import PostgresRepository
from .repository import SQLiteRepository
from .service import OrderInventoryService


class OrderInventoryHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128


def build_app(config: Config) -> tuple[OrderInventoryService, list[str]]:
    applied: list[str] = []
    if config.is_postgres:
        assert config.database_url is not None
        if config.auto_migrate:
            applied = run_postgres_migrations(
                config.database_url,
                config.migrations_dir,
            )
        repo: Any = PostgresRepository(config.database_url)
    else:
        if config.auto_migrate:
            applied = run_migrations(
                config.db_path,
                config.migrations_dir,
                busy_timeout_ms=config.busy_timeout_ms,
            )
        repo = SQLiteRepository(
            config.db_path,
            busy_timeout_ms=config.busy_timeout_ms,
            max_retries=config.max_retries,
        )
    service = OrderInventoryService(repo)
    return service, applied


def create_server(config: Config) -> tuple[OrderInventoryHTTPServer, list[str]]:
    service, applied = build_app(config)
    handler_cls = make_handler_class(service, max_body_bytes=config.max_body_bytes)
    server = OrderInventoryHTTPServer((config.host, config.port), handler_cls)
    return server, applied


def parse_args(argv: Optional[list[str]] = None) -> Config:
    base = Config.from_env()
    parser = argparse.ArgumentParser(
        prog="order-inventory-service",
        description="Transactional Order and Inventory HTTP Service",
    )
    parser.add_argument("--host", default=base.host, help=f"Bind host (default: {base.host})")
    parser.add_argument("--port", type=int, default=base.port, help=f"Bind port (default: {base.port})")
    parser.add_argument("--db-path", default=base.db_path, help=f"SQLite database path (default: {base.db_path})")
    parser.add_argument(
        "--migrations-dir",
        default=base.migrations_dir,
        help=f"Directory of SQL migration files (default: {base.migrations_dir})",
    )
    parser.add_argument(
        "--no-auto-migrate",
        action="store_true",
        help="Disable automatic migration execution on startup.",
    )
    args = parser.parse_args(argv)
    if not (1 <= args.port <= 65535):
        parser.error("--port must be between 1 and 65535")
    return Config(
        host=args.host,
        port=args.port,
        db_path=args.db_path,
        database_url=base.database_url,
        migrations_dir=args.migrations_dir,
        auto_migrate=not args.no_auto_migrate,
        busy_timeout_ms=base.busy_timeout_ms,
        max_retries=base.max_retries,
        max_body_bytes=base.max_body_bytes,
    )


def main(argv: Optional[list[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = parse_args(argv)
    server, applied = create_server(config)
    logger = logging.getLogger("order_service")
    if applied:
        logger.info("Applied migrations: %s", ", ".join(applied))
    else:
        logger.info("Database schema is up to date.")
    host, port = server.server_address[:2]
    db_desc = "postgresql (DATABASE_URL)" if config.is_postgres else f"sqlite ({config.db_path})"
    logger.info(
        "Order and Inventory Service listening on http://%s:%s (db=%s)",
        host,
        port,
        db_desc,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down gracefully...")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
