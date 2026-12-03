"""Wrapper de solo lectura sobre Supplier.svc/json/GetSuppliers.

Reemplaza la lupa de Creditor + la detección de texto "DELETED" en el DOM
(ver modules/creditor_search.py) por una sola llamada JSON. Confirmado en
vivo (2026-12-03): el registro trae "Deleted": bool en el nivel superior.
"""
from .auth import ApiSession
from .exceptions import SupplierNotFoundError

_INFO_TYPES = [
    "PhoneBookEntries", "ExternalMapping", "Currencies", "AmenityLinks", "FYIs",
    "PolicyDetails", "ReplicatedLocations", "IncludePickups",
    "CurrentPeriodBalances", "AllPeriodBalances", "VirtualCreditCards",
]


def get_supplier(session: ApiSession, code: str) -> dict:
    """Devuelve el registro completo del proveedor. Lanza SupplierNotFoundError
    si el código no existe (equivalente a que la lupa del DOM no devuelva filas)."""
    body = session.post("Supplier.svc/json/GetSuppliers", {
        "request": {
            "Codes": [code],
            "SearchParams": {"IncludeDeleted": True},
            "InfoTypes": _INFO_TYPES,
        }
    })
    suppliers = body.get("Suppliers") or []
    for s in suppliers:
        if s.get("Code") == code:
            return s
    raise SupplierNotFoundError(f"Proveedor {code!r} no encontrado vía API")


def is_deleted(session: ApiSession, code: str) -> bool:
    return bool(get_supplier(session, code).get("Deleted"))
