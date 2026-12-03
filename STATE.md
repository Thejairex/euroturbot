# STATE.md

> Generado el 2026-08-18 a partir de CLAUDE.md, historial de commits y el diff sin commitear en el working tree. Ver notas "Por confirmar" donde no hay evidencia directa en el repo.

## Objetivo principal

Automatizar la carga de pagos/facturas de proveedores en TourplanNX (facturación de vouchers) y la creación de cheques asociados, a partir de archivos Excel, con un dashboard web (FastAPI + SSE) para arrancar, monitorear y controlar las corridas.

## Estado general

**En desarrollo activo.** Hay 7 archivos modificados sin commitear (`automatizacion/checks/main.py`, `config/settings.py`, `core/pipeline.py`, `core/stats.py`, `data/tracker.py`, `main.py`, `modules/creditor_search.py`) y el historial reciente muestra commits casi diarios sobre selección de vouchers, cheques y tracker.

## Funcionalidades principales implementadas

- **Pipeline de facturación de vouchers** (`core/pipeline.py`, `modules/`): login en TourplanNX, búsqueda de proveedor, navegación a Accounting → Transactions, carga de Reference/Voucher/Currency, selección de vouchers (masiva y por fila), commit de transacción.
- **Pipeline de cheques** (`automatizacion/checks/`): `cheque_pipeline.py`, `cheque_creator.py`, `voucher_filter.py` — creación de cheques con manejo de `invoice_reference` y proveedores exentos (`proveedores_exentos.csv`).
- **Tracker de estado migrado a PostgreSQL** (`data/tracker.py` + `migrate_to_pg.py`): reemplaza el SQLite (`outputs/tracker.db`) descripto en CLAUDE.md. Guarda estado por archivo y por fila (`processed_files`, `processed_rows`), dedup por hash y backfill de referencias.
- **Dashboard de monitoreo** (`monitor/`, FastAPI + SSE): start/stop, stream de `StatsTracker`, estado del tracker, reset, endpoint de resumen persistente de vouchers/cheques, autenticación por API key + CORS para acceso de terceros.
- **Detección de proveedores DELETED**: si el registro de un proveedor está marcado DELETED en TourplanNX (solo lectura permanente, INSERT nunca se habilita), el pipeline lo marca como estado terminal `disabled` en vez de reintentar indefinidamente (en curso, ver abajo).
- **Reportes de ejecución en Markdown** (`save_summary_report` en `core/stats.py`): resumen legible de cada corrida (OK/failed/skipped, última actividad, estado acumulado del tracker, últimos eventos de log).
- **Dockerización**: `Dockerfile` + `docker-compose.yml` para correr el monitor como contenedor (`euroturbot-monitor`, puerto 8500→8000).

## Funcionalidades en progreso (working tree sin commitear)

- Estado terminal `disabled` para proveedores DELETED: nuevas columnas/métodos en el tracker (`mark_row_disabled`, `mark_rows_disabled_bulk`, `reset_disabled_to_pending`, `get_status_counts`) y detección en `pipeline.py` (`_insert_disabled`) + `creditor_search.py` (`open_supplier` ahora devuelve `bool` indicando DELETED). Nuevo subcomando CLI `--tracker reset-disabled`.
- Filtro de corrida por rango de `Service_Date` (`PROCESS_SERVICE_DATE_FROM`/`_TO` en `config/settings.py`, actualmente fijado a 2007-01-01..2010-12-31) — filas fuera de rango quedan `pending` sin tocar.
- `save_summary_report` extendido a `checks/main.py` (pipeline de cheques) con su propio manejo de excepciones/`KeyboardInterrupt` y reporte `resumen_cheques.md`.

## Sesión 2026-11-11 — fixes en pipeline de cheques (sin commitear)

- `checks/cheque_creator.py` (`read_invoice_summary_by_currency`): dos fixes aplicados y confirmados en vivo contra TourplanNX (ver [DECISIONS.md](DECISIONS.md)):
  1. La grilla de Transactions es virtualizada — ahora se recorre el scroll completo antes de calcular el total/fecha de invoices pendientes (antes solo leía lo visible en el viewport inicial).
  2. Se excluyen del total los invoices que ya tienen un pago aplicado (detectado vía `td.tpcol-relatedreference` de filas tipo "Cheque").
- `checks/cheque_pipeline.py`: nuevo guard que saltea (en vez de intentar crear un cheque) cuando el total pendiente da $0.00 tras excluir lo ya pagado, dejando un motivo explícito en el tracker ("Invoices pendientes cargados en $0.00 — revisar carga de invoices").
- Reprocesados los 172 proveedores que habían fallado históricamente con `FOUND=0`: 76 cheques nuevos creados OK; de los 96 que seguían fallando, 58 resultaron ser el caso "ya pagado + invoice nuevo en $0.00" (ahora se saltean con motivo claro), 13 siguen en `FOUND=0` genuino (incluye `1USH06`, ver T011), resto sin invoices en la grilla para esa moneda.
- Hallazgo nuevo sin resolver: invoices cargados con AMOUNT=0.00 por el pipeline de invoices (no el de cheques) — ver T010.
- Panorama completo del tracker de cheques (no solo los 172 originales): de 883 pares proveedor+moneda esperados, 333 ok, 233 failed, **306 nunca intentados**. De los 233 failed, 124 eran por un segundo bug distinto (ver siguiente punto), 58 por el caso "$0.00" ya descripto, 49 FOUND=0 genuino (parcialmente reprocesado), 2 puntuales.
- **Segundo fix** (commiteado): `confirm_and_select_invoices` seteaba el filtro "Reference Contains" con `sil.locator(REFERENCE_SELECTOR).fill(...)` (locator Playwright capturado antes de activar la tab SELECTION), que podía resolver al `<dialog>` equivocado cuando quedaba más de una instancia de "Select Invoice Lines" en el DOM — mismo problema de pool de dialogs de Angular ya resuelto en otros puntos de esta función (SEARCH, SELECT ALL, tab SELECTION) vía JS nativo sobre `dialog[open]`, pero no en este. Nueva función `_set_reference_contains_filter` sigue el mismo patrón nativo. Era la categoría de falla más grande del tracker (124/233). Confirmado en vivo: cero repeticiones del error en 10 proveedores que antes fallaban siempre con él.
- Ambos fixes commiteados: `431c635` (ya pagado / $0.00) y `dbc7ea5` (Reference Contains nativo).
- Corrida completa del backlog (233 failed + 306 nunca intentados, con tracker activo): 20 cheques nuevos OK, 93 skip por $0.00 (ya descrito), 18 FOUND=0 genuino, 720 sin invoices en la grilla para esa moneda (no-op), 1 falla real (`1EURO1/USD`, ver abajo).
- **Bug de idempotencia autoinfligido y corregido en la misma corrida**: el guard de $0.00 (arriba) escribía `mark_cheque_failed` sin chequear `tracker.is_cheque_done` primero — pisó 3 pares que ya estaban `ok` con un registro `failed` inventado (el cheque real en TourplanNX nunca se tocó, solo el bookkeeping del tracker quedó mal). Fix commiteado `bed7d5b`.
- **Hallazgo grave en `1EURO1/USD` (investigado 2026-11-12)**: el timeout de SAVE (10min) no era un problema de escala per se — `read_invoice_summary_by_currency` (scroll-cap de 80 pasos, ver T011) calculó CHEQUE TOTAL=18.291,67 a partir de una sola fecha, pero el SELECT ALL real de "Select Invoice Lines" encontró 34.166 invoices. Eso disparó el warning "Cheque total mismatch", que `save_cheque` confirmaba con YES **sin loguear el remainder real nunca** — y sin chequear la magnitud. Grep en `automation.log` (string exclusivo de `cheque_creator.py`, confirmado): **1.484 confirmaciones YES ciegas en todo el historial del proyecto**. Mismo patrón que ya causó el bug de sobre-selección de 1006 facturas en invoices (ver DECISIONS.md) — ahí se resolvió yendo a fail-closed; en cheques nunca se había aplicado el mismo criterio.
  - **Fix aplicado** (`checks/cheque_creator.py`): `save_cheque` ahora confirma NO y levanta `ChequeTotalMismatchError` en vez de guardar a ciegas — el pipeline lo marca `failed` con el motivo en vez de crear un cheque con total mal cargado.
  - **T013 CONFIRMADO (2026-11-12), acción pendiente**: se verificó en TourplanNX (vía Chrome DevTools + el endpoint `Accounting.svc/GetAccountingTransactions`, acceso de solo lectura) que el cheque `OP33741EURO1` **sí se guardó del lado servidor** pese al timeout del cliente — `TransactionHeaderId=192568`, fecha 11/Nov/2026. CHEQUE TOTAL ingresado=$18.291,67 contra un total REAL aplicado de **$3.383.769,81** (34.166 líneas de invoice, 146 invoices distintos). El tracker lo tiene como `failed`, así que no se va a reintentar/duplicar solo, pero el cheque real en TourplanNX queda con el descuadre sin corregir — requiere intervención manual (reversar o ajustar) que esta sesión no hizo (fuera de alcance de una investigación de solo lectura).
  - **T015 CONFIRMADO (2026-11-12) — INCIDENTE A ESCALAR**: se auditaron las 372 referencias históricas únicas con este warning (de 1.484 líneas de log, jul-nov/2026) contra TourplanNX real. **355 existen y tienen descuadre real** (no era solo `1EURO1`): 336 con |descuadre| ≥ $1.000, 131 ≥ $100.000, 42 ≥ $1.000.000, sobre 294 proveedores. Suma agregada ≈ USD 460,66M + ARS 2.318,90M. Peor caso: `1TEP01/ARS` — $2,57M ingresados vs. $644,20M aplicados. Reporte completo en `automatizacion/outputs/reports/auditoria_cheques_descuadrados_20261112.csv`. Esta sesión NO intentó ninguna corrección en TourplanNX — es una decisión de negocio/contable que excede el alcance de un cambio de código.

## Sesión 2026-12-03 (madrugada) — bug crítico de navegación, corrida overnight

- Se dejó corriendo desatendida la pipeline de invoices (`main.py --headless`, tracker activo) sobre el resto de `Datos 3 TK 105424.xlsx` (20 filas `failed` reintentables) + el archivo nuevo `Datos 5 TK 110390.xlsx` (~122k filas), con instrucción explícita de monitorear y reparar problemas durante la noche.
- **Bug encontrado y arreglado en vivo**: `navigate_to_transactions()` (`modules/supplier_nav.py`) usaba `nav.get_by_text("ACCOUNTING")` sin `.first`. Justo después de un ciclo de sesión-expirada→relogin, el `<nav>` quedó con el árbol duplicado (mismo patrón de pooling de Angular ya documentado para dialogs), y **el 100% de los proveedores procesados fallaban** con `strict mode violation: locator("nav").get_by_text("ACCOUNTING") resolved to 2 elements` (confirmado: 1EURO1, 1ASP01, 1ASP02, fila 1068, 1CAE01, todos fallando idéntico antes del fix). No era un artefacto puntual del momento del relogin — se repetía en cada proveedor nuevo.
- **Fix**: `.first` agregado tanto al `expect()` como al `.click()` de `ACCOUNTING`, y también al `expect()` de `TRANSACTIONS` (que tenía `.first` solo en el `.click()`, inconsistencia que dejaba el bug mitigado a medias). Ver T016 en TASKS.md.
- El proceso en background que ya tenía el bug cargado en memoria (no se autoactualiza con el fix) se detuvo y se relanzó; confirmado en el reinicio que `1EURO1` navegó a Transactions sin error. Las filas marcadas `failed` por este bug se reintentan solas (1 vez por ejecución, comportamiento ya existente del tracker) — no se tocó el tracker a mano.
- **Corrida overnight detenida 2026-12-03 ~10:15 a pedido del usuario** ("Termine el proceso y dame un informe"), tras ~9h corriendo sin supervisión activa. Resultado: `Datos 3 TK 105424.xlsx` sin cambios respecto al reporte previo (3.396 ok, 11.995 skipped, 20 failed — el mismo `1EURO1/USD VoucherSearchTimeout` de siempre, no relacionado al fix de esta sesión). `Datos 5 TK 110390.xlsx` avanzó 93/1242 proveedores: 2.693 ok, 1.199 skipped, 60.212 failed, 18 processing (se recuperan solos), 57.806 pending.
- **Hallazgo nuevo (T017, sin fix)**: de esos 60.212 failed, **60.199 son de un solo incidente** — después de que `1NHLAN` fallara su `open_supplier` (3 reintentos de "Save" agotados), el siguiente proveedor en la cola (`1EURO1`, la cuenta más grande del dataset) encontró la página en el dashboard **Home** en vez de Creditor, y se marcaron sus 60.199 filas `failed` de una sola vez sin haber intentado nada real. El proveedor siguiente (`1ING01`) abrió normal — no quedó un estado roto persistente. Se reintentan solas en la próxima corrida.

## Funcionalidades pendientes importantes

- Por confirmar: si el `disabled` para proveedores DELETED ya fue validado en TourplanNX real o sigue en prueba (el diff está sin commitear).
- Por confirmar: alcance final del rango `PROCESS_SERVICE_DATE_FROM/TO` — los valores actuales (2007-2010) parecen un rango de prueba/backfill puntual, no un filtro permanente.
- Investigación abierta sobre vouchers "fantasma" en TourplanNX (ver `conclusion.md`): cuantificar cuántos de los ~332k pending restantes corresponden a proveedores DELETED (detectables sin abrir la lupa) vs. vouchers puntuales inexistentes en AP — mencionado como propuesta, sin confirmar si se ejecutó.
- No hay suite de tests ni linter configurado (confirmado en CLAUDE.md) — sigue siendo un pendiente de calidad, no bloqueante.

## Bloqueos conocidos

- **Servidor TourplanNX** devuelve 500 intermitente en `GetSessionData` (login falla con `TypeError: Cannot read properties of null`) — no es un bug propio.
- **Cuenta `PPROVEEDORES`** tiene límite de sesiones concurrentes: si alguien más está logueado, el pipeline no puede conectar.
- **VOUCHER NO.** se autoformatea con comas — comportamiento esperado del sistema, no un bug.
- **CURRENCY dropdown** solo funciona si el campo trae un valor predefinido para poder identificarlo.
- Producción sin entorno de prueba (ver memoria de gobernanza): TourplanNX es el único entorno; no hay registros de prueba, así que cualquier cambio de comportamiento del pipeline es irreversible en producción.

## Última decisión arquitectónica relevante

Migración del tracker de **SQLite → PostgreSQL** (`migrate_to_pg.py`, `data/tracker.py` reescrito con `psycopg2`/placeholders `%s`). Esto reemplaza la descripción de CLAUDE.md ("outputs/tracker.db" SQLite) — el CLAUDE.md del proyecto está desactualizado en ese punto. Ver [DECISIONS.md](DECISIONS.md).

## Sesión 2026-12-03 (tarde) — diseño aprobado de migración a API JSON + Fase 0 de investigación

- Usuario aprobó el plan de reescritura completa del camino de escritura (invoices + cheques) de Playwright/DOM a la API JSON interna de TourplanNX (T018). Plan completo en `C:\Users\User\.claude\plans\familiarizate-con-el-proyecto-typed-reddy.md` (arquitectura `api_client/` + `core/backend.py` con `ExecutionBackend` Protocol, rollout en 4 fases, sin entorno de prueba).
- Se ejecutaron en vivo los 3 primeros pasos de verificación de "Fase 0" (sin ninguna escritura, solo lectura) — ver DECISIONS.md para el detalle completo:
  1. **Riesgo #2 (fuente de líneas de invoice pendientes para cheques) — CERRADO.** `GetAPChequeHeaderDetails` sí devuelve `Cheque.Lines[]` con `InvoiceTransactionId`/`InvoiceLineNumber`/`InvoiceTotalDue` reales cuando el `ChequeTotal` enviado coincide con un saldo pendiente genuino (confirmado con `1BAM02/USD`, invoice `INV646601BAM02`, 5 líneas, $6.636,67). El resultado vacío observado antes con `1ADID1` fue un artefacto de timing post-commit, no una limitación del endpoint.
  2. **Riesgo #1 (regla de branch de cuenta contable) — investigado, SIN regla determinística.** Para la cuenta 511201, `FindGeneralLedgerAccounts` solo la registra bajo branches `EA/EU/LT/TD`, pero el `DefaultDebitAccount.Branch` que trae cada voucher real (`GetCreditorVoucherDetails`) viene en códigos totalmente distintos y variables (`ER`, `EE`, `LA`, `EM`, `PU`, ...) que NUNCA calzan con los branches registrados. Confirma que `InvalidAccountError` es un problema real y preexistente (no introducido por la API) sin resolución automática segura — se mantiene fuera de alcance (manual/fail-closed), igual en ambos backends.
  3. **Riesgo #3 (rango ancho) — CONFIRMADO, más un hallazgo nuevo importante.** Un rango amplio (ej. 1 a 200.000 o más) cuelga el request del lado servidor (timeout ≥15-20s), igual que el `VoucherSearchTimeout` ya conocido del DOM. Además: **`GetCreditorVoucherDetails` NO filtra por `RequestSupplier` del lado servidor** — con un rango angosto (185.000-195.000) devolvió 7.226 vouchers de 371 proveedores distintos, ninguno siendo `1BAM02` (el proveedor pedido). El filtrado por proveedor debe hacerse 100% client-side comparando el campo `SupplierCode` de cada `VoucherDetails`, algo que la lógica de chunking (`chunk_records_for_invoice`) ya hace bien (rangos angostos alrededor de vouchers reales del proveedor), pero que el futuro `api_client/vouchers.py` debe implementar explícitamente, no asumir que el servidor ya filtró.
- Próximo paso (si se continúa): empezar a escribir `api_client/http.py`/`auth.py`/`session_store.py` + los wrappers de solo lectura (`suppliers.py`, `vouchers.py` con el filtrado por `SupplierCode` ya confirmado necesario, `transactions.py`), habilitando el modo sombra (`EXECUTION_BACKEND=api_shadow`) de la Fase 1 del rollout.
