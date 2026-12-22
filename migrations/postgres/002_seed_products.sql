-- PostgreSQL migration 002: repeatable seed catalog data (prices in INR paise).

INSERT INTO products (
    id, name, currency, price_cents, available_qty, reserved_qty, version
) VALUES
    ('PROD-001', 'AeroQuiet Pro Wireless Headphones', 'INR', 1999900, 10, 0, 1),
    ('PROD-002', 'KeyForge Tactile Mechanical Keyboard', 'INR', 849900, 5, 0, 1),
    ('PROD-003', 'ChargeUp 100W GaN USB-C Charger', 'INR', 349900, 25, 0, 1),
    ('PROD-004', 'DataVault 1TB NVMe Portable SSD', 'INR', 899900, 1, 0, 1),
    ('PROD-005', 'DeskZen Ergonomic Monitor Stand', 'INR', 479900, 0, 0, 1)
ON CONFLICT (id) DO NOTHING;

INSERT INTO inventory_ledger (product_id, order_id, delta_available, delta_reserved, reason)
SELECT p.id, NULL, p.available_qty, 0, 'INITIAL_SEED'
FROM products p
WHERE p.id IN ('PROD-001', 'PROD-002', 'PROD-003', 'PROD-004', 'PROD-005')
  AND p.available_qty > 0
  AND NOT EXISTS (
      SELECT 1 FROM inventory_ledger l
      WHERE l.product_id = p.id AND l.reason = 'INITIAL_SEED'
  );
