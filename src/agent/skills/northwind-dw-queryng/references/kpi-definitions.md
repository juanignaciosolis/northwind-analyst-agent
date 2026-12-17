# KPIs Northwind DW (PostgreSQL)

Para ejemplos SQL multi-CTE ver `references/kpi-sql-examples.md`. En `GROUP BY` poné primero dimensiones no temporales y al final las temporales respetando jerarquía.

1. **Facturación neta:** `ROUND(SUM(s.SalesAmount)::numeric, 2)`
2. **Facturación bruta:** `ROUND(SUM(s.UnitPrice * s.Quantity)::numeric, 2)`
3. **Unidades vendidas:** `SUM(s.Quantity)`
4. **Descuento ponderado %:** `ROUND((SUM(s.UnitPrice * s.Quantity * s.Discount) * 100.0 / NULLIF(SUM(s.UnitPrice * s.Quantity), 0))::numeric, 2)`
5. **Participación ventas %:** `ROUND((SUM(s.SalesAmount) * 100.0 / NULLIF(SUM(SUM(s.SalesAmount)) OVER (), 0))::numeric, 2)`
6. **Crecimiento ventas %:** `ROUND(((fn - LAG(fn) OVER (ORDER BY periodo)) * 100.0 / NULLIF(LAG(fn) OVER (ORDER BY periodo), 0))::numeric, 2)` (requiere orden cronológico).
7. **Ticket promedio/orden:** `ROUND((SUM(s.SalesAmount) / NULLIF(COUNT(DISTINCT s.OrderNo), 0))::numeric, 2)` *(no cruzar con product/category)*.
8. **Unidades/orden:** `ROUND((SUM(s.Quantity)::numeric / NULLIF(COUNT(DISTINCT s.OrderNo), 0)), 2)` *(no cruzar con product/category)*.
9. **Ingreso promedio/cliente:** `ROUND((SUM(s.SalesAmount) / NULLIF(COUNT(DISTINCT s.CustomerKey), 0))::numeric, 2)`
10. **Frecuencia compra/cliente:** `ROUND((COUNT(DISTINCT s.OrderNo)::numeric / NULLIF(COUNT(DISTINCT s.CustomerKey), 0)), 2)` *(no cruzar con product/category)*.
11. **Tasa de recompra %:** CTE `ordenes_cliente` por `CustomerKey` -> `ROUND((COUNT(CASE WHEN ordenes_cliente > 1 THEN 1 END) * 100.0 / NULLIF(COUNT(*), 0))::numeric, 2)` *(no cruzar con product/category/OrderNo)*.
12. **Ventas discontinuados %:** `ROUND((SUM(CASE WHEN p.Discontinued = '1' THEN s.SalesAmount ELSE 0 END) * 100.0 / NULLIF(SUM(s.SalesAmount), 0))::numeric, 2)`
13. **Ventas c/1.000 hab.:** `ROUND(((SUM(s.SalesAmount) * 1000.0) / NULLIF(MAX(co.Population), 0))::numeric, 2)` *(solo country/continent/date; excluir Population NULL)*.
14. **ABC / Pareto:** CTE `fn` por entidad -> `ROUND((SUM(fn) OVER (ORDER BY fn DESC ROWS UNBOUNDED PRECEDING) * 100.0 / NULLIF(SUM(fn) OVER (), 0))::numeric, 2)` (A<=80%, B<=95%, C>95%).
15. **Flete total:** CTE deduplicada por `OrderNo` (`MAX(Freight)`) -> `ROUND(SUM(o.freight)::numeric, 2)` *(no cruzar con product/category/supplier)*.
16. **Lead time despacho (días):** CTE por `OrderNo` (`ship_date IS NOT NULL`) -> `ROUND(AVG((ship_date - order_date))::numeric, 2)` *(no cruzar con product/category/supplier)*.
17. **Entregas a tiempo %:** `ROUND((COUNT(DISTINCT CASE WHEN d_ship.Date <= d_due.Date THEN s.OrderNo END) * 100.0 / NULLIF(COUNT(DISTINCT CASE WHEN d_ship.Date IS NOT NULL THEN s.OrderNo END), 0))::numeric, 2)` *(no cruzar con product/category/supplier)*.
18. **Ventas acumuladas:** OBLIGATORIO pre-agregar en CTE por dimensión + `(year, monthnumber)` y luego aplicar ventana: `SUM(ventas_mes) OVER (PARTITION BY <dim> ORDER BY year, monthnumber ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)`. Nunca usar solo `SUM(s.SalesAmount)` sin `OVER` ni ordenar por texto.
19. **Ventas interperíodos:** CTE ordenada -> dif `v - LAG(v, n) OVER (...)` o `%` con `NULLIF(LAG(...), 0)` (`n=1` período previo, `n=12` interanual).
20. **Ventas acumuladas interperíodo (YTD):** `SUM(ventas_mes) OVER (PARTITION BY <dim>, year ORDER BY monthnumber ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)` + `LAG(acum, 12) OVER (PARTITION BY <dim> ORDER BY year, monthnumber)`.
21. **Variación %:** `ROUND(((actual - base) * 100.0 / NULLIF(base, 0))::numeric, 2)` *(no promediar porcentajes)*.
22. **Días promedio de atraso:** CTE deduplicada por `OrderNo` con `d_ship.Date IS NOT NULL` -> `ROUND(AVG(d_ship.Date - d_due.Date)::numeric, 2)` *(usar `GREATEST(0, d_ship.Date - d_due.Date)` solo si piden explícitamente atrasos positivos; no cruzar con product/category/supplier)*.