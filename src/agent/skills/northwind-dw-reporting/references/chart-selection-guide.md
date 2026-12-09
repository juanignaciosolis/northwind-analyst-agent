# Guía de Gráficos (create_plotly_chart_tool)

Reglas:
- Tiempo en eje X: pasá una única columna temporal unificada en dimensions[0] (ej. fecha, año o '2025-03'). Nunca pases año y mes por separado.
- Métricas en eje Y: usá solo columnas numéricas en metrics.
- Series de color: pasá una segunda dimensión en dimensions[1] para mostrar todas las categorías en simultáneo con leyenda.
- Filtro interactivo: usá filter_column únicamente cuando el usuario pida filtrar o un selector interactivo. Esto genera una lista desplegable que filtra todo el gráfico por categoría (con opción Todos).
- Orden en horizontal bar: ordená de menor a mayor (ASC) para que el valor más alto quede arriba.

Selección de chart_type (usar literal exacto):
- Evolución temporal, 1 serie: "lineas" | dimensions=[tiempo], metrics=[val]
- Evolución temporal, 2 a 3 categorías: "multilineas" | dimensions=[tiempo, cat], metrics=[val]
- Evolución temporal, varias métricas sin categoría: "multilineas" | dimensions=[tiempo], metrics=[m1, m2]
- Evolución temporal, más de 3 categorías o composición del total: "column stacker bar" | dimensions=[tiempo, cat], metrics=[val]
- Evolución temporal acumulada bajo curva, 1 serie: "area char" | dimensions=[tiempo], metrics=[val]
- Evolución temporal acumulada, hasta 3 categorías: "multiareachart" | dimensions=[tiempo, cat], metrics=[val]
- Participación sobre total sin tiempo, hasta 5 categorías: "pie chart" | dimensions=[cat], metrics=[val]
- Categorías ordinales o rangos sin tiempo (ej. ABC): "column bar" | dimensions=[cat], metrics=[val]
- Rankings, etiquetas largas o más de 5 categorías nominales: "horizontal bar" | dimensions=[cat], metrics=[val]
- Más de 5 categorías nominales desglosadas por subcategoría: "horizontal stacker bar" | dimensions=[cat, subcat], metrics=[val]