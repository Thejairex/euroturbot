# TASKS.md

> Generado a partir del diff sin commitear, `conclusion.md` y CLAUDE.md. IDs asignados por esta sesión de gobierno — no existían antes.

| ID | Descripción | Estado | Prioridad | Dependencias |
|----|-------------|--------|-----------|--------------|
| T001 | Commitear y validar en TourplanNX el cambio de proveedores DELETED → estado `disabled` (`pipeline.py`, `tracker.py`, `creditor_search.py`) | in_progress | high | — |
| T002 | Confirmar/ajustar el rango `PROCESS_SERVICE_DATE_FROM`/`_TO` en `config/settings.py` (actualmente 2007-01-01..2010-12-31) y decidir si vuelve a `None`/`None` tras el backfill puntual | in_progress | high | T001 |
| T003 | Commitear extensión de `save_summary_report` a `checks/main.py` (reporte `resumen_cheques.md`) | in_progress | medium | — |
| T004 | Actualizar CLAUDE.md: corregir la sección de Tracker (dice SQLite/`outputs/tracker.db`, el código ya usa PostgreSQL vía `migrate_to_pg.py`) | done (2026-11-03) | high | — |
| T005 | Cuantificar en la DB cuántos de los ~332k vouchers `pending` restantes son de proveedores DELETED (detectables sin abrir la lupa) vs. vouchers puntuales inexistentes en AP (propuesta abierta en `conclusion.md`) | pending | medium | T001 |
| T006 | Confirmar si el caso puntual 1AIR01 (vouchers 1683852/1683853, pending sin decisión en la corrida anterior) quedó resuelto como `skipped`/`disabled` en la próxima pasada | pending | medium | T001 |
| T007 | Documentar/confirmar variables de entorno nuevas para Postgres (`DB_HOST`, `DB_PORT`, `DB_DATABASE`, `DB_USERNAME`, `DB_PASSWORD`) en `.env.example` | done (ya estaba en `.env.example`, confirmado 2026-11-03) | medium | T004 |
| T008 | Evaluar agregar tests o al menos smoke tests para el pipeline (hoy no hay suite ni linter, verificación manual vía `--test --row N`) | pending | low | — |
| T009 | Revisar si el trade-off de selección masiva de vouchers (SELECT ALL + rangos densos, fail-closed) sigue vigente o si ya se resolvió por completo (ver memoria `project_bug_sobreseleccion_vouchers`) | pending | medium | — |
| T010 | Investigar por qué el pipeline de invoices cargó algunos invoices con AMOUNT=0.00 (ej. `1COR06/USD`, `1ACO01/USD` — al menos 58 de 96 proveedores reprocesados el 2026-11-11 quedaron así); descubierto investigando falsos `FOUND=0` en cheques, no es un bug del pipeline de cheques | pending | high | — |
| T011 | `1USH06` y otros proveedores con historial muy grande (scrollHeight/clientHeight ~1324x) siguen dando `FOUND=0` en cheques porque el tope de 80 pasos de scroll de `read_invoice_summary_by_currency` no llega a cubrir todo el historial — evaluar usar el filtro server-side "DATE FROM" para acotar antes de scrollear | pending | medium | — |
| T012 | Correr el pipeline de cheques sobre el resto del backlog real (233 `failed` + 306 nunca intentados de 883 pares esperados) ahora que los dos fixes de esta sesión (ya pagado/$0.00 y Reference Contains nativo) están commiteados | done (2026-11-11/12, corrida completa: 20 ok, 93 $0.00 skip, 18 FOUND=0, 720 sin invoices en grilla, 1 falla real — 1EURO1, ver T013) | high | — |
| T013 | Verificar en TourplanNX (manualmente) si el cheque `OP33741EURO1` (1EURO1/USD) quedó creado del lado servidor pese al timeout del modal | **done (2026-11-12) — CONFIRMADO, requiere corrección manual en TourplanNX**: el cheque sí se guardó (`TransactionHeaderId=192568`, 11/Nov/2026). CHEQUE TOTAL ingresado=$18.291,67, pero se aplicó contra **34.166 líneas de invoice reales por $3.383.769,81** (146 invoices distintos, confirmado vía `Accounting.svc/GetAccountingTransactions`). El tracker lo marca `failed`, así que un reintento futuro NO lo va a tocar ni duplicar solo — pero el cheque real en TourplanNX queda con un descuadre de ~$3,37M sin corregir hasta que alguien lo revierta/ajuste a mano | high | — |
| T014 | `save_cheque` confirmaba "Cheque total mismatch" con YES a ciegas (sin loguear el remainder real) — 1.484 ocurrencias en `automation.log` de todo el historial del proyecto, mismo patrón que causó el bug de sobre-selección de 1006 facturas en invoices (ver DECISIONS.md). Arreglado a fail-closed (`ChequeTotalMismatchError`, confirma NO y aborta) | done (2026-11-12, `checks/cheque_creator.py`) | high | — |
| T015 | Cuantificar cuántos de los 1.484 "Warning de descuadre confirmado (YES)" históricos (antes del fix T014) corresponden a cheques `ok` en el tracker con un total realmente mal cargado — sin esto no se sabe el alcance financiero real en TourplanNX (el log nunca guardó el remainder) | pending | high | T014 |

## Notas

- Prioridades asignadas por criterio propio dado el contexto (riesgo de producción, trabajo sin commitear); ajustar si el equipo tiene otro orden real.
- No se listan tareas que no tengan evidencia en el repo o en `conclusion.md` — evitar inventar roadmap no confirmado.
