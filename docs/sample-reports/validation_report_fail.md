# Migration validation report

- **Generated:** 2026-12-03T16:53:36+00:00
- **Result:** ❌ FAIL
- **Duration:** 14.9 s

| Table | Source rows | Target rows | Count | Checksum (source) | Checksum (target) | Checksum | Sample | Result |
|---|---:|---:|:-:|---|---|:-:|:-:|:-:|
| `customers` | 20,000 | 20,000 | ✅ | `1ed0c121da08` | `af5dbe3d9f9f` | ❌ | 200/200 | ❌ |
| `products` | 5,000 | 5,000 | ✅ | `f4d11a11bf7d` | `f4d11a11bf7d` | ✅ | 200/200 | ✅ |
| `orders` | 120,025 | 120,025 | ✅ | `5548f69d38bf` | `72bcd7779843` | ❌ | 200/200 | ❌ |
| `order_items` | 360,168 | 360,167 | ❌ | `e07bff2e533e` | `9a4449f6ea8b` | ❌ | 200/200 | ❌ |

## Differences

### `customers`

- Checksum differs in: pk 0..9,999

| Key | Column | Source | Target | Found by |
|---|---|---|---|---|
| 777 | `city` | `'Hofgeismar'` | `'Sao Paulo'` | checksum drill-down |

### `orders`

- Checksum differs in: pk 0..9,999

| Key | Column | Source | Target | Found by |
|---|---|---|---|---|
| 4242 | `total_amount` | `'1628.01'` | `'1628.02'` | checksum drill-down |

### `order_items`

- Row count differs by -1 (target - source).
- Checksum differs in: pk 120,000..129,999

| Key | Column | Source | Target | Found by |
|---|---|---|---|---|
| 123456 | `<row>` | `'present'` | `'missing'` | checksum drill-down |


## Documented type conversions

These columns are compared at the precision PostgreSQL can store (see `type_mapping.py`):

- `customers.created_at` — sub-microsecond digits (100 ns ticks) are truncated
- `customers.updated_at` — sub-microsecond digits (100 ns ticks) are truncated
- `products.created_at` — sub-microsecond digits (100 ns ticks) are truncated
- `products.updated_at` — sub-microsecond digits (100 ns ticks) are truncated
- `orders.order_date` — sub-microsecond digits (100 ns ticks) are truncated
- `orders.created_at` — sub-microsecond digits (100 ns ticks) are truncated
- `orders.updated_at` — sub-microsecond digits (100 ns ticks) are truncated
- `order_items.created_at` — sub-microsecond digits (100 ns ticks) are truncated
- `order_items.updated_at` — sub-microsecond digits (100 ns ticks) are truncated

## Method

1. **Row counts:** `COUNT_BIG(*)` on SQL Server vs `count(*)` on PostgreSQL.
2. **Checksums:** both tables are streamed in primary-key order; every value is normalized to a canonical text form (decimals without trailing zeros, timestamps as ISO-8601 with microseconds, booleans as 0/1, UUIDs lower-case, explicit NULL marker) and hashed with MD5 per bucket of 10,000 primary-key values. Differing buckets are listed as key ranges.
3. **Sampling:** a random sample of primary keys is fetched from both sides and compared column by column, so differences are reported with the actual values.
