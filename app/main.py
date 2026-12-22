from contextlib import asynccontextmanager
from pathlib import Path
import sqlite3
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "expim_analytics.db"
SQL_REPORT_PATH = BASE_DIR / "sql" / "analytics-report.sql"
TEMPLATES_DIR = BASE_DIR / "templates"


class PurchaseCreate(BaseModel):
    purchase_date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    product_name: str = Field(..., min_length=1, max_length=120)
    qty: int = Field(..., gt=0)
    unit_cost: float = Field(..., ge=0)


class SaleCreate(BaseModel):
    sale_date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    marketplace: str = Field(..., min_length=1, max_length=50)
    product_name: str = Field(..., min_length=1, max_length=120)
    qty: int = Field(..., gt=0)
    unit_price: float = Field(..., ge=0)
    commission: float = Field(0.0, ge=0)
    logistics: float = Field(0.0, ge=0)
    ads: float = Field(0.0, ge=0)


def get_connection(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            sku_internal TEXT NOT NULL UNIQUE
        );

        CREATE TABLE IF NOT EXISTS marketplace_listings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
            marketplace TEXT NOT NULL,
            external_sku TEXT NOT NULL,
            UNIQUE(marketplace, external_sku)
        );

        CREATE TABLE IF NOT EXISTS purchase_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            purchase_date TEXT NOT NULL,
            product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
            qty_initial INTEGER NOT NULL CHECK (qty_initial > 0),
            qty_remaining INTEGER NOT NULL CHECK (qty_remaining >= 0),
            unit_cost REAL NOT NULL CHECK (unit_cost >= 0)
        );

        CREATE TABLE IF NOT EXISTS sales (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sale_date TEXT NOT NULL,
            marketplace TEXT NOT NULL,
            product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
            qty INTEGER NOT NULL CHECK (qty > 0),
            unit_price REAL NOT NULL CHECK (unit_price >= 0)
        );

        CREATE TABLE IF NOT EXISTS sale_fifo_allocations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sale_id INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
            batch_id INTEGER NOT NULL REFERENCES purchase_batches(id) ON DELETE CASCADE,
            qty_allocated INTEGER NOT NULL CHECK (qty_allocated > 0),
            unit_cost REAL NOT NULL CHECK (unit_cost >= 0)
        );

        CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sale_id INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
            commission REAL NOT NULL DEFAULT 0 CHECK (commission >= 0),
            logistics REAL NOT NULL DEFAULT 0 CHECK (logistics >= 0),
            ads REAL NOT NULL DEFAULT 0 CHECK (ads >= 0)
        );
        """
    )
    conn.commit()


def get_or_create_product(conn: sqlite3.Connection, name: str) -> int:
    clean_name = name.strip()
    row = conn.execute("SELECT id FROM products WHERE name = ?", (clean_name,)).fetchone()
    if row:
        return int(row["id"])
    count = conn.execute("SELECT COUNT(*) AS cnt FROM products").fetchone()["cnt"]
    sku = f"SKU-{count + 1:03d}"
    cur = conn.execute(
        "INSERT INTO products (name, sku_internal) VALUES (?, ?)",
        (clean_name, sku),
    )
    product_id = int(cur.lastrowid)
    conn.execute(
        "INSERT OR IGNORE INTO marketplace_listings (product_id, marketplace, external_sku) VALUES (?, 'Ozon', ?)",
        (product_id, f"OZ-{product_id:04d}"),
    )
    conn.execute(
        "INSERT OR IGNORE INTO marketplace_listings (product_id, marketplace, external_sku) VALUES (?, 'WB', ?)",
        (product_id, f"WB-{product_id:04d}"),
    )
    return product_id


def recalculate_fifo(conn: sqlite3.Connection) -> None:
    """Полный детерминированный пересчёт списаний FIFO в хронологическом порядке."""
    conn.execute("DELETE FROM sale_fifo_allocations;")
    conn.execute("UPDATE purchase_batches SET qty_remaining = qty_initial;")

    batches_rows = conn.execute(
        """
        SELECT id, product_id, purchase_date, qty_initial, unit_cost
        FROM purchase_batches
        ORDER BY purchase_date ASC, id ASC
        """
    ).fetchall()

    batches_by_product: dict[int, list[dict]] = {}
    for b in batches_rows:
        batches_by_product.setdefault(int(b["product_id"]), []).append(
            {
                "id": int(b["id"]),
                "purchase_date": b["purchase_date"],
                "qty_remaining": int(b["qty_initial"]),
                "unit_cost": float(b["unit_cost"]),
            }
        )

    sales_rows = conn.execute(
        """
        SELECT id, product_id, sale_date, qty
        FROM sales
        ORDER BY sale_date ASC, id ASC
        """
    ).fetchall()

    for s in sales_rows:
        product_id = int(s["product_id"])
        needed = int(s["qty"])
        sale_date = s["sale_date"]
        available_batches = [
            b
            for b in batches_by_product.get(product_id, [])
            if b["qty_remaining"] > 0 and b["purchase_date"] <= sale_date
        ]
        total_available = sum(b["qty_remaining"] for b in available_batches)
        if total_available < needed:
            raise ValueError(
                f"Недостаточно остатков товара (ID={product_id}) на дату {sale_date}: "
                f"требуется {needed} шт., доступно {total_available} шт."
            )

        for batch in available_batches:
            if needed == 0:
                break
            take = min(batch["qty_remaining"], needed)
            batch["qty_remaining"] -= take
            needed -= take
            conn.execute(
                """
                INSERT INTO sale_fifo_allocations (sale_id, batch_id, qty_allocated, unit_cost)
                VALUES (?, ?, ?, ?)
                """,
                (int(s["id"]), batch["id"], take, batch["unit_cost"]),
            )

    for product_batches in batches_by_product.values():
        for batch in product_batches:
            conn.execute(
                "UPDATE purchase_batches SET qty_remaining = ? WHERE id = ?",
                (batch["qty_remaining"], batch["id"]),
            )


def seed_initial_data(conn: sqlite3.Connection, force: bool = False) -> None:
    if force:
        conn.executescript(
            """
            DELETE FROM expenses;
            DELETE FROM sale_fifo_allocations;
            DELETE FROM sales;
            DELETE FROM purchase_batches;
            DELETE FROM marketplace_listings;
            DELETE FROM products;
            """
        )
    else:
        existing = conn.execute("SELECT COUNT(*) AS cnt FROM purchase_batches").fetchone()["cnt"]
        if existing > 0:
            return

    prod_a = get_or_create_product(conn, "Товар А")
    prod_b = get_or_create_product(conn, "Товар Б")

    # Поступления из ТЗ (год 2026 для корректной ISO-фильтрации)
    purchases = [
        ("2026-12-01", prod_a, 1, 800.0),
        ("2026-12-03", prod_a, 3, 1000.0),
        ("2026-12-04", prod_b, 5, 600.0),
    ]
    for p_date, p_id, qty, cost in purchases:
        conn.execute(
            """
            INSERT INTO purchase_batches (purchase_date, product_id, qty_initial, qty_remaining, unit_cost)
            VALUES (?, ?, ?, ?, ?)
            """,
            (p_date, p_id, qty, qty, cost),
        )

    # Продажи и привязанные к ним расходы из ТЗ
    sales_with_expenses = [
        ("2026-12-05", "Ozon", prod_a, 2, 1500.0, 300.0, 100.0, 150.0),
        ("2026-12-06", "WB", prod_a, 1, 1500.0, 150.0, 50.0, 100.0),
        ("2026-12-07", "Ozon", prod_b, 2, 1200.0, 240.0, 120.0, 80.0),
    ]
    for s_date, mp, p_id, qty, price, comm, logi, ads in sales_with_expenses:
        cur = conn.execute(
            """
            INSERT INTO sales (sale_date, marketplace, product_id, qty, unit_price)
            VALUES (?, ?, ?, ?, ?)
            """,
            (s_date, mp, p_id, qty, price),
        )
        sale_id = int(cur.lastrowid)
        conn.execute(
            """
            INSERT INTO expenses (sale_id, commission, logistics, ads)
            VALUES (?, ?, ?, ?)
            """,
            (sale_id, comm, logi, ads),
        )

    recalculate_fifo(conn)
    conn.commit()


def build_analytics_payload(
    conn: sqlite3.Connection,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> dict:
    df = date_from if date_from else None
    dt = date_to if date_to else None

    sql_query = SQL_REPORT_PATH.read_text(encoding="utf-8")
    matrix_rows = [
        dict(r)
        for r in conn.execute(sql_query, {"date_from": df, "date_to": dt}).fetchall()
    ]

    # Сводка по товарам
    by_product_map: dict[str, dict] = {}
    for row in matrix_rows:
        p = row["product_name"]
        acc = by_product_map.setdefault(
            p,
            {
                "product_name": p,
                "sold_qty": 0,
                "revenue": 0.0,
                "fifo_cogs": 0.0,
                "marketplace_expenses": 0.0,
                "net_profit": 0.0,
            },
        )
        acc["sold_qty"] += row["sold_qty"]
        acc["revenue"] = round(acc["revenue"] + row["revenue"], 2)
        acc["fifo_cogs"] = round(acc["fifo_cogs"] + row["fifo_cogs"], 2)
        acc["marketplace_expenses"] = round(acc["marketplace_expenses"] + row["marketplace_expenses"], 2)
        acc["net_profit"] = round(acc["net_profit"] + row["net_profit"], 2)

    by_product = []
    for acc in by_product_map.values():
        acc["margin_pct"] = round((acc["net_profit"] * 100.0 / acc["revenue"]) if acc["revenue"] > 0 else 0.0, 2)
        by_product.append(acc)
    by_product.sort(key=lambda x: x["net_profit"], reverse=True)

    # Сводка по маркетплейсам
    by_mp_map: dict[str, dict] = {}
    for row in matrix_rows:
        mp = row["marketplace"]
        acc = by_mp_map.setdefault(
            mp,
            {
                "marketplace": mp,
                "sold_qty": 0,
                "revenue": 0.0,
                "fifo_cogs": 0.0,
                "commission": 0.0,
                "logistics": 0.0,
                "ads": 0.0,
                "marketplace_expenses": 0.0,
                "net_profit": 0.0,
            },
        )
        acc["sold_qty"] += row["sold_qty"]
        acc["revenue"] = round(acc["revenue"] + row["revenue"], 2)
        acc["fifo_cogs"] = round(acc["fifo_cogs"] + row["fifo_cogs"], 2)
        acc["commission"] = round(acc["commission"] + row["commission"], 2)
        acc["logistics"] = round(acc["logistics"] + row["logistics"], 2)
        acc["ads"] = round(acc["ads"] + row["ads"], 2)
        acc["marketplace_expenses"] = round(acc["marketplace_expenses"] + row["marketplace_expenses"], 2)
        acc["net_profit"] = round(acc["net_profit"] + row["net_profit"], 2)

    by_marketplace = []
    for acc in by_mp_map.values():
        acc["margin_pct"] = round((acc["net_profit"] * 100.0 / acc["revenue"]) if acc["revenue"] > 0 else 0.0, 2)
        by_marketplace.append(acc)
    by_marketplace.sort(key=lambda x: x["net_profit"], reverse=True)

    # Текущие складские остатки по партиям FIFO
    stock_batches = [
        dict(r)
        for r in conn.execute(
            """
            SELECT
                pb.id AS batch_id,
                pb.purchase_date,
                p.name AS product_name,
                p.sku_internal,
                pb.qty_initial,
                pb.qty_remaining,
                pb.unit_cost,
                ROUND(pb.qty_remaining * pb.unit_cost, 2) AS stock_value
            FROM purchase_batches pb
            JOIN products p ON p.id = pb.product_id
            ORDER BY p.name ASC, pb.purchase_date ASC, pb.id ASC
            """
        ).fetchall()
    ]

    stock_by_product_map: dict[str, dict] = {}
    for b in stock_batches:
        p = b["product_name"]
        acc = stock_by_product_map.setdefault(
            p,
            {"product_name": p, "qty_remaining": 0, "stock_value": 0.0},
        )
        acc["qty_remaining"] += b["qty_remaining"]
        acc["stock_value"] = round(acc["stock_value"] + b["stock_value"], 2)
    stock_summary = list(stock_by_product_map.values())

    # Детализация каждой продажи (Drill-down: из каких партий FIFO и расходов сложилась прибыль)
    sales_rows = conn.execute(
        """
        SELECT
            s.id,
            s.sale_date,
            s.marketplace,
            p.name AS product_name,
            ml.external_sku,
            s.qty,
            s.unit_price,
            ROUND(s.qty * s.unit_price, 2) AS revenue,
            COALESCE(e.commission, 0) AS commission,
            COALESCE(e.logistics, 0) AS logistics,
            COALESCE(e.ads, 0) AS ads,
            ROUND(COALESCE(e.commission, 0) + COALESCE(e.logistics, 0) + COALESCE(e.ads, 0), 2) AS total_expenses
        FROM sales s
        JOIN products p ON p.id = s.product_id
        LEFT JOIN marketplace_listings ml ON ml.product_id = p.id AND ml.marketplace = s.marketplace
        LEFT JOIN expenses e ON e.sale_id = s.id
        WHERE (:date_from IS NULL OR s.sale_date >= :date_from)
          AND (:date_to IS NULL OR s.sale_date <= :date_to)
        ORDER BY s.sale_date ASC, s.id ASC
        """,
        {"date_from": df, "date_to": dt},
    ).fetchall()

    sales_details = []
    for s in sales_rows:
        s_dict = dict(s)
        allocs = [
            dict(a)
            for a in conn.execute(
                """
                SELECT
                    sfa.batch_id,
                    pb.purchase_date,
                    sfa.qty_allocated,
                    sfa.unit_cost,
                    ROUND(sfa.qty_allocated * sfa.unit_cost, 2) AS subtotal
                FROM sale_fifo_allocations sfa
                JOIN purchase_batches pb ON pb.id = sfa.batch_id
                WHERE sfa.sale_id = ?
                ORDER BY pb.purchase_date ASC, pb.id ASC
                """,
                (s_dict["id"],),
            ).fetchall()
        ]
        cogs = round(sum(a["subtotal"] for a in allocs), 2)
        net_profit = round(s_dict["revenue"] - cogs - s_dict["total_expenses"], 2)
        margin_pct = round((net_profit * 100.0 / s_dict["revenue"]) if s_dict["revenue"] > 0 else 0.0, 2)
        s_dict["fifo_allocations"] = allocs
        s_dict["fifo_cogs"] = cogs
        s_dict["net_profit"] = net_profit
        s_dict["margin_pct"] = margin_pct
        sales_details.append(s_dict)

    # Поступления (с фильтром по периоду)
    purchases_list = [
        dict(r)
        for r in conn.execute(
            """
            SELECT
                pb.id,
                pb.purchase_date,
                p.name AS product_name,
                pb.qty_initial,
                pb.qty_remaining,
                pb.unit_cost,
                ROUND(pb.qty_initial * pb.unit_cost, 2) AS total_cost
            FROM purchase_batches pb
            JOIN products p ON p.id = pb.product_id
            WHERE (:date_from IS NULL OR pb.purchase_date >= :date_from)
              AND (:date_to IS NULL OR pb.purchase_date <= :date_to)
            ORDER BY pb.purchase_date ASC, pb.id ASC
            """,
            {"date_from": df, "date_to": dt},
        ).fetchall()
    ]

    total_revenue = round(sum(x["revenue"] for x in sales_details), 2)
    total_cogs = round(sum(x["fifo_cogs"] for x in sales_details), 2)
    total_commission = round(sum(x["commission"] for x in sales_details), 2)
    total_logistics = round(sum(x["logistics"] for x in sales_details), 2)
    total_ads = round(sum(x["ads"] for x in sales_details), 2)
    total_mp_expenses = round(total_commission + total_logistics + total_ads, 2)
    total_profit = round(total_revenue - total_cogs - total_mp_expenses, 2)
    total_margin = round((total_profit * 100.0 / total_revenue) if total_revenue > 0 else 0.0, 2)
    total_stock_value = round(sum(x["stock_value"] for x in stock_summary), 2)
    total_stock_qty = sum(x["qty_remaining"] for x in stock_summary)

    products_catalog = [
        r["name"] for r in conn.execute("SELECT name FROM products ORDER BY name ASC").fetchall()
    ]

    return {
        "filters": {"date_from": df, "date_to": dt},
        "kpi": {
            "revenue": total_revenue,
            "fifo_cogs": total_cogs,
            "marketplace_expenses": total_mp_expenses,
            "expense_breakdown": {
                "commission": total_commission,
                "logistics": total_logistics,
                "ads": total_ads,
            },
            "net_profit": total_profit,
            "margin_pct": total_margin,
            "stock_value": total_stock_value,
            "stock_qty": total_stock_qty,
        },
        "by_product": by_product,
        "by_marketplace": by_marketplace,
        "matrix": matrix_rows,
        "stock_summary": stock_summary,
        "stock_batches": stock_batches,
        "purchases": purchases_list,
        "sales": sales_details,
        "products_catalog": products_catalog,
    }


def create_app(db_path: Path = DEFAULT_DB_PATH) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        conn = get_connection(db_path)
        try:
            init_schema(conn)
            seed_initial_data(conn, force=False)
        finally:
            conn.close()
        yield

    application = FastAPI(
        title="EXPIM Management Analytics Prototype",
        version="1.0.0",
        lifespan=lifespan,
    )
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    @application.get("/", response_class=HTMLResponse)
    def dashboard_page(request: Request):
        return templates.TemplateResponse(request, "index.html", {})

    @application.get("/api/analytics")
    def get_analytics(
        date_from: Optional[str] = Query(None),
        date_to: Optional[str] = Query(None),
    ):
        conn = get_connection(db_path)
        try:
            return build_analytics_payload(conn, date_from=date_from, date_to=date_to)
        finally:
            conn.close()

    @application.post("/api/purchases")
    def add_purchase(payload: PurchaseCreate):
        conn = get_connection(db_path)
        try:
            product_id = get_or_create_product(conn, payload.product_name)
            conn.execute(
                """
                INSERT INTO purchase_batches (purchase_date, product_id, qty_initial, qty_remaining, unit_cost)
                VALUES (?, ?, ?, ?, ?)
                """,
                (payload.purchase_date, product_id, payload.qty, payload.qty, payload.unit_cost),
            )
            recalculate_fifo(conn)
            conn.commit()
            return {"status": "ok"}
        except ValueError as exc:
            conn.rollback()
            raise HTTPException(status_code=400, detail=str(exc))
        finally:
            conn.close()

    @application.post("/api/sales")
    def add_sale(payload: SaleCreate):
        conn = get_connection(db_path)
        try:
            product_id = get_or_create_product(conn, payload.product_name)
            cur = conn.execute(
                """
                INSERT INTO sales (sale_date, marketplace, product_id, qty, unit_price)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    payload.sale_date,
                    payload.marketplace.strip(),
                    product_id,
                    payload.qty,
                    payload.unit_price
                ),
            )
            sale_id = int(cur.lastrowid)
            conn.execute(
                """
                INSERT INTO expenses (sale_id, commission, logistics, ads)
                VALUES (?, ?, ?, ?)
                """,
                (sale_id, payload.commission, payload.logistics, payload.ads),
            )
            recalculate_fifo(conn)
            conn.commit()
            return {"status": "ok", "sale_id": sale_id}
        except ValueError as exc:
            conn.rollback()
            raise HTTPException(status_code=400, detail=str(exc))
        finally:
            conn.close()

    @application.post("/api/reset")
    def reset_demo_data():
        conn = get_connection(db_path)
        try:
            seed_initial_data(conn, force=True)
            return {"status": "ok"}
        finally:
            conn.close()

    return application


app = create_app()
import uvicorn
if __name__ == "__main__":
    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=True)
