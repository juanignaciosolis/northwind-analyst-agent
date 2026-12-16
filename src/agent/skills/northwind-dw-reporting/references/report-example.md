# Ejemplo: Reporte Ejecutivo

Prompt: "Dame un reporte sobre las ventas mes a mes, por categoría de producto y por países de venta."

## 1. Memoria y Referencias
- `recall_memory_tool({"query": "ventas reporte formato", "kinds": ["user_preference", "kpi_definition", "business_rule"], "limit": 5})`
- `load_skill_reference_tool({"skill_name": "northwind-dw-reporting", "relative_path": "assets/executive-report-template.md", "reason": "Estructura base del reporte."})`
- `load_skill_reference_tool({"skill_name": "northwind-dw-reporting", "relative_path": "references/kpi-definitions.md", "reason": "Formulas y definiciones de medidas y KPIs."})`
- `load_skill_reference_tool({"skill_name": "northwind-dw-reporting", "relative_path": "references/chart-selection-guide.md", "reason": "Tipos de gráfico por dimensión."})`

## 2. Consultas (`execute_query_tool`)
Si `status="metadata_only"` (>24 filas), usar `summarize_dataframe_tool` con slice de 20.

- Mensual (`ds_meses`):
  `SELECT d.Year || ' - ' || d.MonthName AS Mes, SUM(s.SalesAmount) AS VentaTotal FROM sales s INNER JOIN date d ON s.OrderDateKey = d.DateKey GROUP BY d.Year, d.MonthNumber, d.MonthName ORDER BY d.Year ASC, d.MonthNumber ASC;`
- Categorías (`ds_categorias`):
  `SELECT c.CategoryName AS Categoria, SUM(s.SalesAmount) AS VentaTotal FROM sales s INNER JOIN product p ON s.ProductKey = p.ProductKey INNER JOIN category c ON p.CategoryKey = c.CategoryKey GROUP BY c.CategoryName ORDER BY VentaTotal DESC;`
- Países (`ds_paises`):
  `SELECT co.CountryName AS Pais, SUM(s.SalesAmount) AS VentaTotal FROM sales s INNER JOIN customer cu ON s.CustomerKey = cu.CustomerKey INNER JOIN city ci ON cu.CityKey = ci.CityKey INNER JOIN state st ON ci.StateKey = st.StateKey INNER JOIN country co ON st.CountryKey = co.CountryKey GROUP BY co.CountryName ORDER BY VentaTotal DESC;`

## 3. Gráficos (`create_plotly_chart_tool`)
- Evolución (`chart_ventas_mes`): `{"dataset_id": "ds_meses", "chart_type": "lineas", "dimensions": ["mes"], "metrics": ["ventatotal"], "title": "Evolución Mensual de Ventas (2016 - 2018)", "x_label": "Período (Año - Mes)", "y_label": "Venta Total ($)"}`
- Categorías (`chart_cat_torta`): `{"dataset_id": "ds_categorias", "chart_type": "pie chart", "dimensions": ["categoria"], "metrics": ["ventatotal"], "title": "Participación de Ventas por Categoría"}`
- Países (`chart_pais_horiz`): `{"dataset_id": "ds_paises", "chart_type": "horizontal bar", "dimensions": ["pais"], "metrics": ["ventatotal"], "title": "Ventas Totales por País", "x_label": "Venta Total ($)", "y_label": "País"}`

## 4. Reporte HTML (`generate_html_report_tool`)
```json
{
  "title": "Reporte Ejecutivo de Ventas — Evolución, Categorías y Países",
  "file_name": "reporte_ventas_northwind",
  "blocks": [
    {"type": "parrafo", "heading": "Resumen Ejecutivo", "content": "Entre jul-2016 y may-2018 las ventas sumaron $1,145,155.87 en 8 categorías y 20 países. El promedio mensual creció de $31,974.98 (2016) a $47,516.63 (2017; +48.6%) y alcanzó $76,621.28 en los primeros 4 meses completos de 2018."},
    {"type": "grafico", "heading": "Evolución Mensual de Ventas", "content": "chart_ventas_mes", "description": "Tendencia alcista desde jul-2016 ($27,246.09) hasta el pico en abr-2018 ($104,619.19), con picos estacionales en dic-2017 ($68,564.33) y Q1-2018. May-2018 ($5,706.00) refleja cierre parcial."},
    {"type": "grafico", "heading": "Mix por Categoría de Producto", "content": "chart_cat_torta", "description": "Beverages ($237,203.94; 20.7%) y Dairy Products ($221,157.30; 19.3%) concentran el 40.0%, seguidas por Confections (14.2%) y Meat/Poultry (12.2%). Condiments, Produce y Grains/Cereals suman 22.9%."},
    {"type": "grafico", "heading": "Distribución por País", "content": "chart_pais_horiz", "description": "EE. UU. ($238,490.39; 20.8%), Alemania ($219,356.06; 19.2%) y Austria ($115,328.31; 10.1%) explican el 50.1% global; los 8 países de menor volumen representan <8% combinado."},
    {"type": "conclusion", "heading": "Diagnóstico y Acciones Sugeridas", "content": "Diagnóstico: Crecimiento mensual sólido con alta dependencia en 2 categorías (Beverages, Dairy Products) y 3 mercados (EE. UU., Alemania, Austria).\n\nAcciones:\n1. Cross-selling en top 3 países: bundles de Condiments, Grains/Cereals y Produce junto con Beverages y Dairy Products para subir el ticket promedio.\n2. Escalar mercados intermedios: focalizar campañas en Brasil ($94,757.94), Francia ($77,056.01), Reino Unido ($57,315.31) y Venezuela ($52,432.20).\n3. Activar cola larga: incentivos por volumen y acuerdos locales en Polonia, Noruega, Argentina y Portugal, replicando tácticas de mar-abr 2018."}
  ]
}
```

## 5. Respuesta Final (Chat)
Sin SQL, código ni IDs `ds_*`/`chart_*`; solo hallazgos, acciones y ruta del `.html`:

> Reporte generado en `src/agent/artifacts/reporte_ventas_northwind.html`.
> - Evolución: $1,145,155.87 totales (jul-2016 a may-2018); promedio mensual de $31,974.98 (2016) a $76,621.28 (ene-abr 2018, pico de $104,619.19 en abr-2018).
> - Categorías: Beverages (20.7%) y Dairy Products (19.3%) concentran el 40.0%.
> - Países: EE. UU. ($238,490.39), Alemania ($219,356.06) y Austria ($115,328.31) suman el 50.1%.
> - Acciones: cross-selling de categorías secundarias en el top 3 de países, aceleración comercial en Brasil y Francia, e incentivos por volumen en plazas de menor penetración.