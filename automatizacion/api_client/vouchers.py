"""Wrapper de solo lectura sobre Accounting.svc/json/GetCreditorVoucherDetails.

Reemplaza el diálogo "Select Vouchers" (lupa, rango From/To, SEARCH, tildado
fila por fila) por una sola llamada JSON. Soporta rango igual que el chunking
actual (core/pipeline.py:chunk_records_for_invoice).

ADVERTENCIAS confirmadas en vivo (2026-12-03, ver DECISIONS.md "Fase 0..."):

1. El endpoint NO filtra por `RequestSupplier` del lado servidor: un rango
   amplio devuelve vouchers de CUALQUIER proveedor que caiga en ese rango
   numérico (los números de voucher son globales, no por proveedor). Por
   eso get_voucher_details() filtra client-side por SupplierCode — es
   obligatorio, no una optimización.
2. Un rango ancho (observado: 200.000+ partiendo cerca de 1) cuelga el
   request del lado servidor, igual que el VoucherSearchTimeout ya conocido
   del DOM. El caller DEBE seguir usando chunk_records_for_invoice (rangos
   angostos alrededor de vouchers reales) — este wrapper no lo resuelve.
   Confirmado en vivo (2026-12-04, proveedor 1KIN07): incluso un rango mucho
   más angosto (~34.000, dentro de VOUCHER_MAX_GAP) puede escanear 24k+
   vouchers de TODOS los proveedores y tardar >30s — no es un cuelgue, es
   una respuesta lenta pero real. Por eso REQUEST_TIMEOUT acá es mayor al
   default de TourplanNXSession.
3. No se confirmó si `InvoiceCurrency` filtra server-side (en la muestra
   amplia aparecieron registros con CostCurrency distinto al pedido). Por
   eso get_voucher_details() también filtra client-side por CostCurrency
   cuando se pasa `currency`.
"""
import datetime

from .auth import ApiSession

# Más alto que el DEFAULT_TIMEOUT genérico (30s) de TourplanNXSession — ver
# advertencia 2 arriba. Margen sobre los ~33.5s observados en vivo para el caso
# más lento confirmado hasta ahora (1KIN07, rango de 34k, 24k+ vouchers).
REQUEST_TIMEOUT = 60


def get_voucher_range(
    session: ApiSession,
    supplier_code: str,
    voucher_from: int,
    voucher_to: int,
    currency: str | None = None,
    reference: str = "",
    transaction_date: str | None = None,
    due_date: str | None = None,
) -> list[dict]:
    """Todo lo que devuelve el servidor para el rango, de CUALQUIER proveedor."""
    today = datetime.date.today().isoformat() + "T00:00:00"
    transaction_date = transaction_date or today
    due_date = due_date or today

    body = session.post("Accounting.svc/json/GetCreditorVoucherDetails", {
        "request": {
            "RequestSupplier": supplier_code,
            "VoucherNumberFrom": voucher_from,
            "VoucherNumberTo": voucher_to,
            "InvoiceCurrency": currency or "",
            "InvoiceSubCode": "",
            "CurrentInvoiceState": {
                "Reference": reference,
                "TransactionDate": transaction_date,
                "DueDate": due_date,
                "Currency": currency or "",
                "SubCode": "",
                "AccountReference": {"Branch": "", "Department": "", "Account": ""},
                "Lines": [],
                "TransactionLineIdsToDelete": [],
            },
            "IncludeAll": True,
        }
    }, timeout=REQUEST_TIMEOUT)
    return body.get("VoucherDetails") or []


def get_voucher_details(
    session: ApiSession,
    supplier_code: str,
    voucher_from: int,
    voucher_to: int,
    currency: str | None = None,
    reference: str = "",
    transaction_date: str | None = None,
    due_date: str | None = None,
) -> list[dict]:
    """Devuelve la lista de VoucherDetails que realmente pertenecen a
    `supplier_code` (y, si se pasa `currency`, también a esa moneda) dentro
    del rango [voucher_from, voucher_to]."""
    details = get_voucher_range(session, supplier_code, voucher_from, voucher_to, currency,
                                reference, transaction_date, due_date)
    filtered = [v for v in details if v.get("SupplierCode") == supplier_code]
    if currency:
        filtered = [v for v in filtered if v.get("CostCurrency") == currency]
    return filtered


def is_invoiced(voucher: dict) -> bool:
    """La búsqueda (IncludeAll) también devuelve vouchers ya facturados.

    Comprobado en vivo (2026-12-30, 1AGU02): el 4445, facturado, vino con
    InvoicedPrice=44 y el aviso VoucherPreviouslyClosed; el 5665, sin facturar,
    con InvoicedPrice=0 y sin ese aviso."""
    return bool(voucher.get("InvoicedPrice")) or \
        "VoucherPreviouslyClosed" in (voucher.get("Warnings") or [])
