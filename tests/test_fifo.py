import re
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import (
    TEMPLATES_DIR,
    build_analytics_payload,
    create_app,
    get_connection,
    get_or_create_product,
    init_schema,
    recalculate_fifo,
)


def make_client(tmp_path: Path) -> TestClient:
    db_file = tmp_path / "test_expim.db"
    app = create_app(db_path=db_file)
    return TestClient(app)


def assert_financial_invariants(db_path: Path) -> None:
    conn = get_connection(db_path)
    try:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()] == ["ok"]

        bad_batches = conn.execute(
            "SELECT id FROM purchase_batches WHERE qty_remaining < 0 OR qty_remaining > qty_initial"
        ).fetchall()
        assert bad_batches == []

        rows = conn.execute(
            """
            SELECT
                p.id,
                COALESCE((SELECT SUM(qty_initial) FROM purchase_batches WHERE product_id = p.id), 0) AS init_qty,
                COALESCE((SELECT SUM(qty_remaining) FROM purchase_batches WHERE product_id = p.id), 0) AS rem_qty,
                COALESCE((SELECT SUM(qty) FROM sales WHERE product_id = p.id), 0) AS sold_qty,
                COALESCE((
                    SELECT SUM(sfa.qty_allocated)
                    FROM sale_fifo_allocations sfa
                    JOIN sales s ON s.id = sfa.sale_id
                    WHERE s.product_id = p.id
                ), 0) AS alloc_qty
            FROM products p
            """
        ).fetchall()
        for r in rows:
            assert r["sold_qty"] == r["alloc_qty"]
            assert r["init_qty"] - r["alloc_qty"] == r["rem_qty"]
    finally:
        conn.close()


def test_seed_fifo_and_financial_metrics(tmp_path: Path):
    """Проверка эталонных данных ТЗ EXPIM: выручка, FIFO-себестоимость, расходы, прибыль и остатки."""
    with make_client(tmp_path) as client:
        resp = client.get("/api/analytics")
        assert resp.status_code == 200
        data = resp.json()

        kpi = data["kpi"]
        assert kpi["revenue"] == 6900.0
        assert kpi["fifo_cogs"] == 4000.0
        assert kpi["marketplace_expenses"] == 1290.0
        assert kpi["expense_breakdown"] == {
            "commission": 690.0,
            "logistics": 270.0,
            "ads": 330.0,
        }
        assert kpi["net_profit"] == 1610.0
        assert kpi["margin_pct"] == 23.33
        assert kpi["stock_qty"] == 4
        assert kpi["stock_value"] == 2800.0

        assert len(data["sales"]) == 3
        first_sale = data["sales"][0]
        assert first_sale["fifo_cogs"] == 1800.0
        assert len(first_sale["fifo_allocations"]) == 2
        assert first_sale["fifo_allocations"][0]["unit_cost"] == 800.0
        assert first_sale["fifo_allocations"][1]["unit_cost"] == 1000.0

        assert sum(r["revenue"] for r in data["by_product"]) == kpi["revenue"]
        assert sum(r["net_profit"] for r in data["by_product"]) == kpi["net_profit"]
        assert sum(r["revenue"] for r in data["by_marketplace"]) == kpi["revenue"]
        assert sum(r["net_profit"] for r in data["by_marketplace"]) == kpi["net_profit"]

    assert_financial_invariants(tmp_path / "test_expim.db")


def test_dashboard_html_and_security_headers(tmp_path: Path):
    """Проверка отдачи дашборда и базовых заголовков безопасности."""
    with make_client(tmp_path) as client:
        resp = client.get("/")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        assert "EXPIM" in resp.text
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY"


def test_add_purchase_and_sale_cross_batch_fifo(tmp_path: Path):
    """Добавление новой закупки по другой цене и продажи, перекрывающей старую и новую партии."""
    with make_client(tmp_path) as client:
        r_purch = client.post(
            "/api/purchases",
            json={
                "purchase_date": "2026-12-08",
                "product_name": "Товар А",
                "qty": 2,
                "unit_cost": 1200.0,
            },
        )
        assert r_purch.status_code == 200

        r_sale = client.post(
            "/api/sales",
            json={
                "sale_date": "2026-12-09",
                "marketplace": "WB",
                "product_name": "Товар А",
                "qty": 2,
                "unit_price": 1600.0,
                "commission": 320.0,
                "logistics": 80.0,
                "ads": 100.0,
            },
        )
        assert r_sale.status_code == 200

        data = client.get("/api/analytics").json()
        last_sale = data["sales"][-1]
        assert last_sale["fifo_cogs"] == 2200.0
        assert len(last_sale["fifo_allocations"]) == 2
        assert last_sale["fifo_allocations"][0]["unit_cost"] == 1000.0
        assert last_sale["fifo_allocations"][1]["unit_cost"] == 1200.0
        assert data["kpi"]["net_profit"] == 2110.0
        assert data["kpi"]["stock_qty"] == 4
        assert data["kpi"]["stock_value"] == 3000.0  # 1*1200 (A) + 3*600 (Б)

    assert_financial_invariants(tmp_path / "test_expim.db")


def test_backdated_purchase_recalculates_fifo(tmp_path: Path):
    """Поступление задним числом должно пересчитать исторические аллокации FIFO и прибыль."""
    with make_client(tmp_path) as client:
        # Добавляем более раннюю и дешёвую партию Товара А (до продажи 05.12)
        r_purch = client.post(
            "/api/purchases",
            json={
                "purchase_date": "2026-11-30",
                "product_name": "Товар А",
                "qty": 1,
                "unit_cost": 500.0,
            },
        )
        assert r_purch.status_code == 200

        data = client.get("/api/analytics").json()
        # Продажа 05.12 (2 шт): 1*500 (30.11) + 1*800 (01.12) = 1300 вместо 1800
        sale_05 = data["sales"][0]
        assert sale_05["fifo_cogs"] == 1300.0
        assert [a["unit_cost"] for a in sale_05["fifo_allocations"]] == [500.0, 800.0]
        # Продажа 06.12 (1 шт): 1*1000 (03.12)
        assert data["sales"][1]["fifo_cogs"] == 1000.0
        # Общая себестоимость снизилась на 500, прибыль выросла на 500: 1610 + 500 = 2110
        assert data["kpi"]["fifo_cogs"] == 3500.0
        assert data["kpi"]["net_profit"] == 2110.0
        # Остаток Товара А: 2 шт * 1000 = 2000; Товар Б: 3 шт * 600 = 1800 -> 5 шт на 3800
        assert data["kpi"]["stock_qty"] == 5
        assert data["kpi"]["stock_value"] == 3800.0

    assert_financial_invariants(tmp_path / "test_expim.db")


def test_backdated_sale_before_first_purchase_rejected(tmp_path: Path):
    """Продажа раньше первого поступления должна быть отклонена без следов в БД."""
    with make_client(tmp_path) as client:
        resp = client.post(
            "/api/sales",
            json={
                "sale_date": "2026-11-30",
                "marketplace": "Ozon",
                "product_name": "Товар А",
                "qty": 1,
                "unit_price": 1500.0,
            },
        )
        assert resp.status_code == 400
        assert "Недостаточно остатков" in resp.json()["detail"]

    assert_financial_invariants(tmp_path / "test_expim.db")
    conn = get_connection(tmp_path / "test_expim.db")
    try:
        assert conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 3
    finally:
        conn.close()


def test_same_day_purchase_and_sale_order(tmp_path: Path):
    """Поступление и продажа одной датой корректно учитываются по FIFO."""
    with make_client(tmp_path) as client:
        assert (
            client.post(
                "/api/purchases",
                json={
                    "purchase_date": "2026-12-10",
                    "product_name": "Товар В",
                    "qty": 2,
                    "unit_cost": 400.0,
                },
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/purchases",
                json={
                    "purchase_date": "2026-12-10",
                    "product_name": "Товар В",
                    "qty": 2,
                    "unit_cost": 700.0,
                },
            ).status_code
            == 200
        )
        r_sale = client.post(
            "/api/sales",
            json={
                "sale_date": "2026-12-10",
                "marketplace": "WB",
                "product_name": "Товар В",
                "qty": 3,
                "unit_price": 1000.0,
            },
        )
        assert r_sale.status_code == 200

        data = client.get("/api/analytics").json()
        sale_v = [s for s in data["sales"] if s["product_name"] == "Товар В"][0]
        assert sale_v["fifo_cogs"] == 1500.0  # 2*400 + 1*700
        assert [a["unit_cost"] for a in sale_v["fifo_allocations"]] == [400.0, 700.0]

    assert_financial_invariants(tmp_path / "test_expim.db")


def test_multi_batch_depletion_three_batches(tmp_path: Path):
    """Одна продажа может последовательно списать остатки сразу из трёх партий FIFO."""
    with make_client(tmp_path) as client:
        for dt, qty, cost in [
            ("2026-12-01", 2, 100.0),
            ("2026-12-02", 2, 200.0),
            ("2026-12-03", 3, 300.0),
        ]:
            assert (
                client.post(
                    "/api/purchases",
                    json={"purchase_date": dt, "product_name": "Товар Три", "qty": qty, "unit_cost": cost},
                ).status_code
                == 200
            )
        r_sale = client.post(
            "/api/sales",
            json={
                "sale_date": "2026-12-05",
                "marketplace": "Ozon",
                "product_name": "Товар Три",
                "qty": 6,
                "unit_price": 500.0,
            },
        )
        assert r_sale.status_code == 200

        data = client.get("/api/analytics").json()
        s = [x for x in data["sales"] if x["product_name"] == "Товар Три"][0]
        assert len(s["fifo_allocations"]) == 3
        assert s["fifo_cogs"] == 1200.0  # 2*100 + 2*200 + 2*300
        assert s["net_profit"] == 1800.0

    assert_financial_invariants(tmp_path / "test_expim.db")


def test_sell_to_exact_zero_then_reject_extra(tmp_path: Path):
    """Продажа в точный ноль проходит, следующая попытка продать 1 шт. отклоняется."""
    with make_client(tmp_path) as client:
        r_ok = client.post(
            "/api/sales",
            json={
                "sale_date": "2026-12-09",
                "marketplace": "Ozon",
                "product_name": "Товар А",
                "qty": 1,
                "unit_price": 1600.0,
                "commission": 160.0,
                "logistics": 60.0,
                "ads": 80.0,
            },
        )
        assert r_ok.status_code == 200
        data = client.get("/api/analytics").json()
        assert data["kpi"]["net_profit"] == 1910.0
        assert data["kpi"]["stock_value"] == 1800.0

        r_fail = client.post(
            "/api/sales",
            json={
                "sale_date": "2026-12-09",
                "marketplace": "Ozon",
                "product_name": "Товар А",
                "qty": 1,
                "unit_price": 1600.0,
            },
        )
        assert r_fail.status_code == 400
        assert "Недостаточно остатков" in r_fail.json()["detail"]

    assert_financial_invariants(tmp_path / "test_expim.db")


def test_prevent_overselling_and_atomic_rollback(tmp_path: Path):
    """Отказ при продаже сверх остатка полностью откатывает продажу и расходы."""
    with make_client(tmp_path) as client:
        r_sale = client.post(
            "/api/sales",
            json={
                "sale_date": "2026-12-09",
                "marketplace": "Ozon",
                "product_name": "Товар А",
                "qty": 5,
                "unit_price": 1500.0,
                "commission": 100.0,
                "logistics": 50.0,
                "ads": 0.0,
            },
        )
        assert r_sale.status_code == 400
        assert "Недостаточно остатков" in r_sale.json()["detail"]

    conn = get_connection(tmp_path / "test_expim.db")
    try:
        assert conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 3
    finally:
        conn.close()
    assert_financial_invariants(tmp_path / "test_expim.db")


def test_oversell_new_product_rolls_back_product_and_listings(tmp_path: Path):
    """При попытке продать несуществующий товар не остаются сироты в products и marketplace_listings."""
    with make_client(tmp_path) as client:
        r = client.post(
            "/api/sales",
            json={
                "sale_date": "2026-12-09",
                "marketplace": "WB",
                "product_name": "Фантомный Товар",
                "qty": 1,
                "unit_price": 500.0,
            },
        )
        assert r.status_code == 400

    conn = get_connection(tmp_path / "test_expim.db")
    try:
        assert conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM marketplace_listings").fetchone()[0] == 4
        assert conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 3
    finally:
        conn.close()


def test_period_filter_keeps_current_stock(tmp_path: Path):
    """Фильтрация по периоду меняет продажи и прибыль, но не искажает текущий складской остаток."""
    with make_client(tmp_path) as client:
        data = client.get("/api/analytics?date_from=2026-12-06&date_to=2026-12-07").json()
        assert data["kpi"]["revenue"] == 3900.0
        assert data["kpi"]["fifo_cogs"] == 2200.0
        assert data["kpi"]["marketplace_expenses"] == 740.0
        assert data["kpi"]["net_profit"] == 960.0
        assert data["kpi"]["stock_qty"] == 4
        assert data["kpi"]["stock_value"] == 2800.0


def test_period_filter_single_bound_and_empty_range(tmp_path: Path):
    """Одиночные границы date_from/date_to и пустой период без деления на ноль."""
    with make_client(tmp_path) as client:
        from_only = client.get("/api/analytics?date_from=2026-12-07").json()
        assert from_only["kpi"]["revenue"] == 2400.0

        to_only = client.get("/api/analytics?date_to=2026-12-05").json()
        assert to_only["kpi"]["revenue"] == 3000.0

        empty = client.get("/api/analytics?date_from=2027-01-01&date_to=2027-01-31").json()
        assert empty["kpi"]["revenue"] == 0.0
        assert empty["kpi"]["net_profit"] == 0.0
        assert empty["kpi"]["margin_pct"] == 0.0
        assert empty["sales"] == []
        assert empty["kpi"]["stock_value"] == 2800.0


def test_period_filter_inverted_and_invalid_dates(tmp_path: Path):
    """Инвертированный период возвращает 400, невалидные даты — 422."""
    with make_client(tmp_path) as client:
        r_inv = client.get("/api/analytics?date_from=2026-12-07&date_to=2026-12-06")
        assert r_inv.status_code == 400
        assert client.get("/api/analytics?date_from=not-a-date").status_code == 422
        assert client.get("/api/analytics?date_to=2026-13-45").status_code == 422


def test_fan_out_protection_multiple_expenses_and_listings(tmp_path: Path):
    """Несколько строк в expenses и несколько листингов в marketplace_listings не дублируют продажи."""
    with make_client(tmp_path) as client:
        conn = get_connection(tmp_path / "test_expim.db")
        try:
            conn.execute(
                "INSERT INTO expenses (sale_id, commission, logistics, ads) VALUES (1, 10, 5, 0)"
            )
            conn.execute(
                "INSERT INTO marketplace_listings (product_id, marketplace, external_sku) VALUES (1, 'Ozon', 'OZ-0001-ALT')"
            )
            conn.commit()
        finally:
            conn.close()

        data = client.get("/api/analytics").json()
        assert len(data["sales"]) == 3
        assert data["kpi"]["revenue"] == 6900.0
        assert data["kpi"]["fifo_cogs"] == 4000.0
        assert data["kpi"]["marketplace_expenses"] == 1305.0
        assert data["kpi"]["net_profit"] == 1595.0
        assert sum(r["revenue"] for r in data["by_product"]) == data["kpi"]["revenue"]
        assert sum(r["net_profit"] for r in data["by_product"]) == data["kpi"]["net_profit"]
        assert sum(r["revenue"] for r in data["by_marketplace"]) == data["kpi"]["revenue"]
        assert sum(r["net_profit"] for r in data["by_marketplace"]) == data["kpi"]["net_profit"]


def test_rounding_consistency_between_kpi_and_sql_report(tmp_path: Path):
    """Себестоимость и прибыль KPI строго совпадают с SQL-отчётом на дробных значениях."""
    db_file = tmp_path / "round_test.db"
    conn = get_connection(db_file)
    try:
        init_schema(conn)
        conn.execute("INSERT INTO products (name, sku_internal) VALUES ('T', 'SKU-001')")
        for dt in ("2026-12-01", "2026-12-02", "2026-12-03"):
            conn.execute(
                "INSERT INTO purchase_batches (purchase_date, product_id, qty_initial, qty_remaining, unit_cost) VALUES (?, 1, 1, 1, 10.004)",
                (dt,),
            )
        conn.execute(
            "INSERT INTO sales (sale_date, marketplace, product_id, qty, unit_price) VALUES ('2026-12-05', 'Ozon', 1, 3, 20.00)"
        )
        conn.execute("INSERT INTO expenses (sale_id, commission, logistics, ads) VALUES (1, 0, 0, 0)")
        recalculate_fifo(conn)
        conn.commit()

        payload = build_analytics_payload(conn)
        assert payload["kpi"]["fifo_cogs"] == 30.01
        assert payload["by_product"][0]["fifo_cogs"] == 30.01
        assert payload["by_marketplace"][0]["fifo_cogs"] == 30.01
        assert payload["sales"][0]["fifo_cogs"] == 30.01
        assert payload["kpi"]["net_profit"] == 29.99
        assert payload["by_product"][0]["net_profit"] == 29.99
    finally:
        conn.close()


def test_decimal_precision_without_float_drift(tmp_path: Path):
    """Сложение дробных сумм (0.1 + 0.2) не даёт артефактов float."""
    with make_client(tmp_path) as client:
        assert (
            client.post(
                "/api/purchases",
                json={"purchase_date": "2026-12-01", "product_name": "Мелочь", "qty": 1, "unit_cost": 0.1},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/sales",
                json={
                    "sale_date": "2026-12-02",
                    "marketplace": "Ozon",
                    "product_name": "Мелочь",
                    "qty": 1,
                    "unit_price": 0.3,
                    "commission": 0.1,
                    "logistics": 0.05,
                    "ads": 0.05,
                },
            ).status_code
            == 200
        )
        data = client.get("/api/analytics").json()
        s = [x for x in data["sales"] if x["product_name"] == "Мелочь"][0]
        assert s["fifo_cogs"] == 0.1
        assert s["total_expenses"] == 0.2
        assert s["net_profit"] == 0.0
        assert s["margin_pct"] == 0.0


def test_sqlite_constraints_check_and_unique(tmp_path: Path):
    """CHECK- и UNIQUE-ограничения SQLite защищают целостность партий, аллокаций и справочников."""
    with make_client(tmp_path):
        conn = get_connection(tmp_path / "test_expim.db")
        try:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("UPDATE purchase_batches SET qty_remaining = 999 WHERE id = 1")
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO sale_fifo_allocations (sale_id, batch_id, qty_allocated, unit_cost) VALUES (1, 1, 1, 800.0)"
                )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO products (name, sku_internal) VALUES ('   ', 'SKU-999')")
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO purchase_batches (purchase_date, product_id, qty_initial, qty_remaining, unit_cost) VALUES ('bad-date', 1, 1, 1, 10)"
                )
        finally:
            conn.close()


def test_sqlite_on_delete_restrict_protects_history(tmp_path: Path):
    """ON DELETE RESTRICT запрещает удаление партий, продаж и товаров с историей."""
    with make_client(tmp_path):
        conn = get_connection(tmp_path / "test_expim.db")
        try:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM purchase_batches WHERE id = 1")
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM sales WHERE id = 1")
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM products WHERE id = 1")
        finally:
            conn.close()


def test_sqlite_indexes_and_wal_mode(tmp_path: Path):
    """Проверка включения WAL и наличия всех индексов по датам и внешним ключам."""
    with make_client(tmp_path):
        conn = get_connection(tmp_path / "test_expim.db")
        try:
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            assert journal_mode.lower() == "wal"

            indexes = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE 'idx_%'"
                ).fetchall()
            }
            expected = {
                "idx_marketplace_listings_prod_mp",
                "idx_purchase_batches_prod_date",
                "idx_sales_date_mp_prod",
                "idx_sales_prod",
                "idx_allocations_sale",
                "idx_allocations_batch",
                "idx_expenses_sale",
            }
            assert expected.issubset(indexes)
        finally:
            conn.close()


def test_unique_sku_internal_after_product_deletion(tmp_path: Path):
    """Удаление неиспользуемого товара не вызывает коллизию SKU при создании следующего."""
    conn = get_connection(tmp_path / "sku_test.db")
    try:
        init_schema(conn)
        p1 = get_or_create_product(conn, "A")
        p2 = get_or_create_product(conn, "B")
        assert p1 != p2
        conn.execute("DELETE FROM marketplace_listings WHERE product_id = ?", (p1,))
        conn.execute("DELETE FROM products WHERE id = ?", (p1,))
        p3 = get_or_create_product(conn, "C")
        conn.commit()
        skus = [r[0] for r in conn.execute("SELECT sku_internal FROM products ORDER BY id").fetchall()]
        assert len(skus) == len(set(skus)) == 2
        assert p3 > p2
    finally:
        conn.close()


@pytest.mark.parametrize(
    "payload",
    [
        {"purchase_date": "2026-13-45", "product_name": "X", "qty": 1, "unit_cost": 10},
        {"purchase_date": "2026-02-30", "product_name": "X", "qty": 1, "unit_cost": 10},
        {"purchase_date": "2026-12-01", "product_name": "   ", "qty": 1, "unit_cost": 10},
        {"purchase_date": "2026-12-01", "product_name": "X", "qty": 0, "unit_cost": 10},
        {"purchase_date": "2026-12-01", "product_name": "X", "qty": -2, "unit_cost": 10},
        {"purchase_date": "2026-12-01", "product_name": "X", "qty": True, "unit_cost": 10},
        {"purchase_date": "2026-12-01", "product_name": "X", "qty": 1, "unit_cost": -1},
        {"purchase_date": "2026-12-01", "product_name": "X" * 121, "qty": 1, "unit_cost": 10},
    ],
)
def test_validation_rejects_invalid_purchase_payloads(tmp_path: Path, payload: dict):
    """Невалидные данные поступления отклоняются с кодом 422."""
    with make_client(tmp_path) as client:
        resp = client.post("/api/purchases", json=payload)
        assert resp.status_code == 422


def test_validation_rejects_infinity_in_purchase_and_sale(tmp_path: Path):
    """Строковые/JSON Infinity отклоняются с кодом 422."""
    with make_client(tmp_path) as client:
        r_p = client.post(
            "/api/purchases",
            content='{"purchase_date":"2026-12-01","product_name":"X","qty":1,"unit_cost":Infinity}',
            headers={"Content-Type": "application/json"},
        )
        assert r_p.status_code == 422

        r_s = client.post(
            "/api/sales",
            content='{"sale_date":"2026-12-01","marketplace":"Ozon","product_name":"X","qty":1,"unit_price":NaN}',
            headers={"Content-Type": "application/json"},
        )
        assert r_s.status_code == 422


@pytest.mark.parametrize(
    "payload",
    [
        {"sale_date": "2026-12-01", "marketplace": "Avito", "product_name": "X", "qty": 1, "unit_price": 10},
        {"sale_date": "2026-12-01", "marketplace": "<script>alert(1)</script>", "product_name": "X", "qty": 1, "unit_price": 10},
        {"sale_date": "2026-12-01", "marketplace": "   ", "product_name": "X", "qty": 1, "unit_price": 10},
        {"sale_date": "2026-02-30", "marketplace": "Ozon", "product_name": "X", "qty": 1, "unit_price": 10},
        {"sale_date": "2026-12-01", "marketplace": "WB", "product_name": "   ", "qty": 1, "unit_price": 10},
        {"sale_date": "2026-12-01", "marketplace": "WB", "product_name": "X", "qty": 1, "unit_price": 10, "commission": -1},
        {"sale_date": "2026-12-01", "marketplace": "WB", "product_name": "X", "qty": 1, "unit_price": 10, "logistics": -5},
        {"sale_date": "2026-12-01", "marketplace": "WB", "product_name": "X", "qty": 1, "unit_price": 10, "ads": -2},
        {"sale_date": "2026-12-01", "marketplace": "WB", "product_name": "X", "qty": 1, "unit_price": True},
    ],
)
def test_validation_rejects_invalid_sale_payloads(tmp_path: Path, payload: dict):
    """Невалидные данные продажи отклоняются с кодом 422."""
    with make_client(tmp_path) as client:
        resp = client.post("/api/sales", json=payload)
        assert resp.status_code == 422


def test_whitespace_trimming_normalizes_product_and_marketplace(tmp_path: Path):
    """Лидирующие и замыкающие пробелы обрезаются при валидации."""
    with make_client(tmp_path) as client:
        r_p = client.post(
            "/api/purchases",
            json={"purchase_date": "2026-12-08", "product_name": "  Товар А  ", "qty": 1, "unit_cost": 1000.0},
        )
        assert r_p.status_code == 200
        r_s = client.post(
            "/api/sales",
            json={
                "sale_date": "2026-12-09",
                "marketplace": "  Ozon  ",
                "product_name": "  Товар А  ",
                "qty": 1,
                "unit_price": 1500.0,
            },
        )
        assert r_s.status_code == 200
        data = client.get("/api/analytics").json()
        assert data["products_catalog"] == ["Товар А", "Товар Б"]


def test_reset_endpoint_restores_seed_data_and_sequences(tmp_path: Path):
    """POST /api/reset атомарно возвращает эталонные данные ТЗ и сбрасывает autoincrement."""
    with make_client(tmp_path) as client:
        client.post(
            "/api/purchases",
            json={"purchase_date": "2026-12-08", "product_name": "Лишний Товар", "qty": 5, "unit_cost": 100.0},
        )
        assert len(client.get("/api/analytics").json()["products_catalog"]) == 3

        r_reset = client.post("/api/reset")
        assert r_reset.status_code == 200

        data = client.get("/api/analytics").json()
        assert data["kpi"]["revenue"] == 6900.0
        assert data["kpi"]["fifo_cogs"] == 4000.0
        assert data["kpi"]["marketplace_expenses"] == 1290.0
        assert data["kpi"]["net_profit"] == 1610.0
        assert data["kpi"]["stock_value"] == 2800.0
        assert data["products_catalog"] == ["Товар А", "Товар Б"]

    conn = get_connection(tmp_path / "test_expim.db")
    try:
        ids = [r[0] for r in conn.execute("SELECT id FROM products ORDER BY id").fetchall()]
        assert ids == [1, 2]
        skus = [r[0] for r in conn.execute("SELECT sku_internal FROM products ORDER BY id").fetchall()]
        assert skus == ["SKU-001", "SKU-002"]
    finally:
        conn.close()
    assert_financial_invariants(tmp_path / "test_expim.db")


def test_xss_protection_in_template_and_api(tmp_path: Path):
    """Проверка экранирования динамических полей в templates/index.html и защиты API."""
    html = (TEMPLATES_DIR / "index.html").read_text(encoding="utf-8")
    assert "function escapeHtml(" in html
    assert "function formatErrorDetail(" in html
    # Все подстановки пользовательских строковых полей в innerHTML должны идти через escapeHtml(...)
    unsafe_patterns = [
        r"\$\{topProd\.product_name\}",
        r"\$\{topExpMp\.marketplace\}",
        r"\$\{r\.product_name\}",
        r"\$\{r\.marketplace\}",
        r"\$\{s\.product_name\}",
        r"\$\{s\.marketplace\}",
        r"\$\{s\.external_sku",
        r"\$\{p\.product_name\}",
        r"\$\{b\.product_name\}",
        r'<option value="\$\{name\}"',
    ]
    for pattern in unsafe_patterns:
        assert re.search(pattern, html) is None, f"Найдена неэкранированная подстановка: {pattern}"

    # В API XSS-строка в marketplace отклоняется, а в product_name возвращается как обычный JSON-текст
    with make_client(tmp_path) as client:
        assert (
            client.post(
                "/api/sales",
                json={
                    "sale_date": "2026-12-09",
                    "marketplace": "<img src=x onerror=alert(1)>",
                    "product_name": "Товар А",
                    "qty": 1,
                    "unit_price": 1500.0,
                },
            ).status_code
            == 422
        )
        xss_name = '<img src=x onerror=alert(1)>'
        r = client.post(
            "/api/purchases",
            json={"purchase_date": "2026-12-09", "product_name": xss_name, "qty": 1, "unit_cost": 100.0},
        )
        assert r.status_code == 200
        assert xss_name in client.get("/api/analytics").json()["products_catalog"]
