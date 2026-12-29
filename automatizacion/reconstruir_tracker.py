"""Reporte de reconstrucción del tracker a partir de TourplanNX (ver RECONSTRUCCION_TRACKER.md).

Solo lee: consulta GetAccountingTransactions por proveedor y escribe CSV en
outputs/reconstruccion/. No toca ninguna base de datos.

Desde automatizacion/:
    python reconstruir_tracker.py "ruta/Datos 3.xlsx" "ruta/Datos 5.xlsx"
    python reconstruir_tracker.py ... --proveedores 1WAL01,1AGU02   # muestra
    python reconstruir_tracker.py ... --validar outputs/reports/Datos3TK_..csv "Datos 3 TK 105424.xlsx"
    python reconstruir_tracker.py ... --solo-cache                  # sin conectarse

Las respuestas quedan en outputs/reconstruccion/cache/, así que una corrida
cortada sigue donde quedó (borrar la carpeta para volver a consultar todo).

Estados del reporte:
    ok            la factura está en TourplanNX
    pending       no se encontró ninguna factura para ese booking
    revisar       no se puede decidir sin mirar (ver columna motivo)
    sin_consultar no se pudo leer el proveedor
"""
import argparse
import csv
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

import pandas as pd

from api_client import transactions
from api_client.auth import ApiSession
from api_client.exceptions import MaxSessionsExceededError
from config.settings import BASE_DIR
from core.pipeline import get_data_rows, get_sheet_names

OUT_DIR = BASE_DIR / "outputs" / "reconstruccion"
MAX_CONSECUTIVE_ERRORS = 5
LINE_FIELDS = ("TransactionType", "Item", "TransactionAmount", "TransactionCurrency",
               "TransactionReference", "RelatedReference")


def norm_booking(value) -> str:
    """'ERFI9968  ' (Excel) y 'ERFI009968' (TourplanNX) son el mismo booking."""
    text = str(value or "").strip().upper()
    match = re.match(r"^([A-Z]*)0*(\d+)$", text)
    return f"{match.group(1)}{match.group(2)}" if match else text


def norm_amount(value) -> float:
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return 0.0


def read_rows(path: Path) -> list[dict]:
    """Filas con el mismo row_index que usa el pipeline, más el booking."""
    sheet = get_sheet_names(path)[0]
    records = get_data_rows(path, sheet)
    head = pd.read_excel(path, sheet_name=sheet, dtype=str, header=None, nrows=10)
    header_row = next(i for i in range(len(head))
                      if "Supplier_Code" in [str(v) for v in head.iloc[i].tolist()])
    bookings = pd.read_excel(path, sheet_name=sheet, dtype=str, header=header_row,
                             usecols=["Supplier_Code", "Booking_Reference"])
    if len(bookings) != len(records):
        raise SystemExit(f"{path.name}: las filas no coinciden con las del pipeline")

    def text(value) -> str:
        return "" if pd.isna(value) else str(value).strip()

    return [{
        "archivo": path.name,
        "row_index": i,
        "proveedor": text(rec.get("Supplier_Code")),
        "voucher": text(rec.get("Voucher_Number")),
        "booking": norm_booking(text(booking)),
        "moneda": text(rec.get("Service_Cost_Currency")),
        "monto": norm_amount(rec.get("ProductCost")),
    } for i, (rec, booking) in enumerate(zip(records, bookings["Booking_Reference"]))
        if text(rec.get("Supplier_Code"))]


def cache_path(supplier: str) -> Path:
    return OUT_DIR / "cache" / (re.sub(r"[^A-Za-z0-9_-]", "_", supplier) + ".json")


def fetch_all(suppliers: list[str], cache_only: bool) -> dict[str, list[dict]]:
    """{proveedor: líneas}. Los que no se pudieron leer no aparecen."""
    result, session, errors = {}, None, 0
    (OUT_DIR / "cache").mkdir(parents=True, exist_ok=True)
    for n, supplier in enumerate(suppliers, 1):
        path = cache_path(supplier)
        if path.exists():
            result[supplier] = json.loads(path.read_text(encoding="utf-8"))
            continue
        if cache_only:
            continue
        try:
            if session is None:
                session = ApiSession()
                session.ensure_logged_in()
            lines = transactions.list_accounting_transactions(session, supplier, timeout=300)
        except MaxSessionsExceededError:
            print("Sin sesiones libres en la cuenta de TourplanNX: reintentar más tarde.")
            break
        except Exception as exc:  # se informa y el proveedor queda sin_consultar
            errors += 1
            print(f"[{n}/{len(suppliers)}] {supplier}: ERROR {exc}")
            if errors >= MAX_CONSECUTIVE_ERRORS:
                print(f"{errors} errores seguidos: se corta la consulta.")
                break
            continue
        errors = 0
        slim = [{k: line.get(k) for k in LINE_FIELDS} for line in lines]
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(slim), encoding="utf-8")
        tmp.replace(path)
        result[supplier] = slim
        print(f"[{n}/{len(suppliers)}] {supplier}: {len(slim)} líneas", flush=True)
    return result


def classify(rows: list[dict], lines_by_supplier: dict[str, list[dict]]) -> None:
    """Agrega estado, referencia, pago, motivo a cada fila (la modifica)."""
    # Cuántos vouchers distintos de los Excel comparten cada clave. El mismo voucher
    # repetido en dos archivos cuenta una sola vez.
    per_file: dict[tuple, Counter] = defaultdict(Counter)
    for r in rows:
        key = (r["proveedor"], r["booking"], r["moneda"], r["monto"])
        per_file[key, r["voucher"]][r["archivo"]] += 1
    expected: Counter = Counter()
    for (key, _voucher), files in per_file.items():
        expected[key] += max(files.values())

    invoices: dict[tuple, list[str]] = defaultdict(list)
    others: set[tuple] = set()
    paid: set[str] = set()
    references: dict[str, set[str]] = defaultdict(set)
    for supplier, lines in lines_by_supplier.items():
        for line in lines:
            kind = line.get("TransactionType")
            ref = line.get("TransactionReference") or ""
            if kind == "Cheque":
                paid.add((supplier, line.get("RelatedReference")))
                continue
            key = (supplier, norm_booking(line.get("Item")),
                   (line.get("TransactionCurrency") or "").strip(),
                   abs(norm_amount(line.get("TransactionAmount"))))
            if kind == "Invoice":
                invoices[key].append(ref)
                references[supplier].add(ref)
            else:
                others.add(key)

    # Segunda pasada por cantidad: TourplanNX puede guardar la factura en otra moneda o
    # con otro importe que el Excel (ARS cargado como USD, costo 0), pero hay una línea
    # de factura por voucher. Lo que no consumió el cruce exacto se reparte por booking.
    by_booking: dict[tuple, list[str]] = defaultdict(list)
    for key, refs in invoices.items():
        by_booking[key[:2]] += refs
    spare = Counter({booking: len(refs) for booking, refs in by_booking.items()})
    needed: Counter = Counter()
    for key, count in expected.items():
        if len(invoices.get(key, [])) >= count:
            spare[key[:2]] -= count
        else:
            needed[key[:2]] += count
    with_other_movements = {key[:2] for key in others}

    for r in rows:
        key = (r["proveedor"], r["booking"], r["moneda"], r["monto"])
        r.update(estado="pending", referencia="", pago="", motivo="")
        if r["proveedor"] not in lines_by_supplier:
            r["estado"] = "sin_consultar"
            continue
        booking = key[:2]
        refs, motive = invoices.get(key, []), ""
        if len(refs) < expected[key] and spare[booking] >= needed[booking]:
            refs, motive = by_booking[booking], "por cantidad: importe o moneda distintos"
        if booking in with_other_movements:
            r.update(estado="revisar", motivo="el booking tiene nota de crédito u otro movimiento")
        elif refs and (motive or len(refs) >= expected[key]):
            r.update(estado="ok", referencia=refs[0], motivo=motive)
            paid_count = sum((r["proveedor"], ref) in paid for ref in refs)
            r["pago"] = "si" if paid_count == len(refs) else "parcial" if paid_count else "no"
        elif spare[booking] > 0:
            r.update(estado="revisar",
                     motivo=f"{spare[booking]} factura(s) libres para {needed[booking]} voucher(s)")
        elif f"INV{r['row_index']}{r['proveedor']}" in references[r["proveedor"]]:
            r.update(estado="revisar",
                     motivo="la referencia que usaría el bot ya existe (la daría por cargada)")


def our_cheques(lines_by_supplier: dict[str, list[dict]]) -> list[tuple]:
    """(proveedor, moneda, referencia) de los cheques emitidos por el bot (OP...)."""
    found = {}
    for supplier, lines in lines_by_supplier.items():
        for line in lines:
            ref = str(line.get("TransactionReference") or "")
            if line.get("TransactionType") == "Cheque" and ref.startswith("OP"):
                found[supplier, (line.get("TransactionCurrency") or "").strip()] = ref
    return sorted((s, c, ref) for (s, c), ref in found.items())


def validate(rows: list[dict], csv_path: Path, filename: str) -> int:
    """Toda fila 'ok' del reporte viejo tiene que salir 'ok'. Devuelve las que no."""
    mine = {r["row_index"]: r for r in rows if r["archivo"] == filename}
    with open(csv_path, encoding="utf-8-sig", errors="replace", newline="") as f:
        old = [o for o in csv.DictReader(f) if o["invoice_status"] == "ok"]
    checked, different = 0, []
    for o in old:
        r = mine.get(int(o["row_index"]))
        if r is None or r["estado"] == "sin_consultar":
            continue
        checked += 1
        if r["estado"] != "ok" or r["proveedor"] != o["supplier_code"].strip():
            different.append((o["row_index"], o["supplier_code"], r["estado"], r["motivo"]))
    print(f"\nValidación contra {csv_path.name}: {checked} de {len(old)} filas ok comparadas, "
          f"{len(different)} distintas")
    for d in different[:20]:
        print("  fila %s %s -> %s %s" % d)
    return len(different)


def write_csv(path: Path, header: list[str], data: list) -> None:
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(data)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("excel", nargs="+", type=Path)
    parser.add_argument("--proveedores", help="solo estos códigos, separados por coma")
    parser.add_argument("--solo-cache", action="store_true", help="no conectarse a TourplanNX")
    parser.add_argument("--validar", nargs=2, metavar=("CSV", "NOMBRE_EXCEL"))
    args = parser.parse_args()

    rows = [r for path in args.excel for r in read_rows(path)]
    if args.proveedores:
        wanted = {s.strip() for s in args.proveedores.split(",")}
        rows = [r for r in rows if r["proveedor"] in wanted]
    suppliers = sorted({r["proveedor"] for r in rows})
    print(f"{len(rows)} filas de {len(suppliers)} proveedores")

    lines = fetch_all(suppliers, args.solo_cache)
    classify(rows, lines)

    columns = ["archivo", "row_index", "proveedor", "voucher", "booking", "moneda",
               "monto", "estado", "referencia", "pago", "motivo"]
    write_csv(OUT_DIR / "reporte.csv", columns, [[r[c] for c in columns] for r in rows])
    write_csv(OUT_DIR / "cheques.csv", ["proveedor", "moneda", "referencia"], our_cheques(lines))

    for name in sorted({r["archivo"] for r in rows}):
        counts = Counter(r["estado"] for r in rows if r["archivo"] == name)
        print(f"{name}: {dict(counts)}")
    print(f"Proveedores leídos: {len(lines)}/{len(suppliers)}. Reporte en {OUT_DIR}")

    different = validate(rows, Path(args.validar[0]), args.validar[1]) if args.validar else 0
    return 1 if different or len(lines) < len(suppliers) else 0


if __name__ == "__main__":
    sys.exit(main())
