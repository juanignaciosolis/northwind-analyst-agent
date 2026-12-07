---
name: northwind-dw-analytics
description: "Consulta y analiza el Data Warehouse Northwind en PostgreSQL. Activar SIEMPRE ante consultas puntuales, pedidos de graficos, pedidos de reportes o análisis OLAP, KPIs (ventas, ticket promedio, descuentos, fletes, entregas, ABC)"
metadata:
  course-version: "1.1.0"
  course-activation: "northwind|cuánto|cuántos|cuál|qué|listar|mostrar|producto|categoría|precio|orden|pedido|cliente|empleado|proveedor|envío|flete|ciudad|país|continente|ventas|facturación|analizar|kpi|abc|pareto|ticket promedio|evolución|ranking|top|graficar|gráfico|reporte|informe|excel|exportar|descargar"
  course-negative-signals: "INSERT|UPDATE|DELETE|DROP|ALTER|crear tabla|borrar datos|saludo|hola|clima|receta"
  course-tool-hints: "execute_query_tool|summarize_dataframe_tool|create_plotly_chart_tool|export_excel_tool|generate_html_report_tool"
  course-resources: "references/kpi-definitions.md|references/kpi-sql-examples.md|references/chart-selection-guide.md|references/report-workflow-example.md|assets/executive-report-template.md"
  course-tags: "northwind|postgresql|data-warehouse|olap|snowflake|analytics|kpi|plotly|excel|html-report"
---

# Flujo de trabajo Analítico

## Instrucciones

Usá las herramientas y recursos según lo que necesite la consulta del usuario:

1. Memoria: Si el usuario expresa una preferencia, regla de negocio, definición de KPI o corrección, consultá recall_memory_tool y actualizala con supersede_memory_tool (o guardala con save_memory_tool si es nueva).
2. Análisis del requerimiento: Analizá la consulta del usuario y descomponela en dimensiones y hechos para responder.
3. Definición de métricas y KPIs: Cuando el usuario pregunte cómo se define o pida calcular métricas de negocio (ventas, facturación bruta/neta, unidades, descuentos, ticket promedio, unidades por orden, frecuencia de compra, tasa de recompra, participación/mix, crecimiento, fletes, lead time, entregas a tiempo, ABC/Pareto, discontinuados o penetración por población), consultá antes references/kpi-definitions.md con load_skill_reference_tool (y references/kpi-sql-examples.md si necesitás ejemplos con CTEs o funciones ventana).
4. Consulta SQL: Diseñá la consulta SQL usando el esquema de esta skill (y las fórmulas de kpi-definitions.md si aplica) y ejecutala con execute_query_tool. Si el reporte abarca múltiples ejes o dimensiones independientes, ejecutá una consulta SQL separada por cada eje.
5. Inspección de volumen: Solo si execute_query_tool devuelve metadata_only, usá summarize_dataframe_tool para explorar el dataset en memoria.
6. Visualización: Si el usuario solicita un gráfico, consultá antes references/chart-selection-guide.md con load_skill_reference_tool y generalo con create_plotly_chart_tool usando el dataset_id obtenido.
7. Exportación de datos: Si el usuario pide descargar, exportar o guardar los datos, usá export_excel_tool pasando el dataset_id correspondiente e informá la ruta del archivo .xlsx generado.
8. Reporte: Si el usuario pide generar, armar o exportar un informe o reporte, consultá primero assets/executive-report-template.md y references/report-workflow-example.md con load_skill_reference_tool para tomar su secuencia de consultas, gráficos y bloques como guía, y luego ejecutá generate_html_report_tool.

## Reglas

- Ejecutá las herramientas de inmediato en el mismo turno sin pedir confirmación previa al usuario.
- Antes de definir o calcular un KPI, verificá su fórmula, granularidad y dimensiones permitidas en references/kpi-definitions.md.
- Antes de armar un reporte HTML multidimensional, leé assets/executive-report-template.md y references/report-workflow-example.md con load_skill_reference_tool.
- Revisá el esquema y las reglas dimensionales de esta skill antes de escribir SQL.
- No uses comillas dobles ni simples para nombrar tablas o columnas en las consultas SQL.
- Prohibido mostrar código SQL, consultas o menciones a dataset_id / chart_id en la respuesta final bajo ninguna circunstancia.
- Respetá siempre las reglas, preferencias y definiciones recuperadas de la memoria.

## Ejemplo

Si el usuario pide un reporte de ventas por múltiples dimensiones (por ejemplo: mes a mes, por categoría de producto y por países de venta) con gráficos:
1. Llamá a recall_memory_tool para verificar reglas o preferencias previas.
2. Llamá a load_skill_reference_tool con relative_path="assets/executive-report-template.md", relative_path="references/chart-selection-guide.md" y relative_path="references/report-workflow-example.md" para seguir la secuencia completa de ejecución y armado de bloques.
3. Ejecutá con execute_query_tool una consulta SQL independiente por cada eje de análisis según el esquema incluido abajo (si alguna devuelve metadata_only, inspeccionala con summarize_dataframe_tool).
4. Generá cada visualización con create_plotly_chart_tool usando el dataset_id de su consulta correspondiente.
5. Ejecutá generate_html_report_tool combinando bloques de tipo "parrafo", "grafico" (con chart_id en content y explicación resumida en description), "tabla" (opcional con dataset_id) y "conclusion" (con diagnóstico y acciones sugeridas).
6. Redactá la respuesta final al usuario presentando brevemente los hallazgos clave, acciones sugeridas y la ruta del archivo generado, sin mencionar SQL ni IDs internos.

## Ventanas de Tiempo y Fechas Relativas

- Períodos relativos o extremos (último período, último mes, último año, primer período, primer mes, primer año, corriente, actual, rango total): no uses CURRENT_DATE ni fechas fijas; calculá el extremo con MIN o MAX sobre las fechas con ventas registradas en sales (por ejemplo, MIN(OrderDateKey) / MAX(OrderDateKey)).
- Fecha por defecto: Salvo que el usuario pida fecha de vencimiento o envío, usá sales.OrderDateKey -> date.DateKey.

## Reglas Dimensionales (Cubo OLAP)

- Cubo atómico: sales(OrderDateKey, ProductKey, CustomerKey). Grano físico: línea de detalle (OrderNo, OrderLineNo).
- Tiempo (Role-Playing): sales.[OrderDateKey | DueDateKey | ShippedDateKey] -> date.DateKey (Date -> WeekNbYear -> MonthNumber -> Quarter -> Semester -> Year). Usá alias distintos por rol.
- Producto (Snowflake): sales.ProductKey -> product.ProductKey -> category.CategoryKey.
- Geografía Cliente (Snowflake): sales.CustomerKey -> customer.CustomerKey -> city -> state -> country -> continent.
- Geografía Proveedor (Snowflake): sales.SupplierKey -> supplier.SupplierKey -> city -> state -> country -> continent.
- Territorio Empleado (Puente): sales.EmployeeKey -> employee.EmployeeKey -> territories -> city -> state -> country -> continent (no uses campos de texto de employee para cruces geográficos).
- Ausente en esquema (prohibido consultar): stock/inventario (UnitsInStock, UnitsOnOrder, ReorderLevel) y costos/márgenes (Cost, CMV, Profit).

## Esquema PostgreSQL Northwind DW

```sql
CREATE TABLE continent(
 ContinentKey int GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
 ContinentName varchar(20) NOT NULL -- Nombre del continente
);

CREATE TABLE country(
 CountryKey int GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
 CountryName varchar(40) NOT NULL, -- Nombre del país
 CountryCode varchar(3) NOT NULL, -- Código de país
 CountryCapital varchar(40) NOT NULL, -- Capital
 Population int NULL, -- Población
 Subdivision text NULL, -- Subdivisión política
 ContinentKey int NOT NULL -- Relación con Continente
);

CREATE TABLE state(
 StateKey int GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
 StateName varchar(40) NOT NULL, -- Nombre del estado/provincia
 EnglishStateName varchar(40) NULL, -- Nombre en inglés
 StateType varchar(40) NOT NULL, -- Tipo de estado
 StateCode varchar(3) NULL, -- Código de estado
 StateCapital varchar(40) NULL, -- Capital del estado
 RegionName varchar(40) NULL, -- Región interna
 RegionCode varchar(3) NULL, -- Código de región
 CountryKey int NOT NULL -- Relación con País
);

CREATE TABLE city(
 CityKey int GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
 CityName varchar(40) NOT NULL, -- Nombre de la ciudad
 StateKey int NOT NULL -- Relación con Estado
);

CREATE TABLE supplier(
 SupplierKey int PRIMARY KEY, -- Clave del proveedor
 CompanyName varchar(40) NOT NULL, -- Nombre de la empresa proveedora
 Address varchar(60) NULL, -- Dirección
 PostalCode varchar(10) NULL, -- Código postal
 CityKey int NULL -- Relación con Ciudad
);

CREATE TABLE customer(
 CustomerKey int GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, -- Clave del cliente
 CustomerID char(5) NOT NULL, -- ID transaccional del cliente
 CompanyName varchar(40) NOT NULL, -- Nombre de la empresa cliente
 Address varchar(60) NULL, -- Dirección
 PostalCode varchar(10) NULL, -- Código postal
 CityKey int NULL -- Relación con Ciudad
);

CREATE TABLE employee(
 EmployeeKey int PRIMARY KEY, -- Clave del empleado
 FirstName varchar(10) NOT NULL, -- Nombre
 LastName varchar(20) NOT NULL, -- Apellido
 Title varchar(30) NULL, -- Cargo
 TitleOfCourtesy varchar(25) NULL, -- Título de cortesía
 BirthDate date NULL, -- Fecha de nacimiento
 HireDate date NULL, -- Fecha de contratación
 Address varchar(60) NULL, -- Dirección residencial
 City varchar(15) NULL, -- Ciudad (texto)
 Region varchar(15) NULL, -- Región (texto)
 PostalCode varchar(10) NULL, -- Código postal
 Country varchar(15) NULL, -- País (texto)
 SupervisorKey int NULL -- Clave del jefe directo
);

CREATE TABLE territories(
 EmployeeKey int NOT NULL, -- Relación con Empleado
 CityKey int NOT NULL, -- Relación con Ciudad
 CONSTRAINT PK_Territories_EmployeeKey_CityKey PRIMARY KEY (EmployeeKey, CityKey)
);

CREATE TABLE category(
 CategoryKey int PRIMARY KEY, -- Clave de la categoría
 CategoryName varchar(15) NOT NULL, -- Nombre de la categoría
 Description text NULL -- Descripción de categoría
);

CREATE TABLE product(
 ProductKey int PRIMARY KEY, -- Clave del producto
 ProductName varchar(40) NOT NULL, -- Nombre del producto
 QuantityPerUnit varchar(20) NULL, -- Cantidad por unidad
 UnitPrice real NULL, -- Precio unitario base
 Discontinued bit NOT NULL, -- Descontinuado ('0'=No, '1'=Sí)
 CategoryKey int NULL -- Relación con Categoría
);

CREATE TABLE shipper(
 ShipperKey int PRIMARY KEY, -- Clave del transportista
 CompanyName varchar(40) NOT NULL -- Nombre de la empresa de transporte
);

CREATE TABLE date(
 DateKey int GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, -- Clave de fecha (AAAAMMDD)
 Date date NULL, -- Fecha formato date
 DayNbWeek smallint NULL, -- Número de día de la semana (1-7)
 DayNameWeek varchar(10) NULL, -- Nombre del día
 DayNbMonth smallint NULL, -- Día del mes (1-31)
 DayNbYear smallint NULL, -- Día del año (1-366)
 WeekNbYear smallint NULL, -- Semana del año (1-53)
 MonthNumber smallint NULL, -- Número de mes (1-12)
 MonthName varchar(10) NULL, -- Nombre del mes
 Quarter smallint NULL, -- Trimestre (1-4)
 Semester smallint NULL, -- Semestre (1-2)
 Year int NULL -- Año
);

CREATE TABLE sales(
 CustomerKey int NOT NULL, -- Relación con Cliente
 EmployeeKey int NOT NULL, -- Relación con Empleado
 OrderDateKey int NOT NULL, -- Relación con Fecha de Orden
 DueDateKey int NOT NULL, -- Relación con Fecha de Vencimiento
 ShippedDateKey int NOT NULL, -- Relación con Fecha de Envío
 ShipperKey int NOT NULL, -- Relación con Transportista
 ProductKey int NOT NULL, -- Relación con Producto
 SupplierKey int NULL, -- Relación con Proveedor
 OrderNo int NOT NULL, -- Número de Pedido
 OrderLineNo int NOT NULL, -- Línea de Detalle del Pedido
 UnitPrice real NOT NULL, -- Precio unitario vendido
 Quantity smallint NOT NULL, -- Cantidad vendida
 Discount real NOT NULL, -- Descuento aplicado
 SalesAmount real NOT NULL, -- Monto total de la venta (Métrica)
 Freight real NOT NULL -- Costo de flete
);