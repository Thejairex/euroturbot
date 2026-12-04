import csv
import re
import shutil
from collections import defaultdict
from pathlib import Path
from threading import Event

import pandas as pd

from config.settings import (
    API_BACKEND_SUPPLIER_ALLOWLIST,
    API_CHEQUE_BACKEND_SUPPLIER_ALLOWLIST,
    BASE_DIR,
    CHEQUE_PAYMENT_TYPE,
    CHEQUE_REFERENCE_PREFIX,
    EXECUTION_BACKEND,
    MAX_VOUCHERS_PER_SUPPLIER,
    MAX_VOUCHERS_DEFER_THRESHOLD,
    MAX_CHUNKS_PER_SUPPLIER_PER_RUN,
    PRIORITY_FILE,
    PROCESS_SERVICE_DATE_FROM,
    PROCESS_SERVICE_DATE_TO,
    READ_EXISTING_REFS,
    VOUCHER_CHUNK_SIZE,
    VOUCHER_MAX_RANGE_WIDTH,
    VOUCHER_MAX_GAP,
)
from config.urls import spa_url
from checks.cheque_creator import read_invoice_summary_by_currency
from checks.cheque_pipeline import emit_cheque_for_currency, load_exempt_suppliers
from core.backend import get_backend
from core.exceptions import SupplierNotFoundError
from core.grouping import group_rows_by_supplier, write_skipped_report, write_oversized_report
from data.tracker import ProcessTracker
from modules.creditor_search import open_supplier, reactivate_creditor, insert_disabled
from modules.login import ensure_logged_in
from modules.supplier_nav import navigate_to_transactions, exit_supplier
from modules.transaction_creator import (
    create_transaction,
    abort_transaction,
    VoucherSearchTimeout,
    InvoiceMismatchError,
    InvoiceSaveError,
)
from utils.logger import log


INPUT_DIR = BASE_DIR / "input"
PROCESSED_DIR = BASE_DIR / "processed"


def _load_priority_ranks() -> dict[str, int]:
    """Lee prioridad.xlsx (hoja 'Hoja1', columna 'Code') y devuelve {codigo_upper: rank},
    donde rank = posición en la lista (para respetar su orden). Vacío si el archivo no
    existe o no se puede leer — en ese caso no hay reordenamiento por prioridad."""
    try:
        df = pd.read_excel(PRIORITY_FILE, sheet_name="Hoja1", dtype=str)
        ranks: dict[str, int] = {}
        for code in df["Code"].tolist():
            c = str(code).strip().upper()
            if c and c not in ranks:  # primera aparición gana
                ranks[c] = len(ranks)
        return ranks
    except FileNotFoundError:
        log.info("Sin archivo de prioridad (%s) — orden normal", PRIORITY_FILE)
        return {}
    except Exception as e:
        log.warning("No se pudo cargar prioridad (%s) — orden normal: %s", PRIORITY_FILE, e)
        return {}


class PipelineStopped(Exception):
    """Excepción interna para señal de stop cooperativo dentro de un grupo."""
    pass


def _voucher_int(voucher) -> int:
    """Número de voucher como int para ordenar/calcular rangos (no-dígitos → 0)."""
    s = str(voucher).replace(",", "").strip()
    return int(s) if s.isdigit() else 0


def _bloque_desde(sub: list[dict]) -> dict:
    """Arma el dict de un bloque/chunk a partir de sus records."""
    nums = [_voucher_int(r.get("voucher")) for r in sub if _voucher_int(r.get("voucher"))]
    return {
        "records": sub,
        "vouchers": [r.get("voucher") for r in sub],
        "total": sum(float(r.get("product_cost") or 0) for r in sub),
        "vfrom": str(min(nums)) if nums else None,
        "vto": str(max(nums)) if nums else None,
    }


def chunk_records_for_invoice(
    records: list[dict], chunk_size: int, max_range_width: int = 0, max_gap: int = 0
) -> list[dict]:
    """Divide los records de una moneda en bloques (cada uno = una factura), ordenados
    por número de voucher.

    Un bloque se corta cuando se cumple lo PRIMERO de:
      - juntar `chunk_size` vouchers, o
      - que el ancho del rango (voucher_actual - voucher_inicio_del_bloque) supere
        `max_range_width` (evita el timeout SQL del SEARCH por rango muy ancho), o
      - que el hueco al voucher anterior (voucher_actual - voucher_previo) supere
        `max_gap` (mantiene los rangos densos: menos vouchers ajenos en el SEARCH).

    Un proveedor chico (<= chunk_size y rango angosto) resulta en 1 solo bloque →
    comportamiento idéntico al flujo masivo de una sola factura.

    Returns:
        Lista de dicts {records, vouchers, total, vfrom, vto} por bloque.
    """
    if chunk_size <= 0:
        chunk_size = len(records) or 1
    ordenados = sorted(records, key=lambda r: _voucher_int(r.get("voucher")))
    bloques: list[dict] = []
    actual: list[dict] = []
    inicio = None
    previo = None
    for rec in ordenados:
        n = _voucher_int(rec.get("voucher"))
        if actual:
            excede_cant = len(actual) >= chunk_size
            excede_ancho = max_range_width > 0 and inicio is not None and n - inicio > max_range_width
            excede_hueco = max_gap > 0 and previo is not None and n and n - previo > max_gap
            if excede_cant or excede_ancho or excede_hueco:
                bloques.append(_bloque_desde(actual))
                actual = []
                inicio = None
        if not actual:
            inicio = n if n else None
        actual.append(rec)
        if n:
            previo = n
    if actual:
        bloques.append(_bloque_desde(actual))
    return bloques


def _classify_by_loaded(
    records: list[dict], loaded_vouchers: set[str]
) -> tuple[list[int], list[int]]:
    """Clasifica row_indices según si su voucher está en loaded_vouchers.

    Si loaded_vouchers está vacío (el campo de voucher no se pudo leer de la API),
    se tratan todos como ok — fallback seguro.

    Returns:
        (ok_indices, skipped_indices)
    """
    if not loaded_vouchers:
        return [r["row_index"] for r in records], []
    ok, skipped = [], []
    for r in records:
        vnorm = str(r.get("voucher", "")).replace(",", "").strip()
        if vnorm in loaded_vouchers:
            ok.append(r["row_index"])
        else:
            skipped.append(r["row_index"])
    return ok, skipped


def _read_existing_references(page, supplier_code: str) -> dict[str, set[str]]:
    """Consulta la API GetAccountingTransactions para obtener referencias INV* existentes
    y los vouchers que contiene cada una.

    Devuelve {reference: {voucher_str, ...}}. Si no se puede leer el campo de voucher
    para una referencia, su set queda vacío — el caller debe tratar eso como "todos ok"
    (fallback seguro: no marcar nada como skipped sin evidencia).

    Devuelve {} si la API falla o no hay transacciones previas.
    """
    if not READ_EXISTING_REFS:
        # Desactivado: la consulta cuelga en proveedores con historial grande (ver
        # settings). La dedup la cubre el manejo de 1038 'Reference Exists' por factura.
        return {}
    try:
        # La consulta GetAccountingTransactions (ShowTrans:'All' desde 2019) puede ser
        # enorme para proveedores masivos (ej. 1ING01, 52k+ registros) y colgar el
        # page.evaluate indefinidamente (no tiene timeout). Se acota con Promise.race +
        # AbortController: si tarda > TIMEOUT, devuelve {__timeout:true} y se sigue sin
        # dedup (el 1038 'Reference Exists' se maneja por chunk/factura igual).
        raw = page.evaluate("""
            async (code) => {
                const TIMEOUT_MS = 90000;
                const ctrl = new AbortController();
                const timeout = new Promise((resolve) => setTimeout(
                    () => { ctrl.abort(); resolve({__timeout: true}); }, TIMEOUT_MS));
                const work = (async () => {
                    let resp;
                    try {
                        resp = await fetch(
                            '/tourplannx/tourplanservices/Services/Accounting.svc/json/GetAccountingTransactions',
                            {
                                method: 'POST',
                                headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
                                body: JSON.stringify({request: {
                                    Code: code,
                                    Ledger: 'AccountsPayable',
                                    InCurrency: null,
                                    Branch: null,
                                    OrderBy: 'TranDate',
                                    ShowTrans: 'All',
                                    DateFrom: '2019-10-01T00:00:00'
                                }}),
                                signal: ctrl.signal
                            }
                        );
                    } catch (e) { return {__error: String(e)}; }
                    if (!resp.ok) return {};
                    const data = await resp.json();
                    const lines = data.AccountingTransactionLines || [];
                    const firstInv = lines.find(l => l.TransactionReference && l.TransactionReference.startsWith('INV'));
                    const fieldKeys = firstInv ? Object.keys(firstInv) : [];
                    const result = {};
                    for (const l of lines) {
                        if (!l.TransactionReference || !l.TransactionReference.startsWith('INV')) continue;
                        const ref = l.TransactionReference;
                        if (!result[ref]) result[ref] = [];
                        const vno = l.VoucherNo || l.VoucherNumber || l.Voucher || l.VoucherRef || '';
                        const vstr = String(vno).replace(/,/g, '').trim();
                        if (vstr && vstr !== '0' && vstr !== 'null' && vstr !== 'undefined') {
                            result[ref].push(vstr);
                        }
                    }
                    return {refs: result, fieldKeys};
                })();
                return await Promise.race([work, timeout]);
            }
        """, supplier_code)
        raw = raw or {}
        if raw.get("__timeout"):
            log.warning("  [DEBUG] _read_existing_references: timeout (90s) para %s — proveedor con "
                        "historial enorme; se sigue sin dedup (1038 se maneja por factura)", supplier_code)
            return {}
        if raw.get("__error"):
            log.warning("  [DEBUG] _read_existing_references fetch error %s: %s", supplier_code, raw.get("__error"))
            return {}
        field_keys = raw.get("fieldKeys", [])
        refs_raw = raw.get("refs", {})
        result: dict[str, set[str]] = {ref: set(vs) for ref, vs in refs_raw.items()}
        inv_refs = [r for r in result if r.startswith("INV")]
        log.info("  [DEBUG] Referencias INV* en TourplanNX (%d): %s", len(inv_refs), sorted(inv_refs))
        if field_keys:
            log.info("  [DEBUG] Campos API línea: %s", field_keys)
        # Advertir si no se encontraron vouchers en ninguna referencia (campo desconocido)
        refs_sin_vouchers = [r for r in result if not result[r]]
        if refs_sin_vouchers and len(refs_sin_vouchers) == len(result):
            log.warning("  [DEBUG] No se leyeron vouchers de la API (campo desconocido) — se usará fallback ok")
        return result
    except Exception as exc:
        log.warning("  [DEBUG] _read_existing_references falló: %s", exc)
        return {}


def _emit_cheque_via_backend(backend, tracker: ProcessTracker | None, supplier_code: str,
                              currency: str, row_index: int, due, total: float,
                              search_until_date: str | None = None) -> str:
    """Igual que checks.cheque_pipeline.emit_cheque_for_currency pero vía `backend` en vez
    de `page` directo — se usa desde el camino chunked (ver core/backend.py), sin tocar
    checks/cheque_pipeline.py (sigue siendo el que usa run_cheque_pipeline/process_row).
    Devuelve 'ok' | 'skipped' | 'failed'."""
    if tracker and tracker.is_cheque_done(supplier_code, currency):
        log.info("  %s/%s ya tiene cheque ok — skip (idempotencia)", supplier_code, currency)
        return "skipped"
    reference = f"{CHEQUE_REFERENCE_PREFIX}{row_index}{supplier_code}"
    invoice_reference = f"INV{row_index}{supplier_code}"
    try:
        found = backend.create_cheque(supplier_code, currency, reference, total, due,
                                      CHEQUE_PAYMENT_TYPE, search_until_date)
        if tracker:
            if found and found > 0:
                tracker.mark_cheque_ok(supplier_code, currency, reference, due,
                                       invoice_reference=invoice_reference)
                return "ok"
            tracker.mark_cheque_failed(
                supplier_code, currency, reference,
                "Select Invoice Lines sin invoices (FOUND=0)", due,
                invoice_reference=invoice_reference)
            return "failed"
    except Exception as e:
        log.error("  Cheque %s/%s FAILED: %s", supplier_code, currency, e)
        if tracker:
            tracker.mark_cheque_failed(supplier_code, currency, reference, str(e), due,
                                       invoice_reference=invoice_reference)
        return "failed"
    return "failed"


def _cargar_chunk_factura(
    backend, supplier_code, currency, chunk_records, select_all, piso=1,
    tracker=None, filename=None,
):
    """Carga un chunk de records como UNA factura, vía `backend.create_invoice_chunk()`
    (INSERT → create_bulk → confirm → lupa SELECT ALL → SAVE para PlaywrightBackend;
    GetCreditorVoucherDetails + CreateAPInvoice para ApiBackend — ver core/backend.py).

    Actualiza el tracker inmediatamente al terminar cada chunk (ok o failed), de modo
    que un reinicio solo reintenta los chunks que realmente fallaron sin duplicar los
    que ya se guardaron en TourplanNX.

    Si el SEARCH da timeout (VoucherSearchTimeout), sub-divide el chunk por rango
    (mitades) reintentando cada mitad como su propia factura, hasta un piso de `piso`
    vouchers. Los chunks irrecuperables se devuelven como fallidos. `backend` ya se hace
    cargo de abortar la transacción ante cualquier excepción (ver PlaywrightBackend/
    ApiBackend.create_invoice_chunk), así que este nivel solo clasifica/loguea/marca
    tracker — no repite el abort.

    Returns:
        (ok_indices, failed_indices, skipped_indices, fail_reason) — filas cargadas / fallidas
        (reintentables) / salteadas (vouchers no disponibles, no reintentables) / motivo del
        fallo (str específico para las failed, o None si no hubo fallo).
    """
    indices = [r["row_index"] for r in chunk_records]
    ref = f"INV{chunk_records[0]['row_index']}{supplier_code}"

    try:
        result = backend.create_invoice_chunk(supplier_code, currency, chunk_records, ref)

        if result.already_existed:
            # La referencia ya existe en TourplanNX (no la detectó _read_existing_references).
            # Marcar ok: la factura está guardada.
            log.info("    Chunk %s: 1038 Reference Exists — ya guardado, marcando %d filas ok",
                      ref, len(result.ok_indices))
            if tracker and filename:
                tracker.mark_rows_ok_bulk(filename, result.ok_indices, reference=ref)
            return (result.ok_indices, [], [], None)

        if not result.ok_indices:
            # Ningún voucher nuestro está en la lupa (no disponibles en TourplanNX).
            # Se saltean (no es reintentable) — igual criterio que el modo chico.
            log.warning("    Chunk %s: ningún voucher del Excel en la lupa — %d filas skipped", ref, len(indices))
            if tracker and filename:
                tracker.mark_rows_skipped_bulk(filename, indices)
            return ([], [], indices, None)

        if result.skipped_indices:
            log.warning("    Chunk %s: %d/%d vouchers no en la lupa → se cargan los %d hallados, el resto skipped",
                        ref, len(result.skipped_indices), len(indices), len(result.ok_indices))

        log.info("    Factura guardada: %d cargados, %d salteados (%s)",
                 len(result.ok_indices), len(result.skipped_indices), currency)
        if tracker and filename:
            tracker.mark_rows_ok_bulk(filename, result.ok_indices, reference=ref)
            if result.skipped_indices:
                tracker.mark_rows_skipped_bulk(filename, result.skipped_indices)
            log.info("  [DEBUG] Tracker: %d ok, %d skipped (ref=%s)",
                      len(result.ok_indices), len(result.skipped_indices), ref)
        return (result.ok_indices, [], result.skipped_indices, None)
    except InvoiceMismatchError as e:
        # Descuadre: el rango trajo vouchers de más/de menos. NO se guardó. Marcar failed
        # para revisión (el reporte de descuadres los recopila del log).
        log.error("    DESCUADRE en chunk %s ref=%s — %s — %d filas failed (NO guardado)",
                  currency, ref, e, len(indices))
        reason = f"Descuadre (no guardado): {e}"
        if tracker and filename:
            tracker.mark_rows_failed_bulk(filename, indices, reason)
        return ([], indices, [], reason)
    except InvoiceSaveError as e:
        # TourplanNX rechazó el SAVE (ej. falta tipo de cambio CLP→ARS para la fecha). NO es
        # un bug ni un cuelgue: es dato/config del servidor. Marcar failed con el motivo real
        # (reintentable: si cargan el tipo de cambio, la próxima corrida lo guarda).
        log.error("    SAVE RECHAZADO en chunk %s ref=%s — %s — %d filas failed", currency, ref, e, len(indices))
        reason = f"SAVE rechazado: {e}"
        if tracker and filename:
            tracker.mark_rows_failed_bulk(filename, indices, reason)
        return ([], indices, [], reason)
    except VoucherSearchTimeout:
        if len(chunk_records) <= piso:
            log.error("    Chunk mínimo (%d) sigue en timeout — marcando %d filas failed",
                      len(chunk_records), len(indices))
            reason = "VoucherSearchTimeout en chunk mínimo"
            if tracker and filename:
                tracker.mark_rows_failed_bulk(filename, indices, reason)
            return ([], indices, [], reason)
        mid = len(chunk_records) // 2
        log.warning("    VoucherSearchTimeout en chunk de %d (%s) — sub-dividiendo en %d + %d",
                    len(chunk_records), currency, mid, len(chunk_records) - mid)
        ok1, f1, s1, r1 = _cargar_chunk_factura(
            backend, supplier_code, currency, chunk_records[:mid], select_all, piso, tracker, filename)
        ok2, f2, s2, r2 = _cargar_chunk_factura(
            backend, supplier_code, currency, chunk_records[mid:], select_all, piso, tracker, filename)
        # Motivo combinado de las mitades (si ambas coinciden, ese; si difieren, "mixto").
        sub_reason = r1 if r1 == r2 else (r1 or r2)
        if r1 and r2 and r1 != r2:
            sub_reason = "VoucherSearchTimeout (subdividido, motivos mixtos)"
        return (ok1 + ok2, f1 + f2, s1 + s2, sub_reason)
    except Exception as e:
        # Cualquier otro fallo del chunk (SAVE colgado, modal inesperado, etc.): marcar este
        # chunk failed sin tirar abajo los demás chunks del proveedor.
        log.error("    Chunk falló (%s): %s — marcando %d filas failed", currency, e, len(indices))
        reason = f"Chunk error: {e}"
        if tracker and filename:
            tracker.mark_rows_failed_bulk(filename, indices, reason)
        return ([], indices, [], reason)


_MESES = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
_FECHA_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?: \d{2}:\d{2}:\d{2}(?:\.\d+)?)?$")

# Overrides verificados manualmente contra TourplanNX: códigos cuyo valor reconstruido
# canónico (DMONYY) NO coincide con el código real guardado en el sistema.
# Confirmados buscándolos en el creditor search (2026-06-18).
_OVERRIDES_CODIGO = {
    "1APR01": "1APRI1",   # Valeria Marina Aprile (Guía)
    "6JUL02": "6JUL2",    # Julie Clugnac (Guía)
    "6AUG01": "6AUGU1",   # Augusto Ushuaia (Restaurante)
}


def _reconstruir_valor_fecha(value):
    """Si Excel convirtió un código/voucher a fecha, reconstruye 'DMONYY' (ej: 1MAR02).

    Devuelve (valor_final, fue_reconstruido). Solo toca strings con pinta de fecha
    stringificada por pandas; los códigos/vouchers normales pasan sin cambios.
    Aplica overrides verificados para los códigos cuyo formato real difiere del canónico.
    """
    if not isinstance(value, str):
        return value, False
    m = _FECHA_RE.match(value.strip())
    if not m:
        return value, False
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    canonico = f"{d}{_MESES[mo - 1]}{y % 100:02d}"
    return _OVERRIDES_CODIGO.get(canonico, canonico), True


# Columnas donde Excel puede auto-convertir un valor tipo "1MAR02" a fecha.
_COLUMNAS_FECHA = ("Supplier_Code", "Voucher_Number")


def _escribir_reporte_reconstruidos(filepath: Path, reconstruidos: list[tuple]):
    """Escribe un CSV con los valores que se reconstruyeron desde fecha (transparencia)."""
    out_dir = BASE_DIR / "outputs" / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"fecha_reconstruidos_{filepath.stem}.csv"
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["row_index", "columna", "valor_leido_excel", "valor_reconstruido"])
        w.writerows(reconstruidos)
    log.info("Reporte de valores reconstruidos desde fecha: %s (%d entradas)", out_path, len(reconstruidos))


def get_data_rows(filepath: Path, sheet_name: str | None = None) -> list[dict]:
    if sheet_name is None:
        sheets = get_sheet_names(filepath)
        if not sheets:
            return []
        sheet_name = sheets[0]
    # Aguas abajo (grouping / process_row / init_rows) solo se usan estas 5 columnas de las
    # 23 del archivo. Leerlas TODAS como objetos sobre 593k filas revienta la RAM (pico de
    # varios GB); por eso: (1) lectura liviana de las primeras filas para ubicar la fila de
    # headers, (2) lectura completa pero SOLO de las 5 columnas necesarias (usecols) → ~5x
    # menos memoria y más rápido.
    needed = ["Supplier_Code", "Supplier_Name", "Voucher_Number",
              "Service_Cost_Currency", "ProductCost", "Service_Date"]
    head = pd.read_excel(filepath, sheet_name=sheet_name, dtype=str, header=None, nrows=10)
    if len(head) < 1:
        return []
    header_row = 2
    for i in range(len(head)):
        if "Supplier_Code" in [str(v) for v in head.iloc[i].tolist()]:
            header_row = i
            break
    header_vals = [str(v) for v in head.iloc[header_row].tolist()]
    cols = [c for c in needed if c in header_vals]
    if "Supplier_Code" not in cols:
        return []
    data = pd.read_excel(filepath, sheet_name=sheet_name, dtype=str,
                         header=header_row, usecols=cols)
    data = data.reset_index(drop=True)
    if data.empty:
        return []

    records = data.to_dict(orient="records")
    reconstruidos = []
    for i, rec in enumerate(records):
        for col in _COLUMNAS_FECHA:
            if col not in rec:
                continue
            nuevo, cambio = _reconstruir_valor_fecha(rec.get(col))
            if cambio:
                reconstruidos.append((i, col, rec.get(col), nuevo))
                rec[col] = nuevo
    if reconstruidos:
        log.warning("get_data_rows: %d valor(es) reconstruidos desde fecha (ej: %s %s -> %s)",
                    len(reconstruidos), reconstruidos[0][1], reconstruidos[0][2], reconstruidos[0][3])
        _escribir_reporte_reconstruidos(filepath, reconstruidos)
    return records


TARGET_SHEET = "TODO SERVICIOS SIN TRANS"


def get_sheet_names(filepath: Path) -> list[str]:
    xls = pd.ExcelFile(filepath)
    sheets = xls.sheet_names
    if TARGET_SHEET in sheets:
        return [TARGET_SHEET]
    return [s for s in sheets if s not in ("Sheet2",)]


def scan_and_disable_deleted_suppliers(page, tracker: ProcessTracker, filename: str, stats,
                                       stop_event: Event | None = None) -> dict:
    """Recorre los proveedores en 'pending'/'failed' de `filename` SIN facturar — solo abre
    cada uno, confirma si está DELETED en TourplanNX (mismo chequeo que process_supplier_group:
    nombre 'DELETED' + INSERT confirmado deshabilitado) y, si es así, marca TODAS sus filas
    pending/failed como 'disabled' de una sola vez.

    Mucho más rápido que dejar que el pipeline normal los descubra uno por uno vía timeouts
    de 30s en INSERT por cada chunk/fila — acá es un solo open_supplier+navigate (~5-8s) por
    proveedor, sin intentar ningún INSERT real.

    Devuelve {"scanned": int, "suppliers_disabled": int, "rows_disabled": int}.
    """
    suppliers = tracker.get_distinct_suppliers(filename, ["pending", "failed"])
    log.info("Escaneo DELETED: %d proveedor(es) a revisar", len(suppliers))

    scanned = 0
    suppliers_disabled = 0
    rows_disabled = 0

    for supplier_code in suppliers:
        if stop_event and stop_event.is_set():
            log.info("Escaneo DELETED detenido por usuario")
            break
        scanned += 1
        stats.set_activity(supplier=supplier_code)
        try:
            is_deleted = open_supplier(page, supplier_code)
            navigate_to_transactions(page)
            if is_deleted and insert_disabled(page):
                indices = tracker.get_row_indices_by_supplier(filename, supplier_code,
                                                               ["pending", "failed"])
                tracker.mark_rows_disabled_bulk(filename, indices, "Proveedor DELETED en TourplanNX")
                suppliers_disabled += 1
                rows_disabled += len(indices)
                log.info("  %s: DELETED confirmado — %d filas → disabled", supplier_code, len(indices))
            exit_supplier(page)
        except SupplierNotFoundError as e:
            log.warning("  %s no encontrado en TourplanNX — sin cambios (%s)", supplier_code, e)
        except Exception as e:
            log.error("  %s: error durante el escaneo: %s", supplier_code, e)
            # Hard recovery: cerrar modales, salir y recargar la SPA (mismo patrón que
            # run_cheque_pipeline) para no perder el resto del escaneo por un cuelgue puntual.
            try:
                abort_transaction(page)
            except Exception:
                pass
            try:
                exit_supplier(page)
            except Exception:
                pass
            try:
                page.goto(spa_url("creditor"))
                page.reload(wait_until="networkidle")
                page.wait_for_load_state("networkidle", timeout=15000)
                ensure_logged_in(page, stats)
            except Exception:
                pass

        if scanned % 25 == 0:
            log.info("  Progreso escaneo: %d/%d proveedores (%d DELETED hasta ahora)",
                     scanned, len(suppliers), suppliers_disabled)

    log.info("Escaneo DELETED finalizado: %d proveedores revisados, %d confirmados DELETED (%d filas → disabled)",
             scanned, suppliers_disabled, rows_disabled)
    return {"scanned": scanned, "suppliers_disabled": suppliers_disabled, "rows_disabled": rows_disabled}


def process_row(page, row: dict, row_index: int, filename: str, tracker: ProcessTracker | None, stats,
                stop_event: Event | None = None, exempt_suppliers: set[str] | None = None):
    """Procesa un único registro. Se usa cuando el proveedor tiene solo 1 voucher."""
    supplier_code = (row.get("Supplier_Code") or "").strip()
    voucher = row.get("Voucher_Number", "?")

    if stop_event and stop_event.is_set():
        raise PipelineStopped()

    log.info("  Procesando fila %d: %s (proveedor: %s)", row_index, voucher, supplier_code)
    stats.set_activity(supplier=supplier_code, currency=row.get("Service_Cost_Currency", ""), voucher=voucher, voucher_idx=1, voucher_total=1)

    if tracker:
        tracker.mark_row_processing(filename, row_index)

    try:
        is_deleted = open_supplier(page, supplier_code)
        navigate_to_transactions(page)
        # No exigir is_deleted (texto "deleted" en el nombre): hay proveedores con
        # SupplierIsDeleted=true real cuyo nombre no lo refleja (ej. 1SCH04) — el chequeo
        # de INSERT deshabilitado ya es una señal confiable por sí sola (lee el atributo
        # DOM real), y reactivate_creditor() no hace nada destructivo si el checkbox ya
        # estaba desmarcado (falso positivo transitorio), solo cuesta unos segundos extra.
        if insert_disabled(page):
            log.warning("  Fila %d: proveedor %s tiene INSERT deshabilitado — intentando "
                        "reactivar automáticamente...", row_index, supplier_code)
            try:
                unflagged = reactivate_creditor(page, supplier_code)
            except Exception as e:
                log.error("  Reactivación de %s falló: %s", supplier_code, e)
                unflagged = False

            if unflagged:
                navigate_to_transactions(page)

            if not unflagged:
                reason = "Proveedor DELETED en TourplanNX — checkbox ya desmarcado o no se pudo guardar"
            elif insert_disabled(page):
                reason = "Proveedor reactivado pero INSERT sigue deshabilitado tras reintento"
            else:
                reason = None

            if reason:
                log.warning("  Fila %d FAILED tras reintento: %s — %s", row_index, supplier_code, reason)
                if tracker:
                    tracker.mark_row_failed(filename, row_index, reason)
                stats.add_voucher_result({
                    "filename": filename, "supplier_code": supplier_code,
                    "voucher": str(voucher), "currency": row.get("Service_Cost_Currency", ""),
                    "status": "failed", "error": reason, "row_index": row_index,
                })
                exit_supplier(page)
                return

            log.info("  Proveedor %s reactivado automáticamente — continuando carga", supplier_code)
            stats.add_reactivated({"filename": filename, "supplier_code": supplier_code, "row_index": row_index})
        page.locator("#creditorview").get_by_role("button", name="INSERT").click()
        create_transaction(page, row, row_index)
        page.get_by_role("dialog").get_by_role("button", name="EXIT").click()
        page.get_by_role("dialog").wait_for(state="hidden", timeout=5000)

        # Cheque inline (mismo criterio que process_supplier_group): antes de salir del
        # proveedor, mientras seguimos parados en Transactions.
        currency = (row.get("Service_Cost_Currency") or "").strip()
        if currency and (not exempt_suppliers or supplier_code.strip().upper() not in exempt_suppliers):
            summary = read_invoice_summary_by_currency(page, supplier_code)
            if currency in summary:
                emit_cheque_for_currency(
                    page, tracker, supplier_code, currency, row_index=row_index,
                    due=summary[currency]["date"], total=summary[currency]["total"],
                    search_until_date=summary[currency].get("search_until"),
                )

        exit_supplier(page)
        if tracker:
            tracker.mark_row_ok(filename, row_index)
        stats.add_voucher_result({
            "filename": filename, "supplier_code": supplier_code,
            "voucher": str(voucher), "currency": row.get("Service_Cost_Currency", ""),
            "status": "ok", "error": None, "row_index": row_index,
        })
        log.info("  Fila %d OK: %s", row_index, voucher)
    except SupplierNotFoundError as e:
        if tracker:
            tracker.mark_row_skipped(filename, row_index)
        stats.add_voucher_result({
            "filename": filename, "supplier_code": supplier_code,
            "voucher": str(voucher), "currency": row.get("Service_Cost_Currency", ""),
            "status": "skipped", "error": str(e), "row_index": row_index,
        })
        log.warning("  Fila %d SKIPPED (proveedor no encontrado): %s — %s", row_index, voucher, e)
    except Exception as e:
        if tracker:
            tracker.mark_row_failed(filename, row_index, str(e))
        stats.add_voucher_result({
            "filename": filename, "supplier_code": supplier_code,
            "voucher": str(voucher), "currency": row.get("Service_Cost_Currency", ""),
            "status": "failed", "error": str(e), "row_index": row_index,
        })
        log.error("  Fila %d FAILED: %s — %s", row_index, voucher, e)
        # Hard recovery: a diferencia de process_supplier_group, este except no tenía
        # ninguna limpieza de página — confirmado en vivo (2026-11-05) que una excepción acá
        # (ej. timeout esperando un elemento que ya no existe tras una navegación fallida)
        # deja la página en un estado roto (a veces el Home de TourplanNX en vez de
        # Creditors) y tumba en cascada TODAS las filas siguientes hasta que alguien corta
        # el proceso a mano. Mismo patrón de recuperación que ya usa cheque_pipeline.py.
        try:
            abort_transaction(page)
        except Exception:
            pass
        try:
            exit_supplier(page)
        except Exception:
            pass
        try:
            page.goto(spa_url("creditor"))
            page.reload(wait_until="networkidle")
            page.wait_for_load_state("networkidle", timeout=15000)
            ensure_logged_in(page, stats)
        except Exception:
            pass


def process_supplier_group(
    backend,
    group: dict,
    rows: list[dict],
    filename: str,
    tracker: ProcessTracker | None,
    stats,
    skipped_report: list | None = None,
    stop_event: Event | None = None,
    max_vouchers: int | None = None,
    oversized_report: list | None = None,
    exempt_suppliers: set[str] | None = None,
):
    """Procesa todos los vouchers de un proveedor en un solo ciclo de navegación."""
    supplier_code = group["supplier_code"]
    records = group["records"]

    # Marcar las filas MEP como 'skipped'
    skipped_mep = group.get("skipped_mep", [])
    if skipped_mep:
        log.info("  Proveedor %s — %d registros MEP ignorados (filas: %s)",
                 supplier_code, len(skipped_mep), skipped_mep)
        if tracker:
            tracker.mark_rows_skipped_bulk(filename, skipped_mep)

    # UNIFICADO: TODOS los proveedores se cargan por el camino CHUNKED (chunks de
    # VOUCHER_CHUNK_SIZE c/u vía _cargar_chunk_factura). Ese camino tiene la selección
    # híbrida (leer grid → SELECT ALL si el rango es limpio, si no por-voucher con scroll),
    # carga parcial (expected_override), fail-closed y manejo de errores de SAVE. El viejo
    # "modo chico" leía el grid una sola vez sin scroll → subseleccionaba con >~20 vouchers
    # por moneda (ej. 1EXPED ARS=233 → solo 20). Queda como legacy (rama else) sin uso.
    es_masivo = group["size"] > 0

    # Posponer proveedores monstruo: si superan el umbral duro se dejan 'pending' (sin
    # tocar) y se registran, para procesarlos en una corrida dedicada. Evita que un
    # proveedor enorme (ej. 1ING01, 52k registros) bloquee el resto del archivo.
    # EXCEPCIÓN: los proveedores de la lista de prioridad NO se posponen (prioridad gana).
    if (MAX_VOUCHERS_DEFER_THRESHOLD and not group.get("priority")
            and group["size"] > MAX_VOUCHERS_DEFER_THRESHOLD):
        log.warning("  Proveedor %s POSPUESTO: %d registros > umbral %d — queda 'pending' "
                    "para una corrida dedicada",
                    supplier_code, group["size"], MAX_VOUCHERS_DEFER_THRESHOLD)
        if oversized_report is not None:
            oversized_report.append({
                "filename": filename,
                "supplier_code": supplier_code,
                "supplier_name": group.get("supplier_name", ""),
                "voucher_count": group["size"],
                "currencies": ", ".join(group.get("total_by_currency", {}).keys()),
                "totals": "; ".join(f"{c}={t:.2f}" for c, t in group.get("total_by_currency", {}).items()),
            })
        return

    if group["size"] == 1:
        rec = records[0]
        # process_row sigue operando sobre `page` directo (flujo DOM liviano de 1 sola
        # factura, distinto del masivo/lupa de abajo) — ver core/backend.py, solo
        # PlaywrightBackend está realmente conectado a run_pipeline hoy.
        process_row(backend.page, rows[rec["row_index"]], rec["row_index"], filename, tracker, stats,
                   stop_event=stop_event, exempt_suppliers=exempt_suppliers)
        return

    if not group["total_by_currency"]:
        log.warning("  Proveedor %s — todos los registros son MEP, nada que procesar", supplier_code)
        return

    log.info("  Proveedor %s — %d registros, masivo por moneda: %s",
             supplier_code, group["size"],
             ", ".join(f"{c}={t:.2f}" for c, t in group["total_by_currency"].items()))

    stats.set_activity(supplier=supplier_code, supplier_name=group.get("supplier_name", ""))

    all_indices = [rec["row_index"] for rec in records]

    if tracker:
        tracker.mark_rows_processing_bulk(filename, all_indices)

    group_ok = True
    group_error = None
    group_timeout = False
    per_row_status: dict[int, str] = {}
    per_row_error: dict[int, str] = {}  # motivo específico por fila failed (para el tracker)
    # Cuenta solo chunks REALES (_cargar_chunk_factura); los que se saltean por 'ya existe
    # en TourplanNX' son casi gratis y no cuentan contra el tope.
    chunks_this_supplier = 0
    budget_exhausted = False
    # Filas que quedan SIN intentar por tope de MAX_CHUNKS_PER_SUPPLIER_PER_RUN — deben
    # volver a 'pending' (se retoman en la próxima corrida), no caer en 'failed' por
    # default junto con las que sí se intentaron y fallaron de verdad.
    budget_deferred_idx: list[int] = []

    try:
        is_deleted = backend.open_supplier(supplier_code)
        backend.navigate_to_transactions()

        # No exigir is_deleted (ver comentario análogo en process_row): el chequeo de
        # INSERT deshabilitado ya es confiable por sí solo.
        if backend.insert_disabled():
            log.warning("  Proveedor %s: INSERT deshabilitado — intentando reactivar "
                        "automáticamente (%d filas)...", supplier_code, len(all_indices))
            try:
                unflagged = backend.reactivate_creditor(supplier_code)
            except Exception as e:
                log.error("  Reactivación de %s falló: %s", supplier_code, e)
                unflagged = False

            if unflagged:
                backend.navigate_to_transactions()

            if not unflagged:
                reason = "Proveedor DELETED en TourplanNX — checkbox ya desmarcado o no se pudo guardar"
            elif backend.insert_disabled():
                reason = "Proveedor reactivado pero INSERT sigue deshabilitado tras reintento"
            else:
                reason = None

            if reason:
                log.warning("  Proveedor %s FAILED tras reintento: %s — %d filas",
                            supplier_code, reason, len(all_indices))
                if tracker:
                    tracker.mark_rows_failed_bulk(filename, all_indices, reason)
                backend.exit_supplier()
                return

            log.info("  Proveedor %s reactivado automáticamente — continuando carga (%d filas)",
                     supplier_code, len(all_indices))
            stats.add_reactivated({"filename": filename, "supplier_code": supplier_code,
                                   "row_index": all_indices[0] if all_indices else None})

        # Leer referencias INV* ya existentes en TourplanNX para este proveedor.
        # Se corre para TODOS los proveedores (masivos y no-masivos) para prevenir el
        # error 1038 "Reference Exists" que deja el pipeline colgado sin manejar.
        existing_refs = backend.existing_references(supplier_code)

        for currency, total in group["total_by_currency"].items():
            # Chequear stop antes de abrir INSERT (no hay modal abierto)
            if stop_event and stop_event.is_set():
                try:
                    backend.exit_supplier()
                except Exception:
                    pass
                raise PipelineStopped()

            records_for_currency = [rec for rec in records if rec["currency"] == currency]

            if budget_exhausted:
                log.warning("  Proveedor %s: tope de %d chunks/corrida alcanzado — moneda %s "
                            "queda pending para la próxima corrida", supplier_code,
                            MAX_CHUNKS_PER_SUPPLIER_PER_RUN, currency)
                budget_deferred_idx.extend(rec["row_index"] for rec in records_for_currency)
                continue

            # ── Modo CHUNKED (proveedores masivos): varias facturas, SELECT ALL por chunk ──
            if es_masivo:
                chunks = chunk_records_for_invoice(
                    records_for_currency, VOUCHER_CHUNK_SIZE, VOUCHER_MAX_RANGE_WIDTH, VOUCHER_MAX_GAP)
                log.info("    Moneda %s: total=%.2f, %d vouchers en %d factura(s) (chunked)",
                         currency, total, len(records_for_currency), len(chunks))
                stats.set_activity(currency=currency, voucher_total=len(records_for_currency), voucher_idx=0)
                for ci, chunk in enumerate(chunks, 1):
                    if stop_event and stop_event.is_set():
                        raise PipelineStopped()
                    if (MAX_CHUNKS_PER_SUPPLIER_PER_RUN
                            and chunks_this_supplier >= MAX_CHUNKS_PER_SUPPLIER_PER_RUN):
                        log.warning("    Tope de %d chunks/corrida alcanzado a mitad de %s — "
                                    "quedan %d chunks (%s) para la próxima corrida",
                                    MAX_CHUNKS_PER_SUPPLIER_PER_RUN, currency,
                                    len(chunks) - ci + 1, currency)
                        budget_exhausted = True
                        for remaining in chunks[ci - 1:]:
                            budget_deferred_idx.extend(r["row_index"] for r in remaining["records"])
                        break
                    chunk_ref = f"INV{chunk['records'][0]['row_index']}{supplier_code}"
                    chunk_indices = [r["row_index"] for r in chunk["records"]]
                    log.info("  [DEBUG] Chunk %d/%d ref=%s — existentes: %s",
                              ci, len(chunks), chunk_ref,
                              "SÍ (saltando)" if chunk_ref in existing_refs else "NO (procesar)")
                    if chunk_ref in existing_refs:
                        loaded_vouchers = existing_refs[chunk_ref]
                        log.info("    Factura %d/%d ya existe en TourplanNX (ref=%s, %d vouchers en API) — saltando",
                                 ci, len(chunks), chunk_ref, len(loaded_vouchers))
                        ok_idx, skip_idx = _classify_by_loaded(
                            chunk["records"], loaded_vouchers)
                        for idx in ok_idx:
                            per_row_status[idx] = "ok"
                            stats.add_voucher_result({
                                "filename": filename, "supplier_code": supplier_code,
                                "voucher": "", "currency": currency,
                                "status": "ok", "error": None, "row_index": idx,
                            })
                        for idx in skip_idx:
                            per_row_status[idx] = "skipped"
                            stats.add_voucher_result({
                                "filename": filename, "supplier_code": supplier_code,
                                "voucher": "", "currency": currency,
                                "status": "skipped", "error": "No cargado en corrida anterior",
                                "row_index": idx,
                            })
                        if tracker and filename:
                            tracker.mark_rows_ok_bulk(filename, ok_idx, reference=chunk_ref)
                            tracker.mark_rows_skipped_bulk(filename, skip_idx)
                        continue
                    log.info("    Factura %d/%d: %d vouchers (rango %s-%s)",
                             ci, len(chunks), len(chunk["records"]), chunk["vfrom"], chunk["vto"])
                    ok_idx, failed_idx, skipped_idx, fail_reason = _cargar_chunk_factura(
                        backend, supplier_code, currency, chunk["records"], select_all=True,
                        tracker=tracker, filename=filename)
                    chunks_this_supplier += 1
                    for idx in ok_idx:
                        per_row_status[idx] = "ok"
                        stats.add_voucher_result({
                            "filename": filename, "supplier_code": supplier_code,
                            "voucher": "", "currency": currency,
                            "status": "ok", "error": None, "row_index": idx,
                        })
                    for idx in skipped_idx:
                        per_row_status[idx] = "skipped"
                        stats.add_voucher_result({
                            "filename": filename, "supplier_code": supplier_code,
                            "voucher": "", "currency": currency,
                            "status": "skipped", "error": "Voucher no disponible en la lupa",
                            "row_index": idx,
                        })
                    for idx in failed_idx:
                        per_row_status[idx] = "failed"
                        if fail_reason:
                            per_row_error[idx] = fail_reason
                        group_ok = False
                        group_error = group_error or f"Chunk fallido ({currency})"

                # Cheque inline: emitir el de esta moneda ahora que sus facturas están
                # guardadas, en la MISMA sesión (sin reabrir el proveedor después). Solo
                # por lo que realmente quedó 'ok' — si hubo fallas parciales, el total
                # leído de la grilla ya refleja nada más que lo efectivamente guardado.
                if not exempt_suppliers or supplier_code.strip().upper() not in exempt_suppliers:
                    ok_idx_currency = [r["row_index"] for r in records_for_currency
                                       if per_row_status.get(r["row_index"]) == "ok"]
                    if ok_idx_currency:
                        summary = backend.read_invoice_summary_by_currency(supplier_code)
                        if currency in summary:
                            _emit_cheque_via_backend(
                                backend, tracker, supplier_code, currency,
                                row_index=min(ok_idx_currency),
                                due=summary[currency]["date"], total=summary[currency]["total"],
                                search_until_date=summary[currency].get("search_until"),
                            )
                continue

        backend.exit_supplier()

    except PipelineStopped:
        raise
    except SupplierNotFoundError as e:
        # El código de proveedor no existe en TourplanNX: marcar todas sus filas como
        # skipped (no tiene sentido reintentar en corridas futuras).
        log.warning("  Proveedor %s no encontrado en TourplanNX — %d filas skipped", supplier_code, len(all_indices))
        if tracker:
            tracker.mark_rows_skipped_bulk(filename, all_indices)
        if skipped_report is not None:
            skipped_report.append({
                "supplier_code": supplier_code, "reason": str(e),
                "row_indices": all_indices,
            })
        return  # no hace recovery — el sistema está bien, el código simplemente no existe
    except Exception as e:
        log.error("  Proveedor %s FAILED: %s", supplier_code, e)
        group_ok = False
        group_error = str(e)
        # Hard recovery: deja el backend en un estado limpio (abort + exit + reload SPA +
        # chequeo de sesión para PlaywrightBackend; no-op para ApiBackend) — ver
        # core/backend.py.
        backend.recover(stats)

    if group_timeout:
        # Caso chico que dio timeout total en el SEARCH (se trata como oversized).
        if tracker:
            tracker.mark_rows_skipped_bulk(filename, all_indices)
        log.warning("  Proveedor %s marcado oversized por timeout (%d filas skipped)",
                    supplier_code, len(all_indices))
    else:
        # Marcar las filas según su estado real, EN LOTE (chunked y chico comparten esto).
        # Antes era un loop fila-por-fila (un UPDATE+commit por fila) que contra Postgres
        # remoto tardaba ~90s+ por proveedor grande. Las sin estado (no procesadas por un
        # error de navegación) → failed — EXCEPTO las diferidas por tope de chunks
        # (budget_deferred_idx), que vuelven a 'pending' para la próxima corrida.
        budget_deferred_set = set(budget_deferred_idx)
        ok_idx = [i for i in all_indices if per_row_status.get(i) == "ok"]
        skip_idx = [i for i in all_indices if per_row_status.get(i) == "skipped"]
        pending_idx = [i for i in all_indices if i in budget_deferred_set and per_row_status.get(i) is None]
        fail_idx = [i for i in all_indices
                    if per_row_status.get(i) not in ("ok", "skipped") and i not in budget_deferred_set]
        if tracker:
            tracker.mark_rows_ok_bulk(filename, ok_idx)
            tracker.mark_rows_skipped_bulk(filename, skip_idx)
            tracker.mark_rows_pending_bulk(filename, pending_idx)
            # Guardar el motivo ESPECÍFICO por fila (Descuadre / SAVE rechazado / timeout / etc.),
            # no el genérico "Chunk fallido". Se agrupa por motivo y se marca por lotes.
            _por_motivo: dict[str, list[int]] = defaultdict(list)
            for i in fail_idx:
                _por_motivo[per_row_error.get(i) or group_error or "no procesado"].append(i)
            for _motivo, _idxs in _por_motivo.items():
                tracker.mark_rows_failed_bulk(filename, _idxs, _motivo)
        ok_n, skip_n, fail_n, pending_n = len(ok_idx), len(skip_idx), len(fail_idx), len(pending_idx)
        if fail_n:
            log.warning("  Proveedor %s: %d ok, %d skipped, %d failed%s", supplier_code, ok_n, skip_n, fail_n,
                        f", {pending_n} pending (tope de chunks)" if pending_n else "")
        else:
            log.info("  Proveedor %s completado: %d ok, %d skipped%s", supplier_code, ok_n, skip_n,
                      f", {pending_n} pending (tope de chunks)" if pending_n else "")


def run_pipeline(
    page,
    stats,
    tracker: ProcessTracker | None = None,
    stop_event: Event | None = None,
    test_config: dict | None = None,
    no_tracker: bool = False,
    limit: int | None = None,
    max_vouchers: int | None = None,
    only_file: str | None = None,
    execution_backend: str | None = None,
):
    # Backend único construido acá, según execution_backend (override de main.py
    # --execution-backend) o si no se pasó, EXECUTION_BACKEND de config/settings.py.
    # Default "playwright": comportamiento idéntico a antes de esta integración. "api":
    # construye un HybridBackend (ver core/backend.py) — Playwright sigue manejando TODA
    # la sesión/DOM y el camino de 1 solo voucher; solo las operaciones de invoice/cheque
    # de los proveedores en los allowlists pasan por api_client/.
    effective_backend = execution_backend or EXECUTION_BACKEND
    if effective_backend == "api":
        from api_client.auth import ApiSession

        session = ApiSession()
        session.ensure_logged_in()
        backend = get_backend(
            "api", page=page, session=session,
            invoice_allowlist=API_BACKEND_SUPPLIER_ALLOWLIST,
            cheque_allowlist=API_CHEQUE_BACKEND_SUPPLIER_ALLOWLIST,
        )
        log.info("EXECUTION_BACKEND=api — HybridBackend activo (invoice allowlist: %d proveedor(es), "
                 "cheque allowlist: %d proveedor(es))",
                 len(API_BACKEND_SUPPLIER_ALLOWLIST), len(API_CHEQUE_BACKEND_SUPPLIER_ALLOWLIST))
    else:
        backend = get_backend("playwright", page=page)

    INPUT_DIR.mkdir(parents=True, exist_ok=True)
    PROCESSED_DIR.mkdir(parents=True, exist_ok=True)
    skipped_report: list[dict] = []
    oversized_report: list[dict] = []

    # Umbral de proveedores grandes (None → usar default de settings; <=0 → sin límite)
    effective_max = max_vouchers if max_vouchers is not None else MAX_VOUCHERS_PER_SUPPLIER

    if no_tracker:
        tracker = None
        pending_files = sorted(INPUT_DIR.glob("*.xlsx"))
    else:
        if tracker is None:
            tracker = ProcessTracker()
        pending_files = tracker.find_pending_files(INPUT_DIR)

    if only_file:
        # Filtra a un único archivo (ej. --test --file para elegir cuál de varios
        # pendientes en input/ probar, en vez del primero por orden alfabético).
        target_name = Path(only_file).name
        pending_files = [f for f in pending_files if f.name == target_name]
        if not pending_files:
            log.warning("Archivo %s no está entre los pendientes de input/", target_name)
            return

    if not pending_files:
        log.info("No hay archivos pendientes en input/")
        return

    log.info("Archivos pendientes: %d", len(pending_files))

    for filepath in pending_files:
        if stop_event and stop_event.is_set():
            log.info("Detenido por usuario")
            break

        filename = filepath.name

        # ── Fuente de las filas: base o Excel ──────────────────────────────────────
        # Si el archivo ya está cargado en el tracker y su hash coincide (mismo .xlsx
        # sin cambios), se reconstruyen las filas desde la base y se evita re-parsear el
        # Excel. Si cambió o es nuevo, se lee el Excel. get_all_records devuelve None para
        # filas pre-migración (sin product_cost) → fallback a Excel para no perder montos.
        rows = None
        reused_from_db = False
        fstatus = None
        current_hash = None
        if tracker:
            fstatus = tracker.get_file_status(filename)
            current_hash = tracker.file_hash(filepath)
            if fstatus and fstatus.get("file_hash") == current_hash:
                db_rows = tracker.get_all_records(filename)
                if db_rows:
                    rows = db_rows
                    reused_from_db = True
                    log.info("Procesando archivo: %s (%d filas desde la base, sin releer Excel)",
                             filename, len(rows))
                    stats.set_activity(file=filename)

        if rows is None:
            if test_config and test_config.get("sheet"):
                sheet_name = test_config["sheet"]
            else:
                sheets = get_sheet_names(filepath)
                sheet_name = sheets[0] if sheets else None
            if not sheet_name:
                log.warning("  Sin hojas en %s, moviendo a processed/", filename)
                shutil.move(str(filepath), str(PROCESSED_DIR / filename))
                continue
            log.info("Procesando archivo: %s (hoja: %s)", filename, sheet_name)
            stats.set_activity(file=filename, sheet=sheet_name)
            rows = get_data_rows(filepath, sheet_name)
            if not rows:
                log.warning("  Sin datos en %s, moviendo a processed/", filename)
                shutil.move(str(filepath), str(PROCESSED_DIR / filename))
                continue

        if tracker:
            if not reused_from_db:
                # init_rows sobre archivos enormes contra Postgres remoto es lentísimo
                # (593k filas ≈ 10 min). Si el archivo ya está cargado (mismo hash y la
                # cantidad de filas coincide), se omite: las filas y sus estados ya están
                # en el tracker. El parseo del Excel de arriba igual se necesita para los
                # montos (que no se guardan en filas pre-migración).
                already_loaded = (
                    fstatus is not None
                    and fstatus.get("file_hash") == current_hash
                    and tracker.count_rows(filename) >= len(rows)
                )
                if already_loaded:
                    log.info("  Filas ya cargadas en el tracker (%d) — se omite init_rows", len(rows))
                else:
                    tracker.mark_file_pending(filename, current_hash, len(rows))
                    tracker.init_rows(filename, rows)
            tracker.mark_file_processing(filename)
            # Recuperar grupos interrumpidos por una caída previa (processing → pending)
            recovered = tracker.reset_processing_to_pending(filename)
            if recovered:
                log.info("  Recuperadas %d filas 'processing' → 'pending' (corrida previa interrumpida)", recovered)
            # Reintentar las filas 'failed' (errores transitorios: falta tipo de cambio,
            # SAVE rechazado, etc.) una vez por ejecución.
            reintentos = tracker.reset_failed_to_pending(filename)
            if reintentos:
                log.info("  Reintentando %d filas 'failed' → 'pending' (1 vez por ejecución)", reintentos)
            # Las 'skipped' NO se reintentan: son terminales (Found=0 = ya facturado / no en
            # la lupa, MEP, proveedor inexistente). Reintentarlas cada corrida gastaba horas
            # en vacíos (~90s/dud). Si hace falta reprocesarlas, resetear el tracker a mano.
            pending_rows = tracker.get_pending_rows(filename)
        else:
            pending_rows = [{"row_index": i} for i in range(len(rows))]

        if test_config and test_config.get("test"):
            supplier_filter = test_config.get("supplier")
            suppliers_filter = test_config.get("suppliers")
            row_filter = test_config.get("row")
            if suppliers_filter:
                pending_rows = [
                    r for r in pending_rows
                    if (rows[r["row_index"]].get("Supplier_Code") or "").strip() in suppliers_filter
                ]
                if not pending_rows:
                    log.warning("  Ningún proveedor de %s encontrado o ya procesado", suppliers_filter)
            elif supplier_filter:
                pending_rows = [
                    r for r in pending_rows
                    if (rows[r["row_index"]].get("Supplier_Code") or "").strip() == supplier_filter
                ]
                if not pending_rows:
                    log.warning("  Proveedor %s no encontrado o ya procesado", supplier_filter)
            elif row_filter is not None:
                pending_rows = [r for r in pending_rows if r["row_index"] == row_filter]
                if not pending_rows:
                    log.warning("  Fila %d ya procesada o no existe", row_filter)
            else:
                pending_rows = pending_rows[:1]

        if PROCESS_SERVICE_DATE_FROM or PROCESS_SERVICE_DATE_TO:
            antes = len(pending_rows)
            def _en_rango(idx):
                sd = (rows[idx].get("Service_Date") or "")[:10]  # "YYYY-MM-DD"
                if not sd:
                    return False
                if PROCESS_SERVICE_DATE_FROM and sd < PROCESS_SERVICE_DATE_FROM:
                    return False
                if PROCESS_SERVICE_DATE_TO and sd > PROCESS_SERVICE_DATE_TO:
                    return False
                return True
            pending_rows = [r for r in pending_rows if _en_rango(r["row_index"])]
            log.info("  Filtro Service_Date [%s .. %s]: %d/%d filas pending entran en rango "
                     "(resto queda pending sin tocar)",
                     PROCESS_SERVICE_DATE_FROM, PROCESS_SERVICE_DATE_TO, len(pending_rows), antes)

        total = len(pending_rows)
        pending_indices = [r["row_index"] for r in pending_rows]
        groups = group_rows_by_supplier(rows, pending_indices)

        # Prioridad: los proveedores de prioridad.xlsx van PRIMERO (en el orden del
        # archivo), antes del recorte por lote — así sobreviven al slice de --limit.
        # sort estable: los no-prioritarios reciben clave grande e igual → conservan su
        # orden original de Excel. Además marca g["priority"] para saltear el defer.
        priority_ranks = _load_priority_ranks()
        if priority_ranks:
            for g in groups:
                g["priority"] = g["supplier_code"].strip().upper() in priority_ranks
            groups.sort(key=lambda g: priority_ranks.get(g["supplier_code"].strip().upper(), 10**9))
            n_prio = sum(1 for g in groups if g.get("priority"))
            log.info("  Prioridad: %d proveedor(es) de la lista movidos al frente", n_prio)

        if limit is not None and limit > 0 and len(groups) > limit:
            log.info("  Lote: procesando %d de %d proveedores pendientes", limit, len(groups))
            groups = groups[:limit]

        # Cheque inline: cargado una sola vez por corrida (no por proveedor).
        exempt_suppliers = load_exempt_suppliers()

        stats.set_total_planned(len(groups))

        pipeline_stopped = False
        for i, group in enumerate(groups, 1):
            if stop_event and stop_event.is_set():
                log.info("Detenido por usuario durante el procesamiento")
                pipeline_stopped = True
                break

            label = f"Proveedor {group['supplier_code']} ({group['size']} voucher{'s' if group['size'] > 1 else ''})"
            step = stats.add_step(label)
            stats.mark_running(step)
            try:
                process_supplier_group(backend, group, rows, filename, tracker, stats, skipped_report,
                                       stop_event=stop_event, max_vouchers=effective_max,
                                       oversized_report=oversized_report,
                                       exempt_suppliers=exempt_suppliers)
                stats.mark_ok(step)
            except PipelineStopped:
                stats.mark_skipped(step)
                log.info("  Detenido durante proveedor %s — filas vuelven a pending", group["supplier_code"])
                if tracker:
                    for rec in group["records"]:
                        tracker.mark_row_pending(filename, rec["row_index"])
                pipeline_stopped = True
                break
            except Exception as e:
                stats.mark_failed(step, str(e))

            log.info("  Progreso archivo: %d/%d proveedores", i, len(groups))

        # Determinar si mover el archivo o dejarlo en input/.
        # Las filas 'failed' también retienen el archivo en input/ para reintentarlas
        # en la próxima ejecución (reset_failed_to_pending al reiniciar).
        remaining = tracker.get_pending_rows(filename) if tracker else []
        failed_restantes = tracker.count_failed_rows(filename) if tracker else 0
        stopped = pipeline_stopped or bool(stop_event and stop_event.is_set())

        if remaining or failed_restantes or stopped:
            if tracker:
                tracker.mark_file_processing(filename)
            log.info("Archivo %s incompleto: %d pendientes, %d failed (reintenta próxima corrida) — permanece en input/",
                     filename, len(remaining), failed_restantes)
        else:
            moved = PROCESSED_DIR / filename
            shutil.move(str(filepath), str(moved))
            log.info("Archivo movido a processed/: %s", filename)
            if tracker:
                tracker.mark_file_completed(filename)

        if pipeline_stopped:
            break

        if test_config and test_config.get("test"):
            log.info("Modo prueba: solo 1 archivo procesado")
            break

    report_path = write_skipped_report(skipped_report)
    if report_path:
        log.info("Reporte de vouchers salteados: %s (%d entradas)", report_path, len(skipped_report))
    oversized_path = write_oversized_report(oversized_report)
    if oversized_path:
        log.info("Reporte de proveedores grandes (saltados): %s (%d entradas)", oversized_path, len(oversized_report))
    log.info("Pipeline finalizado")
