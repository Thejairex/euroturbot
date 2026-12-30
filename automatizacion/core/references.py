"""REFERENCE de facturas y cheques en TourplanNX (máximo 20 caracteres).

`INV{marca}{fila}{proveedor}`: la marca son 2 letras que salen del nombre del Excel,
para que la misma fila de dos archivos no comparta referencia. Las referencias cargadas
antes (sin marca) tienen un dígito después de INV, así que tampoco coinciden.
"""
import hashlib


def _file_tag(filename: str | None) -> str:
    if not filename:
        return ""
    n = int.from_bytes(hashlib.sha1(filename.encode("utf-8")).digest()[:4], "big") % 676
    return chr(65 + n // 26) + chr(65 + n % 26)


def invoice_reference(filename: str | None, row_index: int, supplier_code: str) -> str:
    return f"INV{_file_tag(filename)}{row_index}{supplier_code}"


def cheque_reference(prefix: str, filename: str | None, row_index: int, supplier_code: str) -> str:
    return f"{prefix}{_file_tag(filename)}{row_index}{supplier_code}"
