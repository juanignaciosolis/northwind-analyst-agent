# Guía de Gráficos (create_plotly_chart_tool)

- **Eje X temporal:** 1 sola columna unificada en `dimensions[0]` (ej. `'2025-03'`, nunca año y mes separados).
- **Eje Y:** solo columnas numéricas en `metrics`.
- **Series:** 2ª dimensión en `dimensions[1]`.
- **Filtro:** `filter_column` solo si el usuario pide filtro/selector interactivo.
- **Orden horizontal bar:** `ASC` para que el mayor quede arriba.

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