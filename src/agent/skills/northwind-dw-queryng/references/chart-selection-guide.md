# Guía de Gráficos (create_plotly_chart_tool)

- **Eje X temporal:** 1 columna unívoca en `dimensions[0]` (`YYYY-MM`, `YYYY-Q#`, `year` o `date`; nunca mes suelto si cruza años) ordenada `ASC` (para "últimos N": `DESC LIMIT N` en CTE y `ORDER BY periodo ASC` afuera). Comparativa interanual: `[mes, year]`.
- **Eje Y:** solo columnas numéricas en `metrics`.
- **Series:** 2ª dimensión en `dimensions[1]`.
- **Filtro:** `filter_column` solo si el usuario pide filtro/selector interactivo.
- **Orden horizontal bar:** `ASC` para que el mayor quede arriba.
- **Etiquetas:** `title`, `x_label` y `y_label` en lenguaje de negocio (no nombres técnicos de columna).

## `chart_type` (literal exacto)
- Temporal, 1 serie: `"lineas"` | `[tiempo]`, `[val]`
- Temporal, 2-3 categorías: `"multilineas"` | `[tiempo, cat]`, `[val]`
- Temporal, varias métricas: `"multilineas"` | `[tiempo]`, `[m1, m2]`
- Temporal, >3 categorías o composición: `"column stacker bar"` | `[tiempo, cat]`, `[val]`
- Temporal acumulado, 1 serie: `"area char"` | `[tiempo]`, `[val]`
- Temporal acumulado, ≤3 categorías: `"multiareachart"` | `[tiempo, cat]`, `[val]`
- Participación sin tiempo, ≤5 categorías: `"pie chart"` | `[cat]`, `[val]`
- Categorías ordinales/rangos (ABC): `"column bar"` | `[cat]`, `[val]`
- Rankings, etiquetas largas o >5 categorías: `"horizontal bar"` | `[cat]`, `[val]`
- >5 categorías con subcategoría: `"horizontal stacker bar"` | `[cat, subcat]`, `[val]`