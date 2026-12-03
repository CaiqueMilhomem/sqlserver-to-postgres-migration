# Run metrics

- **Started:** 2026-12-03T16:50:36+00:00
- **Environment:** Python 3.12.14 on Windows 11 (AMD64)
- **Batch size:** 10,000
- **Validation:** PASS
- **Total time:** 125.2 s

| Step | Time (s) | Rows | Rows/s | Detail |
|---|---:|---:|---:|---|
| connect | 48.32 | — | — | wait until both databases accept connections |
| seed | 36.93 | 505,114 | 13,676 | synthetic data into SQL Server |
| migrate-schema | 2.63 | — | — | 4 tables (recreated) |
| load | 22.99 | 505,114 | 21,971 | full |
| validate | 14.37 | 1,010,228 | 70,296 | counts + checksums + sample (both sides) |

## Load by table

| Table | Mode | Rows read | Inserted | Updated | Unchanged | Time (s) | Rows/s |
|---|---|---:|---:|---:|---:|---:|---:|
| `customers` | full | 20,000 | 20,000 | 0 | 0 | 1.14 | 17,513 |
| `products` | full | 5,000 | 5,000 | 0 | 0 | 0.34 | 14,535 |
| `orders` | full | 120,000 | 120,000 | 0 | 0 | 6.89 | 17,419 |
| `order_items` | full | 360,114 | 360,114 | 0 | 0 | 13.02 | 27,656 |
