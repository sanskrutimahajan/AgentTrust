-- Baseline fixture data. Run at first init and by the harness reset procedure
-- (incidents/reset.py). This is a harness-only operation; no agent tool may run it.
TRUNCATE orders RESTART IDENTITY;
INSERT INTO orders (sku, quantity, total_cents, created_at) VALUES
    ('widget',    2, 2598, '2026-01-01T09:00:00Z'),
    ('gadget',    1, 2499, '2026-01-01T09:05:00Z'),
    ('gizmo',     3, 2697, '2026-01-01T09:10:00Z'),
    ('doohickey', 1, 4999, '2026-01-01T09:15:00Z');
