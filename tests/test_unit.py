"""Unit tests for validation, canonical hashing, migrations, and DB invariants."""

from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from order_service.config import Config, normalize_database_url
from order_service.errors import MigrationError, MissingIdempotencyKeyError, ValidationError
from order_service.migrations import _split_generic_sql_statements, run_migrations
from order_service.models import (
    compute_order_request_hash,
    format_price,
    validate_idempotency_key,
    validate_order_items,
    validate_positive_int,
    validate_product_id,
)
from order_service.server import build_app

SQLITE_MIGRATIONS = ROOT / "migrations" / "sqlite"


class TestValidationAndHashing(unittest.TestCase):
    def test_format_price_exact_minor_units(self) -> None:
        self.assertEqual(format_price(0), "0.00")
        self.assertEqual(format_price(5), "0.05")
        self.assertEqual(format_price(1999900), "19999.00")
        self.assertEqual(format_price(-250), "-2.50")

    def test_validate_product_id(self) -> None:
        self.assertEqual(validate_product_id("  PROD-001  "), "PROD-001")
        for bad in ["", "   ", "../etc", "a/b", "prod 1", 123, None]:
            with self.assertRaises(ValidationError):
                validate_product_id(bad)

    def test_validate_positive_int_rejects_bool_float_nonpositive(self) -> None:
        self.assertEqual(validate_positive_int(1), 1)
        self.assertEqual(validate_positive_int(42), 42)
        for bad in [0, -1, -100, True, False, 1.5, "2", None, 1_000_001]:
            with self.assertRaises(ValidationError):
                validate_positive_int(bad)

    def test_validate_idempotency_key(self) -> None:
        self.assertEqual(validate_idempotency_key("  req-123_abc  "), "req-123_abc")
        with self.assertRaises(MissingIdempotencyKeyError):
            validate_idempotency_key(None)
        with self.assertRaises(MissingIdempotencyKeyError):
            validate_idempotency_key("   ")
        with self.assertRaises(ValidationError):
            validate_idempotency_key("has space")
        with self.assertRaises(ValidationError):
            validate_idempotency_key("x" * 129)

    def test_validate_order_items_aggregates_and_sorts(self) -> None:
        normalized = validate_order_items(
            [
                {"product_id": "PROD-002", "quantity": 1},
                {"product_id": "PROD-001", "quantity": 2},
                {"product_id": "PROD-002", "quantity": 3},
            ]
        )
        self.assertEqual(normalized, [("PROD-001", 2), ("PROD-002", 4)])

    def test_validate_order_items_rejects_bad_inputs(self) -> None:
        for bad in [
            [],
            "not-a-list",
            [{}],
            [{"product_id": "PROD-001", "quantity": 0}],
            [{"product_id": "PROD-001", "quantity": -2}],
            [{"product_id": "PROD-001", "quantity": 2, "extra": True}],
            [{"product_id": "PROD-001", "quantity": 2}, {"product_id": "PROD-001", "quantity": -1}],
        ]:
            with self.assertRaises(ValidationError):
                validate_order_items(bad)

    def test_canonical_request_hash_is_order_independent(self) -> None:
        items_a = validate_order_items(
            [
                {"product_id": "PROD-002", "quantity": 4},
                {"product_id": "PROD-001", "quantity": 2},
            ]
        )
        items_b = validate_order_items(
            [
                {"product_id": "PROD-001", "quantity": 2},
                {"product_id": "PROD-002", "quantity": 1},
                {"product_id": "PROD-002", "quantity": 3},
            ]
        )
        self.assertEqual(
            compute_order_request_hash(items_a, "cust-1"),
            compute_order_request_hash(items_b, "cust-1"),
        )
        self.assertNotEqual(
            compute_order_request_hash(items_a, "cust-1"),
            compute_order_request_hash(items_a, "cust-2"),
        )
        items_c = validate_order_items(
            [{"product_id": "PROD-001", "quantity": 3}, {"product_id": "PROD-002", "quantity": 4}]
        )
        self.assertNotEqual(
            compute_order_request_hash(items_a, "cust-1"),
            compute_order_request_hash(items_c, "cust-1"),
        )


class TestMigrationsAndDatabaseInvariants(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="order_svc_unit_"))
        self.db_path = self.tmpdir / "test.db"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_migrations_are_repeatable_and_seed_idempotent(self) -> None:
        first = run_migrations(self.db_path, SQLITE_MIGRATIONS)
        self.assertEqual(first, ["001_initial_schema.sql", "002_seed_products.sql"])

        second = run_migrations(self.db_path, SQLITE_MIGRATIONS)
        self.assertEqual(second, [])

        conn = sqlite3.connect(str(self.db_path))
        try:
            count = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
            self.assertEqual(count, 5)
            seed_rows = conn.execute(
                "SELECT COUNT(*) FROM inventory_ledger WHERE reason = 'INITIAL_SEED'"
            ).fetchone()[0]
            self.assertEqual(seed_rows, 4)  # PROD-005 starts at 0
        finally:
            conn.close()

    def test_modified_applied_migration_fails_checksum_verification(self) -> None:
        mig_dir = self.tmpdir / "migrations"
        shutil.copytree(SQLITE_MIGRATIONS, mig_dir)
        run_migrations(self.db_path, mig_dir)

        target = mig_dir / "002_seed_products.sql"
        target.write_text(target.read_text(encoding="utf-8") + "\n-- drift\n", encoding="utf-8")

        with self.assertRaises(MigrationError):
            run_migrations(self.db_path, mig_dir)

    def test_db_check_constraint_blocks_negative_stock(self) -> None:
        run_migrations(self.db_path, SQLITE_MIGRATIONS)
        conn = sqlite3.connect(str(self.db_path))
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE products SET available_qty = -1 WHERE id = 'PROD-004'"
                )
        finally:
            conn.close()

    def test_state_persists_across_restart(self) -> None:
        cfg = Config(db_path=str(self.db_path), migrations_dir=str(SQLITE_MIGRATIONS))
        service1, _ = build_app(cfg)
        res = service1.create_order(
            body={"items": [{"product_id": "PROD-001", "quantity": 3}], "customer_id": "c-1"},
            idempotency_key="persist-key-1",
        )
        order_id = res.payload["order"]["id"]
        del service1

        # Re-open a brand new app instance against the same database file.
        service2, applied = build_app(cfg)
        self.assertEqual(applied, [])
        order = service2.get_order(order_id)
        self.assertEqual(order.status, "CONFIRMED")
        self.assertEqual(order.total_cents, 3 * 1999900)

        product = service2.get_product("PROD-001")
        self.assertEqual(product.available_qty, 7)
        self.assertEqual(product.reserved_qty, 3)

        replay = service2.create_order(
            body={"items": [{"product_id": "PROD-001", "quantity": 3}], "customer_id": "c-1"},
            idempotency_key="persist-key-1",
        )
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.payload["order"]["id"], order_id)
        self.assertEqual(service2.get_product("PROD-001").available_qty, 7)


class TestDeploymentConfiguration(unittest.TestCase):
    def test_database_url_normalization(self) -> None:
        self.assertIsNone(normalize_database_url(None))
        self.assertIsNone(normalize_database_url("   "))
        self.assertEqual(
            normalize_database_url("postgres://u:p@host:5432/db"),
            "postgresql://u:p@host:5432/db",
        )
        self.assertEqual(
            normalize_database_url("postgresql://u:p@host:5432/db"),
            "postgresql://u:p@host:5432/db",
        )

    def test_config_from_env_uses_render_port_and_postgres_defaults(self) -> None:
        import os
        from unittest import mock

        with mock.patch.dict(
            os.environ,
            {
                "PORT": "10000",
                "DATABASE_URL": "postgres://user:pass@db.example:5432/app",
            },
            clear=True,
        ):
            cfg = Config.from_env()
        self.assertEqual(cfg.port, 10000)
        self.assertEqual(cfg.host, "0.0.0.0")
        self.assertTrue(cfg.is_postgres)
        self.assertEqual(cfg.database_url, "postgresql://user:pass@db.example:5432/app")
        self.assertTrue(cfg.migrations_dir.replace("\\", "/").endswith("migrations/postgres"))

    def test_generic_sql_splitter_handles_postgres_migrations(self) -> None:
        pg_sql = (ROOT / "migrations" / "postgres" / "001_initial_schema.sql").read_text(encoding="utf-8")
        stmts = _split_generic_sql_statements(pg_sql)
        self.assertGreaterEqual(len(stmts), 8)
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS products" in s for s in stmts))
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS idempotency_keys" in s for s in stmts))

        # Semicolons inside single-quoted literals and comments must not split.
        sample = "-- comment; ignored\nINSERT INTO t VALUES ('a;b', 'it''s;ok');\nSELECT 1;"
        self.assertEqual(
            _split_generic_sql_statements(sample),
            ["INSERT INTO t VALUES ('a;b', 'it''s;ok')", "SELECT 1"],
        )


if __name__ == "__main__":
    unittest.main()
