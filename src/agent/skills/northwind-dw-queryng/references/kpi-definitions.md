# KPIs Northwind DW (PostgreSQL)

Para CTEs, ventanas complejas y cruces multi-grano, usá `references/kpi-sql-examples.md`.

Convención de cada ficha:
- **Fórmula SQL:** expresión exacta de cálculo.
- **Dimensiones válidas:** tablas/atributos por los que se puede agrupar (`GROUP BY`) o filtrar (`WHERE`).
- **Prohibido cruzar con:** tablas/niveles que rompen el grano de la métrica.

1. Facturación neta (`facturacion_neta`) - Ingreso neto tras descuentos (`OrderNo, OrderLineNo`).
  - Fórmula SQL: `ROUND(SUM(s.SalesAmount)::numeric, 2)`
  - Dimensiones válidas: `date` (`OrderDateKey`, `DueDateKey`, `ShippedDateKey`), `product`, `category`, `customer`, geografía cliente (`city`/`state`/`country`/`continent`), `employee`, `territories`, `supplier`, geografía proveedor, `shipper`.

2. Facturación bruta (`facturacion_bruta`) - Ingreso bruto antes de descuentos (`OrderNo, OrderLineNo`).
- Fórmula SQL: `ROUND(SUM(s.UnitPrice * s.Quantity)::numeric, 2)`
  - Dimensiones válidas: `date`, `product`, `category`, `customer`, geografía cliente, `employee`, `territories`, `supplier`, geografía proveedor, `shipper`.

3. Unidades vendidas (`unidades_vendidas`) - Volumen físico (`OrderNo, OrderLineNo`).
- Fórmula SQL: `SUM(s.Quantity)`
  - Dimensiones válidas: `date`, `product`, `category`, `customer`, geografía cliente, `employee`, `territories`, `supplier`, geografía proveedor, `shipper`.

4. Descuento ponderado % (`descuento_ponderado_pct`) - Descuento efectivo ponderado por importe bruto (`OrderNo, OrderLineNo`).
- Fórmula SQL: `ROUND((SUM(s.UnitPrice * s.Quantity * s.Discount) * 100.0 / NULLIF(SUM(s.UnitPrice * s.Quantity), 0))::numeric, 2)`
  - Dimensiones válidas: `date`, `product`, `category`, `customer`, geografía cliente, `employee`, `territories`, `supplier`, geografía proveedor, `shipper`.

5. Participación / mix de ventas % (`participacion_ventas_pct`) - Peso sobre facturación neta del corte.
- Fórmula SQL: `ROUND((SUM(s.SalesAmount) * 100.0 / NULLIF(SUM(SUM(s.SalesAmount)) OVER (), 0))::numeric, 2)`
  - Dimensiones válidas: `category`, `product`, `customer`, geografía cliente, `employee`, `territories`, `supplier`, `shipper`.

6. Variación de ventas entre períodos % (`crecimiento_ventas_pct`) - Cambio % vs. período anterior (`year`, `quarter` o `year` + `monthnumber` en `date`).
- Fórmula SQL: `ROUND(((facturacion_neta - LAG(facturacion_neta) OVER (ORDER BY periodo)) * 100.0 / NULLIF(LAG(facturacion_neta) OVER (ORDER BY periodo), 0))::numeric, 2)`
  - Dimensiones válidas: `date` (`OrderDateKey`), opcional `PARTITION BY` por `category`, `country` o `employee`.
  - Prohibido cruzar con: cortes sin orden cronológico.

7. Ticket promedio por orden (`ticket_promedio_orden`) - Facturación neta por `OrderNo` único.
- Fórmula SQL: `ROUND((SUM(s.SalesAmount) / NULLIF(COUNT(DISTINCT s.OrderNo), 0))::numeric, 2)`
  - Dimensiones válidas: `date` (`OrderDateKey`, `ShippedDateKey`), `customer`, geografía cliente, `employee`, `territories`, `shipper`.
  - Prohibido cruzar con: `product`, `category`.

8. Unidades por orden (`unidades_por_orden`) - Unidades promedio por `OrderNo` único.
- Fórmula SQL: `ROUND((SUM(s.Quantity)::numeric / NULLIF(COUNT(DISTINCT s.OrderNo), 0)), 2)`
  - Dimensiones válidas: `date` (`OrderDateKey`), `customer`, geografía cliente, `employee`, `territories`, `shipper`.
  - Prohibido cruzar con: `product`, `category`.

9. Ingreso promedio por cliente (`ingreso_promedio_cliente`) - Facturación neta por `CustomerKey` activo.
- Fórmula SQL: `ROUND((SUM(s.SalesAmount) / NULLIF(COUNT(DISTINCT s.CustomerKey), 0))::numeric, 2)`
  - Dimensiones válidas: `date` (`OrderDateKey`), geografía cliente, `employee`, `territories`, `category`, `product`.

10. Frecuencia de compra por cliente (`frecuencia_compra_cliente`) - Órdenes únicas por `CustomerKey` activo.
- Fórmula SQL: `ROUND((COUNT(DISTINCT s.OrderNo)::numeric / NULLIF(COUNT(DISTINCT s.CustomerKey), 0)), 2)`
  - Dimensiones válidas: `date` (`OrderDateKey`), geografía cliente, `employee`, `territories`.
  - Prohibido cruzar con: `product`, `category`.

11. Tasa de recompra % (`tasa_recompra_pct`) - % de clientes activos con más de 1 orden distinta (`ordenes_cliente` por `CustomerKey`).
- Fórmula SQL: `ROUND((COUNT(CASE WHEN ordenes_cliente > 1 THEN 1 END) * 100.0 / NULLIF(COUNT(*), 0))::numeric, 2)`
  - Dimensiones válidas: `date` (`OrderDateKey`), geografía cliente, `employee`, `territories`.
  - Prohibido cruzar con: `product`, `category`, `OrderNo`.

12. Dependencia de productos discontinuados % (`ventas_discontinuados_pct`) - % de facturación neta en `product.Discontinued = '1'`.
- Fórmula SQL: `ROUND((SUM(CASE WHEN p.Discontinued = '1' THEN s.SalesAmount ELSE 0 END) * 100.0 / NULLIF(SUM(s.SalesAmount), 0))::numeric, 2)`
  - Dimensiones válidas: `date` (`OrderDateKey`), `category`, `supplier`, `customer`, geografía cliente, `employee`.

13. Ventas cada 1.000 hab. (`ventas_cada_1000_hab`) - Facturación neta ajustada por `country.Population` (`CountryKey`).
- Fórmula SQL: `ROUND(((SUM(s.SalesAmount) * 1000.0) / NULLIF(MAX(co.Population), 0))::numeric, 2)`
  - Dimensiones válidas: `country`, `continent`, `date` (`OrderDateKey`).
  - Prohibido cruzar con: `city`, `product`, `customer`, o países con `co.Population IS NULL`.

14. Clasificación ABC / Pareto (`clasificacion_abc`) - % acumulado sobre facturación neta (A menor o igual a 80%, B menor o igual a 95%, C mayor a 95%).
- Fórmula SQL: `ROUND((SUM(facturacion_neta) OVER (ORDER BY facturacion_neta DESC ROWS UNBOUNDED PRECEDING) * 100.0 / NULLIF(SUM(facturacion_neta) OVER (), 0))::numeric, 2) AS pct_acumulado`
  - Dimensiones válidas: `product`, `customer`, `category`, `supplier`, `employee`.
  - Prohibido cruzar con: series temporales continuas.

15. Flete total (`flete_total`) - Suma de `Freight` deduplicado por `OrderNo` (`MAX(Freight)` por orden antes de sumar).
- Fórmula SQL: `ROUND(SUM(o.freight)::numeric, 2)`
  - Dimensiones válidas: `date` (`OrderDateKey`, `ShippedDateKey`), `customer`, geografía cliente, `employee`, `territories`, `shipper`.
  - Prohibido cruzar con: `product`, `category`, `supplier`.

16. Lead time de despacho (`lead_time_despacho_dias`) - Días promedio entre orden y despacho (`d_ship.Date IS NOT NULL`).
- Fórmula SQL: `ROUND(AVG((ship_date - order_date))::numeric, 2)`
  - Dimensiones válidas: `date` (`OrderDateKey`), `shipper`, `customer`, geografía cliente, `employee`, `territories`.
  - Prohibido cruzar con: `product`, `category`, `supplier`.

17. Entregas a tiempo % (`entregas_a_tiempo_pct`) - % de órdenes despachadas con `d_ship.Date <= d_due.Date`.
- Fórmula SQL: `ROUND((COUNT(DISTINCT CASE WHEN d_ship.Date <= d_due.Date THEN s.OrderNo END) * 100.0 / NULLIF(COUNT(DISTINCT CASE WHEN d_ship.Date IS NOT NULL THEN s.OrderNo END), 0))::numeric, 2)`
  - Dimensiones válidas: `date` (`OrderDateKey`), `shipper`, `customer`, geografía cliente, `employee`, `territories`.
  - Prohibido cruzar con: `product`, `category`, `supplier`.

18. Ventas acumuladas (`ventas_acumuladas`) - Suma progresiva sobre eje ordenado. Pre-agregar en CTE por grano y claves numéricas (`year, monthnumber`) antes de aplicar `OVER (...)`, manteniendo el mismo `ORDER BY` en la ventana y en la consulta final.
- Fórmula SQL continuo: `SUM(ventas_periodo) OVER (ORDER BY year, monthnumber ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)`
  - Fórmula SQL particionado / ordinal: `SUM(<metrica>) OVER (<PARTITION BY ...> ORDER BY <orden_numerico_o_ranking> ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)`
  - Dimensiones válidas: `date` (`OrderDateKey`), `category`, `product`, `customer`, `employee`, geografía o ranking con `ORDER BY` determinista.
  - Prohibido cruzar con: `OVER` mezclado con `GROUP BY` sin CTE previa cuando hay particiones o dimensiones adicionales; tampoco ordenar por texto de mes/período en la ventana.
  - Siempre en `GROUP BY` coloca primero las demas dimensiones y por ultimo las dimensiones temporales respetando la jerarquia

19. Ventas interperíodos (`ventas_interperiodos`) - Diferencia o % vs. período anterior (`LAG(..., 1)` mes/año) o mismo mes año anterior (`LAG(..., 12)`).
- Fórmula SQL dif: `ventas_actual - LAG(ventas_actual, 1) OVER (<PARTITION BY ...> ORDER BY <orden>)`
  - Fórmula SQL %: `ROUND(((ventas_actual - LAG(ventas_actual, <n>) OVER (<PARTITION BY ...> ORDER BY <orden>)) * 100.0 / NULLIF(LAG(ventas_actual, <n>) OVER (<PARTITION BY ...> ORDER BY <orden>), 0))::numeric, 2)`
  - Dimensiones válidas: `date` (`OrderDateKey`), `category`, `product`, `customer`, `employee`, geografía.
  - Siempre en `GROUP BY` coloca primero las demas dimensiones y por ultimo las dimensiones temporales respetando la jerarquia

20. Ventas acumuladas interperíodo (`ventas_acumuladas_interperiodo`) - Compara acumulado actual (ej. YTD) vs. acumulado del ciclo previo.
- Fórmula SQL YTD: `SUM(ventas_mes) OVER (<PARTITION BY ...> year ORDER BY monthnumber ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)`
  - Fórmula SQL ciclo previo / %: `LAG(acum_actual, 12) OVER (<PARTITION BY ...> ORDER BY year, monthnumber)` y `ROUND(((acum_actual - acum_anterior) * 100.0 / NULLIF(acum_anterior, 0))::numeric, 2)`
  - Dimensiones válidas: `date` (`OrderDateKey`), `category`, `product`, `customer`, `employee`, geografía.
  - Siempre en `GROUP BY` coloca primero las demas dimensiones y por ultimo las dimensiones temporales respetando la jerarquia

21. Variación porcentual (`variacion_pct`) - Cambio relativo % respecto a un valor base (`NULLIF(..., 0)` obligatorio; no promediar % directamente).
- Fórmula SQL: `ROUND(((valor_actual - valor_base) * 100.0 / NULLIF(valor_base, 0))::numeric, 2)`
  - Dimensiones válidas: las de la métrica base (`date`, `product`/`category`, `customer`, `employee`, geografía).
  - Siempre en `GROUP BY` coloca primero las demas dimensiones y por ultimo las dimensiones temporales respetando la jerarquia

22. Días de atraso (`dias_de_atraso`) - Diferencia en días entre la fecha de despacho y la fecha de vencimiento (`d_ship.Date - d_due.Date`) en órdenes despachadas (`d_ship.Date IS NOT NULL`), deduplicando por orden (`OrderNo`) antes de promediar.
- Fórmula SQL: `ROUND(AVG(d_ship.Date - d_due.Date)::numeric, 2)` *(sobre órdenes deduplicadas por `OrderNo`; usar `GREATEST(0, d_ship.Date - d_due.Date)` si se pide contar solo atrasos positivos y `0` en entregas a tiempo o anticipadas)*
  - Dimensiones válidas: `date` (`OrderDateKey`, `DueDateKey`, `ShippedDateKey`), `shipper`, `customer`, geografía cliente, `employee`, `territories`.
  - Prohibido cruzar con: `product`, `category`, `supplier`.