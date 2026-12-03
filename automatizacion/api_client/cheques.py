"""Wrapper de escritura sobre Accounting.svc/json/GetAPChequeHeaderDetails y
Accounting.svc/json/CreateAPCheque.

Reemplaza TODO el diálogo "Select Invoice Lines" del DOM (lupa, SEARCH,
SELECT ALL) — ver DECISIONS.md, riesgo #2 cerrado: con un `ChequeTotal` que
coincide con un saldo pendiente real, GetAPChequeHeaderDetails devuelve
`Cheque.Lines[]` con las líneas de invoice pendientes directamente
(InvoiceTransactionId/InvoiceLineNumber/InvoiceTotalDue), sin necesitar
reconstruir nada a mano desde GetAccountingTransactions.

VALIDACIÓN CLIENT-SIDE OBLIGATORIA DEL TOTAL (ver DECISIONS.md, "Cheque
total mismatch — se decidió NO probarlo con un commit real"): ni el dry-run
(SaveChanges:false) ni el payload real de CreateAPCheque tienen ninguna
señal de descuadre — confirmado en vivo que un dry-run con un ChequeTotal
deliberadamente mal calculado devuelve igual `ChequeTotal:0.0, Lines:null,
WarningCodes:[]`, y el payload real no tiene ningún campo `StopOnWarnings`
(a diferencia de CreateAPInvoice). Es exactamente el mecanismo que causó el
incidente T015 (355 cheques reales con descuadre, ~USD 460M + ARS 2.300M
agregados — ver TASKS.md). Por eso create_cheque() SIEMPRE calcula el total
real a partir de las líneas que devuelve GetAPChequeHeaderDetails (sumando
InvoiceTotalDue) y lo compara contra `cheque_total` (el total que el caller
espera pagar) ANTES de llamar CreateAPCheque — nunca delega esa validación
al servidor, y nunca confirma un descuadre "igual" como hacía el DOM antes
del fix de 2026-11-12.
"""
import datetime

from config.settings import CHEQUE_PAYMENT_TYPE

from .auth import ApiSession
from .exceptions import ApiUnmappedResponseError, ChequeTotalMismatchError

MAX_REFERENCE_LENGTH = 20
CHEQUE_TOTAL_TOLERANCE = 0.01


def get_header_lines(
    session: ApiSession,
    supplier_code: str,
    currency: str,
    cheque_total: float,
    reference: str,
    due_date: str,
    payment_type: str = CHEQUE_PAYMENT_TYPE,
    transaction_date: str | None = None,
) -> list[dict]:
    """Líneas de invoice pendientes para este proveedor+moneda, vía
    GetAPChequeHeaderDetails. Requiere que `cheque_total` coincida con el
    saldo pendiente real: con un total que no calza, el servidor puede
    devolver `Lines` vacío o incompleto, no un error explícito (ver
    DECISIONS.md, riesgo #2 cerrado)."""
    today = datetime.date.today().isoformat() + "T00:00:00"
    transaction_date = transaction_date or today
    body = session.post("Accounting.svc/json/GetAPChequeHeaderDetails", {
        "request": {
            "HeaderDetails": {
                "SupplierCode": supplier_code,
                "Currency": currency,
                "ChequeTotal": round(cheque_total, 2),
                "ChequeTypeCode": payment_type,
                "ReferenceNumber": reference,
                "DueDate": due_date,
                "ExchangeRate": {"Divider": 1, "Multiplier": 1},
                "TransactionDate": transaction_date,
            },
            "BuildChequeStructure": True,
            "ShowFullyPaidItems": False,
        }
    })
    cheque = body.get("Cheque") or {}
    return cheque.get("Lines") or []


def build_cheque_lines(header_lines: list[dict]) -> tuple[list[dict], float]:
    """Arma las Lines[] de CreateAPCheque pagando el saldo COMPLETO de cada
    línea devuelta (equivalente a SELECT ALL del DOM — el pipeline siempre
    paga todo lo pendiente encontrado, nunca selección parcial). Devuelve
    (lines, total_calculado) para que el caller valide el total ANTES de
    comitear."""
    lines = []
    total = 0.0
    for line in header_lines:
        paid = round(line["InvoiceTotalDue"], 2)
        lines.append({
            "PaidThisCheque": paid,
            "InvoiceLineNumber": line["InvoiceLineNumber"],
            "InvoiceTransactionId": line["InvoiceTransactionId"],
        })
        total += paid
    return lines, round(total, 2)


def create_cheque(
    session: ApiSession,
    supplier_code: str,
    currency: str,
    reference: str,
    cheque_total: float,
    due_date: str,
    payment_type: str = CHEQUE_PAYMENT_TYPE,
    transaction_date: str | None = None,
) -> int:
    """Crea un cheque real para supplier_code+currency, pagando el saldo
    completo de cada invoice pendiente que devuelva GetAPChequeHeaderDetails
    (equivalente a SELECT ALL en el DOM).

    Fail-closed: calcula el total real de las líneas devueltas y lo compara
    contra `cheque_total` ANTES de llamar CreateAPCheque con
    SaveChanges:true — ver docstring del módulo.

    Raises:
        ChequeTotalMismatchError: el total de las líneas encontradas no
            coincide con `cheque_total` (dentro de CHEQUE_TOTAL_TOLERANCE).
            Verificado ANTES de comitear — nunca se llega a mandar el
            request con SaveChanges:true en este caso.
        ApiUnmappedResponseError: CreateAPCheque devolvió un WarningCode
            pese al chequeo client-side — el cheque puede haber quedado
            guardado igual (el servidor no tiene ningún freno propio aquí),
            así que se trata como fail-closed y requiere revisión manual.

    Returns:
        Cantidad de líneas de invoice aplicadas (0 si no había nada
        pendiente — mismo semantics que found<=0 en el DOM).
    """
    if len(reference) > MAX_REFERENCE_LENGTH:
        raise ValueError(
            f"Reference {reference!r} ({len(reference)} caracteres) excede el límite "
            f"de {MAX_REFERENCE_LENGTH} caracteres de TourplanNX"
        )

    today = datetime.date.today().isoformat() + "T00:00:00"
    transaction_date = transaction_date or today

    header_lines = get_header_lines(
        session, supplier_code, currency, cheque_total, reference,
        due_date, payment_type, transaction_date,
    )
    if not header_lines:
        return 0

    lines, computed_total = build_cheque_lines(header_lines)
    remainder = round(computed_total - round(cheque_total, 2), 2)
    if abs(remainder) > CHEQUE_TOTAL_TOLERANCE:
        raise ChequeTotalMismatchError(
            f"Cheque total mismatch (fail-closed, SIN comitear): esperado={cheque_total:.2f} "
            f"real(suma de {len(lines)} líneas)={computed_total:.2f} remainder={remainder:.2f} "
            f"— {supplier_code}/{currency} ref={reference!r}"
        )

    body = session.post("Accounting.svc/json/CreateAPCheque", {
        "request": {
            "Cheque": {
                "SupplierCode": supplier_code,
                "Reference": reference,
                "ChequeTypeCode": payment_type,
                "TransactionDate": transaction_date,
                "Currency": currency,
                "UserDescriptions": ["", "", ""],
                "ChequeTotal": computed_total,
                "TransactionId": None,
                "ExchangeRate": {"Divider": 1, "Multiplier": 1},
                "Lines": lines,
            },
            "SaveChanges": True,
            "ReturnChequeLines": False,
        }
    })
    cheque = body.get("Cheque") or {}
    warnings = cheque.get("WarningCodes") or []
    if warnings:
        raise ApiUnmappedResponseError(
            f"CreateAPCheque devolvió WarningCodes pese a que el total ya había sido validado "
            f"client-side ({supplier_code}/{currency} ref={reference!r}): {warnings!r} — el cheque "
            f"puede haberse guardado igual, requiere revisión manual en TourplanNX"
        )
    return len(lines)
