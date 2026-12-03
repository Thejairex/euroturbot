# DECISIONS.md

> Decisiones inferidas de CLAUDE.md, mensajes de commit y el código/diff actual. Donde no hay evidencia textual del "por qué", se marca "Por confirmar".

---

### Migración del tracker de SQLite a PostgreSQL

- **Contexto**: el tracker original (`ProcessTracker`, SQLite en `outputs/tracker.db`) documentado en CLAUDE.md dedupica archivos/filas procesadas. El código actual de `data/tracker.py` ya usa `psycopg2` con placeholders `%s` y existe `migrate_to_pg.py` con modo `--import-sqlite` para migrar los datos existentes.
- **Decisión tomada**: reemplazar SQLite por PostgreSQL como store del tracker, manteniendo el mismo esquema lógico (`processed_files`, `processed_rows`).
- **Consecuencias / trade-offs**: Por confirmar el motivo exacto (concurrencia, acceso remoto desde el dashboard, volumen de filas). Como efecto colateral, requiere una instancia Postgres accesible vía `DB_HOST/DB_PORT/DB_DATABASE/DB_USERNAME/DB_PASSWORD` (variables no documentadas en el CLAUDE.md actual) y el `.env` debe actualizarse. CLAUDE.md quedó desactualizado en este punto y debería corregirse.

---

### Threading cooperativo con `_stop_event` + `os._exit()` al finalizar

- **Contexto**: Playwright sync API es bloqueante; el dashboard necesita poder arrancar/parar el pipeline sin congelar el servidor FastAPI.
- **Decisión tomada**: correr `run_pipeline`/`run_automation` en un thread daemon desde el monitor, compartiendo un único `StatsTracker` global y un `threading.Event` (`_stop_event`) que se chequea entre archivos y entre filas (no interrumpe la fila en curso). Al finalizar, se cierra el navegador con timeout de 15s en un thread separado y luego se fuerza `os._exit()`.
- **Consecuencias / trade-offs**: la parada es "cooperativa", no inmediata (una fila en curso siempre termina). `os._exit()` evita que Playwright deje threads colgados, pero salta el shutdown normal de Python (no se ejecutan otros `atexit`/finally fuera de lo ya envuelto explícitamente en `_cleanup`/`_finish`).

---

### Proveedores DELETED como estado terminal (`disabled`), no reintentable

- **Contexto**: la investigación documentada en `conclusion.md` encontró proveedores marcados "DELETED" en TourplanNX cuyo registro completo (incluido Transactions/INSERT) queda de solo lectura para siempre — no es un error transitorio.
- **Decisión tomada** (en curso, sin commitear): detectar el texto "deleted" en la fila del dropdown de búsqueda (`open_supplier` ahora devuelve `bool`) y, si además se confirma que el botón INSERT está deshabilitado (`_insert_disabled`), marcar la fila/proveedor como `disabled` en el tracker en vez de `failed`. A diferencia de `failed`/`skipped`, `disabled` **nunca** se resetea automáticamente al arrancar — solo manualmente vía `--tracker reset-disabled`.
- **Consecuencias / trade-offs**: evita reintentar indefinidamente proveedores que ya no existen en TourplanNX (ahorro de tiempo de corrida). Riesgo: si la heurística de detección de "DELETED" tiene falsos positivos, esas filas quedan atascadas hasta un reset manual explícito.

---

### Filtro opcional de corrida por rango de `Service_Date`

- **Contexto**: necesidad de poder acotar qué filas pending se levantan en una corrida puntual (p. ej. para un backfill de un rango de fechas viejo), sin tocar el resto del tracker.
- **Decisión tomada**: `PROCESS_SERVICE_DATE_FROM`/`PROCESS_SERVICE_DATE_TO` en `config/settings.py`, comparación lexicográfica sobre el string ISO `YYYY-MM-DD` de la columna `Service_Date` del Excel. Las filas fuera de rango quedan `pending` intactas (no se marcan de ninguna forma), para poder recogerlas solas si el rango se amplía o se quita.
- **Consecuencias / trade-offs**: es un filtro global de proceso (constante en `settings.py`), no un parámetro de CLI/dashboard — cambiarlo requiere editar código y redeployar. Por confirmar si esto es temporal (valores actuales 2007-01-01/2010-12-31 parecen un backfill puntual) o pensado como mecanismo permanente.

---

### Reportes de ejecución en Markdown (`save_summary_report`)

- **Contexto**: el log crudo es difícil de revisar para saber "qué pasó" en una corrida, especialmente si se cortó a mitad (Ctrl+C, excepción, force-stop del monitor, o un kill duro del proceso).
- **Decisión tomada**: generar un reporte Markdown (`outputs/reports/resumen_ejecucion.md` / `resumen_cheques.md`) con estado final, duración, progreso, última actividad conocida, proveedores fallidos y estado acumulado del tracker — llamado desde todos los caminos de salida que pasan por código Python (`_cleanup`/`_finish` en `main.py`, `finally` en `checks/main.py`).
- **Consecuencias / trade-offs**: un kill duro del proceso (taskkill /F, corte de luz) no genera reporte de esa corrida — limitación reconocida explícitamente en el propio código, no cubierta ni cubrible.

---

### Selección de vouchers: SELECT ALL + rangos densos con Service Date To (fail-closed)

- **Contexto**: bug de sobre-selección de vouchers ajenos a un proveedor en producción (ver memoria `project_bug_sobreseleccion_vouchers`), con 1006 facturas afectadas.
- **Decisión tomada**: priorizar integridad de datos (fail-closed: si hay ambigüedad, no se guarda) sobre velocidad de carga masiva; camino de solución identificado: SELECT ALL con Service Date To + rangos densos para hacer la selección determinística.
- **Consecuencias / trade-offs**: la carga masiva por selección amplia es "no confiable" según la memoria del proyecto — mitigado con lectura de referencias INV* existentes antes de cada corrida (ver `pipeline.py`, comentario sobre error 1038 "Reference Exists"). Por confirmar el estado final de este trade-off (si ya se resolvió por completo o sigue mitigado parcialmente).

---

### Lectura de invoices pendientes en la grilla virtualizada de Transactions (cheques)

- **Contexto**: `read_invoice_summary_by_currency` (`checks/cheque_creator.py`) necesita calcular, por proveedor+moneda, el total y la fecha más nueva de los invoices nuestros aún sin pagar, para armar el cheque y el filtro PAYMENT DATE TO de "Select Invoice Lines". La grilla `tp-grid.tpgrid` es virtualizada (el DOM solo renderiza las filas visibles del scroll actual) y mezcla filas tipo "Invoice" con filas tipo "Cheque" ya aplicadas contra invoices previos.
- **Decisión tomada** (2026-11-11): (1) recorrer el scroll completo de la grilla (hasta 80 pasos, con sleeps entre cada uno para que Angular re-renderice) en vez de leer `tr.tpgrid` una sola vez, acumulando filas por `td.tpcol-item`. (2) Excluir del total/fecha cualquier invoice cuya REFERENCE aparezca como `td.tpcol-relatedreference` ("APPLY") de una fila que no sea tipo "Invoice" (p. ej. "Cheque") — esa columna señala qué invoice saldó ese pago, así que su presencia significa que el invoice ya está pagado y no debe sumarse de nuevo.
- **Consecuencias / trade-offs**: confirmado en vivo que ambos problemas eran reales y causaban falsos `FOUND=0` en "Select Invoice Lines" (277/306 fallos históricos aprox. por el primero; al menos 58 de 96 proveedores reprocesados el 2026-11-11 por el segundo). Límite conocido sin resolver: el tope de 80 pasos de scroll no alcanza a cubrir el historial completo de proveedores muy grandes (`1USH06`, ratio scrollHeight/clientHeight ~1324x) — para esos casos el 'latest' sigue quedando desactualizado. Hallazgo colateral sin resolver: se encontraron invoices nuevos cargados con AMOUNT=0.00 (ej. `1COR06/USD`, `1ACO01/USD`, al menos 58 casos) — posible bug en el pipeline de carga de invoices, no en el de cheques; no investigado en esta sesión.

---

### Guardado de cheques fail-closed ante "Cheque total mismatch"

- **Contexto**: `save_cheque` (`checks/cheque_creator.py`) confirmaba con YES, a ciegas y sin loguear el remainder real, cualquier warning "Cheque total mismatch" al guardar. Confirmado en vivo (2026-11-11, `1EURO1/USD`): CHEQUE TOTAL se calculó en 18.291,67 a partir de `read_invoice_summary_by_currency` (grilla con scroll-cap de 80 pasos, ver el límite conocido de la decisión anterior sobre T011), pero el SELECT ALL real de "Select Invoice Lines" encontró 34.166 invoices — un descuadre de esa escala, confirmado con YES, habría guardado un cheque con el total mal cargado. Grep en `automation.log` (string exclusivo de `cheque_creator.py`): 1.484 confirmaciones YES ciegas en todo el historial del proyecto, sin que ninguna quedara registrada con su remainder real. Mismo patrón que ya causó el bug de sobre-selección de 1006 facturas en el pipeline de invoices (ver "Selección de vouchers: SELECT ALL + rangos densos..." arriba), resuelto ahí yendo a fail-closed — el cheque nunca había aplicado el mismo criterio.
- **Decisión tomada** (2026-11-12): `save_cheque` ahora confirma NO (no YES) y levanta `ChequeTotalMismatchError` cuando aparece el warning; `create_cheque` aborta la transacción (como con cualquier otra excepción) y el pipeline marca el par `failed` con el motivo, en vez de guardar el cheque con el total mal cargado.
- **Consecuencias / trade-offs**: cheques que antes se guardaban igual con un descuadre ahora quedan `failed` y requieren revisión manual (no hay forma automática de recalcular el CHEQUE TOTAL correcto sin resolver primero el scroll-cap de T011, causa raíz probable de la mayoría de estos casos). Queda sin resolver si alguno de los 1.484 casos históricos (anteriores a este fix) ya dejó un cheque con total incorrecto en TourplanNX — el log nunca guardó el remainder real, así que no se puede auditar retroactivamente solo con logs (ver T013/T015 en TASKS.md).
- **Auditoría retroactiva (2026-11-12, T015)**: se verificó cada una de las 372 referencias históricas con este warning directamente contra TourplanNX (vía el endpoint `Accounting.svc/GetAccountingTransactions`, acceso de solo lectura). Resultado: **355 cheques existen realmente** con un descuadre real entre el CHEQUE TOTAL ingresado y lo efectivamente aplicado — 131 con descuadre ≥ $100.000 y 42 ≥ $1.000.000 en su propia moneda, sobre 294 proveedores distintos, acumulado jul-nov/2026 (antes y además de este fix). Esto confirma que el patrón no era un caso aislado de `1EURO1` sino una falla sistémica de todo el pipeline de cheques desde su origen. Reporte completo: `automatizacion/outputs/reports/auditoria_cheques_descuadrados_20261112.csv`. **Decisión pendiente, no tomada por esta sesión**: qué hacer con los 355 cheques ya guardados en producción (requiere criterio contable/de negocio, no una corrección de código).

---

### Navegación a Transactions: `.first` en TODOS los locators de ACCOUNTING/TRANSACTIONS

- **Contexto**: `navigate_to_transactions` (`modules/supplier_nav.py`) ya usaba `.first` en el `.click()` de `TRANSACTIONS`, pero no en su `expect(...).to_be_visible()`, y no lo usaba en absoluto para `ACCOUNTING` (ni expect ni click). Confirmado en vivo (2026-12-03, overnight run sobre `Datos 5 TK 110390.xlsx`): justo tras un ciclo sesión-expirada→relogin, el `<nav>` quedó con el árbol duplicado (mismo patrón de pooling de Angular que dialogs), y el `expect()` de `ACCOUNTING` tiraba `strict mode violation: resolved to 2 elements` para el 100% de los proveedores procesados (no solo el primero tras el relogin) hasta que se aplicó el fix.
- **Decisión tomada**: agregar `.first` de forma simétrica a los cuatro puntos (expect + click, de ACCOUNTING y de TRANSACTIONS), en vez de confiar en que el click aislado ya alcanzaba.
- **Consecuencias / trade-offs**: el proceso que ya estaba corriendo con el bug cargado en memoria tuvo que detenerse y relanzarse manualmente — un fix de código no se aplica a un proceso Python ya en ejecución. Las filas que habían fallado por este bug se reintentan solas en la próxima corrida (comportamiento ya existente de `reset_failed_to_pending`, 1 vez por ejecución).

---

### Dockerización del monitor (no del pipeline CLI)

- **Contexto**: `docker-compose.yml` define solo el servicio `euroturbot-monitor` (FastAPI + dashboard), montando `input/`, `processed/`, `outputs/` como volúmenes y exponiendo el puerto 8500→8000.
- **Decisión tomada**: correr el dashboard containerizado con `shm_size: 256mb` (necesario para Chromium/Playwright dentro del contenedor) y red externa `proxy` (sugiere reverse proxy compartido con otros servicios).
- **Consecuencias / trade-offs**: Por confirmar si el CLI (`main.py` directo) se sigue usando fuera de Docker para pruebas puntuales (`--test --row N --visible`) mientras el servicio productivo corre en contenedor, según sugiere CLAUDE.md.
