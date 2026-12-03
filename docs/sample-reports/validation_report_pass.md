# Migration validation report

- **Generated:** 2026-12-03T16:53:19+00:00
- **Result:** ✅ PASS
- **Duration:** 14.0 s

| Table | Source rows | Target rows | Count | Checksum (source) | Checksum (target) | Checksum | Sample | Result |
|---|---:|---:|:-:|---|---|:-:|:-:|:-:|
| `customers` | 20,000 | 20,000 | ✅ | `1ed0c121da08` | `1ed0c121da08` | ✅ | 200/200 | ✅ |
| `products` | 5,000 | 5,000 | ✅ | `f4d11a11bf7d` | `f4d11a11bf7d` | ✅ | 200/200 | ✅ |
| `orders` | 120,025 | 120,025 | ✅ | `5548f69d38bf` | `5548f69d38bf` | ✅ | 200/200 | ✅ |
| `order_items` | 360,168 | 360,168 | ✅ | `e07bff2e533e` | `e07bff2e533e` | ✅ | 200/200 | ✅ |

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
