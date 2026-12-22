# Задание №1. Архитектура системы и структура базы данных

## 1. Архитектурная схема системы

Система строится по модульному слоистому принципу вокруг единого ядра данных (Single Source of Truth), чтобы новые направления (автозакупки, склад, AI-ассистенты) подключались через API и события без переработки фундамента:

```mermaid
flowchart TD
    subgraph External["Внешние источники данных"]
        OZ["Ozon Seller API"]
        WB["Wildberries API"]
        ERP["Ручной ввод / 1С / Поставщики"]
    end

    subgraph Ingestion["Слой интеграции и нормализации"]
        ADP["Адаптеры площадок (Ozon / WB Connectors)"]
        INBOX["Inbox / Staging (raw_marketplace_events, идемпотентность)"]
        NORM["Нормализатор и маппинг SKU"]
    end

    subgraph Core["Единое финансово-товарное ядро (PostgreSQL / SQLite)"]
        CAT["Каталог и маппинг (products, marketplace_listings)"]
        BATCH["Партионный склад (purchase_batches)"]
        SALES["Продажи и возвраты (sales, returns)"]
        FIFO["FIFO-движок и аллокации (sale_fifo_allocations)"]
        EXP["Финансовый журнал и корректировки (expenses, adjustments)"]
    end

    subgraph Analytics["Аналитический слой и расширения"]
        MART["Аналитические витрины и SQL-отчёты"]
        UI["Веб-интерфейс управленческой аналитики"]
        AI["AI-ассистенты и агенты (SQL / API Read-Only)"]
        AUTO["Модуль автозакупок и прогнозирования"]
    end

    OZ --> ADP
    WB --> ADP
    ERP --> NORM
    ADP --> INBOX --> NORM
    NORM --> CAT
    NORM --> BATCH
    NORM --> SALES
    NORM --> EXP
    BATCH --> FIFO
    SALES --> FIFO
    CAT & FIFO & EXP --> MART
    MART --> UI
    MART --> AI
    MART --> AUTO
```

---

## 2. Основные сущности и структура БД (SQL DDL)

* **`products`** — единый внутренний справочник товаров компании (эталонный артикул `sku_internal`).
* **`marketplace_listings`** — связка внутреннего товара с разными внешними идентификаторами на площадках (`Ozon SKU / Offer ID`, `WB nmID / Barcode`). Решает задачу продажи одного товара под разными ID на разных маркетплейсах.
* **`purchase_batches`** — партии закупок. Каждый приход формирует отдельную партию со своей датой, количеством (`qty_initial`), текущим остатком (`qty_remaining`) и закупочной ценой (`unit_cost`).
* **`sales` и `sale_fifo_allocations`** — факты продаж и таблица списаний по методу FIFO. Одна продажа может закрываться из нескольких партий закупки (например, 1 шт. из партии по 800 ₽ и 1 шт. из партии по 1000 ₽), что фиксируется построчно в `sale_fifo_allocations` для полной прозрачности себестоимости.
* **`returns`** — возвраты покупателей с привязкой к исходной продаже для корректного восстановления остатка партии и сторнирования выручки/себестоимости.
* **`expenses`** — постатейные расходы и удержания маркетплейсов (комиссия, логистика, реклама, хранение) с привязкой к операции или периоду/товару.
* **`raw_marketplace_events`** — журнал сырых входящих событий от API площадок с уникальным ключом `(marketplace, external_event_id, payload_hash)` для идемпотентности и безопасного пересчёта изменений задним числом.

```sql
CREATE TABLE products (
    id              BIGSERIAL PRIMARY KEY,
    sku_internal    VARCHAR(64) NOT NULL UNIQUE,
    name            VARCHAR(255) NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE marketplace_listings (
    id              BIGSERIAL PRIMARY KEY,
    product_id      BIGINT NOT NULL REFERENCES products(id),
    marketplace     VARCHAR(32) NOT NULL, -- 'Ozon', 'WB'
    external_sku    VARCHAR(128) NOT NULL,
    barcode         VARCHAR(64),
    UNIQUE (marketplace, external_sku)
);

CREATE TABLE purchase_batches (
    id              BIGSERIAL PRIMARY KEY,
    purchase_date   DATE NOT NULL,
    product_id      BIGINT NOT NULL REFERENCES products(id),
    qty_initial     INTEGER NOT NULL CHECK (qty_initial > 0),
    qty_remaining   INTEGER NOT NULL CHECK (qty_remaining >= 0),
    unit_cost       NUMERIC(12, 2) NOT NULL CHECK (unit_cost >= 0),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE sales (
    id              BIGSERIAL PRIMARY KEY,
    external_id     VARCHAR(128),
    sale_date       DATE NOT NULL,
    marketplace     VARCHAR(32) NOT NULL,
    product_id      BIGINT NOT NULL REFERENCES products(id),
    qty             INTEGER NOT NULL CHECK (qty > 0),
    unit_price      NUMERIC(12, 2) NOT NULL CHECK (unit_price >= 0),
    status          VARCHAR(32) NOT NULL DEFAULT 'completed',
    UNIQUE (marketplace, external_id)
);

CREATE TABLE sale_fifo_allocations (
    id              BIGSERIAL PRIMARY KEY,
    sale_id         BIGINT NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
    batch_id        BIGINT NOT NULL REFERENCES purchase_batches(id),
    qty_allocated   INTEGER NOT NULL CHECK (qty_allocated > 0),
    unit_cost       NUMERIC(12, 2) NOT NULL CHECK (unit_cost >= 0)
);

CREATE TABLE returns (
    id              BIGSERIAL PRIMARY KEY,
    sale_id         BIGINT NOT NULL REFERENCES sales(id),
    return_date     DATE NOT NULL,
    qty             INTEGER NOT NULL CHECK (qty > 0),
    restocked       BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE expenses (
    id              BIGSERIAL PRIMARY KEY,
    sale_id         BIGINT REFERENCES sales(id) ON DELETE CASCADE,
    marketplace     VARCHAR(32) NOT NULL,
    product_id      BIGINT REFERENCES products(id),
    expense_date    DATE NOT NULL,
    commission      NUMERIC(12, 2) NOT NULL DEFAULT 0,
    logistics       NUMERIC(12, 2) NOT NULL DEFAULT 0,
    ads             NUMERIC(12, 2) NOT NULL DEFAULT 0
);

CREATE TABLE raw_marketplace_events (
    id              BIGSERIAL PRIMARY KEY,
    marketplace     VARCHAR(32) NOT NULL,
    external_id     VARCHAR(128) NOT NULL,
    event_type      VARCHAR(64) NOT NULL,
    payload         JSONB NOT NULL,
    payload_hash    VARCHAR(64) NOT NULL,
    received_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (marketplace, external_id, payload_hash)
);
```

---

## 3. Интеграция с API Ozon и Wildberries и обновления задним числом

1. **Единые адаптеры + слой нормализации:** каждый маркетплейс обслуживается изолированным коннектором (`OzonConnector`, `WBConnector`), который забирает сырые JSON-ответы и кладёт их в `raw_marketplace_events`. Далее нормализатор преобразует разные форматы в единые внутренние сущности (`sales`, `returns`, `expenses`), сопоставляя товары через `marketplace_listings`.
2. **Обработка изменений задним числом:** маркетплейсы часто уточняют комиссии, логистику или статусы выкупа через несколько дней/недель. При получении обновлённого события с тем же `external_id`, но новым `payload_hash`:
   * Финансовые корректировки фиксируются как дельта-записи или обновление версии документа без потери аудиторского следа.
   * При изменении количества или даты в историческом периоде запускается детерминированный пересчёт FIFO-цепочки с даты самого раннего затронутого документа.

---

## 4. Расширяемость системы без переработки основы

* **Отделение ядра от витрин (Core vs Data Marts):** все новые модули (прогнозирование закупок, юнит-экономика, управленческие дашборды) читают данные из стандартизированных SQL-представлений (Views / Materialized Views) и REST API, не залезая напрямую в логику расчёта FIFO.
* **Событийная шина (Outbox / Domain Events):** при проведении закупки, продажи или изменении остатка ядро публикует событие (`StockChanged`, `SaleRecorded`, `MarginDropped`). Новые модули (уведомления в Telegram, автозаказ поставщику) подписываются на эти события независимо.
* **Подключение ИИ-ассистентов и агентов:** агенты работают поверх read-only аналитического слоя (через типизированные инструменты/API и семантический слой метрик), получая уже выверенную себестоимость FIFO и маржинальность без риска исказить финансовые расчёты.
