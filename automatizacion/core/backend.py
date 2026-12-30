"""Adaptador ExecutionBackend: une el camino Playwright/DOM (existente, sin tocar) y el
camino API JSON directa (api_client/, ver DECISIONS.md/TASKS.md T018) detrás de una
interfaz común chica, siguiendo el diseño del plan de migración
(C:\\Users\\User\\.claude\\plans\\familiarizate-con-el-proyecto-typed-reddy.md, sección
"Diseño: estructura de módulos nuevos").

Conectado a core/pipeline.py (process_supplier_group/_cargar_chunk_factura, vía
run_pipeline) — ver DECISIONS.md, sesión 2026-12-04. checks/cheque_pipeline.py y
process_row (camino de 1 solo voucher) siguen recibiendo `page` directamente, sin
cambios, a propósito (ver HybridBackend más abajo).

HybridBackend: implementa ExecutionBackend combinando PlaywrightBackend (siempre, para
sesión/DOM: open_supplier/navigate_to_transactions/insert_disabled/reactivate_creditor/
exit_supplier/recover/.page) y ApiBackend (opcional, solo para
create_invoice_chunk/existing_references de los proveedores en
config.settings.API_BACKEND_SUPPLIER_ALLOWLIST, y create_cheque/
read_invoice_summary_by_currency de los proveedores en
API_CHEQUE_BACKEND_SUPPLIER_ALLOWLIST). Es lo que construye run_pipeline() cuando
EXECUTION_BACKEND=api — con EXECUTION_BACKEND=playwright (default) sigue
construyéndose un PlaywrightBackend liso, comportamiento idéntico a antes de esta
integración.

Diseño de create_invoice_chunk(): replica el "camino feliz" (un solo intento, sin
subdivisión ni tracker) de core/pipeline.py:_cargar_chunk_factura — la subdivisión por
VoucherSearchTimeout y el marcado de tracker/stats siguen siendo responsabilidad del
caller (igual que hoy), no de este adaptador. El contrato es el mismo para ambos backends:
- Nunca lanza por "Reference Exists": lo trata como éxito idempotente (ChunkResult con
  already_existed=True, todos los índices ok) — mismo criterio de negocio que ya aplica
  _cargar_chunk_factura hoy para el camino Playwright.
- Cualquier otra falla (cuenta inválida, descuadre, rechazo de SAVE, timeout de búsqueda)
  se propaga como excepción — las clases son las MISMAS entre ambos backends
  (api_client/exceptions.py reusa/alias la taxonomía de modules.transaction_creator /
  checks.cheque_creator), así que un futuro caller no necesita un except por backend.

ApiBackend y el riesgo #1 (branch de cuenta contable): `api_client/invoices.py` valida
cada DefaultDebitAccount contra el plan de cuentas ANTES de comitear y rechaza con
InvalidAccountError si no es una combinación real — confirmado en vivo (ver DECISIONS.md)
que esto bloquea la gran mayoría de los vouchers reales tal cual vienen de
GetCreditorVoucherDetails, sin una regla de resolución automática todavía. ApiBackend NO
intenta resolver esto por su cuenta (sería inventar una regla no validada) — deja que
InvalidAccountError se propague, fail-closed, igual que el resto del código del proyecto.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from checks.cheque_creator import create_cheque as _pw_create_cheque
from checks.cheque_creator import read_invoice_summary_by_currency as _pw_read_invoice_summary
from modules.creditor_search import insert_disabled as _pw_insert_disabled
from modules.creditor_search import open_supplier as _pw_open_supplier
from modules.creditor_search import reactivate_creditor as _pw_reactivate_creditor
from modules.supplier_nav import exit_supplier as _pw_exit_supplier
from modules.supplier_nav import navigate_to_transactions as _pw_navigate_to_transactions
from modules.transaction_creator import (
    ReferenceExistsError,
    abort_transaction,
    add_vouchers_via_search,
    confirm_bulk_transaction,
    create_bulk_transaction,
    invoice_tolerance,
    save_invoice,
)
from utils.logger import log


@dataclass
class ChunkResult:
    """Resultado de intentar cargar UN chunk (una factura) de vouchers.

    ok_indices/skipped_indices son row_index del Excel, igual que ya usa
    core/pipeline.py. already_existed=True significa que la Reference ya existía
    (idempotente: se asume que ese chunk ya quedó guardado en una corrida anterior,
    todos sus índices van en ok_indices)."""
    ok_indices: list[int]
    skipped_indices: list[int]
    reference: str
    already_existed: bool = False


class ExecutionBackend(Protocol):
    """Ver docstring del módulo. Firmas minimalistas: ambos backends asumen que el
    caller ya resolvió qué proveedor/moneda/chunk procesar — este adaptador no decide
    orquestación, solo ejecuta una operación concreta."""

    def open_supplier(self, code: str) -> bool:
        """Devuelve True si el proveedor está marcado DELETED en TourplanNX."""
        ...

    def insert_disabled(self) -> bool:
        """True si el INSERT de Transactions está deshabilitado para el proveedor
        actualmente abierto (ver open_supplier)."""
        ...

    def reactivate_creditor(self, code: str) -> bool:
        """Intenta desmarcar el flag DELETED. True si lo logró."""
        ...

    def navigate_to_transactions(self) -> None: ...

    def exit_supplier(self) -> None: ...

    def existing_references(self, supplier_code: str) -> dict[str, set[str]]:
        """{reference: {voucher_str, ...}} de invoices (INV*) ya cargadas."""
        ...

    def create_invoice_chunk(
        self, supplier_code: str, currency: str, chunk_records: list[dict], reference: str
    ) -> ChunkResult: ...

    def read_invoice_summary_by_currency(self, supplier_code: str) -> dict:
        """{moneda: {date, total, search_until}} de los invoices que nosotros cargamos
        y siguen sin pagar."""
        ...

    def create_cheque(
        self, supplier_code: str, currency: str, reference: str, cheque_total: float,
        due_date: str, payment_type: str, search_until_date: str | None = None,
    ) -> int:
        """Devuelve la cantidad de invoices aplicados (0 si no había nada pendiente)."""
        ...

    def recover(self, stats=None) -> None:
        """Hard recovery tras una excepción no controlada a mitad de un proveedor/chunk:
        deja el backend en un estado limpio para seguir con el próximo proveedor. No-op
        para ApiBackend (no hay navegación/sesión de página que limpiar)."""
        ...


class PlaywrightBackend:
    """Envuelve, sin modificarlas, las funciones ya existentes de modules.*/checks.*
    que operan sobre una página Playwright. El camino de producción actual."""

    def __init__(self, page):
        self.page = page

    def open_supplier(self, code: str) -> bool:
        return _pw_open_supplier(self.page, code)

    def insert_disabled(self) -> bool:
        return _pw_insert_disabled(self.page)

    def reactivate_creditor(self, code: str) -> bool:
        return _pw_reactivate_creditor(self.page, code)

    def navigate_to_transactions(self) -> None:
        _pw_navigate_to_transactions(self.page)

    def exit_supplier(self) -> None:
        _pw_exit_supplier(self.page)

    def existing_references(self, supplier_code: str) -> dict[str, set[str]]:
        from core.pipeline import _read_existing_references
        return _read_existing_references(self.page, supplier_code)

    def create_invoice_chunk(
        self, supplier_code: str, currency: str, chunk_records: list[dict], reference: str
    ) -> ChunkResult:
        from core.pipeline import _voucher_int

        page = self.page
        vouchers_list = [r["voucher"] for r in chunk_records]
        nums = [_voucher_int(r["voucher"]) for r in chunk_records if _voucher_int(r["voucher"])]
        vfrom = str(min(nums)) if nums else None
        vto = str(max(nums)) if nums else None
        total = sum(float(r.get("product_cost") or 0) for r in chunk_records)
        all_indices = [r["row_index"] for r in chunk_records]

        page.locator("#creditorview").get_by_role("button", name="INSERT").click()
        create_bulk_transaction(page, total, currency, reference)
        try:
            confirm_bulk_transaction(page)
        except ReferenceExistsError:
            log.info("    [backend] Chunk %s: 1038 Reference Exists — ya guardado", reference)
            try:
                abort_transaction(page)
            except Exception:
                pass
            return ChunkResult(ok_indices=all_indices, skipped_indices=[], reference=reference,
                               already_existed=True)

        try:
            result = add_vouchers_via_search(page, vouchers_list, vfrom, vto, select_all=True)
            loaded_set = {str(v).replace(",", "").strip() for v in result["loaded"]}
            loaded_recs = [r for r in chunk_records
                           if str(r["voucher"]).replace(",", "").strip() in loaded_set]
            loaded_idx = [r["row_index"] for r in loaded_recs]
            notfound_idx = [r["row_index"] for r in chunk_records if r["row_index"] not in set(loaded_idx)]

            if not loaded_recs:
                abort_transaction(page)
                return ChunkResult(ok_indices=[], skipped_indices=all_indices, reference=reference)

            expected_loaded = sum(float(r.get("product_cost") or 0) for r in loaded_recs)
            save_invoice(page, tolerance=invoice_tolerance(len(loaded_recs)), expected_override=expected_loaded)
            return ChunkResult(ok_indices=loaded_idx, skipped_indices=notfound_idx, reference=reference)
        except Exception:
            try:
                abort_transaction(page)
            except Exception:
                pass
            raise

    def read_invoice_summary_by_currency(self, supplier_code: str) -> dict:
        return _pw_read_invoice_summary(self.page, supplier_code)

    def create_cheque(
        self, supplier_code: str, currency: str, reference: str, cheque_total: float,
        due_date: str, payment_type: str, search_until_date: str | None = None,
    ) -> int:
        return _pw_create_cheque(
            self.page, supplier_code, currency, reference, cheque_total, due_date,
            payment_type, search_until_date,
        )

    def recover(self, stats=None) -> None:
        from config.urls import spa_url
        from modules.login import ensure_logged_in

        page = self.page
        try:
            abort_transaction(page)
        except Exception:
            pass
        try:
            _pw_exit_supplier(page)
        except Exception:
            pass
        try:
            page.goto(spa_url("creditor"))
            page.reload(wait_until="networkidle")
            page.wait_for_load_state("networkidle", timeout=15000)
            ensure_logged_in(page, stats)
        except Exception:
            pass


class ApiBackend:
    """Envuelve api_client/ (ver DECISIONS.md/TASKS.md T018). Sin estado de navegación
    (no hay 'página actual'): navigate_to_transactions/exit_supplier son no-ops, e
    insert_disabled() refleja el resultado del último open_supplier()."""

    def __init__(self, session):
        self.session = session
        self._last_deleted = False

    def open_supplier(self, code: str) -> bool:
        from api_client import suppliers
        self._last_deleted = suppliers.is_deleted(self.session, code)
        return self._last_deleted

    def insert_disabled(self) -> bool:
        return self._last_deleted

    def reactivate_creditor(self, code: str) -> bool:
        # Sin endpoint de escritura confirmado para destildar el flag DELETED (ver
        # docstring del módulo y el plan, sección "Qué queda fuera de alcance") —
        # fail-closed: nunca devuelve True sin haberlo logrado de verdad.
        log.warning("    [ApiBackend] reactivate_creditor(%s): sin endpoint de escritura "
                    "confirmado — requiere reactivación manual en TourplanNX", code)
        return False

    def navigate_to_transactions(self) -> None:
        pass

    def exit_supplier(self) -> None:
        pass

    def existing_references(self, supplier_code: str) -> dict[str, set[str]]:
        from api_client import transactions
        return transactions.existing_invoice_references(self.session, supplier_code)

    def create_invoice_chunk(
        self, supplier_code: str, currency: str, chunk_records: list[dict], reference: str
    ) -> ChunkResult:
        from api_client import invoices, vouchers
        from api_client.exceptions import InvoiceReferenceExistsError
        from core.pipeline import _voucher_int

        all_indices = [r["row_index"] for r in chunk_records]
        nums = [_voucher_int(r["voucher"]) for r in chunk_records if _voucher_int(r["voucher"])]
        if not nums:
            return ChunkResult(ok_indices=[], skipped_indices=all_indices, reference=reference)

        resolved = vouchers.get_voucher_details(
            self.session, supplier_code, min(nums), max(nums), currency=currency)
        resolved_by_num = {str(v["ServiceLineId"]): v for v in resolved}

        matched: list[tuple[dict, dict]] = []
        notfound_idx: list[int] = []
        for r in chunk_records:
            v = resolved_by_num.get(str(_voucher_int(r["voucher"])))
            if v is None:
                notfound_idx.append(r["row_index"])
            elif vouchers.is_invoiced(v):
                log.warning("    [backend] Voucher %s ya facturado en TourplanNX — no se vuelve a cargar",
                            v["ServiceLineId"])
                notfound_idx.append(r["row_index"])
            else:
                matched.append((r, v))

        if not matched:
            return ChunkResult(ok_indices=[], skipped_indices=all_indices, reference=reference)

        try:
            invoices.create_invoice(self.session, [v for _, v in matched], reference)
        except InvoiceReferenceExistsError:
            log.info("    [backend] Chunk %s: Reference Exists — ya guardado", reference)
            return ChunkResult(ok_indices=all_indices, skipped_indices=[], reference=reference,
                               already_existed=True)

        ok_idx = [r["row_index"] for r, _ in matched]
        return ChunkResult(ok_indices=ok_idx, skipped_indices=notfound_idx, reference=reference)

    def read_invoice_summary_by_currency(self, supplier_code: str) -> dict:
        from api_client import transactions

        lines = transactions.list_accounting_transactions(self.session, supplier_code)
        paid_refs = transactions.paid_invoice_references(self.session, supplier_code)
        by_currency: dict[str, dict] = {}
        for line in lines:
            if line.get("TransactionType") != "Invoice":
                continue
            ref = line.get("TransactionReference") or ""
            if not ref.startswith("INV") or supplier_code not in ref or ref in paid_refs:
                continue
            cur = line.get("TransactionCurrency")
            entry = by_currency.setdefault(cur, {"total": 0.0, "dates": []})
            entry["total"] += line.get("TransactionAmount", 0.0)
            date = line.get("TransactionDate")
            if date:
                entry["dates"].append(date)

        result: dict[str, dict] = {}
        for cur, data in by_currency.items():
            if not data["dates"]:
                continue
            # Fechas ISO (formato de la API, no 'DD/Mon/YYYY' del DOM) — self-consistente
            # dentro de ApiBackend.create_cheque, que también trabaja en ISO.
            dates_sorted = sorted(data["dates"])
            result[cur] = {
                "date": dates_sorted[0],
                "search_until": None,
                "total": round(data["total"], 2),
            }
        return result

    def create_cheque(
        self, supplier_code: str, currency: str, reference: str, cheque_total: float,
        due_date: str, payment_type: str, search_until_date: str | None = None,
    ) -> int:
        from api_client import cheques
        return cheques.create_cheque(
            self.session, supplier_code, currency, reference, cheque_total, due_date, payment_type)

    def recover(self, stats=None) -> None:
        pass


class HybridBackend:
    """Playwright para TODO lo de sesión/DOM (open_supplier/navigate_to_transactions/
    insert_disabled/reactivate_creditor/exit_supplier/recover/.page — process_row, el
    camino de 1 solo voucher, solo sabe hablar con `.page`) + ApiBackend SOLO para
    create_invoice_chunk/existing_references de los proveedores en `invoice_allowlist`,
    y SOLO para create_cheque/read_invoice_summary_by_currency de los proveedores en
    `cheque_allowlist` (gate separado y más angosto a propósito — ver T015 en
    TASKS.md: cheques descuadrados es el incidente más caro del proyecto).

    Un proveedor fuera de ambos allowlists se comporta IDÉNTICO a PlaywrightBackend
    liso. Riesgo #1 (branch de cuenta contable) sigue sin resolución automática
    general (ver DECISIONS.md) — agregar un proveedor a invoice_allowlist sin haber
    confirmado antes que su branch resuelve limpio hará que ese proveedor falle con
    InvalidAccountError en vez de cargarse."""

    def __init__(self, playwright_backend: "PlaywrightBackend", api_backend: "ApiBackend",
                 invoice_allowlist: set[str] | None = None,
                 cheque_allowlist: set[str] | None = None):
        self.pw = playwright_backend
        self.api = api_backend
        self.invoice_allowlist = invoice_allowlist or set()
        self.cheque_allowlist = cheque_allowlist or set()

    @property
    def page(self):
        return self.pw.page

    def _uses_api_for_invoice(self, supplier_code: str) -> bool:
        return supplier_code.strip().upper() in self.invoice_allowlist

    def _uses_api_for_cheque(self, supplier_code: str) -> bool:
        return supplier_code.strip().upper() in self.cheque_allowlist

    def open_supplier(self, code: str) -> bool:
        return self.pw.open_supplier(code)

    def insert_disabled(self) -> bool:
        return self.pw.insert_disabled()

    def reactivate_creditor(self, code: str) -> bool:
        return self.pw.reactivate_creditor(code)

    def navigate_to_transactions(self) -> None:
        self.pw.navigate_to_transactions()

    def exit_supplier(self) -> None:
        self.pw.exit_supplier()

    def recover(self, stats=None) -> None:
        self.pw.recover(stats)

    def existing_references(self, supplier_code: str) -> dict[str, set[str]]:
        if self._uses_api_for_invoice(supplier_code):
            return self.api.existing_references(supplier_code)
        return self.pw.existing_references(supplier_code)

    def create_invoice_chunk(
        self, supplier_code: str, currency: str, chunk_records: list[dict], reference: str
    ) -> ChunkResult:
        if self._uses_api_for_invoice(supplier_code):
            return self.api.create_invoice_chunk(supplier_code, currency, chunk_records, reference)
        return self.pw.create_invoice_chunk(supplier_code, currency, chunk_records, reference)

    def read_invoice_summary_by_currency(self, supplier_code: str) -> dict:
        if self._uses_api_for_cheque(supplier_code):
            return self.api.read_invoice_summary_by_currency(supplier_code)
        return self.pw.read_invoice_summary_by_currency(supplier_code)

    def create_cheque(
        self, supplier_code: str, currency: str, reference: str, cheque_total: float,
        due_date: str, payment_type: str, search_until_date: str | None = None,
    ) -> int:
        if self._uses_api_for_cheque(supplier_code):
            return self.api.create_cheque(supplier_code, currency, reference, cheque_total,
                                          due_date, payment_type, search_until_date)
        return self.pw.create_cheque(supplier_code, currency, reference, cheque_total,
                                     due_date, payment_type, search_until_date)


def get_backend(mode: str, *, page=None, session=None,
                invoice_allowlist: set[str] | None = None,
                cheque_allowlist: set[str] | None = None) -> ExecutionBackend:
    """Factory: el caller ya tiene construido el recurso correspondiente (page de
    Playwright y/o ApiSession). Lee lo mínimo de config/settings.py indirectamente —
    las allowlists las recibe el caller como parámetro, no las importa acá, para no
    atar este módulo a nombres concretos de config.settings (run_pipeline en
    core/pipeline.py es quien los lee)."""
    if mode == "playwright":
        if page is None:
            raise ValueError("PlaywrightBackend requiere 'page'")
        return PlaywrightBackend(page)
    if mode == "api":
        if page is None:
            raise ValueError("HybridBackend requiere 'page' (Playwright sigue manejando sesión/DOM)")
        if session is None:
            raise ValueError("HybridBackend requiere 'session' (ApiSession)")
        return HybridBackend(PlaywrightBackend(page), ApiBackend(session),
                             invoice_allowlist=invoice_allowlist, cheque_allowlist=cheque_allowlist)
    raise ValueError(f"EXECUTION_BACKEND desconocido: {mode!r}")
