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

# Branch/Department por defecto que GetCreditorVoucherDetails devuelve para una
# porcion grande de vouchers reales (confirmado en vivo, 2026-12-04) es invalido
# ("ER" no esta registrado para ninguna cuenta probada). resolve_branch_from_history()
# es la unica red de reintento: usa el historial del PROPIO proveedor (GetSuppliers
# Balances) en vez de inventar una regla global — ver DECISIONS.md "Riesgo #1,
# heuristica de branch por historial".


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


def resolve_branch_from_history(
    session: ApiSession, supplier_code: str, department: str, account: str
) -> str | None:
    """Alternativa cuando el branch que trae GetCreditorVoucherDetails no es
    válido (ver is_valid()): busca en GetSuppliers().Balances del proveedor
    todos los Branch distintos con los que tiene historial de facturas. Si hay
    EXACTAMENTE uno y es una combinación (branch, department) real para
    `account`, lo devuelve — es evidencia específica de ESE proveedor, no una
    regla general. Si hay cero (proveedor sin historial) o más de uno (branch
    ambiguo), devuelve None — fail-closed, nunca inventa un branch sin señal.

    Validado en vivo (2026-12-04) sobre 120 proveedores reales de producción:
    49/120 (41%) tenían exactamente un branch distinto en su historial, y en
    los 49 casos esa combinación resultó válida para la cuenta 511201 (0 falsos
    positivos) — pero es evidencia histórica de una muestra, no una garantía
    matemática; por eso sigue habiendo un InvalidAccountError real para el
    resto (ambiguos o sin historial)."""
    from . import suppliers

    try:
        supplier = suppliers.get_supplier(session, supplier_code)
    except Exception:
        return None
    balances = supplier.get("Balances") or []
    branches = {
        b["Key"]["Branch"] for b in balances
        if b.get("Key", {}).get("Branch")
    }
    if len(branches) != 1:
        return None
    branch = next(iter(branches))
    valid_combos = {(b["Branch"], b["Department"]) for b in find_branches(session, account)}
    return branch if (branch, department) in valid_combos else None
