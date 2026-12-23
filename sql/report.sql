-- Отчёт "прибыль по площадке и товару" с FIFO-себестоимостью на чистом SQL (SQLite >= 3.25, оконные функции).
-- Параметры: :date_from, :date_to (ISO-даты, включительно). Суммы в копейках.
--
-- Идея: поступления и продажи каждого товара выстраиваются на числовой оси нарастающим итогом.
-- Партия поступления занимает отрезок [cum_start, cum_end), продажа — свой отрезок.
-- Пересечение отрезка продажи с отрезком партии = сколько штук продажа взяла из этой партии (FIFO).
-- Кумулятивы считаются по ВСЕЙ истории, фильтр по периоду применяется только к итоговым продажам.
-- Ограничение: запрос не учитывает дату поступления относительно даты продажи (продажа "раньше" прихода);
-- такие случаи ловит движок на Python (app.py), он же является источником истины для UI.

WITH p AS (
    SELECT id, product_id, qty, unit_cost,
           SUM(qty) OVER (PARTITION BY product_id ORDER BY date, id) AS cum_end
    FROM purchases
),
p2 AS (SELECT *, cum_end - qty AS cum_start FROM p),
s AS (
    SELECT id, product_id, date, channel, qty, unit_price,
           SUM(qty) OVER (PARTITION BY product_id ORDER BY date, id) AS cum_end
    FROM sales
),
s2 AS (SELECT *, cum_end - qty AS cum_start FROM s),
alloc AS (                                   -- FIFO-распределение: продажа <- партия
    SELECT s2.id AS sale_id,
           MAX(0, MIN(s2.cum_end, p2.cum_end) - MAX(s2.cum_start, p2.cum_start)) AS q,
           p2.unit_cost
    FROM s2 JOIN p2 ON p2.product_id = s2.product_id
),
cogs AS (SELECT sale_id, SUM(q * unit_cost) AS cogs FROM alloc GROUP BY sale_id)
SELECT s2.channel,
       pr.name                                                   AS product,
       SUM(s2.qty)                                               AS units,
       SUM(s2.qty * s2.unit_price)                               AS revenue,
       SUM(COALESCE(c.cogs, 0))                                  AS cogs,
       SUM(COALESCE(e.commission + e.logistics + e.ads, 0))      AS expenses,
       SUM(s2.qty * s2.unit_price) - SUM(COALESCE(c.cogs, 0))
         - SUM(COALESCE(e.commission + e.logistics + e.ads, 0))  AS profit,
       ROUND(100.0 * (SUM(s2.qty * s2.unit_price) - SUM(COALESCE(c.cogs, 0))
         - SUM(COALESCE(e.commission + e.logistics + e.ads, 0))) / SUM(s2.qty * s2.unit_price), 1) AS margin_pct
FROM s2
JOIN products pr ON pr.id = s2.product_id
LEFT JOIN cogs c ON c.sale_id = s2.id
LEFT JOIN sale_expenses e ON e.sale_id = s2.id
WHERE s2.date BETWEEN :date_from AND :date_to
GROUP BY s2.channel, pr.name
ORDER BY profit DESC;
