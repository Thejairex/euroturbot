"""Wrapper de escritura sobre Accounting.svc/json/CreateAPInvoice.

Reemplaza todo el flujo "Insert Invoice" del DOM (INSERT, lupa Select
Vouchers, carga de Invoice Line por voucher, SAVE) por una sola llamada:
los vouchers ya vienen resueltos por api_client/vouchers.py
(GetCreditorVoucherDetails), así que acá solo hace falta armar el payload
y comitear.

FAIL-CLOSED EN 2 CAPAS, NINGUNA DELEGADA AL SERVIDOR (ver DECISIONS.md,
"Cuenta contable inválida..." y "el dry-run SÍ detecta 1038..."):

1. Cuenta contable: validate_accounts() chequea CADA DefaultDebitAccount
   contra FindGeneralLedgerAccounts (api_client/gl_accounts.py) ANTES de
   construir el payload. CreateAPInvoice NUNCA rechaza una cuenta inválida
   — la sustituye en silencio por la cuenta placeholder "999999" y comitea
   igual, con WarningCodes:[] vacío (confirmado en vivo, tanto en dry-run
   como en commit real).
2. Reference: create_invoice() SIEMPRE hace un dry-run (SaveChanges:false)
   primero e inspecciona WarningCodes antes de intentar el commit real.
   Confirmado en vivo: una colisión REAL de (Code, Reference) para el MISMO
   proveedor sí aparece en el dry-run como WarningCodes:["ReferenceExists"]
   (TransactionId negativo, como cualquier dry-run) — la conclusión previa
   de que "el dry-run no valida nada de negocio" se basó en un test cruzado
   entre proveedores que nunca iba a colisionar (la unicidad es por
   (Code, Reference), no global). Por eso NUNCA se intenta el commit real
   si el dry-run ya marcó un WarningCode — ni siquiera uno no reconocido.

Gotchas de serialización confirmados en vivo (ver DECISIONS.md) y ya
resueltos acá:
  - BookingId/ServiceLineId vienen como float en GetCreditorVoucherDetails;
    CreateAPInvoice los rechaza si no se envían como integer puro.
  - El nombre real es WithheldAmountValue/WithheldAmountTaxValue — NO
    WithHeldAmount/WithHeldTax, que son los nombres que usa el voucher.
  - ActionList es obligatorio; omitirlo da un error genérico y confuso
    ("Incomplete withheld values, unable to convert") que no apunta al
    campo real faltante.
  - Reference tiene un límite duro de 20 caracteres.
"""
import datetime

from . import gl_accounts
from .auth import ApiSession
from .exceptions import ApiUnmappedResponseError, InvalidAccountError, InvoiceReferenceExistsError
from utils.logger import log

MAX_REFERENCE_LENGTH = 20


def build_line(voucher: dict) -> dict:
    """Arma una Line de CreateAPInvoice a partir de un VoucherDetails de
    GetCreditorVoucherDetails (ver api_client/vouchers.py)."""
    return {
        "Description1": (voucher.get("BookingName") or "")[:50],
        "Description2": "", "Description3": "", "Description4": "",
        "ServiceLineId": int(voucher["ServiceLineId"]),
        "Quantity1": 1, "Quantity2": 1, "UnitPrice": 0,
        "Value": round(voucher["Cost"], 2),
        "TaxValue": round(voucher["CostTax"], 2),
        "WithheldAmountValue": 0,
        "WithheldAmountTaxValue": 0,
        "Currency": voucher["CostCurrency"],
        "DebitAccount": dict(voucher["DefaultDebitAccount"]),
        "ServiceDate": voucher["ServiceDate"],
        "TicketNumber": 0,
        "VoucherStatus": voucher.get("VoucherStatus", "NotPrinted"),
        "ActionList": {"ActionCode": "InvoiceOnly", "Description1": "", "Description2": ""},
        "closeVoucher": True,
        "openVoucher": False,
        "BookingId": int(voucher["BookingId"]),
        "VoucherClosed": True,
        "TransactionLineId": -1,
    }


def build_invoice_payload(
    vouchers_chunk: list[dict],
    reference: str,
    transaction_date: str,
    due_date: str,
    save_changes: bool,
) -> dict:
    """vouchers_chunk: VoucherDetails del MISMO proveedor y la MISMA moneda
    (ver core/pipeline.py:chunk_records_for_invoice) — una invoice por
    chunk, una Line por voucher."""
    first = vouchers_chunk[0]
    return {
        "request": {
            "Invoice": {
                "Code": first["SupplierCode"],
                "Currency": first["CostCurrency"],
                "DueDate": due_date,
                "Ledger": "AccountsPayable",
                "Lines": [build_line(v) for v in vouchers_chunk],
                "Reference": reference,
                "SubCode": "",
                "TaxMode": "TaxInclusive",
                "TransactionDate": transaction_date,
                "TransactionId": -1,
            },
            "BuilderType": "General",
            "HeaderDetails": {"Account": {"Account": None, "Branch": None, "Department": None}},
            "SaveChanges": save_changes,
            "StopOnWarnings": True,
        }
    }


def validate_accounts(session: ApiSession, vouchers_chunk: list[dict]) -> None:
    """Valida el DefaultDebitAccount de CADA voucher del chunk contra
    FindGeneralLedgerAccounts antes de construir el payload. Es la red de
    seguridad real para una cuenta inválida — ver docstring del módulo.

    Si el branch que trae el voucher es inválido, intenta UNA alternativa antes
    de rendirse: gl_accounts.resolve_branch_from_history() mira el historial
    propio del proveedor (GetSuppliers().Balances) y, si encuentra un único
    branch histórico y es válido para esa cuenta, lo adopta (mutando
    acct["Branch"] in-place, ANTES de que build_line() arme el payload) — ver
    DECISIONS.md "Riesgo #1, heurística de branch por historial" para la
    validación en vivo (120 proveedores, 49 con señal limpia, 0 falsos
    positivos). Si no hay señal limpia (sin historial o branch ambiguo), sigue
    fail-closed como antes.

    Raises:
        InvalidAccountError: el branch original es inválido y no hay una
            alternativa histórica limpia para resolverlo.
    """
    resolved_cache: dict[str, str | None] = {}
    for v in vouchers_chunk:
        acct = v["DefaultDebitAccount"]
        branch, department, account = acct.get("Branch"), acct.get("Department"), acct.get("Account")
        if gl_accounts.is_valid(session, branch, department, account):
            continue

        supplier_code = v.get("SupplierCode")
        if supplier_code not in resolved_cache:
            resolved_cache[supplier_code] = gl_accounts.resolve_branch_from_history(
                session, supplier_code, department, account
            )
        resolved_branch = resolved_cache[supplier_code]

        if resolved_branch is not None:
            log.warning(
                "  [api_client] Branch %r inválido para cuenta %s/%s (proveedor %s, voucher %s) — "
                "resuelto a %r vía historial propio del proveedor (único branch, validado)",
                branch, department, account, supplier_code, v.get("ServiceLineId"), resolved_branch,
            )
            acct["Branch"] = resolved_branch
            continue

        raise InvalidAccountError(
            f"Cuenta contable inválida para voucher {v.get('ServiceLineId')} "
            f"(proveedor {v.get('SupplierCode')}): {acct!r} no está registrada en el plan de cuentas "
            f"y el proveedor no tiene un branch histórico único para resolverlo automáticamente",
            voucher=str(v.get("ServiceLineId")),
            account=f"{branch}/{department}/{account}",
        )


def create_invoice(
    session: ApiSession,
    vouchers_chunk: list[dict],
    reference: str,
    transaction_date: str | None = None,
    due_date: str | None = None,
) -> dict:
    """Crea una invoice real a partir de un chunk de vouchers del mismo
    proveedor y moneda. Ver docstring del módulo para las 2 capas fail-closed.

    Raises:
        InvalidAccountError: alguna cuenta del chunk no está registrada.
        InvoiceReferenceExistsError: 1038 — la Reference ya existe para
            este proveedor (detectado en el dry-run, antes de comitear).
        ApiUnmappedResponseError: cualquier WarningCode no reconocido en el
            dry-run, o una respuesta de commit cuya cuenta no coincide con
            la pedida (señal de una sustitución silenciosa no prevista por
            la validación previa — nunca se asume éxito sin chequear esto).

    Returns:
        El dict "Invoice" de la respuesta del commit real (SaveChanges:true).
    """
    if not vouchers_chunk:
        raise ValueError("vouchers_chunk vacío")
    if len(reference) > MAX_REFERENCE_LENGTH:
        raise ValueError(
            f"Reference {reference!r} ({len(reference)} caracteres) excede el límite "
            f"de {MAX_REFERENCE_LENGTH} caracteres de TourplanNX"
        )

    validate_accounts(session, vouchers_chunk)

    today = datetime.date.today().isoformat() + "T00:00:00"
    transaction_date = transaction_date or today
    due_date = due_date or today

    dry_payload = build_invoice_payload(vouchers_chunk, reference, transaction_date, due_date, save_changes=False)
    dry_body = session.post("Accounting.svc/json/CreateAPInvoice", dry_payload)
    warnings = (dry_body.get("Invoice") or {}).get("WarningCodes") or []
    for code in warnings:
        if code == "ReferenceExists":
            raise InvoiceReferenceExistsError(
                f"1038 Reference Exists: la referencia {reference!r} ya existe para este proveedor "
                f"(detectado en dry-run, sin comitear)"
            )
        raise ApiUnmappedResponseError(
            f"CreateAPInvoice (dry-run) devolvió un WarningCode no reconocido: {code!r} — "
            f"fail-closed, no se intenta el commit real"
        )

    commit_payload = build_invoice_payload(vouchers_chunk, reference, transaction_date, due_date, save_changes=True)
    body = session.post("Accounting.svc/json/CreateAPInvoice", commit_payload)
    invoice = body.get("Invoice") or {}

    # Defensa en profundidad: si pese a validate_accounts() el servidor
    # devolvió una cuenta distinta a la pedida en alguna línea, no asumir
    # éxito silenciosamente (ver DECISIONS.md: la sustitución a "999999" no
    # deja ningún WarningCode ni excepción).
    for expected, actual_line in zip(vouchers_chunk, invoice.get("Lines") or []):
        expected_acct = expected["DefaultDebitAccount"]
        actual_acct = actual_line.get("DebitAccount") or {}
        if actual_acct.get("Account") != expected_acct.get("Account"):
            raise ApiUnmappedResponseError(
                f"CreateAPInvoice devolvió una cuenta distinta a la pedida para el voucher "
                f"{expected.get('ServiceLineId')}: pedido={expected_acct!r} devuelto={actual_acct!r} "
                f"— la invoice ya quedó comiteada, requiere revisión manual en TourplanNX"
            )

    return invoice
