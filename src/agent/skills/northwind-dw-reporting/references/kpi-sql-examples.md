# Ejemplos de Consultas SQL Complejas — Northwind DW (PostgreSQL)

## 1. Rotación de Artículos con Mínimo 6 Meses de Ventas

Calcula la velocidad mensual de salida en unidades y en órdenes únicas por producto, descartando artículos con menos de 6 meses distintos de historial comercial.

```sql
WITH rotacion_base AS (
    SELECT
        p.ProductKey,
        p.ProductName AS producto,
        c.CategoryName AS categoria,
        COUNT(DISTINCT (d_ord.Year * 100 + d_ord.MonthNumber)) AS meses_con_ventas,
        COUNT(DISTINCT s.OrderNo) AS ordenes_unicas,
        SUM(s.Quantity) AS unidades_totales,
        ROUND(SUM(s.SalesAmount)::numeric, 2) AS facturacion_neta
    FROM sales s
    JOIN product p ON s.ProductKey = p.ProductKey
    JOIN category c ON p.CategoryKey = c.CategoryKey
    JOIN date d_ord ON s.OrderDateKey = d_ord.DateKey
    GROUP BY p.ProductKey, p.ProductName, c.CategoryName
    HAVING COUNT(DISTINCT (d_ord.Year * 100 + d_ord.MonthNumber)) >= 6
)
SELECT
    producto,
    categoria,
    meses_con_ventas,
    ordenes_unicas,
    unidades_totales,
    facturacion_neta,
    ROUND((unidades_totales::numeric / meses_con_ventas), 2) AS rotacion_unidades_mes,
    ROUND((ordenes_unicas::numeric / meses_con_ventas), 2) AS rotacion_ordenes_mes
FROM rotacion_base
ORDER BY rotacion_unidades_mes DESC;
```

---

## 2. Logística: Flete Deduplicado, Lead Time y Entregas a Tiempo por Transportista

Deduplica `Freight` a nivel de `OrderNo` antes de agregar y cruza tres roles de la dimensión `date` (`d_ord`, `d_due`, `d_ship`).

```sql
WITH ordenes_logisticas AS (
    SELECT
        s.OrderNo,
        sh.CompanyName AS transportista,
        MAX(s.Freight) AS freight,
        MIN(d_ord.Date) AS order_date,
        MIN(d_due.Date) AS due_date,
        MIN(d_ship.Date) AS ship_date
    FROM sales s
    JOIN shipper sh ON s.ShipperKey = sh.ShipperKey
    JOIN date d_ord ON s.OrderDateKey = d_ord.DateKey
    JOIN date d_due ON s.DueDateKey = d_due.DateKey
    LEFT JOIN date d_ship ON s.ShippedDateKey = d_ship.DateKey
    GROUP BY s.OrderNo, sh.CompanyName
)
SELECT
    transportista,
    COUNT(OrderNo) AS total_ordenes,
    ROUND(SUM(freight)::numeric, 2) AS flete_total,
    ROUND(AVG((ship_date - order_date)) FILTER (WHERE ship_date IS NOT NULL)::numeric, 2) AS lead_time_despacho_dias,
    ROUND(
        (COUNT(CASE WHEN ship_date IS NOT NULL AND ship_date <= due_date THEN 1 END) * 100.0
        / NULLIF(COUNT(CASE WHEN ship_date IS NOT NULL THEN 1 END), 0))::numeric,
        2
    ) AS entregas_a_tiempo_pct
FROM ordenes_logisticas
GROUP BY transportista
ORDER BY flete_total DESC;
```

---

## 3. Clasificación ABC (Pareto) de Productos por Facturación Neta

Agrega ventas por producto en un primer CTE y calcula el porcentaje acumulado mediante funciones ventana (`OVER`).

```sql
WITH ventas_producto AS (
    SELECT
        p.ProductKey,
        p.ProductName AS producto,
        c.CategoryName AS categoria,
        ROUND(SUM(s.SalesAmount)::numeric, 2) AS facturacion_neta
    FROM sales s
    JOIN product p ON s.ProductKey = p.ProductKey
    JOIN category c ON p.CategoryKey = c.CategoryKey
    GROUP BY p.ProductKey, p.ProductName, c.CategoryName
),
pareto AS (
    SELECT
        producto,
        categoria,
        facturacion_neta,
        ROUND(
            (SUM(facturacion_neta) OVER (ORDER BY facturacion_neta DESC ROWS UNBOUNDED PRECEDING)
            * 100.0 / NULLIF(SUM(facturacion_neta) OVER (), 0))::numeric,
            2
        ) AS pct_acumulado
    FROM ventas_producto
)
SELECT
    producto,
    categoria,
    facturacion_neta,
    pct_acumulado,
    CASE
        WHEN pct_acumulado <= 80.0 THEN 'A'
        WHEN pct_acumulado <= 95.0 THEN 'B'
        ELSE 'C'
    END AS clase_abc
FROM pareto
ORDER BY facturacion_neta DESC;
```

---

## 4. Desempeño Comercial Multi-Granularidad por País Cliente y Año

Combina métricas de línea (`Facturación Neta`, `Unidades`, `Descuento Ponderado`) con métricas de orden (`Ticket Promedio por Orden`) y de cliente (`Facturación Promedio por Cliente`) navegando la jerarquía Snowflake de geografía.

```sql
SELECT
    d_ord.Year AS anio,
    co.CountryName AS pais_cliente,
    COUNT(DISTINCT s.OrderNo) AS ordenes_unicas,
    COUNT(DISTINCT s.CustomerKey) AS clientes_activos,
    ROUND(SUM(s.SalesAmount)::numeric, 2) AS facturacion_neta,
    SUM(s.Quantity) AS unidades_vendidas,
    ROUND(
        (SUM(s.UnitPrice * s.Quantity * s.Discount) * 100.0
        / NULLIF(SUM(s.UnitPrice * s.Quantity), 0))::numeric,
        2
    ) AS descuento_ponderado_pct,
    ROUND(
        (SUM(s.SalesAmount) / NULLIF(COUNT(DISTINCT s.OrderNo), 0))::numeric,
        2
    ) AS ticket_promedio_orden,
    ROUND(
        (SUM(s.SalesAmount) / NULLIF(COUNT(DISTINCT s.CustomerKey), 0))::numeric,
        2
    ) AS ingreso_promedio_cliente
FROM sales s
JOIN date d_ord ON s.OrderDateKey = d_ord.DateKey
JOIN customer cu ON s.CustomerKey = cu.CustomerKey
JOIN city ci ON cu.CityKey = ci.CityKey
JOIN state st ON ci.StateKey = st.StateKey
JOIN country co ON st.CountryKey = co.CountryKey
GROUP BY d_ord.Year, co.CountryName
ORDER BY anio ASC, facturacion_neta DESC;
```