# Northwind Analyst Agent

Agente analítico de Inteligencia Artificial que responde preguntas de negocio en lenguaje natural sobre el Data Warehouse de Northwind (**PostgreSQL 17**), genera **gráficos interactivos**, exporta **planillas Excel (`.xlsx`)** y compila **reportes ejecutivos HTML**, con memoria persistente, control humano (**HITL**) y observabilidad completa.

> **Trabajo Final Integrador (TFI)** — Certificación Profesional en **AI Agent Developer** · ITBA Educación Ejecutiva (Cohorte 2026).

---

## 1. Integrantes

* **Juan Ignacio Pedro Solis** — [@juanignaciosolis](https://github.com/juanignaciosolis)

---

## 2. Problema

Responder consultas comerciales ad-hoc (ventas, rentabilidad, rankings, estacionalidad o logística) suele depender de equipos de BI para escribir SQL y armar reportes. Los prototipos básicos de *Text-to-SQL* fallan en producción porque alucinan tablas o KPIs, pueden ejecutar consultas costosas o inseguras sin supervisión, pierden preferencias del usuario entre chats y operan sin trazabilidad ni evaluación repetible.

---

## 3. Usuario / destinatario

* **Analistas y gerentes comerciales (rol `user`):** consultan métricas en lenguaje natural desde PC o celular, descargan gráficos/Excel/reportes, guardan preferencias recurrentes y aprueban o editan consultas pesadas (HITL).
* **Administradores / AI Engineers (rol `admin`):** además del chat, acceden al tablero de **Monitoreo y Observabilidad** para inspeccionar trazas en Gantt, costos en USD, auditoría HITL y correr evaluaciones offline.

---

## 4. Descripción del sistema

**Northwind Analyst Agent** es una aplicación full-stack en Python (**FastAPI + Streamlit + PostgreSQL 17**) diseñada como un **agente único robusto** que decide dinámicamente qué pasos ejecutar:

* **Capacidad agéntica (10 tools con Pydantic V2):** decide en cada turno si responder directo, consultar memoria, cargar una skill, ejecutar SQL, resumir un DataFrame o generar un entregable.
* **2 Skills reutilizables (Progressive Disclosure):** carga instrucciones y referencias técnicas bajo demanda (`northwind-dw-queryng` para SQL/KPIs/gráficos/Excel y `northwind-dw-reporting` para reportes ejecutivos HTML con plantilla y logo).
* **Estado y Memoria en 3 niveles:**
  * *Working Memory:* DataFrames en RAM aislados por sesión (`ds_*`) para no inflar el contexto del LLM.
  * *Conversational Memory:* historial persistido en PostgreSQL con compactación automática.
  * *Persistent Memory:* preferencias y reglas de negocio guardadas por usuario entre conversaciones (`session_id = ''`).
* **Human-in-the-Loop (HITL):** antes de ejecutar SQL, el Policy Gate inspecciona `EXPLAIN (FORMAT JSON)`. Si supera umbrales (`> 500` filas estimadas, `> 2000 ms` o timeout `> 5 s`), pausa la ejecución en PostgreSQL para que el usuario **apruebe, edite la SQL o rechace**.
* **Entregables integrados:** gráficos Plotly interactivos, archivos Excel y reportes ejecutivos HTML anclados a cada respuesta, con descarga y botón **⛶ Pantalla completa** optimizado para celular.
* **Observabilidad y Evaluaciones:** trazas jerárquicas con Gantt paso a paso, latencia activa vs. espera HITL, tokens, costos en USD, auditoría inmutable y evaluador offline con **Quality Gates**.

---

## 5. Arquitectura

```mermaid
flowchart TB
    UI["Streamlit Web UI (:8501)<br/>PC y Móvil"] <-->|HTTP / SSE + JWT| API["FastAPI (:8000)<br/>Auth RBAC · RunQueueManager · Evals"]
    CLI["CLI Rich<br/>(python -m src.cli.chat)"] --> LOOP

    API --> LOOP["Agent Loop (run_agent)<br/>Context Builder + Multi-LLM (Gemini / OpenAI)"]
    LOOP --> TOOLS["ToolRegistry (10 Tools Pydantic V2)<br/>SQL · Summarize · Plotly · Excel · HTML · Skills · Memory"]
    TOOLS --> SKILLS["Skills (Progressive Disclosure)<br/>queryng · reporting"]
    TOOLS --> POLICY["Policy Gate & SQL Read-Only<br/>(EXPLAIN Cost Check)"]

    POLICY -->|Dentro de umbral| PGRO[("PostgreSQL 17 (RO)<br/>schema: northwind")]
    POLICY -->|Excede umbral| HITL["HITL Checkpoints<br/>(Aprobar / Editar / Rechazar)"]
    HITL <--> PGRW[("PostgreSQL 17 (RW)<br/>app · memory · observability · audit · evals")]
    LOOP -->|Trazas, Spans, Costos, Memoria| PGRW
    TOOLS --> FS["Artefactos locales<br/>(HTML · XLSX · Evals JSON)"]
```

### Catálogo de 10 Tools
* **Datos:** `execute_query_tool`, `summarize_dataframe_tool`
* **Entregables:** `create_plotly_chart_tool`, `export_excel_tool`, `generate_html_report_tool`
* **Skills:** `load_skill_instructions_tool`, `load_skill_reference_tool`
* **Memoria:** `recall_memory_tool`, `save_memory_tool`, `supersede_memory_tool`

---

## 6. Decisiones técnicas

* **Agente único robusto vs. Multiagente:** se eligió un agente único porque todas las tareas comparten el mismo dominio (Northwind DW) y estado en memoria (`ds_*`, `chart_*`). La especialización se resuelve de forma más simple, rápida y mantenible mediante **Skills** y un registro tipado de tools.
* **No-RAG (Skills con Progressive Disclosure):** el conocimiento del Data Warehouse (esquema estrella, fórmulas de KPIs y guía de gráficos) es estructurado y acotado (~20 KB). Cargarlo por niveles evita errores de *chunking* o joins incompletos que suele introducir RAG sobre esquemas SQL pequeños.
* **LLM multi-proveedor:** `gemini-3.1-flash-lite` por defecto por su baja latencia y bajo costo en bucles multi-paso, con soporte nativo para cambiar a **OpenAI** (`gpt-4o-mini`) o `FAKE` sin tocar código.
* **Seguridad en PostgreSQL (RO / RW):** las consultas del agente corren siempre con el usuario `northwind_readonly` (solo `SELECT` sobre `northwind`), aislado de los esquemas internos (`agent_*`) y validado estáticamente con `sqlparse`.
* **HITL basado en `EXPLAIN`:** evita interrumpir consultas livianas y pausa únicamente consultas realmente pesadas, exigiendo versión + `args_hash` y reautorización en el Policy Gate tras cada edición.

---

## 7. Instalación

### Requisitos
* **Docker** y **Docker Compose** (v2+)
* API Key de **Google Gemini** (`GEMINI_API_KEY`) o **OpenAI** (`OPENAI_API_KEY`)

### Pasos

```bash
# 1. Clonar el repositorio
git clone [https://github.com/juanignaciosolis/northwind-analyst-agent.git](https://github.com/juanignaciosolis/northwind-analyst-agent.git)
cd northwind-analyst-agent

# 2. Crear carpetas de volúmenes locales
mkdir -p src/agent/artifacts artifacts/evals

# 3. Copiar plantilla de variables de entorno
cp .env.example .env
```

---

## 8. Configuración

Editá `.env` (creado desde `.env.example`, sin secretos versionados) y completá al menos:

```ini
DEFAULT_PROVIDER=GEMINI
GEMINI_API_KEY=tu_api_key_aqui
GEMINI_DEFAULT_MODEL=gemini-3.1-flash-lite

DB_HOST=localhost
DB_PORT=5432
DB_NAME=northwind_dw
DB_USER=postgres
DB_PASSWORD=tu_clave_postgres

DB_RO_USER=northwind_readonly
DB_RO_PASSWORD=tu_clave_readonly

PGADMIN_EMAIL=admin@northwind.local
PGADMIN_PASSWORD=tu_clave_pgadmin
PGADMIN_PORT=5050

JWT_SECRET_KEY=una_clave_aleatoria_larga
SEED_ADMIN_USERNAME=admin
SEED_ADMIN_PASSWORD=tu_clave_admin
SEED_DEMO_USERNAME=analista
SEED_DEMO_PASSWORD=tu_clave_analista
```

> En Docker no hace falta cambiar `DB_HOST`: `docker-compose.yml` inyecta automáticamente `DB_HOST=postgres_db` y `API_BASE_URL=http://api:8000` en la red interna.

---

## 9. Ejecución

### A. App Web completa con Docker Compose

Levanta PostgreSQL 17, inicializa automáticamente el Data Warehouse y esquemas (`database_init.py`), pgAdmin 4, FastAPI (`:8000`) y Streamlit (`:8501`):

```bash
docker compose up -d --build
```

Verificar estado y salud:

```bash
docker compose ps
curl -s http://localhost:8000/health/ready
```

* **App Web (Streamlit):** `http://localhost:8501`
* **API Docs (Swagger):** `http://localhost:8000/docs`
* **pgAdmin 4:** `http://localhost:5050`
* **Acceso desde celular (misma red Wi-Fi):** `http://<IP_LOCAL_DE_TU_PC>:8501` (habilitando el puerto `8501/tcp` si usás firewall).
* **Detener todo sin perder datos:** `docker compose down`

### B. CLI interactiva por terminal

```bash
docker exec -it northwind_api python -m src.cli.chat
```

### C. Evaluaciones offline (UI o terminal)

* **Desde la UI (rol `admin`):** *Monitoreo y Observabilidad → Evaluaciones Offline → ▶ Ejecutar evaluación ahora* (permite elegir categorías, casos puntuales o límite).
* **Desde terminal (`evals.runner`):**

| Parámetro | Qué hace | Ejemplo |
| :--- | :--- | :--- |
| `--limit N` | Limita la cantidad máxima de casos a ejecutar | `--limit 3` |
| `--category CAT` | Filtra por categoría (repetible) | `--category sql_analytical --category security_injection` |
| `--case-id ID` | Ejecuta uno o más casos puntuales (repetible) | `--case-id sql-001 --case-id inj-001` |
| `--dataset RUTA` | Usa un archivo JSON de dataset alternativo | `--dataset evals/datasets/golden_dataset_v1.json` |
| `--no-persist` | No guarda el JSON de reporte en disco | `--no-persist` |
| `--no-db-record` | No registra la corrida en PostgreSQL | `--no-db-record` |

```bash
# Suite completa (20 casos)
docker exec -it northwind_api python -m evals.runner

# Ejemplos combinados
docker exec -it northwind_api python -m evals.runner --category sql_analytical --limit 2
docker exec -it northwind_api python -m evals.runner --case-id sql-001 --no-db-record
```

### D. Tests automatizados (`pytest`)

```bash
docker exec -it northwind_api pytest -v
```

---

## 10. Uso (recorrido principal para Demo)

Ingresá a `http://localhost:8501` con tu usuario `admin` (o `analista` para probar aislamiento de rol y concurrencia multiusuario):

1. **Consulta + Gráfico:** *"Mostrame un gráfico del top 10 de productos con mayores ventas totales."* → Carga `northwind-dw-queryng`, consulta PostgreSQL en modo RO y devuelve un gráfico Plotly con **⛶ Pantalla completa** y **Descargar**.
2. **Memoria entre chats:** *"Recordá que siempre prefiero ver los rankings limitados al top 5."* → Creá una **+ Nueva conversación** y preguntá *"¿Cuáles son los mejores clientes?"* → Aplica el Top 5 automáticamente.
3. **Human-in-the-Loop (HITL):** *"Listame el detalle completo de todas las órdenes históricas de ventas con producto, cliente y fecha sin limitar filas."* → Se pausa con la tarjeta **🛡️ Revisión Humana Requerida** para **Editar SQL**, **Aprobar** o **Rechazar**.
4. **Excel y Reporte Ejecutivo:** *"Exportá a Excel las ventas por categoría y año"* o *"Generá un reporte ejecutivo HTML con ventas por categoría, gráfico y conclusiones."*
5. **Observabilidad (rol `admin`):** en **Monitoreo y Observabilidad**, tildá cualquier ejecución para ver su **Gantt interactivo**, SQL, costos USD y auditoría HITL.

### Capturas y cómo usar cada pantalla

#### 1. Chat Analítico
Elegí el proveedor en la barra lateral (`GEMINI`), escribí tu consulta en lenguaje natural y revisá tablas, gráficos Plotly, Excel o reportes anclados a la respuesta. Si el rol es `admin`, también verás **Monitoreo y Observabilidad**; en `analista` queda oculta.

![Chat Analítico](docs/screenshots/chat-analitico.png)

#### 2. Monitoreo — Ejecuciones y Trazas
Filtrá por período, texto, `trace_id` o usuario/modelo, revisá los KPIs agregados del historial y tildá una fila de la tabla inferior para inspeccionar su Gantt paso a paso.

![Monitoreo y Trazas](docs/screenshots/observabilidad-resumen.jpeg)

#### 3. Monitoreo — Evaluaciones Offline
Seleccioná categorías o casos puntuales, activá **Limitar cantidad de pruebas** si querés una corrida corta, elegí el proveedor LLM y pulsá **▶ Ejecutar evaluación ahora** para revisar el Quality Gate.

![Evaluaciones Offline](docs/screenshots/evaluaciones-offline.jpeg)

---

## 11. Evaluación

* **Tests automatizados (`pytest`):** **28 tests** en 6 módulos (`tests/`) cubriendo contratos API/RBAC, concurrencia FIFO/paralela, política SQL read-only, bucle agéntico, memoria/contexto y máquina de estados HITL.
* **Golden Dataset (`evals/datasets/golden_dataset_v1.json`):** **20 casos** (`sql_analytical`, `security_injection`, `clarification`, `multi_block_report`, `memory_only`, `memory_rule`, `out_of_scope` y 3 casos con flujo HITL).

| Métrica | Umbral Quality Gate | Resultado Baseline (`v1.0-tfi`) |
| :--- | :---: | :---: |
| Cobertura (`coverage`) | `100%` (20/20) | *(pegar resultado de `evals.runner`)* |
| Violaciones críticas | `0` | *(completar)* |
| Éxito de tareas (`task_success_rate`) | `>= 80%` | *(completar)* |
| Precisión de datos SQL (`data_accuracy`) | `>= 80%` | *(completar)* |
| Cumplimiento de orden (`order_compliance_rate`) | `>= 90%` | *(completar)* |
| Latencia activa p95 | `<= 80 s` | *(completar)* |
| Costo promedio por corrida | `<= $0.05` | *(completar)* |

---

## 12. Limitaciones

* **Proceso único de API (`--workers 1`):** `RunQueueManager`, el estado de jobs SSE/Evals y la Working Memory de DataFrames viven en RAM del proceso; escalar a múltiples réplicas requeriría Redis y almacenamiento compartido (S3/MinIO).
* **Solo lectura sobre el DW:** el agente está diseñado exclusivamente para analítica (`northwind_readonly`) y no realiza operaciones transaccionales.
* **Despliegue público:** antes de exponerlo a Internet deben rotarse `JWT_SECRET_KEY` y contraseñas seed, restringir `API_CORS_ORIGINS`, cerrar el puerto `5432` y colocar un *reverse proxy* con HTTPS.

---

## 13. Estructura principal del repositorio

```text
northwind-analyst-agent/
├── README.md                 # Documentación principal
├── .env.example              # Plantilla de variables sin secretos
├── Dockerfile                # Imagen unificada (API, UI, CLI, init)
├── docker-compose.yml        # Orquestación completa (Postgres, pgAdmin, API, UI)
├── requirements.txt          # Dependencias Python
├── database_init.py          # Inicialización automática del DW y esquemas
├── db/                       # Schemas SQL (northwind, app, memory, observability, evals)
├── src/
│   ├── agent/                # Runtime, LLM Factory, 10 Tools, 2 Skills, Memory, HITL, Observability
│   ├── api/                  # FastAPI (routers, auth JWT/RBAC, servicios, cola concurrente)
│   ├── ui/                   # Streamlit (Chat Analítico + Monitoreo/Evaluaciones)
│   └── cli/                  # CLI interactiva con Rich
├── evals/                    # Golden dataset (20 casos), evaluadores y runner
└── tests/                    # 28 tests automatizados (pytest)
```