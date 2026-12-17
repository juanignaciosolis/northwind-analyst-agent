---
name: northwind-dw-queryng
description: "Consultas de datos, KPIs, gráficos sueltos o exportación a Excel (.xlsx) sobre Northwind. NO usar para reportes ejecutivos ni informes HTML."
metadata:
  course-version: "1.3.0"
  course-activation: "northwind|cuánto|cuántos|cuál|qué|listar|mostrar|producto|categoría|precio|orden|pedido|cliente|empleado|proveedor|envío|flete|ciudad|país|continente|ventas|facturación|analizar|kpi|abc|pareto|ticket promedio|evolución|ranking|top|graficar|gráfico|excel|exportar|descargar"
  course-negative-signals: "INSERT|UPDATE|DELETE|DROP|ALTER|crear tabla|borrar datos|saludo|hola|clima|receta|reporte|informe|resumen ejecutivo|documento|reporte ejecutivo"
  course-tool-hints: "execute_query_tool|summarize_dataframe_tool|create_plotly_chart_tool|export_excel_tool"
  course-resources: "references/dw-star-schema.md|references/kpi-definitions.md|references/kpi-sql-examples.md|references/chart-selection-guide.md"
  course-tags: "northwind|postgresql|data-warehouse|olap|analytics|kpi|charts|excel"
---

# Flujo Analítico Directo

## Pasos obligatorios (en orden)
1. **Memoria:** Llamá siempre a `recall_memory_tool`. Si el usuario define o corrige una regla/KPI/preferencia legítima, persistila con `save_memory_tool` o `supersede_memory_tool`.
2. **Validar alcance:** Si el pedido es ambiguo (faltan métricas, dimensiones o criterios clave), pedí aclaración breve y frená sin ejecutar SQL. Si pide datos ausentes (stock, costos, márgenes) o acciones prohibidas, rechazalo.
3. **Referencias (solo las que aún no estén en contexto):** Cargá con `load_skill_reference_tool`:
   - `references/dw-star-schema.md` (obligatorio antes de SQL).
   - `references/kpi-definitions.md` (obligatorio siempre que haya métricas, KPIs, acumulados, porcentajes, fletes o tiempos).
   - `references/chart-selection-guide.md` (obligatorio antes de SQL si se pide gráfico).
   - `references/kpi-sql-examples.md` (solo si la consulta requiere CTEs/ventanas complejas).
4. **SQL:** Ejecutá una o varias consultas con `execute_query_tool` (alias en español y descriptivos). Usá `LIMIT` solo cuando el usuario pida explícitamente un Top-N. Si devuelve `metadata_only`, inspeccioná con `summarize_dataframe_tool`.
5. **Entregables (si se piden):**
   - Gráfico: `create_plotly_chart_tool` con `dataset_id` y eje X temporal unificado en una sola columna.
   - Excel: `export_excel_tool` con `dataset_id`.
6. **Respuesta:** Hallazgos claros y rutas de archivos generados. Sin SQL, bloques de código ni IDs internos (`ds_*`, `chart_*`).