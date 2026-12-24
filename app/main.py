from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
import math
from pathlib import Path
import sqlite3
from typing import Optional
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "expim_analytics.db"
SQL_REPORT_PATH = BASE_DIR / "sql" / "analytics-report.sql"
TEMPLATES_DIR = BASE_DIR / "templates"

ALLOWED_MARKETPLACES = ("Ozon", "WB")
TWO_PLACES = Decimal("0.01")


def _dec(value: object) -> Decimal:
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _money_dec(value: Decimal) -> Decimal:
    return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _money(value: Decimal) -> float:
    return float(_money_dec(value))


@lru_cache(maxsize=1)
def _load_report_sql() -> str:
    return SQL_REPORT_PATH.read_text(encoding="utf-8")


def _reject_bool_float(v: object) -> object:
    if isinstance(v, bool):
        raise ValueError("Булево значение недопустимо для числового поля")
    return v


class PurchaseCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    purchase_date: date
    product_name: str = Field(..., min_length=1, max_length=120)
    qty: StrictInt = Field(..., gt=0, le=1_000_000)
    unit_cost: float = Field(..., ge=0, le=1_000_000_000, allow_inf_nan=False)

    @field_validator("product_name")
    @classmethod
    def validate_product_name(cls, v: str) -> str:
        if not v:
            raise ValueError("Название товара не может быть пустым")
        return v

    @field_validator("unit_cost", mode="before")
    @classmethod
    def reject_bool_cost(cls, v: object) -> object:
        return _reject_bool_float(v)


class SaleCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    sale_date: date
    marketplace: str = Field(..., min_length=1, max_length=50)
    product_name: str = Field(..., min_length=1, max_length=120)
    qty: StrictInt = Field(..., gt=0, le=1_000_000)
    unit_price: float = Field(..., ge=0, le=1_000_000_000, allow_inf_nan=False)
    commission: float = Field(0.0, ge=0, le=1_000_000_000, allow_inf_nan=False)
    logistics: float = Field(0.0, ge=0, le=1_000_000_000, allow_inf_nan=False)
    ads: float = Field(0.0, ge=0, le=1_000_000_000, allow_inf_nan=False)

    @field_validator("marketplace")
    @classmethod
    def validate_marketplace(cls, v: str) -> str:
        if v not in ALLOWED_MARKETPLACES:
            raise ValueError(f"Допустимые площадки: {', '.join(ALLOWED_MARKETPLACES)}")
        return v

    @field_validator("product_name")
    @classmethod
    def validate_product_name(cls, v: str) -> str:
        if not v:
            raise ValueError("Название товара не может быть пустым")
        return v

    @field_validator("unit_price", "commission", "logistics", "ads", mode="before")
    @classmethod
    def reject_bool_numbers(cls, v: object) -> object:
        return _reject_bool_float(v)


def get_connection(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 30000;")
    if str(db_path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE CHECK (length(trim(name)) > 0),
            sku_internal TEXT NOT NULL UNIQUE CHECK (length(trim(sku_internal)) > 0)
        );

        CREATE TABLE IF NOT EXISTS marketplace_listings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE RESTRICT,
            marketplace TEXT NOT NULL CHECK (length(trim(marketplace)) > 0),
            external_sku TEXT NOT NULL CHECK (length(trim(external_sku)) > 0),
            UNIQUE(marketplace, external_sku)
        );

        CREATE TABLE IF NOT EXISTS purchase_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            purchase_date TEXT NOT NULL CHECK (purchase_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
            product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE RESTRICT,
            qty_initial INTEGER NOT NULL CHECK (qty_initial > 0),
            qty_remaining INTEGER NOT NULL CHECK (qty_remaining >= 0 AND qty_remaining <= qty_initial),
            unit_cost REAL NOT NULL CHECK (unit_cost >= 0)
        );

        CREATE TABLE IF NOT EXISTS sales (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sale_date TEXT NOT NULL CHECK (sale_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
            marketplace TEXT NOT NULL CHECK (length(trim(marketplace)) > 0),
            product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE RESTRICT,
            qty INTEGER NOT NULL CHECK (qty > 0),
            unit_price REAL NOT NULL CHECK (unit_price >= 0)
        );

        CREATE TABLE IF NOT EXISTS sale_fifo_allocations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sale_id INTEGER NOT NULL REFERENCES sales(id) ON DELETE RESTRICT,
            batch_id INTEGER NOT NULL REFERENCES purchase_batches(id) ON DELETE RESTRICT,
            qty_allocated INTEGER NOT NULL CHECK (qty_allocated > 0),
            unit_cost REAL NOT NULL CHECK (unit_cost >= 0),
            UNIQUE(sale_id, batch_id)
        );

        CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sale_id INTEGER NOT NULL REFERENCES sales(id) ON DELETE RESTRICT,
            commission REAL NOT NULL DEFAULT 0 CHECK (commission >= 0),
            logistics REAL NOT NULL DEFAULT 0 CHECK (logistics >= 0),
            ads REAL NOT NULL DEFAULT 0 CHECK (ads >= 0)
        );

        CREATE INDEX IF NOT EXISTS idx_marketplace_listings_prod_mp
            ON marketplace_listings(product_id, marketplace);
        CREATE INDEX IF NOT EXISTS idx_purchase_batches_prod_date
            ON purchase_batches(product_id, purchase_date, id);
        CREATE INDEX IF NOT EXISTS idx_sales_date_mp_prod
            ON sales(sale_date, marketplace, product_id);
        CREATE INDEX IF NOT EXISTS idx_sales_prod
            ON sales(product_id);
        CREATE INDEX IF NOT EXISTS idx_allocations_sale
            ON sale_fifo_allocations(sale_id);
        CREATE INDEX IF NOT EXISTS idx_allocations_batch
            ON sale_fifo_allocations(batch_id);
        CREATE INDEX IF NOT EXISTS idx_expenses_sale
            ON expenses(sale_id);
        """
    )
    conn.commit()


def get_or_create_product(conn: sqlite3.Connection, name: str) -> int:
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Название товара не может быть пустым")
    row = conn.execute("SELECT id FROM products WHERE name = ?", (clean_name,)).fetchone()
    if row:
        return int(row["id"])
    temp_sku = f"SKU-TMP-{uuid4().hex}"
    cur = conn.execute(
        "INSERT INTO products (name, sku_internal) VALUES (?, ?)",
        (clean_name, temp_sku),
    )
    product_id = int(cur.lastrowid)
    sku = f"SKU-{product_id:03d}"
    conn.execute("UPDATE products SET sku_internal = ? WHERE id = ?", (sku, product_id))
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
    if not force:
        existing = conn.execute("SELECT COUNT(*) AS cnt FROM purchase_batches").fetchone()["cnt"]
        if existing > 0:
            return

    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")

    try:
        if force:
            # Удаление строго в порядке зависимостей (из-за ON DELETE RESTRICT)
            # без executescript(), чтобы сохранить атомарность транзакции.
            conn.execute("DELETE FROM expenses;")
            conn.execute("DELETE FROM sale_fifo_allocations;")
            conn.execute("DELETE FROM sales;")
            conn.execute("DELETE FROM purchase_batches;")
            conn.execute("DELETE FROM marketplace_listings;")
            conn.execute("DELETE FROM products;")
            has_seq = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
            ).fetchone()
            if has_seq:
                conn.execute(
                    """
                    DELETE FROM sqlite_sequence
                    WHERE name IN (
                        'products',
                        'marketplace_listings',
                        'purchase_batches',
                        'sales',
                        'sale_fifo_allocations',
                        'expenses'
                    );
                    """
                )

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
    except Exception:
        conn.rollback()
        raise


def build_analytics_payload(
    conn: sqlite3.Connection,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> dict:
    df = date_from if date_from else None
    dt = date_to if date_to else None

    sql_query = _load_report_sql()
    matrix_rows = [
        dict(r)
        for r in conn.execute(sql_query, {"date_from": df, "date_to": dt}).fetchall()
    ]

    # Сводка по товарам (точная Decimal-агрегация без float-дрейфа)
    by_product_acc: dict[str, dict] = {}
    for row in matrix_rows:
        p = row["product_name"]
        acc = by_product_acc.setdefault(
            p,
            {
                "product_name": p,
                "sold_qty": 0,
                "revenue": Decimal("0"),
                "fifo_cogs": Decimal("0"),
                "marketplace_expenses": Decimal("0"),
                "net_profit": Decimal("0"),
            },
        )
        acc["sold_qty"] += int(row["sold_qty"])
        acc["revenue"] += _dec(row["revenue"])
        acc["fifo_cogs"] += _dec(row["fifo_cogs"])
        acc["marketplace_expenses"] += _dec(row["marketplace_expenses"])
        acc["net_profit"] += _dec(row["net_profit"])

    by_product = []
    for acc in by_product_acc.values():
        rev = acc["revenue"]
        prof = acc["net_profit"]
        margin = _money((prof * Decimal("100") / rev) if rev > 0 else Decimal("0"))
        by_product.append(
            {
                "product_name": acc["product_name"],
                "sold_qty": acc["sold_qty"],
                "revenue": _money(rev),
                "fifo_cogs": _money(acc["fifo_cogs"]),
                "marketplace_expenses": _money(acc["marketplace_expenses"]),
                "net_profit": _money(prof),
                "margin_pct": margin,
            }
        )
    by_product.sort(key=lambda x: x["net_profit"], reverse=True)

    # Сводка по маркетплейсам
    by_mp_acc: dict[str, dict] = {}
    for row in matrix_rows:
        mp = row["marketplace"]
        acc = by_mp_acc.setdefault(
            mp,
            {
                "marketplace": mp,
                "sold_qty": 0,
                "revenue": Decimal("0"),
                "fifo_cogs": Decimal("0"),
                "commission": Decimal("0"),
                "logistics": Decimal("0"),
                "ads": Decimal("0"),
                "marketplace_expenses": Decimal("0"),
                "net_profit": Decimal("0"),
            },
        )
        acc["sold_qty"] += int(row["sold_qty"])
        acc["revenue"] += _dec(row["revenue"])
        acc["fifo_cogs"] += _dec(row["fifo_cogs"])
        acc["commission"] += _dec(row["commission"])
        acc["logistics"] += _dec(row["logistics"])
        acc["ads"] += _dec(row["ads"])
        acc["marketplace_expenses"] += _dec(row["marketplace_expenses"])
        acc["net_profit"] += _dec(row["net_profit"])

    by_marketplace = []
    for acc in by_mp_acc.values():
        rev = acc["revenue"]
        prof = acc["net_profit"]
        margin = _money((prof * Decimal("100") / rev) if rev > 0 else Decimal("0"))
        by_marketplace.append(
            {
                "marketplace": acc["marketplace"],
                "sold_qty": acc["sold_qty"],
                "revenue": _money(rev),
                "fifo_cogs": _money(acc["fifo_cogs"]),
                "commission": _money(acc["commission"]),
                "logistics": _money(acc["logistics"]),
                "ads": _money(acc["ads"]),
                "marketplace_expenses": _money(acc["marketplace_expenses"]),
                "net_profit": _money(prof),
                "margin_pct": margin,
            }
        )
    by_marketplace.sort(key=lambda x: x["net_profit"], reverse=True)

    # Текущие складские остатки по партиям FIFO (не зависят от фильтра периода продаж)
    stock_batches_rows = conn.execute(
        """
        SELECT
            pb.id AS batch_id,
            pb.purchase_date,
            p.name AS product_name,
            p.sku_internal,
            pb.qty_initial,
            pb.qty_remaining,
            pb.unit_cost
        FROM purchase_batches pb
        JOIN products p ON p.id = pb.product_id
        ORDER BY p.name ASC, pb.purchase_date ASC, pb.id ASC
        """
    ).fetchall()

    stock_batches = []
    stock_by_product_acc: dict[str, dict] = {}
    total_stock_value_dec = Decimal("0")
    total_stock_qty = 0

    for b in stock_batches_rows:
        qty_rem = int(b["qty_remaining"])
        val_raw = _dec(qty_rem) * _dec(b["unit_cost"])
        total_stock_value_dec += val_raw
        total_stock_qty += qty_rem
        stock_batches.append(
            {
                "batch_id": int(b["batch_id"]),
                "purchase_date": b["purchase_date"],
                "product_name": b["product_name"],
                "sku_internal": b["sku_internal"],
                "qty_initial": int(b["qty_initial"]),
                "qty_remaining": qty_rem,
                "unit_cost": _money(_dec(b["unit_cost"])),
                "stock_value": _money(val_raw),
            }
        )
        acc = stock_by_product_acc.setdefault(
            b["product_name"],
            {"product_name": b["product_name"], "qty_remaining": 0, "stock_value": Decimal("0")},
        )
        acc["qty_remaining"] += qty_rem
        acc["stock_value"] += val_raw

    stock_summary = [
        {
            "product_name": acc["product_name"],
            "qty_remaining": acc["qty_remaining"],
            "stock_value": _money(acc["stock_value"]),
        }
        for acc in stock_by_product_acc.values()
    ]

    # Детализация каждой продажи с предварительной агрегацией expenses и marketplace_listings
    # (защита от Cartesian fan-out и строго 1 строка на s.id)
    sales_rows = conn.execute(
        """
        WITH sale_expenses AS (
            SELECT
                sale_id,
                SUM(commission) AS commission,
                SUM(logistics) AS logistics,
                SUM(ads) AS ads
            FROM expenses
            GROUP BY sale_id
        ),
        primary_listing AS (
            SELECT
                product_id,
                marketplace,
                MIN(external_sku) AS external_sku
            FROM marketplace_listings
            GROUP BY product_id, marketplace
        )
        SELECT
            s.id,
            s.sale_date,
            s.marketplace,
            p.name AS product_name,
            pl.external_sku,
            s.qty,
            s.unit_price,
            COALESCE(se.commission, 0) AS commission,
            COALESCE(se.logistics, 0) AS logistics,
            COALESCE(se.ads, 0) AS ads
        FROM sales s
        JOIN products p ON p.id = s.product_id
        LEFT JOIN primary_listing pl ON pl.product_id = p.id AND pl.marketplace = s.marketplace
        LEFT JOIN sale_expenses se ON se.sale_id = s.id
        WHERE (:date_from IS NULL OR s.sale_date >= :date_from)
          AND (:date_to IS NULL OR s.sale_date <= :date_to)
        ORDER BY s.sale_date ASC, s.id ASC
        """,
        {"date_from": df, "date_to": dt},
    ).fetchall()

    # Единый запрос аллокаций FIFO (без N+1)
    allocs_by_sale: dict[int, list[sqlite3.Row]] = {}
    if sales_rows:
        sale_ids = [int(s["id"]) for s in sales_rows]
        placeholders = ",".join("?" for _ in sale_ids)
        alloc_rows = conn.execute(
            f"""
            SELECT
                sfa.sale_id,
                sfa.batch_id,
                pb.purchase_date,
                sfa.qty_allocated,
                sfa.unit_cost
            FROM sale_fifo_allocations sfa
            JOIN purchase_batches pb ON pb.id = sfa.batch_id
            WHERE sfa.sale_id IN ({placeholders})
            ORDER BY pb.purchase_date ASC, pb.id ASC
            """,
            sale_ids,
        ).fetchall()
        for a in alloc_rows:
            allocs_by_sale.setdefault(int(a["sale_id"]), []).append(a)

    sales_details = []
    total_revenue_dec = Decimal("0")
    total_cogs_dec = Decimal("0")
    total_commission_dec = Decimal("0")
    total_logistics_dec = Decimal("0")
    total_ads_dec = Decimal("0")

    for s in sales_rows:
        sale_id = int(s["id"])
        qty = int(s["qty"])
        unit_price_dec = _dec(s["unit_price"])
        rev_dec = _dec(qty) * unit_price_dec
        comm_dec = _dec(s["commission"])
        logi_dec = _dec(s["logistics"])
        ads_dec = _dec(s["ads"])
        exp_dec = comm_dec + logi_dec + ads_dec

        allocs = []
        cogs_dec = Decimal("0")
        for a in allocs_by_sale.get(sale_id, []):
            qty_alloc = int(a["qty_allocated"])
            cost_dec = _dec(a["unit_cost"])
            sub_dec = _dec(qty_alloc) * cost_dec
            cogs_dec += sub_dec
            allocs.append(
                {
                    "batch_id": int(a["batch_id"]),
                    "purchase_date": a["purchase_date"],
                    "qty_allocated": qty_alloc,
                    "unit_cost": _money(cost_dec),
                    "subtotal": _money(sub_dec),
                }
            )

        profit_dec = rev_dec - cogs_dec - exp_dec
        margin_pct = _money((profit_dec * Decimal("100") / rev_dec) if rev_dec > 0 else Decimal("0"))

        total_revenue_dec += rev_dec
        total_cogs_dec += cogs_dec
        total_commission_dec += comm_dec
        total_logistics_dec += logi_dec
        total_ads_dec += ads_dec

        sales_details.append(
            {
                "id": sale_id,
                "sale_date": s["sale_date"],
                "marketplace": s["marketplace"],
                "product_name": s["product_name"],
                "external_sku": s["external_sku"],
                "qty": qty,
                "unit_price": _money(unit_price_dec),
                "revenue": _money(rev_dec),
                "commission": _money(comm_dec),
                "logistics": _money(logi_dec),
                "ads": _money(ads_dec),
                "total_expenses": _money(exp_dec),
                "fifo_allocations": allocs,
                "fifo_cogs": _money(cogs_dec),
                "net_profit": _money(profit_dec),
                "margin_pct": margin_pct,
            }
        )

    # Поступления (с фильтром по периоду)
    purchases_rows = conn.execute(
        """
        SELECT
            pb.id,
            pb.purchase_date,
            p.name AS product_name,
            pb.qty_initial,
            pb.qty_remaining,
            pb.unit_cost
        FROM purchase_batches pb
        JOIN products p ON p.id = pb.product_id
        WHERE (:date_from IS NULL OR pb.purchase_date >= :date_from)
          AND (:date_to IS NULL OR pb.purchase_date <= :date_to)
        ORDER BY pb.purchase_date ASC, pb.id ASC
        """,
        {"date_from": df, "date_to": dt},
    ).fetchall()

    purchases_list = [
        {
            "id": int(r["id"]),
            "purchase_date": r["purchase_date"],
            "product_name": r["product_name"],
            "qty_initial": int(r["qty_initial"]),
            "qty_remaining": int(r["qty_remaining"]),
            "unit_cost": _money(_dec(r["unit_cost"])),
            "total_cost": _money(_dec(r["qty_initial"]) * _dec(r["unit_cost"])),
        }
        for r in purchases_rows
    ]

    total_mp_expenses_dec = total_commission_dec + total_logistics_dec + total_ads_dec
    total_profit_dec = total_revenue_dec - total_cogs_dec - total_mp_expenses_dec
    total_margin = _money(
        (total_profit_dec * Decimal("100") / total_revenue_dec)
        if total_revenue_dec > 0
        else Decimal("0")
    )

    products_catalog = [
        r["name"] for r in conn.execute("SELECT name FROM products ORDER BY name ASC").fetchall()
    ]

    return {
        "filters": {"date_from": df, "date_to": dt},
        "kpi": {
            "revenue": _money(total_revenue_dec),
            "fifo_cogs": _money(total_cogs_dec),
            "marketplace_expenses": _money(total_mp_expenses_dec),
            "expense_breakdown": {
                "commission": _money(total_commission_dec),
                "logistics": _money(total_logistics_dec),
                "ads": _money(total_ads_dec),
            },
            "net_profit": _money(total_profit_dec),
            "margin_pct": total_margin,
            "stock_value": _money(total_stock_value_dec),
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

    @application.exception_handler(RequestValidationError)
    async def validation_exception_handler(_request: Request, exc: RequestValidationError):
        def sanitize(value: object) -> object:
            if isinstance(value, float) and not math.isfinite(value):
                return str(value)
            if isinstance(value, dict):
                return {k: sanitize(v) for k, v in value.items()}
            if isinstance(value, list):
                return [sanitize(v) for v in value]
            if isinstance(value, tuple):
                return [sanitize(v) for v in value]
            if isinstance(value, (str, int, float, bool)) or value is None:
                return value
            return str(value)

        return JSONResponse(status_code=422, content={"detail": sanitize(exc.errors())})

    @application.middleware("http")
    async def add_security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        return response

    @application.get("/", response_class=HTMLResponse)
    def dashboard_page(request: Request):
        return templates.TemplateResponse(request, "index.html", {})

    @application.get("/api/analytics")
    def get_analytics(
        date_from: Optional[date] = Query(None),
        date_to: Optional[date] = Query(None),
    ):
        if date_from is not None and date_to is not None and date_from > date_to:
            raise HTTPException(
                status_code=400,
                detail="Дата начала периода не может быть позже даты окончания",
            )
        conn = get_connection(db_path)
        try:
            return build_analytics_payload(
                conn,
                date_from=date_from.isoformat() if date_from else None,
                date_to=date_to.isoformat() if date_to else None,
            )
        finally:
            conn.close()

    @application.post("/api/purchases")
    def add_purchase(payload: PurchaseCreate):
        conn = get_connection(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            product_id = get_or_create_product(conn, payload.product_name)
            conn.execute(
                """
                INSERT INTO purchase_batches (purchase_date, product_id, qty_initial, qty_remaining, unit_cost)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    payload.purchase_date.isoformat(),
                    product_id,
                    payload.qty,
                    payload.qty,
                    payload.unit_cost,
                ),
            )
            recalculate_fifo(conn)
            conn.commit()
            return {"status": "ok"}
        except ValueError as exc:
            conn.rollback()
            raise HTTPException(status_code=400, detail=str(exc))
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise HTTPException(status_code=400, detail=f"Ошибка целостности данных: {exc}")
        except sqlite3.OperationalError:
            conn.rollback()
            raise HTTPException(status_code=503, detail="База данных временно занята, повторите попытку")
        finally:
            conn.close()

    @application.post("/api/sales")
    def add_sale(payload: SaleCreate):
        conn = get_connection(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            product_id = get_or_create_product(conn, payload.product_name)
            cur = conn.execute(
                """
                INSERT INTO sales (sale_date, marketplace, product_id, qty, unit_price)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    payload.sale_date.isoformat(),
                    payload.marketplace,
                    product_id,
                    payload.qty,
                    payload.unit_price,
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
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise HTTPException(status_code=400, detail=f"Ошибка целостности данных: {exc}")
        except sqlite3.OperationalError:
            conn.rollback()
            raise HTTPException(status_code=503, detail="База данных временно занята, повторите попытку")
        finally:
            conn.close()

    @application.post("/api/reset")
    def reset_demo_data():
        conn = get_connection(db_path)
        try:
            seed_initial_data(conn, force=True)
            return {"status": "ok"}
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise HTTPException(status_code=400, detail=f"Ошибка целостности данных: {exc}")
        except sqlite3.OperationalError:
            conn.rollback()
            raise HTTPException(status_code=503, detail="База данных временно занята, повторите попытку")
        finally:
            conn.close()

    return application


app = create_app()
if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=8001, reload=True)
