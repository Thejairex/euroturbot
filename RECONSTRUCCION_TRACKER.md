# Reconstruir el tracker desde TourplanNX

Estudio del 2026-12-29. El tracker PostgreSQL anterior (`13.140.221.8`) se da por perdido.
**No correr el bot hasta completar esto**: con el tracker vacío se vuelve a intentar todo lo ya cargado.

## Qué se comprobó (solo lectura)

- `GetAccountingTransactions` funciona desde el servidor. Para `1AGU02` devolvió 50.493 líneas.
- Cada línea trae `TransactionType`, `Item`, `TransactionAmount`, `TransactionCurrency`,
  `TransactionReference` y `RelatedReference`. **No trae número de voucher.**
- `Item` es el `Booking_Reference` del Excel con el número rellenado a 6 dígitos (`ERFI9968` → `ERFI009968`).
- Prueba con `1WAL01` contra el reporte del 2026-12-02: las 6 filas `ok` aparecen como líneas `Invoice`
  con el mismo booking e importe; la fila `skipped` no aparece. Sus cheques figuran como líneas `Cheque`
  con `RelatedReference` = referencia de la factura.
- `GetCreditorVoucherDetails` dio HTTP 500 en la única prueba. No se investigó.

## Fuentes que quedan en la PC de desarrollo (`automatizacion/`)

| Fuente | Cubre | Uso |
|---|---|---|
| `outputs/reports/Datos3TK_registros_completos_20261202.csv` | 15.411 filas de Datos 3 (3.396 ok, 2.900 con cheque ok) | Validar la reconstrucción |
| `outputs/logs/automation.log` | 2026-06-05 a 2026-12-14 | Segunda validación |
| `input/` y `processed/` (`.xlsx`) | 1.365 proveedores | Filas a clasificar |
| `outputs/tracker.db` | Solo "Datos 2", de junio, y está dañado | No sirve |

## Primera opción a descartar: un Excel nuevo

Los Excel tienen las columnas `InvoicedServiceCurrency` y `ChequeServiceCurrency`. En los tres archivos
valen 0 en todas las filas, así que **no se sabe si el export las completa**. Preguntar a quien los genera.
Si las completa, un export nuevo da el estado por voucher y es mejor que cualquier reconstrucción.
Cómo comprobarlo: el voucher 4445 de `1AGU02` (cargado el 2026-12-03) debe venir con 44.

## Reconstrucción desde TourplanNX

1. Por proveedor, una llamada a `GetAccountingTransactions` (1.365 proveedores, solo lectura).
2. Clave de cruce: proveedor + moneda + booking + importe. Entran **todas** las líneas `Invoice`,
   también las cargadas a mano.
3. La clave se repite mucho (en Datos 5 solo 24.237 de 121.928 filas tienen clave única). Se compara
   por cantidad:
   - facturas ≥ filas del grupo: todas `ok`;
   - sin facturas: `pending`;
   - menos facturas que filas: el grupo queda `skipped` para revisión manual (no se adivina cuál falta).
4. Cheques: una factura está pagada si una línea `Cheque` la nombra en `RelatedReference`.
   El tracker marca cheques por proveedor + moneda: marcar `ok` bloquea cheques futuros de ese par.
5. Generar primero un reporte, sin escribir en ninguna base. Criterio para aceptarlo: encuentra las
   3.396 filas `ok` del CSV; cada diferencia se explica.
6. Recién entonces cargar la base `euroturbot` y pasar `~/euroturbot-tracker.env` al `.env` del bot.

## Riesgos

- No se recuperan los estados `failed`, `skipped` ni `disabled`: el bot los vuelve a evaluar.
- La referencia es `INV{row_index}{proveedor}` sin nombre de archivo. Una fila de un Excel puede repetir
  la referencia de otra, TourplanNX responde "Reference Exists" y el bot la marca `ok` sin cargarla.
  El reporte debe listar las filas `pending` cuya referencia ya existe.
- Que un grupo quede `ok` depende de que booking e importe coincidan exactamente; las facturas cargadas
  con otro importe (por ejemplo en 0,00, T010) dejan la fila como `pending`.

## Script de reporte

`automatizacion/reconstruir_tracker.py` genera `outputs/reconstruccion/reporte.csv` y `cheques.csv`.
No escribe en ninguna base. Probado sin conexión: las reglas con datos armados, y `1WAL01` con las
líneas vistas en TourplanNX (6 de 6 `ok`). **La consulta de todos los proveedores todavía no se corrió.**

Para correrlo en el servidor, los Excel van en `automatizacion/outputs/reconstruccion/excel/`
(**nunca en `input/`**: el bot los procesaría). Primero una muestra con `--proveedores`.

Además de las reglas de arriba, quedan `revisar`: los bookings con nota de crédito, los que tienen
facturas por otro importe y las filas cuya referencia ya existe en TourplanNX.

## Muestra del 2026-12-29 (Datos 3)

Se leyeron 4 de 10 proveedores; la consulta se cortó con `MaxUsersExceeded`. De 1.042 filas que el
reporte del 2 de diciembre daba `ok`, 114 no coincidían con el cruce por importe, y las 114 estaban
en TourplanNX: la factura con la referencia vieja existe y contiene el booking. Causas: filas con
costo 0 y filas en ARS cargadas en USD. Por eso hay una segunda pasada **por cantidad de facturas del
booking** (marcada en la columna `motivo`). Puede dar `ok` de más si el booking tiene facturas de
servicios que no están en los Excel. Falta volver a correr la muestra con esta regla.

Repetida con la regla nueva (mismos 4 proveedores, sin conectarse): **0 distintas de 1.042**.
Además dio `ok` a 228 filas que el reporte viejo tenía `skipped` (172 por cantidad, 56 exactas) y a 3
`failed`. Sin revisar si están realmente cargadas. Si no lo están, el bot no las cargaría.

### Revisión de los `skipped` que dan `ok`

Se repitió sin conexión con **los tres Excel juntos**, que es como hay que correrlo siempre: con uno solo,
las facturas de vouchers de otros archivos quedan "libres" y el cruce por cantidad da `ok` de más.

- `skipped` que dan `ok`: 215 (más 1 `failed`). 46 coinciden en booking, moneda e importe; el resto
  salió por cantidad (con costo 0 o importe distinto). Casi todas apuntan a facturas del bot (`INV...`).
- El bot saltea una fila, entre otros casos, cuando el voucher no aparece en la lupa, lo que es compatible
  con que ya esté facturado. No se pudo confirmar voucher por voucher (el endpoint dio HTTP 500).
- De las 1.042 `ok` comparables, 6 pasan a `revisar` (menos facturas que vouchers del booking).
- Pendiente: en Datos 5, 25.447 filas quedan `revisar`, casi todas por bookings con menos facturas que
  vouchers (4 proveedores). Hay que decidir cómo resolverlas antes de cargar la base.

### Las filas `revisar` de Datos 5

82.409 filas leídas (un voucher por fila), 25.447 `revisar`: 20.009 de `1EURO1` y 5.389 de `1AGU02`.
Ninguna columna del Excel separa las cargadas de las que no. `Voucher_Status = I` (34.367 filas, casi
solo en Datos 5) **no alcanza**: 40% de esas filas no tiene ninguna factura de su booking, y 43% de las
que están en blanco sí. Qué significa `I` hay que preguntarlo a quien genera el Excel.

**Regla propuesta:** cargar `revisar` como `skipped` (el bot no las toca) con la lista aparte.
Pasarlas a `pending` solo si se comprueba que la búsqueda de vouchers no devuelve los ya facturados.

**Comprobación pendiente, también necesaria para las `pending`:** pedir `GetCreditorVoucherDetails`
por un voucher ya facturado (1AGU02, 4445) y ver si aparece. El servidor tiene `EXECUTION_BACKEND=api`
y ese camino manda `IncludeAll: true`; no se sabe si eso incluye los facturados. Si los incluye, el bot
podría facturarlos dos veces.

## La búsqueda de vouchers devuelve los ya facturados (2026-12-30)

`GetCreditorVoucherDetails` con `IncludeAll: true`, 1AGU02:

| Voucher | `VoucherStatus` | `InvoicedPrice` | `VoucherPreviouslyClosed` |
|---|---|---|---|
| 4445 (facturado) | `Closed` | 44.0 | sí |
| 5665 (sin facturar) | `NotPrinted` | 0.0 | no |

El bot no filtraba: por la vía API habría intentado facturar de nuevo (no se sabe si TourplanNX lo
rechaza). `vouchers.is_invoiced` los excluye ahora y la fila queda `skipped`. No se comprobó qué hace
la lupa de la vía Playwright.

Estos campos dicen el estado de cada voucher: consultarlos puede reemplazar el cruce por importe y
cantidad, y resolver las filas `revisar`. Falta probar consultas por rango.

### Consulta por rango: funciona (2026-12-30)

Vouchers 4440 a 4460, `currency='USD'`: 21 vouchers de 9 proveedores; los 4 de 1AGU02 (4443, 4444, 4445 y
4460) facturados. Sin moneda, el mismo rango había dado HTTP 500. El proveedor pedido no filtra en el
servidor, así que recorriendo los números una vez por moneda se obtienen todos los proveedores.

**Es mejor que el cruce por importe y cantidad.** Falta medir cuántos números entran en una consulta y
cuánto tarda, y leer los números de voucher de los Excel para saber cuántas consultas hacen falta.

## Plan vigente: por estado de voucher

`automatizacion/reconstruir_por_vouchers.py` (reemplaza al cruce por importe). 225.736 filas; con
`--ancho 5000` son 701 consultas (con 10.000, unas 360). No se midió cuánto tarda cada una ni el ancho
máximo. Probado solo sin conexión.

1. `--max-consultas 3` para medir. Usa la sesión guardada; `--login` inicia una sola si venció.
2. Completo. Se puede cortar y seguir.
3. `--solo-cache --cargar`, con las variables de `~/euroturbot-tracker.env`
   (`docker exec --env-file`). `revisar` se carga como `skipped`. No pisa archivos ya cargados.

**Los cheques no se cargan** y siguen pendientes. Las filas `ok` quedan sin referencia de factura.

### Medición (2026-12-30, sesión guardada)

3 consultas ARS de ancho 5000: 3469, 3835 y 1908 vouchers, 2 a 3 s cada una. Quedan 698. Los rangos
medidos son números bajos; los demás pueden tardar más.

### Resultado completo (2026-12-30)

701 consultas, sin errores. `outputs/reconstruccion/reporte_vouchers.csv` en el servidor.

| Archivo | ok | pending | revisar |
|---|---|---|---|
| Datos TK | 75990 | 12404 | 3 |
| Datos 3 | 3006 | 12404 | 1 |
| Datos 5 | 12593 | 109333 | 2 |

Los 12404 pendientes de TK y de Datos 3 son los mismos (proveedor, voucher) y están dentro de los de
Datos 5: cargar los tres tal cual los deja pendientes tres veces.

Contra el tracker viejo (Datos 3): ok→ok 2912, ok→pending 483, ok→revisar 1, skipped→ok 94,
skipped→pending 11901, failed→pending 20.

**Bug del bot:** 461 de esos 483 son proveedores con una sola fila. `process_row` llena el formulario,
no presiona OK (`create_transaction`), sale con EXIT y marca la fila `ok`: según el código, nunca se
cargaron. Falta corregirlo antes de correr.

### Carga preparada (sin ejecutar)

Cada voucher pendiente queda pendiente en un solo archivo (el que más tiene: Datos 5); en los otros es
`repetido` y se carga como `skipped`. Reporte generado en el servidor (2026-12-30): Datos 5 109333 pendientes; TK y Datos 3, 12404 repetidos y ningún pendiente.

En el servidor, tras desplegar:

```bash
docker exec --env-file ~/euroturbot-tracker.env euroturbot-monitor sh -c \
  'python reconstruir_por_vouchers.py outputs/reconstruccion/excel/*.xlsx --solo-cache --cargar'
```

Antes de confirmar, la primera línea `Cargando en` debe decir `pgsql` y `euroturbot`. El bot tiene que
correr con esas mismas variables en `.env` y con el mismo Excel (mismo nombre y contenido) en `input/`.

**Riesgo abierto:** la referencia `INV{fila}{proveedor}` no distingue archivos. Si una factura de Datos 5
coincide con una ya cargada desde otro archivo, `_classify_by_loaded` marca `skipped` sin cargar.

**Cargado el 2026-12-30** en `euroturbot` (verificado en la base): Datos 5 ok 12593 / pending 109333 / skipped 2; TK ok 75990 / skipped 12407; Datos 3 ok 3006 / skipped 12405.

**Referencias (2026-12-30):** resuelto el riesgo de referencias repetidas: `INV{marca}{fila}{proveedor}`
(`core/references.py`, 2 letras según el nombre del Excel; máximo 17 de 20 caracteres con estos datos).
No renombrar un Excel a medio procesar. Probado sin conexión; falta desplegar.
