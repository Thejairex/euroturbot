"""Wrapper de solo lectura sobre Accounting.svc/json/GetAccountingTransactions.

Mismo endpoint que ya usa core/pipeline.py:_read_existing_references() vía
page.evaluate(fetch(...)) — acá se vuelve a implementar sobre un cliente HTTP
puro, lo que permite levantar la limitación que mantiene READ_EXISTING_REFS
apagado: la causa documentada en config/settings.py es que el JSON.parse
DENTRO del browser cuelga con historiales enormes (ej. 1ING01), no que la
consulta en sí sea inviable. Un json.loads de Python (implementado en C) no
tiene ese problema.
"""
import datetime

from .auth import ApiSession

DEFAULT_DATE_FROM = "2019-10-01T00:00:00"


def list_accounting_transactions(
    session: ApiSession,
    supplier_code: str,
    date_from: str = DEFAULT_DATE_FROM,
    timeout: int = 90,
) -> list[dict]:
    """Devuelve AccountingTransactionLines crudo para el proveedor (ya viene
    filtrado por `Code` del lado servidor — a diferencia de
    GetCreditorVoucherDetails, acá sí se confirmó que el filtro por proveedor
    funciona, porque el endpoint recibe `Code` como parámetro directo del
    request, no un filtro de búsqueda separado)."""
    body = session.post("Accounting.svc/json/GetAccountingTransactions", {
        "request": {
            "Code": supplier_code,
            "Ledger": "AccountsPayable",
            "InCurrency": None,
            "Branch": None,
            "OrderBy": "TranDate",
            "ShowTrans": "All",
            "DateFrom": date_from,
        }
    }, timeout=timeout)
    return body.get("AccountingTransactionLines") or []


def existing_invoice_references(session: ApiSession, supplier_code: str) -> dict[str, set[str]]:
    """{reference: {voucher_str, ...}} de las invoices (INV*) ya cargadas para el
    proveedor. Equivalente a core/pipeline.py:_read_existing_references(), para
    deduplicar antes de crear una invoice nueva."""
    lines = list_accounting_transactions(session, supplier_code)
    result: dict[str, set[str]] = {}
    for line in lines:
        ref = line.get("TransactionReference")
        if not ref or not str(ref).startswith("INV"):
            continue
        vno = line.get("VoucherNo") or line.get("VoucherNumber") or line.get("Voucher") or line.get("VoucherRef") or ""
        vstr = str(vno).replace(",", "").strip()
        if vstr and vstr not in ("0", "null", "undefined"):
            result.setdefault(ref, set()).add(vstr)
        else:
            result.setdefault(ref, set())
    return result


def paid_invoice_references(session: ApiSession, supplier_code: str) -> set[str]:
    """Referencias de invoice (INV*) que YA tienen un pago aplicado: una línea de
    tipo Cheque (u otro TransactionType de pago) cuyo RelatedReference apunta a
    esa invoice. Mismo patrón que el filtro ya implementado en
    checks/cheque_creator.py vía la columna td.tpcol-relatedreference del DOM —
    ver DECISIONS.md, riesgo #2 cerrado."""
    lines = list_accounting_transactions(session, supplier_code)
    return {
        line.get("RelatedReference")
        for line in lines
        if line.get("TransactionType") != "Invoice" and line.get("RelatedReference")
    }
