"""Repeatable, checksum-verified SQLite migration runner."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

from .errors import MigrationError
from .models import utc_now_iso


def _split_sql_statements(sql: str) -> list[str]:
    """Split a SQL script into individual executable statements without executescript().

    Avoiding sqlite3.Connection.executescript() prevents Python's implicit COMMIT
    so every migration executes atomically inside a single BEGIN IMMEDIATE transaction.
    """
    cleaned_lines: list[str] = []
    for line in sql.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("--"):
            continue
        cleaned_lines.append(line)

    statements: list[str] = []
    buffer: list[str] = []
    for line in cleaned_lines:
        buffer.append(line)
        candidate = "\n".join(buffer)
        if sqlite3.complete_statement(candidate):
            stmt = candidate.strip()
            if stmt:
                statements.append(stmt)
            buffer.clear()

    remainder = "\n".join(buffer).strip()
    if remainder:
        statements.append(remainder)
    return statements


def _ensure_migrations_table(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                filename   TEXT PRIMARY KEY,
                checksum   TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
            """
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def run_migrations(
    db_path: str | Path,
    migrations_dir: str | Path,
    busy_timeout_ms: int = 5000,
) -> list[str]:
    """Apply pending *.sql migrations in lexicographical order.

    Returns the list of migration filenames newly applied in this call.
    Safe to run repeatedly on every service startup.
    """
    db_file = Path(db_path)
    if str(db_path) != ":memory:":
        db_file.parent.mkdir(parents=True, exist_ok=True)

    mig_path = Path(migrations_dir)
    if not mig_path.is_dir():
        raise MigrationError(f"Migrations directory does not exist: {mig_path}")

    sql_files = sorted(p for p in mig_path.iterdir() if p.is_file() and p.suffix == ".sql")
    if not sql_files:
        raise MigrationError(f"No .sql migration files found in {mig_path}")

    conn = sqlite3.connect(str(db_path), isolation_level=None, timeout=busy_timeout_ms / 1000.0)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")

        _ensure_migrations_table(conn)

        rows = conn.execute("SELECT filename, checksum FROM schema_migrations").fetchall()
        applied = {row[0]: row[1] for row in rows}
        newly_applied: list[str] = []

        for file_path in sql_files:
            content = file_path.read_text(encoding="utf-8")
            checksum = hashlib.sha256(content.encode("utf-8")).hexdigest()

            if file_path.name in applied:
                if applied[file_path.name] != checksum:
                    raise MigrationError(
                        f"Migration '{file_path.name}' was modified after being applied "
                        f"(recorded checksum {applied[file_path.name][:12]}, "
                        f"current checksum {checksum[:12]})."
                    )
                continue

            statements = _split_sql_statements(content)
            conn.execute("BEGIN IMMEDIATE")
            try:
                for stmt in statements:
                    conn.execute(stmt)
                conn.execute(
                    "INSERT INTO schema_migrations (filename, checksum, applied_at) VALUES (?, ?, ?)",
                    (file_path.name, checksum, utc_now_iso()),
                )
                conn.execute("COMMIT")
            except Exception as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise MigrationError(
                    f"Failed to apply migration '{file_path.name}': {exc}"
                ) from exc

            newly_applied.append(file_path.name)

        return newly_applied
    finally:
        conn.close()


def _split_generic_sql_statements(sql: str) -> list[str]:
    """Split standard SQL into statements while respecting line comments and single quotes."""
    statements: list[str] = []
    buf: list[str] = []
    in_single = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if not in_single and ch == "-" and i + 1 < n and sql[i + 1] == "-":
            while i < n and sql[i] != "\n":
                i += 1
            continue
        if ch == "'":
            buf.append(ch)
            if in_single and i + 1 < n and sql[i + 1] == "'":
                buf.append("'")
                i += 2
                continue
            in_single = not in_single
            i += 1
            continue
        if ch == ";" and not in_single:
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf.clear()
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


def run_postgres_migrations(
    database_url: str,
    migrations_dir: str | Path,
    *,
    connect_timeout_s: int = 10,
) -> list[str]:
    """Apply pending PostgreSQL *.sql migrations safely under an advisory lock."""
    try:
        import psycopg
    except ImportError as exc:
        raise MigrationError(
            "PostgreSQL migrations require 'psycopg[binary]'. "
            "Install it with: pip install -r requirements.txt"
        ) from exc

    norm_url = database_url.strip()
    if norm_url.startswith("postgres://"):
        norm_url = "postgresql://" + norm_url[len("postgres://"):]

    mig_path = Path(migrations_dir)
    if not mig_path.is_dir():
        raise MigrationError(f"Migrations directory does not exist: {mig_path}")

    sql_files = sorted(p for p in mig_path.iterdir() if p.is_file() and p.suffix == ".sql")
    if not sql_files:
        raise MigrationError(f"No .sql migration files found in {mig_path}")

    advisory_lock_id = 728391042
    conn = psycopg.connect(norm_url, connect_timeout=connect_timeout_s, autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (advisory_lock_id,))
        try:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS schema_migrations (
                            filename   TEXT        PRIMARY KEY,
                            checksum   TEXT        NOT NULL,
                            applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                        )
                        """
                    )

            with conn.cursor() as cur:
                cur.execute("SELECT filename, checksum FROM schema_migrations")
                applied = {str(r[0]): str(r[1]) for r in cur.fetchall()}

            newly_applied: list[str] = []
            for file_path in sql_files:
                content = file_path.read_text(encoding="utf-8")
                checksum = hashlib.sha256(content.encode("utf-8")).hexdigest()

                if file_path.name in applied:
                    if applied[file_path.name] != checksum:
                        raise MigrationError(
                            f"Migration '{file_path.name}' was modified after being applied "
                            f"(recorded checksum {applied[file_path.name][:12]}, "
                            f"current checksum {checksum[:12]})."
                        )
                    continue

                statements = _split_generic_sql_statements(content)
                try:
                    with conn.transaction():
                        with conn.cursor() as cur:
                            for stmt in statements:
                                cur.execute(stmt)
                            cur.execute(
                                "INSERT INTO schema_migrations (filename, checksum) VALUES (%s, %s)",
                                (file_path.name, checksum),
                            )
                except Exception as exc:
                    raise MigrationError(
                        f"Failed to apply PostgreSQL migration '{file_path.name}': {exc}"
                    ) from exc

                newly_applied.append(file_path.name)

            return newly_applied
        finally:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s)", (advisory_lock_id,))
    finally:
        conn.close()
