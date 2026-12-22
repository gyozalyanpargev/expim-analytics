-- Управленческий финансовый отчёт в разрезе товаров и маркетплейсов
-- Использует данные продаж, партионных списаний FIFO и операционных расходов
WITH fifo_cogs AS (
    SELECT
        sale_id,
        SUM(qty_allocated * unit_cost) AS cogs_amount
    FROM sale_fifo_allocations
    GROUP BY sale_id
),
sale_expenses AS (
    SELECT
        sale_id,
        SUM(commission) AS commission_amount,
        SUM(logistics) AS logistics_amount,
        SUM(ads) AS ads_amount,
        SUM(commission + logistics + ads) AS total_expenses
    FROM expenses
    GROUP BY sale_id
)
SELECT
    p.name AS product_name,
    s.marketplace,
    COUNT(DISTINCT s.id) AS orders_count,
    SUM(s.qty) AS sold_qty,
    ROUND(SUM(s.qty * s.unit_price), 2) AS revenue,
    ROUND(COALESCE(SUM(fc.cogs_amount), 0), 2) AS fifo_cogs,
    ROUND(COALESCE(SUM(se.commission_amount), 0), 2) AS commission,
    ROUND(COALESCE(SUM(se.logistics_amount), 0), 2) AS logistics,
    ROUND(COALESCE(SUM(se.ads_amount), 0), 2) AS ads,
    ROUND(COALESCE(SUM(se.total_expenses), 0), 2) AS marketplace_expenses,
    ROUND(
        SUM(s.qty * s.unit_price)
        - COALESCE(SUM(fc.cogs_amount), 0)
        - COALESCE(SUM(se.total_expenses), 0),
        2
    ) AS net_profit,
    ROUND(
        CASE
            WHEN SUM(s.qty * s.unit_price) > 0 THEN
                (
                    SUM(s.qty * s.unit_price)
                    - COALESCE(SUM(fc.cogs_amount), 0)
                    - COALESCE(SUM(se.total_expenses), 0)
                ) * 100.0 / SUM(s.qty * s.unit_price)
            ELSE 0
        END,
        2
    ) AS margin_pct
FROM sales s
JOIN products p ON p.id = s.product_id
LEFT JOIN fifo_cogs fc ON fc.sale_id = s.id
LEFT JOIN sale_expenses se ON se.sale_id = s.id
WHERE (:date_from IS NULL OR s.sale_date >= :date_from)
  AND (:date_to IS NULL OR s.sale_date <= :date_to)
GROUP BY p.name, s.marketplace
ORDER BY net_profit DESC, product_name ASC;
