# Esquema Northwind DW (PostgreSQL)

## Jerarquías y Joins (seguir la cadena exacta, no saltear tablas)
- **Producto:** `sales.ProductKey -> product.ProductKey` y `product.CategoryKey -> category.CategoryKey` *(nunca unir `sales` directo con `category`)*.
- **Tiempo (Role-Playing):** `sales.[OrderDateKey|DueDateKey|ShippedDateKey] -> date.DateKey` *(default `OrderDateKey`; usar alias distintos por rol)*.
- **Geografía Cliente:** `sales.CustomerKey -> customer.CustomerKey -> city.CityKey -> state.StateKey -> country.CountryKey -> continent.ContinentKey`.
- **Geografía Proveedor:** `sales.SupplierKey -> supplier.SupplierKey -> city.CityKey -> state.StateKey -> country.CountryKey -> continent.ContinentKey`.
- **Territorio Empleado (N:N):** `sales.EmployeeKey -> employee.EmployeeKey -> territories(EmployeeKey, CityKey) -> city.CityKey -> state.StateKey -> country.CountryKey -> continent.ContinentKey` *(no usar columnas de texto de `employee`)*.
- **Transportista:** `sales.ShipperKey -> shipper.ShipperKey`.
- **Jerarquía Empleados:** `employee.SupervisorKey -> employee.EmployeeKey` *(siempre `WITH RECURSIVE`, nunca `JOIN` de 1 nivel)*.

## Reglas Críticas
- **Grano:** `sales` está a nivel línea `(OrderNo, OrderLineNo)`.
- **Fechas relativas** ("último mes/año", "últimos 2 años", "actual", "rango total"): nunca uses `CURRENT_DATE`, fechas fijas, `MAX(Date) FROM date` solo ni `MAX(d.Year), MAX(d.MonthNumber)` por separado; calculá siempre `MIN(d.Date)` / `MAX(d.Date)` (con alias explícito) sobre `sales s JOIN date d ON s.OrderDateKey = d.DateKey` (o `ORDER BY d.Year DESC, d.MonthNumber DESC LIMIT 1` para el último mes).
- **Flete (`Freight`) y métricas por orden:** `Freight` se repite por línea. Incluí las dimensiones de la orden (ej. `d.Year`, `d.Quarter`, `sh.CompanyName`, `cu.CustomerKey`) **dentro** de la CTE agrupada por `OrderNo` (`SELECT s.OrderNo, d.Year, d.Quarter, SUM(s.SalesAmount) AS venta_orden, MAX(s.Freight) AS flete_orden FROM sales s JOIN date d ON s.OrderDateKey = d.DateKey GROUP BY s.OrderNo, d.Year, d.Quarter`) y luego sumá desde esa CTE. **NUNCA vuelvas a unir una CTE agrupada por `OrderNo` con `sales`**.
- **Jerarquía de empleados (`Sales` + `Territories`):** nunca unas `sales` y `territories` en la misma consulta antes de agregar. Cuando pidan métricas de un empleado y sus subordinados, usá `WITH RECURSIVE jerarquia(root_id, emp_id)` y agregá **tanto ventas como territorios** sobre `jerarquia.emp_id` (en CTEs separadas agrupadas por `root_id`: `SUM(v.ventas)` para ventas y `COUNT(DISTINCT t.CityKey)` o `SUM(t.cant)` según se pida, nunca uniendo `territories` solo a `e.EmployeeKey`).
- **Descuentos:** `Discount` es proporción `0..1`. Monto descontado = `SUM(s.UnitPrice::numeric * s.Quantity * s.Discount::numeric)`.
- **Ausente en esquema (rechazar):** stock/inventario (`UnitsInStock`, `UnitsOnOrder`, `ReorderLevel`) y costos/márgenes (`Cost`, `CMV`, `Profit`).
- **Incluir ceros:** si preguntan "quiénes son X y cuántas Y hicieron", usá `LEFT JOIN` para no descartar entidades con 0.

## Tablas
- `continent(ContinentKey PK, ContinentName)`
- `country(CountryKey PK, CountryName, CountryCode, CountryCapital, Population, Subdivision, ContinentKey FK)`
- `state(StateKey PK, StateName, EnglishStateName, StateType, StateCode, StateCapital, RegionName, RegionCode, CountryKey FK)`
- `city(CityKey PK, CityName, StateKey FK)`
- `supplier(SupplierKey PK, CompanyName, Address, PostalCode, CityKey FK)`
- `customer(CustomerKey PK, CustomerID, CompanyName, Address, PostalCode, CityKey FK)`
- `employee(EmployeeKey PK, FirstName, LastName, Title, TitleOfCourtesy, BirthDate, HireDate, Address, City, Region, PostalCode, Country, SupervisorKey FK)`
- `territories(EmployeeKey PK/FK, CityKey PK/FK)`
- `category(CategoryKey PK, CategoryName, Description)`
- `product(ProductKey PK, ProductName, QuantityPerUnit, UnitPrice, Discontinued bit ['0'=No,'1'=Sí], CategoryKey FK)`
- `shipper(ShipperKey PK, CompanyName)`
- `date(DateKey PK, Date, DayNbWeek, DayNameWeek, DayNbMonth, DayNbYear, WeekNbYear, MonthNumber, MonthName, Quarter, Semester, Year)`
- `sales(CustomerKey FK, EmployeeKey FK, OrderDateKey FK, DueDateKey FK, ShippedDateKey FK, ShipperKey FK, ProductKey FK, SupplierKey FK, OrderNo, OrderLineNo, UnitPrice, Quantity, Discount, SalesAmount, Freight)`