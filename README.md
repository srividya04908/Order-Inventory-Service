# Order and Inventory Service

**Live Application:** [https://order-inventory-service-pv56.onrender.com/](https://order-inventory-service-pv56.onrender.com/)

This is the deployed **Order and Inventory Service**, publicly accessible via HTTPS on Render (includes the interactive dashboard UI, `/health` check, and REST API endpoints). *(Note: Render free-tier instances may take ~50 seconds to wake after idle.)*

A self-contained, runnable **Order and Inventory Service** implemented in **Python 3 (standard library only, zero third-party dependencies)** with real ACID relational transactions, atomic multi-item stock reservation, idempotent order creation, exact-once cancellation stock restoration, and an append-only inventory audit ledger.

> **Database choice & environment note:** PostgreSQL and Docker are not installed in this environment, so the live runnable service uses **SQLite 3.50.4** configured in **WAL mode** with `PRAGMA synchronous = FULL`, `PRAGMA foreign_keys = ON`, `CHECK (available_qty >= 0)` constraints, and explicit `BEGIN IMMEDIATE` transactions. Equivalent **PostgreSQL 14+ migrations** (`migrations/postgres/`) and a **`docker-compose.yml`** are included for local PostgreSQL provisioning, though they were not executed against a live PostgreSQL server here.

---

## Architecture

```mermaid
flowchart LR
    Client["HTTP Client / API Consumers"]
    Server["ThreadingHTTPServer\n(server.py)"]
    Router["REST API Dispatcher\n(api.py)"]
    Service["OrderInventoryService\nValidation & Hashing (service.py)"]
    Repo["SQLiteRepository\nBEGIN IMMEDIATE Tx (repository.py)"]
    Mig["Migration Runner\nSHA-256 Verified (migrations.py)"]
    DB[("SQLite WAL Database\nproducts, orders, order_items,\nidempotency_keys, inventory_ledger")]

    Client -->|"JSON / HTTP\nIdempotency-Key"| Server
    Server --> Router
    Router --> Service
    Service --> Repo
    Mig -->|"Startup DDL + Seed"| DB
    Repo -->|"Atomic SQL + CHECK constraints"| DB
```

### Module layout

```text
order-inventory-service/
├── docker-compose.yml                 # Local PostgreSQL 16 setup (auto-loads migrations/postgres)
├── pyproject.toml                     # Package metadata (stdlib only, zero runtime deps)
├── .env.example                       # Sample environment variables
├── migrations/
│   ├── sqlite/
│   │   ├── 001_initial_schema.sql     # SQLite schema with CHECK, UNIQUE & FK constraints
│   │   └── 002_seed_products.sql      # Repeatable 5-product seed catalog (INR paise)
│   └── postgres/
│       ├── 001_initial_schema.sql     # Equivalent PostgreSQL 14+ DDL
│       └── 002_seed_products.sql      # Repeatable PostgreSQL seed data
├── src/order_service/
│   ├── config.py                      # Environment-driven config
│   ├── errors.py                      # Typed domain errors → consistent HTTP status codes
│   ├── models.py                      # Validation, price formatting, SHA-256 canonical hashing
│   ├── migrations.py                  # Transactional, checksum-verified migration runner
│   ├── repository.py                  # Transactional SQLite persistence & invariants
│   ├── service.py                     # Business logic & state-transition rules
│   ├── api.py                         # Framework-free REST API routing & JSON handling
│   ├── server.py                      # ThreadingHTTPServer + CLI flags
│   └── __main__.py                    # python -m order_service entrypoint
├── scripts/
│   ├── run.ps1                        # Windows PowerShell server launcher
│   └── test.ps1                       # Windows PowerShell test runner
└── tests/
    ├── test_unit.py                   # Validation, hashing, migrations, DB checks, restart
    ├── test_api.py                    # End-to-end HTTP API & state-machine tests
    └── test_concurrency.py            # Simultaneous last-item, burst-retry & cancel races
```

---

## Transaction, Concurrency, and Idempotency Design

### Inventory protection inside the database transaction

All mutations execute inside explicit **`BEGIN IMMEDIATE` ... `COMMIT` / `ROLLBACK`** database transactions using a fresh short-lived SQLite connection per operation (`isolation_level=None`, `PRAGMA journal_mode = WAL`, `PRAGMA synchronous = FULL`, `PRAGMA foreign_keys = ON`, `PRAGMA busy_timeout = 5000`).

1. **Why `BEGIN IMMEDIATE`?** In SQLite, a default deferred `BEGIN` can start as a reader and later fail immediately with `SQLITE_BUSY` when upgrading to a writer without honoring `busy_timeout`. `BEGIN IMMEDIATE` acquires the write lock up front so concurrent writers serialize cleanly and respect `busy_timeout`. Transient busy errors are retried with bounded exponential backoff + jitter.
2. **Conditional atomic updates (never check-then-act in Python):**
   ```sql
   UPDATE products
   SET available_qty = available_qty - ?,
       reserved_qty  = reserved_qty  + ?,
       version       = version + 1,
       updated_at    = ?
   WHERE id = ? AND available_qty >= ?
   ```
   A database-level `CHECK (available_qty >= 0)` and `CHECK (reserved_qty >= 0)` act as a final safety net so stock can never become negative even if application logic had a bug.
3. **All-or-nothing multi-item orders:** Items are aggregated by `product_id` and sorted ascending by `product_id` (deterministic lock ordering, preventing deadlocks when ported to PostgreSQL row locks). If **any** requested product is missing (`404`) or fails `rowcount == 1` (`409 INSUFFICIENT_STOCK`), the exception rolls back the entire transaction—**zero partial reservations** remain.
4. **Exact-once cancellation stock restoration:**
   ```sql
   UPDATE orders
   SET status = 'CANCELLED', updated_at = ?, cancelled_at = ?, cancellation_reason = ?
   WHERE id = ? AND status = 'CONFIRMED'
   ```
   Stock is restored **only if `rowcount == 1`**. Under concurrent cancellations, exactly one writer wins the status transition and restores stock; all others see `CANCELLED` and return `stock_restored: false, already_cancelled: true` without touching inventory.
5. **Audit invariant:** Every stock change writes a matching row to `inventory_ledger` in the **same transaction** (`INITIAL_SEED`, `ORDER_RESERVED`, `ORDER_CANCELLED`, `ORDER_FULFILLED`, `MANUAL_RESTOCK`).

### Order lifecycle & transitions

| From | Action / Endpoint | Result |
|---|---|---|
| *(new)* | `POST /api/v1/orders` | Creates `CONFIRMED` order, deducts `available_qty`, adds `reserved_qty` |
| `CONFIRMED` | `POST /api/v1/orders/{id}/cancel` | Moves to `CANCELLED`, restores stock **once** (`stock_restored: true`) |
| `CANCELLED` | `POST /api/v1/orders/{id}/cancel` | Safe retry: `200 OK`, `stock_restored: false`, `already_cancelled: true` |
| `CONFIRMED` | `PATCH /api/v1/orders/{id}/status` `{"status":"FULFILLED"}` | Moves to `FULFILLED`, decrements `reserved_qty` (`available_qty` stays deducted) |
| `CONFIRMED` | `PATCH /api/v1/orders/{id}/status` `{"status":"CANCELLED"}` | Moves to `CANCELLED`, restores stock **once** |
| `FULFILLED` | `POST /cancel` or `PATCH /status` `CANCELLED` | Rejected `409 ORDER_NOT_CANCELLABLE` (stock NOT restored) |
| `CANCELLED` / `FULFILLED` | `PATCH /status` to any state (including reopening `CONFIRMED`) | Rejected `409 INVALID_STATE_TRANSITION` |

### Idempotency & delivery guarantees

- `POST /api/v1/orders` requires an `Idempotency-Key` header (1–128 printable non-whitespace ASCII chars).
- Requests are canonicalized (duplicate `product_id` entries summed, sorted by `product_id`, combined with `customer_id`) and hashed with **SHA-256**.
- On a committed `201 Created` order, the key, request hash, and exact response JSON are inserted into `idempotency_keys` **inside the same database transaction** as the order and inventory deduction.
- **Replay with same key & equivalent payload** (even with items listed in a different order): returns **`200 OK`**, header `Idempotent-Replay: true`, body `"idempotent_replay": true`, and the original committed order payload—no duplicate order and no second stock deduction.
- **Reuse with same key & different payload**: rejected with **`409 Conflict` (`IDEMPOTENCY_KEY_CONFLICT`)**.
- **Failed order creations** (`400`, `404`, `409 INSUFFICIENT_STOCK`): roll back completely and are **not** stored in `idempotency_keys`. Retrying when stock is still insufficient returns `409` again; retrying after a restock is permitted to succeed cleanly.
- **Honest scope of guarantees:** These guarantees provide **exactly-once database state transitions** for a given `Idempotency-Key` within this single database instance. They do **not** provide end-to-end exactly-once delivery across external payment processors, message brokers, or lost HTTP responses before the client reads the reply (which is why clients should safely retry with the same `Idempotency-Key`).

### Mapping to PostgreSQL (`migrations/postgres/`)

Under PostgreSQL (`READ COMMITTED`), the same logic maps cleanly with:
- Conditional `UPDATE products ... WHERE id = $1 AND available_qty >= $2` (row-level write lock per updated row) in ascending `product_id` order (or `SELECT ... FOR UPDATE` in sorted `product_id` order before mutating).
- `UNIQUE (idempotency_key)` / `PRIMARY KEY (key)` on `idempotency_keys` (`INSERT ... ON CONFLICT DO NOTHING` or catching `UniqueViolation` to re-read the committed record).
- Conditional `UPDATE orders SET status = 'CANCELLED' WHERE id = $1 AND status = 'CONFIRMED' RETURNING id` as the exact-once restore guard.

---

## Seed Data

Applied repeatably by `migrations/sqlite/002_seed_products.sql` (prices stored in integer INR paise):

| Product ID | Name | Price (INR) | Initial `available_qty` |
|---|---|---:|---:|
| `PROD-001` | AeroQuiet Pro Wireless Headphones | `19999.00` | `10` |
| `PROD-002` | KeyForge Tactile Mechanical Keyboard | `8499.00` | `5` |
| `PROD-003` | ChargeUp 100W GaN USB-C Charger | `3499.00` | `25` |
| `PROD-004` | DataVault 1TB NVMe Portable SSD | `8999.00` | `1` *(last-item demo)* |
| `PROD-005` | DeskZen Ergonomic Monitor Stand | `4799.00` | `0` *(out-of-stock demo)* |

---

## Deployment (GitHub + Render + PostgreSQL)

This project supports **both** persistence backends seamlessly:
- **Production / Cloud (`DATABASE_URL` set):** Uses **PostgreSQL** (`psycopg[binary]` v3 in `requirements.txt`), binds to `0.0.0.0:$PORT`, applies `migrations/postgres/*.sql` safely under a PostgreSQL advisory lock (`pg_advisory_lock`), and uses `SELECT ... FOR UPDATE` in sorted `product_id` order plus conditional atomic updates and `CHECK`/`UNIQUE` constraints.
- **Local Development (`DATABASE_URL` unset):** Uses **SQLite 3.50 (WAL mode)** with zero third-party packages.

### Deploy on Render (Blueprint — recommended)

Included [`render.yaml`](render.yaml) provisions:
1. A managed **PostgreSQL** database (`order-inventory-db`).
2. A **Python 3.12 Web Service** (`order-inventory-service`) configured with:
   - **Build command:** `pip install -r requirements.txt`
   - **Start command:** `PYTHONPATH=src python -m order_service --host 0.0.0.0`
   - **Health check path:** `/health`
   - **`DATABASE_URL`** wired automatically from `order-inventory-db`

After pushing this repository to GitHub:
1. In Render Dashboard, click **New +** → **Blueprint**.
2. Select your GitHub repository and branch `main`.
3. Click **Apply** to create PostgreSQL + the web service.

---

## Local Setup & Run Commands

### Option A: Run immediately with Python 3 (SQLite WAL — no Docker required)

From the project directory (`order-inventory-service/`):

```powershell
# PowerShell
$env:PYTHONPATH = "src"
python -m order_service --host 127.0.0.1 --port 8080 --db-path data/order_inventory.db

# Or use the helper script:
.\scripts\run.ps1
```

```bash
# Linux / macOS
PYTHONPATH=src python3 -m order_service --host 127.0.0.1 --port 8080 --db-path data/order_inventory.db
```

On startup, the service automatically applies any pending migrations in `migrations/sqlite/` (skipping already-applied files and verifying SHA-256 checksums) and enables WAL mode.

### Option B: Provision local PostgreSQL via Docker Compose

```bash
docker compose up -d postgres
```

PostgreSQL 16 starts on port `5432` and automatically runs `migrations/postgres/001_initial_schema.sql` and `002_seed_products.sql`. *(Not executed in this environment because Docker is not installed; a PostgreSQL Python adapter is intentionally omitted rather than shipping untested code.)*

### Environment variables (see `.env.example`)

| Variable | Default | Purpose |
|---|---|---|
| `ORDER_SERVICE_HOST` | `127.0.0.1` | Bind address |
| `ORDER_SERVICE_PORT` | `8080` | HTTP port |
| `ORDER_SERVICE_DB_PATH` | `data/order_inventory.db` | SQLite file path |
| `ORDER_SERVICE_MIGRATIONS_DIR` | `migrations/sqlite` | Directory of `.sql` migrations |
| `ORDER_SERVICE_AUTO_MIGRATE` | `true` | Apply pending migrations on startup |
| `ORDER_SERVICE_BUSY_TIMEOUT_MS` | `5000` | SQLite lock wait timeout |

---

## REST API Reference

All responses return UTF-8 JSON. Errors use a consistent envelope:

```json
{
  "error": {
    "code": "INSUFFICIENT_STOCK",
    "message": "Insufficient stock for one or more requested items. No inventory was reserved.",
    "details": {
      "shortfalls": [{ "product_id": "PROD-004", "requested_qty": 2, "available_qty": 1 }]
    }
  }
}
```

| Method | Endpoint | Purpose | Success | Common Errors |
|---|---|---|---|---|
| `GET` | `/health` | Service status, DB mode & migration list | `200` | `405` |
| `GET` | `/api/v1/products` | List products & stock counts | `200` | `400`, `405` |
| `GET` | `/api/v1/products/{id}` | Retrieve product & inventory | `200` | `404` |
| `GET` | `/api/v1/products/{id}/availability?quantity=N` | Check whether `N` units are available | `200` | `400`, `404` |
| `POST` | `/api/v1/products/{id}/restock` | Add stock (`{"quantity": N}`) | `200` | `400`, `404` |
| `GET` | `/api/v1/products/{id}/ledger` | View append-only inventory audit ledger | `200` | `400`, `404` |
| `POST` | `/api/v1/orders` | Atomically reserve stock & create order (requires `Idempotency-Key`) | `201` / `200` (replay) | `400`, `404`, `409` |
| `GET` | `/api/v1/orders` | List orders (`?status=...&limit=...`) | `200` | `400` |
| `GET` | `/api/v1/orders/{id}` | Retrieve order details & status | `200` | `404` |
| `POST` | `/api/v1/orders/{id}/cancel` | Cancel eligible order & restore stock once | `200` | `404`, `409` |
| `PATCH` | `/api/v1/orders/{id}/status` | Strict state transition (`CANCELLED` / `FULFILLED`) | `200` | `400`, `404`, `409` |

*(Stock reservation is coupled atomically to `POST /api/v1/orders` rather than a separate dangling reservation endpoint, ensuring reserved stock always belongs to a committed order.)*

### Sample `curl` requests

```bash
# 1. Health check
curl http://127.0.0.1:8080/health

# 2. List products and check availability for 2 units of PROD-001
curl http://127.0.0.1:8080/api/v1/products
curl "http://127.0.0.1:8080/api/v1/products/PROD-001/availability?quantity=2"

# 3. Create an order (reserves stock atomically)
curl -X POST http://127.0.0.1:8080/api/v1/orders \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-order-001" \
  -d '{"customer_id":"cust-1","items":[{"product_id":"PROD-001","quantity":2},{"product_id":"PROD-002","quantity":1}]}'

# 4. Safe retry with the same Idempotency-Key (returns 200 OK, Idempotent-Replay: true)
curl -i -X POST http://127.0.0.1:8080/api/v1/orders \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-order-001" \
  -d '{"customer_id":"cust-1","items":[{"product_id":"PROD-002","quantity":1},{"product_id":"PROD-001","quantity":2}]}'

# 5. Reusing the key with a different payload (returns 409 IDEMPOTENCY_KEY_CONFLICT)
curl -X POST http://127.0.0.1:8080/api/v1/orders \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-order-001" \
  -d '{"customer_id":"cust-1","items":[{"product_id":"PROD-001","quantity":1}]}'

# 6. Retrieve order details
curl http://127.0.0.1:8080/api/v1/orders/<ORDER_ID>

# 7. Cancel order (restores stock exactly once)
curl -X POST http://127.0.0.1:8080/api/v1/orders/<ORDER_ID>/cancel \
  -H "Content-Type: application/json" \
  -d '{"reason":"Customer cancelled"}'

# 8. Repeat cancellation (200 OK, stock_restored: false, already_cancelled: true)
curl -X POST http://127.0.0.1:8080/api/v1/orders/<ORDER_ID>/cancel

# 9. View inventory audit ledger for PROD-001
curl http://127.0.0.1:8080/api/v1/products/PROD-001/ledger
```

---

## Automated Tests

Exact test command:

```powershell
# PowerShell
.\scripts\test.ps1
# or:
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -p "test_*.py" -v
```

```bash
# Linux / macOS
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

Test suites:
- **`tests/test_unit.py`** — input validation, exact minor-unit price formatting, canonical request hashing, repeatable & checksum-verified migrations, DB-level `CHECK (available_qty >= 0)` constraint, and restart persistence.
- **`tests/test_api.py`** — full HTTP lifecycle against a real `ThreadingHTTPServer` + SQLite WAL file (health, availability, order creation, idempotent replay, key conflict, multi-item atomic rollback, unknown products, repeated cancellation, fulfillment, strict state transitions, error envelopes, restock, and restart persistence).
- **`tests/test_concurrency.py`** — synchronized (`threading.Barrier`) simultaneous HTTP requests against the real SQLite WAL database:
  - 20 concurrent buyers competing for the last 1 unit of `PROD-004` → exactly `1 × 201 Created`, `19 × 409 INSUFFICIENT_STOCK`, final stock `0`, reserved `1`.
  - 12 concurrent retries with the same `Idempotency-Key` → `1 × 201 Created`, `11 × 200 OK` replay, 1 order, 1 stock deduction.
  - 12 concurrent cancellations of the same order → exactly 1 restores stock, 11 are no-ops.
  - 12 concurrent multi-item orders submitted in alternating item order → exactly 5 succeed, 7 roll back with zero partial reservations, ledger matches DB state.

---

## Limitations

- Single-node SQLite WAL database in the live runnable service (serializes writes cleanly on one host, ideal for local dev and single-instance deployments; horizontal multi-writer scaling requires PostgreSQL).
- Docker Compose & PostgreSQL migrations are provided but were not run against a live PostgreSQL server in this environment.
- No authentication/authorization layer is included (focus is transactional order & inventory correctness).
- Chunked HTTP transfer encoding is rejected with `411 Length Required`; max JSON body size is `1 MiB`.
