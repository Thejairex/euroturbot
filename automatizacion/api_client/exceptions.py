"""Excepciones del backend API.

Reusa la taxonomía existente del pipeline DOM (core/exceptions.py,
modules/transaction_creator.py, checks/cheque_creator.py) para que
core/pipeline.py y checks/cheque_pipeline.py sigan manejando los mismos
`except` sin importar qué backend lanzó el error — ver plan de migración
(C:\\Users\\User\\.claude\\plans\\familiarizate-con-el-proyecto-typed-reddy.md).

Solo se agregan acá las clases genuinamente nuevas, propias de hablar HTTP
en vez de DOM (no tienen equivalente en el pipeline Playwright).
"""
from core.exceptions import LoginError, SupplierNotFoundError
from modules.transaction_creator import (
    InvalidAccountError,
    VoucherSearchTimeout,
    ReferenceExistsError as InvoiceReferenceExistsError,
    InvoiceSaveError,
    InvoiceMismatchError,
)
from checks.cheque_creator import (
    ReferenceExistsError as ChequeReferenceExistsError,
    ChequeTotalMismatchError,
)


class ApiHttpError(Exception):
    """La respuesta HTTP no fue 200, o el cuerpo no se pudo interpretar como JSON."""

    def __init__(self, message: str, status: int | None = None, body: str | None = None):
        super().__init__(message)
        self.status = status
        self.body = body


class ApiUnmappedResponseError(Exception):
    """La API devolvió algo que no matchea ninguna forma conocida (WarningCodes no
    mapeados, campo esperado ausente, etc.). Fail-closed: nunca asumir éxito ante
    una respuesta que no se entiende — ver plan, "Riesgos adicionales" #6."""


class MaxSessionsExceededError(Exception):
    """LoginResult == 'MaxUsersExceeded': la cuenta ya tiene el máximo de sesiones
    concurrentes para PPROVEEDORES (confirmado ~4 en vivo, 2026-12-03 — ver
    DECISIONS.md "Riesgo #4 cerrado"). Es una condición reintentable/alertable, no
    un crash: el caller debe hacer backoff, nunca reintentar pasando OldLoginId
    (eso mata la sesión referenciada incluso si el login nuevo también falla)."""


__all__ = [
    "LoginError",
    "SupplierNotFoundError",
    "InvalidAccountError",
    "VoucherSearchTimeout",
    "InvoiceReferenceExistsError",
    "InvoiceSaveError",
    "InvoiceMismatchError",
    "ChequeReferenceExistsError",
    "ChequeTotalMismatchError",
    "ApiHttpError",
    "ApiUnmappedResponseError",
    "MaxSessionsExceededError",
]
