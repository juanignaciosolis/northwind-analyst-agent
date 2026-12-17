---
name: northwind-dw-reporting
description: "Reportes ejecutivos e informes HTML completos con múltiples secciones, gráficos y diagnóstico. NO usar para preguntas puntuales, gráficos sueltos ni solo Excel."
metadata:
  course-version: "1.2.0"
  course-activation: "reporte|informe|resumen ejecutivo|documento|análisis integral|diagnóstico"
  course-negative-signals: "INSERT|UPDATE|DELETE|DROP|ALTER|crear tabla|borrar datos|saludo|hola|clima|receta|solo excel|solo gráfico"
  course-tool-hints: "execute_query_tool|summarize_dataframe_tool|create_plotly_chart_tool|generate_html_report_tool"
  course-resources: "assets/executive-report-template.md|references/report-workflow-example.md"
  course-tags: "northwind|postgresql|data-warehouse|olap|analytics|reporting|html-report|charts"
---

# Flujo de Reporting Ejecutivo

## Pasos obligatorios (en orden)
1. **Memoria:** Llamá siempre a `recall_memory_tool`. Si el usuario define/corrige reglas legítimas, guardalas con `save_memory_tool` o `supersede_memory_tool`.
2. **Validar alcance:** Si el pedido no especifica dimensiones, métricas o secciones del reporte, pedí aclaración breve y frená antes de consultar. Si están claros, continuá hasta generar el HTML en este mismo turno.
3. **Referencias (OBLIGATORIO antes de cualquier SQL):** Cargá con `load_skill_reference_tool`:
   - De `skill_name="northwind-dw-queryng"`: `references/dw-star-schema.md`, `references/kpi-definitions.md` y (si incluye gráficos) `references/chart-selection-guide.md`.
   - De esta skill: `assets/executive-report-template.md` y `references/report-workflow-example.md`.
   *Prohibido llamar a `execute_query_tool` antes de cargar `references/dw-star-schema.md`.*
4. **SQL:** Ejecutá una consulta independiente por cada eje/dimensión con `execute_query_tool` (alias en español). Si devuelve `metadata_only`, inspeccioná con `summarize_dataframe_tool` (primeros 20 registros).
5. **Gráficos:** Creá cada gráfico con `create_plotly_chart_tool` usando su `dataset_id` y conservá el `chart_id`.
6. **HTML:** Ejecutá `generate_html_report_tool` con `title` y `blocks` ordenados:
   - `parrafo` / `conclusion`: texto redactado en `content`.
   - `grafico`: `chart_id` en `content` y explicación breve en `description`.
   - `tabla`: `dataset_id` en `content` (máx. 30 filas) y `description`.
   Si supera el límite de bloques, consolidá y reintentá.
7. **Respuesta:** Síntesis ejecutiva, acciones recomendadas y ruta del `.html`. Sin SQL ni IDs internos.