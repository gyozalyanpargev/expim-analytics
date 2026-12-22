from pathlib import Path
from fastapi.testclient import TestClient
from app.main import create_app


def make_client(tmp_path: Path) -> TestClient:
    db_file = tmp_path / "test_expim.db"
    app = create_app(db_path=db_file)
    return TestClient(app)


def test_seed_fifo_and_financial_metrics(tmp_path: Path):
    """Проверка эталонных данных ТЗ EXPIM: выручка, FIFO-себестоимость, расходы, прибыль и остатки."""
    with make_client(tmp_path) as client:
        resp = client.get("/api/analytics")
        assert resp.status_code == 200
        data = resp.json()

        kpi = data["kpi"]
        # Выручка: (2*1500) + (1*1500) + (2*1200) = 3000 + 1500 + 2400 = 6900
        assert kpi["revenue"] == 6900.0
        # FIFO COGS:
        # Продажа 05.12 (Товар А, 2 шт): 1*800 + 1*1000 = 1800
        # Продажа 06.12 (Товар А, 1 шт): 1*1000 = 1000
        # Продажа 07.12 (Товар Б, 2 шт): 2*600 = 1200
        # Итого FIFO = 4000
        assert kpi["fifo_cogs"] == 4000.0
        # Расходы: (300+100+150) + (150+50+100) + (240+120+80) = 550 + 300 + 440 = 1290
        assert kpi["marketplace_expenses"] == 1290.0
        # Чистая прибыль: 6900 - 4000 - 1290 = 1610
        assert kpi["net_profit"] == 1610.0

        # Остатки: Товар А = 1 шт * 1000 = 1000; Товар Б = 3 шт * 600 = 1800 -> Итого 4 шт на 2800
        assert kpi["stock_qty"] == 4
        assert kpi["stock_value"] == 2800.0


def test_add_purchase_and_sale_cross_batch_fifo(tmp_path: Path):
    """Добавление новой закупки по другой цене и продажи, перекрывающей остаток старой и новой партий."""
    with make_client(tmp_path) as client:
        # Добавляем поступление Товара А: 2 шт по 1200 руб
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

        # Продаём 2 шт Товара А на WB: должно списать 1 шт из партии по 1000 и 1 шт из новой партии по 1200 -> 2200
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
        # Прибыль последней продажи: 3200 - 2200 - 500 = 500; общая прибыль: 1610 + 500 = 2110
        assert data["kpi"]["net_profit"] == 2110.0


def test_prevent_overselling_beyond_stock(tmp_path: Path):
    """Система не позволяет продать больше товара, чем числится на остатке на дату продажи."""
    with make_client(tmp_path) as client:
        r_sale = client.post(
            "/api/sales",
            json={
                "sale_date": "2026-12-09",
                "marketplace": "Ozon",
                "product_name": "Товар А",
                "qty": 5,  # доступно только 1 шт
                "unit_price": 1500.0,
                "commission": 100.0,
                "logistics": 50.0,
                "ads": 0.0,
            },
        )
        assert r_sale.status_code == 400
        assert "Недостаточно остатков" in r_sale.json()["detail"]


def test_period_filter(tmp_path: Path):
    """Проверка фильтрации показателей за выбранный диапазон дат."""
    with make_client(tmp_path) as client:
        data = client.get("/api/analytics?date_from=2026-12-06&date_to=2026-12-07").json()
        assert data["kpi"]["revenue"] == 3900.0  # 1500 (WB) + 2400 (Ozon)
        assert data["kpi"]["fifo_cogs"] == 2200.0  # 1000 + 1200
        assert data["kpi"]["marketplace_expenses"] == 740.0  # 300 + 440
        assert data["kpi"]["net_profit"] == 960.0
