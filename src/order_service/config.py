"""Environment-based runtime configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


def _parse_bool(value: Optional[str], default: bool) -> bool:
    if value is None:
        return default
    norm = value.strip().lower()
    if norm in ("1", "true", "yes", "on"):
        return True
    if norm in ("0", "false", "no", "off"):
        return False
    return default


def _default_migrations_dir(backend: str = "sqlite") -> Path:
    # <repo>/src/order_service/config.py -> <repo>/migrations/<backend>
    return Path(__file__).resolve().parents[2] / "migrations" / backend


def normalize_database_url(url: Optional[str]) -> Optional[str]:
    if url is None:
        return None
    trimmed = url.strip()
    if not trimmed:
        return None
    if trimmed.startswith("postgres://"):
        return "postgresql://" + trimmed[len("postgres://"):]
    return trimmed


@dataclass(frozen=True)
class Config:
    host: str = "127.0.0.1"
    port: int = 8080
    db_path: str = "data/order_inventory.db"
    database_url: Optional[str] = None
    migrations_dir: str = str(_default_migrations_dir("sqlite"))
    auto_migrate: bool = True
    busy_timeout_ms: int = 5000
    max_retries: int = 5
    max_body_bytes: int = 1024 * 1024  # 1 MiB

    @property
    def is_postgres(self) -> bool:
        return bool(self.database_url)

    @classmethod
    def from_env(cls) -> "Config":
        raw_port = os.environ.get("ORDER_SERVICE_PORT") or os.environ.get("PORT") or "8080"
        port = int(raw_port)
        if not (1 <= port <= 65535):
            raise ValueError(f"PORT must be in 1..65535, got {port}")
        busy_timeout = int(os.environ.get("ORDER_SERVICE_BUSY_TIMEOUT_MS", "5000"))
        if busy_timeout < 0:
            raise ValueError("ORDER_SERVICE_BUSY_TIMEOUT_MS must be >= 0")

        database_url = normalize_database_url(os.environ.get("DATABASE_URL"))
        backend = "postgres" if database_url else "sqlite"

        # Default to 0.0.0.0 in cloud environments (when PORT or DATABASE_URL is provided).
        default_host = "0.0.0.0" if (os.environ.get("PORT") or database_url) else "127.0.0.1"
        host = os.environ.get("ORDER_SERVICE_HOST", default_host)
        migrations_dir = os.environ.get(
            "ORDER_SERVICE_MIGRATIONS_DIR", str(_default_migrations_dir(backend))
        )
        return cls(
            host=host,
            port=port,
            db_path=os.environ.get("ORDER_SERVICE_DB_PATH", "data/order_inventory.db"),
            database_url=database_url,
            migrations_dir=migrations_dir,
            auto_migrate=_parse_bool(os.environ.get("ORDER_SERVICE_AUTO_MIGRATE"), True),
            busy_timeout_ms=busy_timeout,
        )
