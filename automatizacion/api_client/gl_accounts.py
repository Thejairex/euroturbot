"""Wrapper de solo lectura sobre Accounting.svc/json/FindGeneralLedgerAccounts.

Valida que una cuenta contable (Branch, Department, Account) resuelta por
GetCreditorVoucherDetails (DefaultDebitAccount) sea una combinación
realmente registrada en el plan de cuentas, ANTES de enviarla a
CreateAPInvoice — ver DECISIONS.md "Cuenta contable inválida...". Confirmado
en vivo (2026-12-03) que ni el commit real ni el dry-run de CreateAPInvoice
rechazan una cuenta inválida: la sustituyen en silencio por la cuenta
placeholder "999999" ("CUENTA POZO (CONTROLAR PERIODICAMENTE)" — una cuenta
real y registrada, no un valor arbitrario) y devuelven WarningCodes:[] vacío
en ambos casos. api_client/invoices.py llama is_valid() ANTES de cada
commit y trata cualquier cuenta sin candidato válido como fail-closed de
entrada — es la única red de seguridad real, el servidor no ofrece ninguna.

Forma del request confirmada en vivo: {"request": {"Account": "<código,
máx 6 caracteres>"}} es el ÚNICO filtro que funciona — anidarlo bajo
AccountReference, o mandar el request vacío, NO filtra nada (devuelve TODO
el plan de cuentas). Una cuenta inexistente devuelve {"Accounts": []} (no
es un error HTTP); un código de más de 6 caracteres sí es un HTTP 500 de
validación ("exceeds maximum length of 6 characters").
"""
from .auth import ApiSession

PLACEHOLDER_ACCOUNT = "999999"


def find_branches(session: ApiSession, account: str) -> list[dict]:
    """Devuelve [{"Branch", "Department", "Account"}, ...] — todas las
    combinaciones (Branch, Department) realmente registradas para `account`
    en el plan de cuentas. Lista vacía si la cuenta no existe en absoluto."""
    body = session.post("Accounting.svc/json/FindGeneralLedgerAccounts", {
        "request": {"Account": account}
    })
    return [a["AccountReference"] for a in (body.get("Accounts") or [])]


def is_valid(session: ApiSession, branch: str, department: str, account: str) -> bool:
    """True si (branch, department, account) es una combinación realmente
    registrada en el plan de cuentas.

    Nunca valida la cuenta placeholder PLACEHOLDER_ACCOUNT como válida por sí
    misma: si el caller llega a pedir validar esa cuenta, algo más arriba ya
    resolvió mal el DefaultDebitAccount — se trata como inválido de entrada,
    no como un caso legítimo."""
    if account == PLACEHOLDER_ACCOUNT:
        return False
    branches = find_branches(session, account)
    return any(
        b.get("Branch") == branch and b.get("Department") == department
        for b in branches
    )
