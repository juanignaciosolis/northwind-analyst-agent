---
name: northwind-dw-reporting
description: "Generación exclusiva de reportes ejecutivos e informes HTML completos con múltiples secciones, gráficos y diagnóstico. NO usar para preguntas puntuales, gráficos sueltos ni exportación a Excel."
metadata:
  course-version: "1.1.0"
  course-activation: "reporte|informe|resumen ejecutivo|documento|análisis integral|diagnóstico"
  course-negative-signals: "INSERT|UPDATE|DELETE|DROP|ALTER|crear tabla|borrar datos|saludo|hola|clima|receta|solo excel|solo gráfico"
  course-tool-hints: "execute_query_tool|summarize_dataframe_tool|create_plotly_chart_tool|generate_html_report_tool"
  course-resources: "assets/executive-report-template.md|references/report-workflow-example.md"
  course-tags: "northwind|postgresql|data-warehouse|olap|analytics|reporting|html-report|charts"
---

# Flujo de trabajo de Reporting Ejecutivo

No redactes ninguna respuesta al usuario hasta haber ejecutado `generate_html_report_tool` en este turno.

## Instrucciones

1. Memoria: Siempre consultá recall_memory_tool para recuperar preferencias, reglas de negocio, formatos o KPIs guardados. Si el usuario define o corrige una regla, guardala con save_memory_tool o actualizala con supersede_memory_tool.
2. Plantillas: Cargá assets/executive-report-template.md y references/report-example.md de esta skill con load_skill_reference_tool para guiar el formato y la secuencia de bloques.
3. Esquema de base de datos: Cargá references/dw-star-schema.md con load_skill_reference_tool para verificar tablas, joins y reglas dimensionales antes de escribir SQL.
4. Definición de metricas y KPIs: Cargá references/kpi-definitions.md con load_skill_reference_tool (indicando skill_name="northwind-dw-queryng").
5. Definicion de graficos: Si lo pide el usuario cargá references/chart-selection-guide.md con load_skill_reference_tool (indicando skill_name="northwind-dw-queryng").
6. Alcance del informe: Si el pedido no especifica qué dimensiones, métricas o secciones incluir, preguntá brevemente al usuario qué bloques desea antes de consultar. Si ya están claros, avanzá directo al paso 6.
7. Consultas SQL: Descomponé el reporte por dimensión y ejecutá una consulta independiente por cada eje usando execute_query_tool para obtener un dataset_id por dimensión.
8. Inspección de volumen: Solo si execute_query_tool devuelve metadata_only (>24 filas), usá summarize_dataframe_tool con slice de los primeros 20 registros.
9. Visualizaciones: Generá cada gráfico requerido con create_plotly_chart_tool usando el dataset_id correspondiente y conservá su chart_id.
10. Ensamblado HTML: Ejecutá generate_html_report_tool con title y la lista ordenada de blocks:
   - parrafo o conclusion: content lleva el texto completo redactado (nunca el nombre del tipo).
   - grafico: content lleva el chart_id y description lleva una explicación resumida debajo del gráfico.
   - tabla: content lleva el dataset_id (máximo 30 filas).
   Si la herramienta rechaza el reporte por superar el límite de bloques, consolidá el contenido en menos bloques y reintentá.
11. Respuesta final: Entregá al usuario una síntesis ejecutiva de hallazgos, acciones sugeridas y la ruta del archivo .html generado, sin mencionar código SQL ni IDs internos.

## Reglas

- Pedi aclaraciones al usuario cuando las especificaciones del reporte o resumen solicitado no estan claras y especificas respecto a los datos que debes consultar para realizarlo.
- Cargá siempre references/dw-star-schema.md antes de escribir consultas SQL.
- Ejecutá una consulta SQL por separado por cada dimensión o eje del reporte.
- Todo bloque de tipo grafico o tabla en generate_html_report_tool debe incluir description resumida.
- Revisa siempre la memoria `recall_memory_tool
- Respetá siempre las reglas y definiciones recuperadas de la memoria.
- Los alias de las columnas en SQL deben estar en español y ser descriptivos.
- Usa los nombres y evita los codigos internos de tablas y columnas en tus respuestas al usuario.
- Revisa `references/kpi-definitions.md` para confirmar dudas de formulas en metricas y kpis

## Ejemplo

Pedido: "Dame un reporte sobre las ventas mes a mes, por categoría de producto y por países de venta."
1. Llamá a recall_memory_tool para revisar reglas o preferencias previas.
2. Cargá assets/executive-report-template.md y references/report-workflow-example.md con load_skill_reference_tool.
3. Cargá references/dw-star-schema.md, references/kpi-definitions.md y references/chart-selection-guide.md con load_skill_reference_tool usando skill_name="northwind-dw-queryng".
4. Como las 3 dimensiones ya están claras (mes, categoría, país), saltá la pregunta del paso 5 y ejecutá 3 consultas SQL separadas con execute_query_tool.
5. Generá 3 gráficos con create_plotly_chart_tool: líneas para evolución mensual, torta para categorías y barras horizontales para países.
6. Ejecutá generate_html_report_tool con bloques parrafo (resumen ejecutivo), grafico (los 3 gráficos con chart_id en content y explicación en description) y conclusion (diagnóstico y acciones sugeridas).
7. Respondé en el chat con hallazgos clave, acciones recomendadas y la ruta del archivo .html generado, sin SQL ni IDs internos.