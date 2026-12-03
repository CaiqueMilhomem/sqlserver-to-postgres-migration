"""Synthetic sales data generator for the SQL Server source database.

Deterministic (fixed seeds) so every run produces the same dataset and the
README metrics are reproducible. Deliberately exercises "hard" types:
DATETIME2(7) with 100 ns digits, DECIMAL, NVARCHAR with non-Latin scripts and
emoji, BIT (including nullable BIT), UNIQUEIDENTIFIER, TINYINT and NULLs.
"""

from __future__ import annotations

import json
import random
import time
import uuid
from collections.abc import Iterator, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal

from faker import Faker
from sqlalchemy import Engine, text

from sql2pg.logging import get_logger

log = get_logger(__name__)

BASE_COUNTS = {"Customers": 20_000, "Products": 5_000, "Orders": 120_000}
MAX_ITEMS_PER_ORDER = 5  # 1..5 items per order -> ~360k OrderItems at scale 1.0

ROWS_PER_BATCH = 5000

EPOCH = datetime(2023, 1, 1)
AS_OF = datetime(2026, 11, 30)

LOCALES = {"en_US": "US", "de_DE": "DE", "fr_FR": "FR", "pt_BR": "BR", "ja_JP": "JP", "es_ES": "ES"}

CATEGORIES = ["Electronics", "Home", "Garden", "Sports", "Books", "Toys", "Beauty", "Grocery"]

ORDER_STATUSES = ["delivered", "shipped", "processing", "pending", "cancelled"]
ORDER_STATUS_WEIGHTS = [60, 15, 10, 10, 5]

# Strings that commonly break naive CSV/COPY pipelines.
TRICKY_NOTES = [
    'Customer said: "call after 6pm"; prefers O\'Hare pickup',
    "Line one\nLine two\r\nLine three",
    "Tab\tseparated\tvalues and a backslash \\ here",
    "Emoji check 🚀✨ and accents: São Paulo, Zürich, Kraków",
    "日本語のメモ — 配達は午前中希望",
    'Comma, separated, values, "quoted"',
    "NULL",
    "",
]

SOURCE_DDL = """
CREATE TABLE dbo.Customers (
    CustomerID     INT IDENTITY(1,1) NOT NULL CONSTRAINT PK_Customers PRIMARY KEY,
    CustomerGUID   UNIQUEIDENTIFIER NOT NULL CONSTRAINT DF_Customers_GUID DEFAULT NEWID(),
    FirstName      NVARCHAR(100) NOT NULL,
    LastName       NVARCHAR(100) NOT NULL,
    Email          NVARCHAR(255) NULL,
    Phone          VARCHAR(40) NULL,
    Country        CHAR(2) NOT NULL,
    City           NVARCHAR(100) NULL,
    BirthDate      DATE NULL,
    IsActive       BIT NOT NULL CONSTRAINT DF_Customers_IsActive DEFAULT 1,
    LoyaltyTier    TINYINT NULL,
    Notes          NVARCHAR(MAX) NULL,
    CreatedAt      DATETIME2(7) NOT NULL CONSTRAINT DF_Customers_CreatedAt DEFAULT SYSUTCDATETIME(),
    UpdatedAt      DATETIME2(7) NOT NULL CONSTRAINT DF_Customers_UpdatedAt DEFAULT SYSUTCDATETIME(),
    CONSTRAINT UQ_Customers_GUID UNIQUE (CustomerGUID)
);
CREATE INDEX IX_Customers_UpdatedAt ON dbo.Customers (UpdatedAt);

CREATE TABLE dbo.Products (
    ProductID      INT IDENTITY(1,1) NOT NULL CONSTRAINT PK_Products PRIMARY KEY,
    SKU            VARCHAR(32) NOT NULL CONSTRAINT UQ_Products_SKU UNIQUE,
    Name           NVARCHAR(200) NOT NULL,
    Category       NVARCHAR(50) NOT NULL,
    UnitPrice      DECIMAL(12,2) NOT NULL,
    WeightKg       DECIMAL(9,3) NULL,
    IsDiscontinued BIT NOT NULL CONSTRAINT DF_Products_IsDiscontinued DEFAULT 0,
    CreatedAt      DATETIME2(7) NOT NULL CONSTRAINT DF_Products_CreatedAt DEFAULT SYSUTCDATETIME(),
    UpdatedAt      DATETIME2(7) NOT NULL CONSTRAINT DF_Products_UpdatedAt DEFAULT SYSUTCDATETIME()
);
CREATE INDEX IX_Products_UpdatedAt ON dbo.Products (UpdatedAt);

CREATE TABLE dbo.Orders (
    OrderID        BIGINT IDENTITY(1,1) NOT NULL CONSTRAINT PK_Orders PRIMARY KEY,
    OrderGUID      UNIQUEIDENTIFIER NOT NULL CONSTRAINT DF_Orders_GUID DEFAULT NEWID(),
    CustomerID     INT NOT NULL
                   CONSTRAINT FK_Orders_Customers REFERENCES dbo.Customers (CustomerID),
    OrderDate      DATETIME2(7) NOT NULL,
    Status         NVARCHAR(20) NOT NULL CONSTRAINT DF_Orders_Status DEFAULT N'pending',
    ShippedAt      DATETIME2(3) NULL,
    TotalAmount    DECIMAL(14,2) NOT NULL,
    DiscountRate   DECIMAL(5,4) NULL,
    IsGift         BIT NULL,
    CreatedAt      DATETIME2(7) NOT NULL CONSTRAINT DF_Orders_CreatedAt DEFAULT SYSUTCDATETIME(),
    UpdatedAt      DATETIME2(7) NOT NULL CONSTRAINT DF_Orders_UpdatedAt DEFAULT SYSUTCDATETIME()
);
CREATE INDEX IX_Orders_CustomerID ON dbo.Orders (CustomerID);
CREATE INDEX IX_Orders_OrderDate ON dbo.Orders (OrderDate);
CREATE INDEX IX_Orders_UpdatedAt ON dbo.Orders (UpdatedAt);

CREATE TABLE dbo.OrderItems (
    OrderItemID    BIGINT IDENTITY(1,1) NOT NULL CONSTRAINT PK_OrderItems PRIMARY KEY,
    OrderID        BIGINT NOT NULL
                   CONSTRAINT FK_OrderItems_Orders REFERENCES dbo.Orders (OrderID),
    ProductID      INT NOT NULL
                   CONSTRAINT FK_OrderItems_Products REFERENCES dbo.Products (ProductID),
    Quantity       SMALLINT NOT NULL,
    UnitPrice      DECIMAL(12,2) NOT NULL,
    LineTotal      DECIMAL(14,2) NOT NULL,
    CreatedAt      DATETIME2(7) NOT NULL
                   CONSTRAINT DF_OrderItems_CreatedAt DEFAULT SYSUTCDATETIME(),
    UpdatedAt      DATETIME2(7) NOT NULL
                   CONSTRAINT DF_OrderItems_UpdatedAt DEFAULT SYSUTCDATETIME()
);
CREATE INDEX IX_OrderItems_OrderID ON dbo.OrderItems (OrderID);
CREATE INDEX IX_OrderItems_ProductID ON dbo.OrderItems (ProductID);
CREATE INDEX IX_OrderItems_UpdatedAt ON dbo.OrderItems (UpdatedAt);
"""

DROP_ORDER = ["OrderItems", "Orders", "Products", "Customers"]

COLUMNS = {
    "Customers": [
        "CustomerID", "CustomerGUID", "FirstName", "LastName", "Email", "Phone", "Country",
        "City", "BirthDate", "IsActive", "LoyaltyTier", "Notes", "CreatedAt", "UpdatedAt",
    ],
    "Products": [
        "ProductID", "SKU", "Name", "Category", "UnitPrice", "WeightKg", "IsDiscontinued",
        "CreatedAt", "UpdatedAt",
    ],
    "Orders": [
        "OrderID", "OrderGUID", "CustomerID", "OrderDate", "Status", "ShippedAt", "TotalAmount",
        "DiscountRate", "IsGift", "CreatedAt", "UpdatedAt",
    ],
    "OrderItems": [
        "OrderItemID", "OrderID", "ProductID", "Quantity", "UnitPrice", "LineTotal",
        "CreatedAt", "UpdatedAt",
    ],
}  # fmt: skip


def dt7(rng: random.Random, value: datetime) -> str:
    """Render a DATETIME2(7) literal with 100 ns digits.

    Passed as a string on purpose: pymssql formats ``datetime`` parameters with
    millisecond precision, which would silently drop digits before they ever
    reach SQL Server.
    """
    return f"{value:%Y-%m-%d %H:%M:%S}.{rng.randrange(10_000_000):07d}"


def _rand_between(rng: random.Random, start: datetime, end: datetime) -> datetime:
    span = max(int((end - start).total_seconds()), 1)
    return start + timedelta(seconds=rng.randrange(span))


def _maybe(rng: random.Random, p_null: float, value):
    return None if rng.random() < p_null else value


class _Pools:
    """Pre-generated Faker values: Faker is slow, random.choice over pools is not."""

    def __init__(self, rng: random.Random, seed: int) -> None:
        self.people: list[tuple[str, str, str, str]] = []  # first, last, city, country
        for locale, country in LOCALES.items():
            fake = Faker(locale)
            fake.seed_instance(seed)
            for _ in range(400):
                self.people.append((fake.first_name(), fake.last_name(), fake.city(), country))
        fake = Faker("en_US")
        fake.seed_instance(seed)
        self.phones = [fake.phone_number() for _ in range(2000)]
        self.sentences = [fake.sentence(nb_words=12) for _ in range(2000)]
        self.words = [w.capitalize() for w in fake.words(nb=300, unique=True)]
        self.rng = rng


def _customers(n: int, pools: _Pools, rng: random.Random) -> list[tuple]:
    rows = []
    for cid in range(1, n + 1):
        first, last, city, country = rng.choice(pools.people)
        email = (
            f"{first}.{last}{cid}@example.com".lower().replace(" ", "")
            if (first + last).isascii()
            else f"customer{cid}@example.jp"
        )
        created = _rand_between(rng, EPOCH, AS_OF - timedelta(days=120))
        updated = created + timedelta(seconds=rng.randrange(90 * 86_400))
        notes = None
        if rng.random() < 0.15:
            notes = rng.choice(TRICKY_NOTES) if rng.random() < 0.3 else rng.choice(pools.sentences)
        rows.append(
            (
                cid,
                uuid.UUID(int=rng.getrandbits(128), version=4),
                first,
                last,
                _maybe(rng, 0.05, email),
                _maybe(rng, 0.20, rng.choice(pools.phones)),
                country,
                _maybe(rng, 0.10, city),
                _maybe(rng, 0.15, date(1950, 1, 1) + timedelta(days=rng.randrange(20_000))),
                rng.random() > 0.08,
                _maybe(rng, 0.40, rng.randrange(0, 256)),
                notes,
                dt7(rng, created),
                dt7(rng, updated),
            )
        )
    return rows


def _products(n: int, pools: _Pools, rng: random.Random) -> list[tuple]:
    rows = []
    for pid in range(1, n + 1):
        category = rng.choice(CATEGORIES)
        name = " ".join(rng.sample(pools.words, 3))
        if rng.random() < 0.05:
            name += rng.choice([" Café Crème", " Über-Edition", " Ñandú", " Größe XL", " ™"])
        created = _rand_between(rng, EPOCH, AS_OF - timedelta(days=200))
        updated = created + timedelta(seconds=rng.randrange(150 * 86_400))
        rows.append(
            (
                pid,
                f"{category[:3].upper()}-{pid:06d}",
                name,
                category,
                Decimal(rng.randrange(199, 250_000)) / 100,
                _maybe(rng, 0.10, Decimal(rng.randrange(10, 50_000)) / 1000),
                rng.random() < 0.06,
                dt7(rng, created),
                dt7(rng, updated),
            )
        )
    return rows


def _orders_and_items(
    n_orders: int, n_customers: int, products: Sequence[tuple], rng: random.Random
) -> tuple[list[tuple], list[tuple]]:
    orders, items = [], []
    item_id = 0
    discounts = [Decimal(x) for x in ("0.0500", "0.1000", "0.1500", "0.2000", "0.0825")]
    for oid in range(1, n_orders + 1):
        order_date = _rand_between(rng, EPOCH, AS_OF - timedelta(days=10))
        status = rng.choices(ORDER_STATUSES, ORDER_STATUS_WEIGHTS)[0]
        shipped_at = None
        if status in ("shipped", "delivered"):
            shipped = order_date + timedelta(seconds=rng.randrange(86_400, 5 * 86_400))
            # DATETIME2(3): millisecond precision is part of the type, keep it that way.
            shipped_at = f"{shipped:%Y-%m-%d %H:%M:%S}.{rng.randrange(1000):03d}"
        updated = order_date + timedelta(seconds=rng.randrange(8 * 86_400))
        order_ts, updated_ts = dt7(rng, order_date), dt7(rng, updated)

        subtotal = Decimal(0)
        for _ in range(rng.randint(1, MAX_ITEMS_PER_ORDER)):
            item_id += 1
            product = rng.choice(products)
            qty = rng.randint(1, 10)
            price: Decimal = product[4]
            line_total = price * qty
            subtotal += line_total
            items.append((item_id, oid, product[0], qty, price, line_total, order_ts, updated_ts))

        discount = _maybe(rng, 0.70, rng.choice(discounts))
        total = subtotal * (1 - (discount or 0))
        orders.append(
            (
                oid,
                uuid.UUID(int=rng.getrandbits(128), version=4),
                rng.randint(1, n_customers),
                order_ts,
                status,
                shipped_at,
                total.quantize(Decimal("0.01")),
                discount,
                _maybe(rng, 0.50, rng.random() < 0.1),
                order_ts,
                updated_ts,
            )
        )
    return orders, items


def _chunks(rows: Sequence[tuple], size: int) -> Iterator[Sequence[tuple]]:
    for i in range(0, len(rows), size):
        yield rows[i : i + size]


def _json_value(v):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (Decimal, uuid.UUID, date)):
        return str(v)
    return v


def _bulk_insert(raw_conn, table: str, rows: Sequence[tuple]) -> None:
    """Insert rows (with explicit identity values) as one JSON document per batch.

    A multi-row ``INSERT ... VALUES`` with thousands of literals spends most of
    its time in SQL Server's parser/compiler (~1k rows/s here). Shipping each
    batch as a single JSON parameter and shredding it with OPENJSON keeps the
    statement text constant and small; SQL Server converts the text values to
    the column types on insert.
    """
    cols = COLUMNS[table]
    shape = ", ".join(f"[{c}] NVARCHAR(MAX) '$[{i}]'" for i, c in enumerate(cols))
    col_list = ", ".join(f"[{c}]" for c in cols)
    sql = f"INSERT INTO dbo.{table} ({col_list}) SELECT {col_list} FROM OPENJSON(%s) WITH ({shape})"
    cursor = raw_conn.cursor()
    cursor.execute(f"SET IDENTITY_INSERT dbo.{table} ON")
    for chunk in _chunks(rows, ROWS_PER_BATCH):
        payload = json.dumps([[_json_value(v) for v in row] for row in chunk], ensure_ascii=False)
        cursor.execute(sql, (payload,))
    cursor.execute(f"SET IDENTITY_INSERT dbo.{table} OFF")
    raw_conn.commit()


def source_has_data(engine: Engine) -> bool:
    with engine.connect() as conn:
        exists = conn.execute(text("SELECT OBJECT_ID('dbo.OrderItems', 'U')")).scalar()
        if exists is None:
            return False
        return bool(conn.execute(text("SELECT TOP 1 1 FROM dbo.OrderItems")).scalar())


def seed(engine: Engine, *, scale: float = 1.0, seed_value: int = 42) -> dict[str, int]:
    """Drop and recreate the source tables, then fill them. Returns row counts per table."""
    rng = random.Random(seed_value)
    counts = {t: max(1, int(n * scale)) for t, n in BASE_COUNTS.items()}

    started = time.perf_counter()
    pools = _Pools(rng, seed_value)
    customers = _customers(counts["Customers"], pools, rng)
    products = _products(counts["Products"], pools, rng)
    orders, items = _orders_and_items(counts["Orders"], counts["Customers"], products, rng)
    data = {"Customers": customers, "Products": products, "Orders": orders, "OrderItems": items}
    log.info(
        "seed.generated",
        rows={t: len(r) for t, r in data.items()},
        seconds=round(time.perf_counter() - started, 2),
    )

    with engine.begin() as conn:
        for table in DROP_ORDER:
            conn.exec_driver_sql(f"DROP TABLE IF EXISTS dbo.{table}")
        for stmt in SOURCE_DDL.split(";"):
            if stmt.strip():
                conn.exec_driver_sql(stmt)

    raw = engine.raw_connection()
    try:
        for table in ("Customers", "Products", "Orders", "OrderItems"):
            t0 = time.perf_counter()
            _bulk_insert(raw.driver_connection, table, data[table])
            elapsed = time.perf_counter() - t0
            log.info(
                "seed.table_loaded",
                table=table,
                rows=len(data[table]),
                seconds=round(elapsed, 2),
                rows_per_s=round(len(data[table]) / elapsed),
            )
    finally:
        raw.close()

    return {t: len(r) for t, r in data.items()}
