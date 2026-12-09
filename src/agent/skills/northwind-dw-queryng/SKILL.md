---
name: northwind-dw-queryng
description: "Consultas puntuales de datos, cálculo de KPIs, gráficos aislados o exportación a Excel (.xlsx) sobre Northwind. NO usar si el usuario pide un reporte ejecutivo, informe completo o documento HTML."
metadata:
  course-version: "1.2.0"
  course-activation: "northwind|cuánto|cuántos|cuál|qué|listar|mostrar|producto|categoría|precio|orden|pedido|cliente|empleado|proveedor|envío|flete|ciudad|país|continente|ventas|facturación|analizar|kpi|abc|pareto|ticket promedio|evolución|ranking|top|graficar|gráfico|excel|exportar|descargar"
  course-negative-signals: "INSERT|UPDATE|DELETE|DROP|ALTER|crear tabla|borrar datos|saludo|hola|clima|receta|reporte|informe|resumen ejecutivo|documento|reporte ejecutivo"
  course-tool-hints: "execute_query_tool|summarize_dataframe_tool|create_plotly_chart_tool|export_excel_tool"
  course-resources: "references/kpi-definitions.md|references/kpi-sql-examples.md|references/chart-selection-guide.md|references/dw-star-schema.md"
  course-tags: "northwind|postgresql|data-warehouse|olap|analytics|kpi|charts|excel"
---

# Flujo Analítico Directo

Ejecutá los pasos en cadena en el mismo turno, sin pedir confirmación previa al usuario.

## Pasos

1. **Memoria:** Llamá a `recall_memory_tool` para traer preferencias, KPIs o reglas activas. Si el usuario define o corrige una regla, guardala con `save_memory_tool` o actualizala con `supersede_memory_tool`.
2. **Referencias técnicas:** Cargá con `load_skill_reference_tool`:
   - `references/dw-star-schema.md` (obligatorio antes de escribir SQL, si aún no está en contexto).
   - `references/kpi-definitions.md` (si el pedido involucra métricas o KPIs).
   - `references/kpi-sql-examples.md` (opcional, si necesitás CTEs o funciones ventana).
3. **Consulta SQL:** Ejecutá la consulta con `execute_query_tool` (los alias de las columnas deben estar en espaniol y ser descriptivos). Si devuelve `metadata_only`, inspeccioná el dataset con `summarize_dataframe_tool`.
4. **Salidas opcionales (solo si se solicitan):**
   - **Gráfico:** Cargá `references/chart-selection-guide.md` con `load_skill_reference_tool` y crealo con `create_plotly_chart_tool` usando el `dataset_id`.
   - **Excel:** Generá el `.xlsx` con `export_excel_tool` usando el `dataset_id`.
5. **Respuesta final:** Presentá hallazgos claros y rutas de archivos generados, sin incluir SQL, bloques de código ni IDs internos (`ds_*`, `chart_*`).

## Ejemplo

Pedido: *"Ventas mensuales y gráfico de evolución."*
1. `recall_memory_tool` → verificar reglas de ventas.
2. `load_skill_reference_tool` → cargar `references/dw-star-schema.md` y `references/kpi-definitions.md`.
3. `execute_query_tool` → obtener ventas mensuales (`dataset_id`).
4. `load_skill_reference_tool` (`references/chart-selection-guide.md`) → `create_plotly_chart_tool` con ese `dataset_id`.
5. Responder al usuario con hallazgos y ruta del gráfico, sin SQL ni IDs internos.