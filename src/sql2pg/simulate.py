"""Simulate ongoing OLTP activity on the source, to demonstrate incremental loads.

Updates and inserts a small number of rows and stamps them with
``UpdatedAt = SYSUTCDATETIME()``, exactly like an application would. The next
``sql2pg load`` should then read only these rows.
"""

from __future__ import annotations

import random

from pydantic import BaseModel
from sqlalchemy import Engine, text

from sql2pg.logging import get_logger

log = get_logger(__name__)


class SimulationResult(BaseModel):
    customers_updated: int
    products_updated: int
    orders_updated: int
    orders_inserted: int
    order_items_inserted: int


def simulate_changes(
    engine: Engine,
    *,
    customers: int = 50,
    products: int = 20,
    orders: int = 100,
    new_orders: int = 25,
    seed: int | None = None,
) -> SimulationResult:
    rng = random.Random(seed)
    with engine.begin() as conn:
        customers_updated = conn.execute(
            text(
                """
                UPDATE c
                SET Email = CONCAT(N'updated.', c.CustomerID, N'@example.com'),
                    City = N'São Paulo',
                    LoyaltyTier = COALESCE(c.LoyaltyTier, 0) % 255 + 1,
                    Notes = N'Updated by simulate-changes 🚀',
                    UpdatedAt = SYSUTCDATETIME()
                FROM dbo.Customers c
                WHERE c.CustomerID IN (
                    SELECT TOP (:n) CustomerID FROM dbo.Customers ORDER BY NEWID())
                """
            ),
            {"n": customers},
        ).rowcount

        products_updated = conn.execute(
            text(
                """
                UPDATE p
                SET UnitPrice = CAST(p.UnitPrice * 1.05 AS DECIMAL(12,2)),
                    UpdatedAt = SYSUTCDATETIME()
                FROM dbo.Products p
                WHERE p.ProductID IN (
                    SELECT TOP (:n) ProductID FROM dbo.Products ORDER BY NEWID())
                """
            ),
            {"n": products},
        ).rowcount

        orders_updated = conn.execute(
            text(
                """
                UPDATE o
                SET Status = N'delivered',
                    ShippedAt = COALESCE(o.ShippedAt, SYSUTCDATETIME()),
                    UpdatedAt = SYSUTCDATETIME()
                FROM dbo.Orders o
                WHERE o.OrderID IN (
                    SELECT TOP (:n) OrderID FROM dbo.Orders
                    WHERE Status IN (N'pending', N'processing', N'shipped')
                    ORDER BY NEWID())
                """
            ),
            {"n": orders},
        ).rowcount

        max_customer = conn.execute(text("SELECT MAX(CustomerID) FROM dbo.Customers")).scalar()
        items_inserted = 0
        for _ in range(new_orders):
            order_id = conn.execute(
                text(
                    """
                    INSERT INTO dbo.Orders (CustomerID, OrderDate, Status, TotalAmount, IsGift)
                    OUTPUT INSERTED.OrderID
                    VALUES (:customer, SYSUTCDATETIME(), N'pending', 0, :gift)
                    """
                ),
                {"customer": rng.randint(1, max_customer), "gift": rng.choice([True, False, None])},
            ).scalar_one()
            items_inserted += conn.execute(
                text(
                    """
                    INSERT INTO dbo.OrderItems (OrderID, ProductID, Quantity, UnitPrice, LineTotal)
                    SELECT TOP (:k) :order_id, ProductID, :qty, UnitPrice, UnitPrice * :qty
                    FROM dbo.Products WHERE IsDiscontinued = 0 ORDER BY NEWID()
                    """
                ),
                {"k": rng.randint(1, 4), "order_id": order_id, "qty": rng.randint(1, 5)},
            ).rowcount
            conn.execute(
                text(
                    """
                    UPDATE dbo.Orders
                    SET TotalAmount = (SELECT SUM(LineTotal) FROM dbo.OrderItems
                                       WHERE OrderID = :order_id)
                    WHERE OrderID = :order_id
                    """
                ),
                {"order_id": order_id},
            )

    result = SimulationResult(
        customers_updated=customers_updated,
        products_updated=products_updated,
        orders_updated=orders_updated,
        orders_inserted=new_orders,
        order_items_inserted=items_inserted,
    )
    log.info("simulate.done", **result.model_dump())
    return result
