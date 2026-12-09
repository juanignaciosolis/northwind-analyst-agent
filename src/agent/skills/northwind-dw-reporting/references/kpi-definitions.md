# Definiciones de KPIs — Northwind DW (PostgreSQL)

> Para consultas SQL completas con CTEs, funciones ventana y cruces multi-granularidad, consultá `references/kpi-sql-examples.md` mediante `load_skill_reference_tool`.

## Catálogo de Métricas

### 1. Facturación Neta (`facturacion_neta`)
- **Significado:** Ingreso total facturado en líneas de venta luego de aplicar descuentos.
- **Unidad:** Moneda
- **Granularidad:** Línea de pedido (`OrderNo, OrderLineNo`)
- **Aditividad:** Aditiva
- **Fórmula SQL:** `ROUND(SUM(s.SalesAmount)::numeric, 2)`
- **Dimensiones permitidas:** Tiempo (`OrderDateKey`, `DueDateKey`, `ShippedDateKey`), producto / categoría, cliente / geografía cliente, empleado / territorio, proveedor / geografía proveedor, transportista.
- **Dimensiones restringidas:** Ninguna.

### 2. Facturación Bruta (`facturacion_bruta`)
- **Significado:** Ingreso total previo a la aplicación de descuentos comerciales (`UnitPrice * Quantity`). Permite medir la brecha absoluta frente a la Facturación Neta.
- **Unidad:** Moneda
- **Granularidad:** Línea de pedido (`OrderNo, OrderLineNo`)
- **Aditividad:** Aditiva
- **Fórmula SQL:** `ROUND(SUM(s.UnitPrice * s.Quantity)::numeric, 2)`
- **Dimensiones permitidas:** Tiempo (`OrderDateKey`, `DueDateKey`, `ShippedDateKey`), producto / categoría, cliente / geografía cliente, empleado / territorio, proveedor / geografía proveedor, transportista.
- **Dimensiones restringidas:** Ninguna.

### 3. Unidades Vendidas (`unidades_vendidas`)
- **Significado:** Volumen físico total de unidades vendidas.
- **Unidad:** Unidades
- **Granularidad:** Línea de pedido (`OrderNo, OrderLineNo`)
- **Aditividad:** Aditiva
- **Fórmula SQL:** `SUM(s.Quantity)`
- **Dimensiones permitidas:** Tiempo (`OrderDateKey`, `DueDateKey`, `ShippedDateKey`), producto / categoría, cliente / geografía cliente, empleado / territorio, proveedor / geografía proveedor, transportista.
- **Dimensiones restringidas:** Ninguna.

### 4. Descuento Ponderado (%) (`descuento_ponderado_pct`)
- **Significado:** Porcentaje efectivo de descuento ponderado por el importe bruto de cada línea (`UnitPrice * Quantity`).
- **Unidad:** Porcentaje
- **Granularidad:** Línea de pedido (`OrderNo, OrderLineNo`)
- **Aditividad:** No aditiva
- **Fórmula SQL:** `ROUND((SUM(s.UnitPrice * s.Quantity * s.Discount) * 100.0 / NULLIF(SUM(s.UnitPrice * s.Quantity), 0))::numeric, 2)`
- **Dimensiones permitidas:** Tiempo (`OrderDateKey`, `DueDateKey`, `ShippedDateKey`), producto / categoría, cliente / geografía cliente, empleado / territorio, proveedor / geografía proveedor, transportista.
- **Dimensiones restringidas:** Ninguna.

### 5. Participación / Mix de Ventas (%) (`participacion_ventas_pct`)
- **Significado:** Peso porcentual de cada segmento (categoría, país, empleado, proveedor) sobre la Facturación Neta total del corte analizado.
- **Unidad:** Porcentaje
- **Granularidad:** Entidad o dimensión agregada
- **Aditividad:** No aditiva
- **Fórmula SQL:** `ROUND((SUM(s.SalesAmount) * 100.0 / NULLIF(SUM(SUM(s.SalesAmount)) OVER (), 0))::numeric, 2)`
- **Dimensiones permitidas:** Categoría, producto, cliente / geografía cliente, empleado / territorio, proveedor, transportista.
- **Dimensiones restringidas:** Ninguna.

### 6. Variación de Ventas entre Períodos (%) (`crecimiento_ventas_pct`)
- **Significado:** Tasa de crecimiento porcentual de la Facturación Neta respecto al período inmediatamente anterior (mensual, trimestral o interanual).
- **Unidad:** Porcentaje
- **Granularidad:** Período temporal (`Year`, `Quarter` o `Year + MonthNumber`)
- **Aditividad:** No aditiva
- **Fórmula SQL:** `ROUND(((facturacion_neta - LAG(facturacion_neta) OVER (ORDER BY periodo)) * 100.0 / NULLIF(LAG(facturacion_neta) OVER (ORDER BY periodo), 0))::numeric, 2)`
- **Dimensiones permitidas:** Tiempo (`OrderDateKey`), opcionalmente particionado (`PARTITION BY`) por categoría, país o empleado.
- **Dimensiones restringidas:** Cortes sin orden cronológico.

### 7. Ticket Promedio por Orden (`ticket_promedio_orden`)
- **Significado:** Facturación neta promedio generada por cada pedido único (`OrderNo`).
- **Unidad:** Moneda por orden
- **Granularidad:** Orden (`OrderNo`)
- **Aditividad:** No aditiva
- **Fórmula SQL:** `ROUND((SUM(s.SalesAmount) / NULLIF(COUNT(DISTINCT s.OrderNo), 0))::numeric, 2)`
- **Dimensiones permitidas:** Tiempo (`OrderDateKey`, `ShippedDateKey`), cliente / geografía cliente, empleado / territorio, transportista.
- **Dimensiones restringidas:** Producto, categoría.

### 8. Unidades por Orden — Profundidad de Canasta (`unidades_por_orden`)
- **Significado:** Cantidad promedio de unidades físicas incluidas en cada pedido único (`OrderNo`). Mide el volumen de armado de pedido y cross-selling.
- **Unidad:** Unidades por orden
- **Granularidad:** Orden (`OrderNo`)
- **Aditividad:** No aditiva
- **Fórmula SQL:** `ROUND((SUM(s.Quantity)::numeric / NULLIF(COUNT(DISTINCT s.OrderNo), 0)), 2)`
- **Dimensiones permitidas:** Tiempo (`OrderDateKey`), cliente / geografía cliente, empleado / territorio, transportista.
- **Dimensiones restringidas:** Producto, categoría.

### 9. Facturación Promedio por Cliente (`ingreso_promedio_cliente`)
- **Significado:** Facturación neta promedio generada por cada cliente único activo en el período.
- **Unidad:** Moneda por cliente
- **Granularidad:** Cliente (`CustomerKey`)
- **Aditividad:** No aditiva
- **Fórmula SQL:** `ROUND((SUM(s.SalesAmount) / NULLIF(COUNT(DISTINCT s.CustomerKey), 0))::numeric, 2)`
- **Dimensiones permitidas:** Tiempo (`OrderDateKey`), geografía cliente, empleado / territorio, categoría / producto.
- **Dimensiones restringidas:** Ninguna.

### 10. Frecuencia de Compra por Cliente (`frecuencia_compra_cliente`)
- **Significado:** Cantidad promedio de órdenes únicas realizadas por cada cliente activo en el período analizado.
- **Unidad:** Órdenes por cliente
- **Granularidad:** Cliente (`CustomerKey`)
- **Aditividad:** No aditiva
- **Fórmula SQL:** `ROUND((COUNT(DISTINCT s.OrderNo)::numeric / NULLIF(COUNT(DISTINCT s.CustomerKey), 0)), 2)`
- **Dimensiones permitidas:** Tiempo (`OrderDateKey`), geografía cliente, empleado / territorio.
- **Dimensiones restringidas:** Producto, categoría.

### 11. Tasa de Recompra de Clientes (%) (`tasa_recompra_pct`)
- **Significado:** Porcentaje de clientes activos que realizaron 2 o más órdenes distintas dentro del período evaluado.
- **Unidad:** Porcentaje
- **Granularidad:** Cliente (`CustomerKey`)
- **Aditividad:** No aditiva
- **Fórmula SQL:** `ROUND((COUNT(CASE WHEN ordenes_cliente > 1 THEN 1 END) * 100.0 / NULLIF(COUNT(*), 0))::numeric, 2)` *(calculado sobre CTE con `COUNT(DISTINCT s.OrderNo) AS ordenes_cliente` agrupado por `CustomerKey`)*
- **Dimensiones permitidas:** Tiempo (`OrderDateKey`), geografía cliente, empleado / territorio.
- **Dimensiones restringidas:** Producto, categoría, orden individual.

### 12. Dependencia de Productos Discontinuados (%) (`ventas_discontinuados_pct`)
- **Significado:** Porcentaje de la Facturación Neta proveniente de artículos marcados como discontinuados (`product.Discontinued = '1'`). Mide exposición comercial de ingresos a catálogo dado de baja.
- **Unidad:** Porcentaje
- **Granularidad:** Línea de pedido (`OrderNo, OrderLineNo`)
- **Aditividad:** No aditiva
- **Fórmula SQL:** `ROUND((SUM(CASE WHEN p.Discontinued = '1' THEN s.SalesAmount ELSE 0 END) * 100.0 / NULLIF(SUM(s.SalesAmount), 0))::numeric, 2)`
- **Dimensiones permitidas:** Tiempo (`OrderDateKey`), categoría, proveedor, cliente / geografía cliente, empleado.
- **Dimensiones restringidas:** Ninguna.

### 13. Penetración Comercial por Población (`ventas_cada_1000_hab`)
- **Significado:** Facturación neta generada por cada 1.000 habitantes del país del cliente (`country.Population`). Permite comparar mercados ajustando por tamaño demográfico.
- **Unidad:** Moneda cada 1.000 habitantes
- **Granularidad:** País (`CountryKey`)
- **Aditividad:** No aditiva
- **Fórmula SQL:** `ROUND(((SUM(s.SalesAmount) * 1000.0) / NULLIF(MAX(co.Population), 0))::numeric, 2)` *(requiere `co.Population IS NOT NULL`)*
- **Dimensiones permitidas:** País (`country`), continente (`continent`), tiempo (`OrderDateKey`).
- **Dimensiones restringidas:** Ciudad, estado/provincia, producto, cliente individual.

### 14. Clasificación ABC / Pareto (`clasificacion_abc`)
- **Significado:** Segmentación de entidades según su aporte acumulado a la Facturación Neta (`A` <= 80%, `B` > 80% y <= 95%, `C` > 95%).
- **Unidad:** Categoría discreta (`A | B | C`) y porcentaje acumulado
- **Granularidad:** Entidad agregada (`ProductKey`, `CustomerKey`, `CategoryKey` o `SupplierKey`)
- **Aditividad:** No aditiva
- **Fórmula SQL:** `ROUND((SUM(facturacion_neta) OVER (ORDER BY facturacion_neta DESC ROWS UNBOUNDED PRECEDING) * 100.0 / NULLIF(SUM(facturacion_neta) OVER (), 0))::numeric, 2) AS pct_acumulado`
- **Dimensiones permitidas:** Producto, cliente, categoría, proveedor, empleado.
- **Dimensiones restringidas:** Series temporales continuas.

### 15. Flete Total (`flete_total`)
- **Significado:** Costo total de envío por orden única, deduplicando `Freight` por `OrderNo` (`SELECT OrderNo, MAX(Freight) AS freight FROM sales GROUP BY OrderNo`) antes de sumar.
- **Unidad:** Moneda
- **Granularidad:** Orden (`OrderNo`)
- **Aditividad:** Semi-aditiva
- **Fórmula SQL:** `ROUND(SUM(o.freight)::numeric, 2)`
- **Dimensiones permitidas:** Tiempo (`OrderDateKey`, `ShippedDateKey`), cliente / geografía cliente, empleado / territorio, transportista.
- **Dimensiones restringidas:** Producto, categoría, proveedor.

### 16. Lead Time de Despacho (`lead_time_despacho_dias`)
- **Significado:** Tiempo promedio en días corridos desde la fecha de orden hasta la fecha de despacho en órdenes despachadas (`d_ship.Date IS NOT NULL`).
- **Unidad:** Días
- **Granularidad:** Orden (`OrderNo`)
- **Aditividad:** No aditiva
- **Fórmula SQL:** `ROUND(AVG((ship_date - order_date))::numeric, 2)`
- **Dimensiones permitidas:** Tiempo (`OrderDateKey`), transportista, cliente / geografía cliente, empleado / territorio.
- **Dimensiones restringidas:** Producto, categoría, proveedor.

### 17. Entregas a Tiempo (`entregas_a_tiempo_pct`)
- **Significado:** Porcentaje de órdenes despachadas en o antes de la fecha de vencimiento comprometida (`d_ship.Date <= d_due.Date`).
- **Unidad:** Porcentaje
- **Granularidad:** Orden (`OrderNo`)
- **Aditividad:** No aditiva
- **Fórmula SQL:** `ROUND((COUNT(DISTINCT CASE WHEN d_ship.Date <= d_due.Date THEN s.OrderNo END) * 100.0 / NULLIF(COUNT(DISTINCT CASE WHEN d_ship.Date IS NOT NULL THEN s.OrderNo END), 0))::numeric, 2)`
- **Dimensiones permitidas:** Tiempo (`OrderDateKey`), transportista, cliente / geografía cliente, empleado / territorio.
- **Dimensiones restringidas:** Producto, categoría, proveedor.