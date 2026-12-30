"""Reconstruye el tracker con el estado real de cada voucher (ver RECONSTRUCCION_TRACKER.md).

Recorre los números de voucher de los Excel por rangos (GetCreditorVoucherDetails,
solo lectura) y escribe outputs/reconstruccion/reporte_vouchers.csv. Solo con
--cargar escribe en el tracker configurado. No emite ni modifica nada en TourplanNX.

Desde automatizacion/:
    python reconstruir_por_vouchers.py A.xlsx B.xlsx --max-consultas 3   # prueba
    python reconstruir_por_vouchers.py A.xlsx B.xlsx                     # todo
    python reconstruir_por_vouchers.py A.xlsx B.xlsx --solo-cache --cargar

Usa la sesión guardada. Si venció, termina; con --login inicia UNA sola.

Estados:
    ok            el voucher está facturado
    pending       el voucher existe y no está facturado
    revisar       la búsqueda no lo devuelve (se carga como 'skipped')
    repetido      pendiente que ya queda pendiente en otro archivo (se carga como 'skipped')
    sin_consultar su rango todavía no se consultó (impide --cargar)
"""
import argparse
import csv
import json
import sys
from collections import Counter
from pathlib import Path

from api_client import vouchers
from api_client.auth import ApiSession
from config.settings import BASE_DIR, DB_CONNECTION, DB_DATABASE, DB_HOST
from core.pipeline import get_data_rows, get_sheet_names
from data.tracker import ProcessTracker
from reconstruir_tracker import read_rows, write_csv

OUT_DIR = BASE_DIR / "outputs" / "reconstruccion"
CACHE_DIR = OUT_DIR / "vouchers"
MAX_CONSECUTIVE_ERRORS = 5
MIN_SPLIT = 50
FIELDS = ("ServiceLineId", "SupplierCode", "CostCurrency", "VoucherStatus", "Cost",
          "InvoicedPrice", "Warnings")


def voucher_number(value) -> int | None:
    try:
        return int(float(str(value).replace(",", "").strip())) or None
    except ValueError:
        return None


def load_cache() -> tuple[dict, dict]:
    """(vouchers {(número, proveedor): datos}, rangos consultados {moneda: [(de, a)]})."""
    found, covered = {}, {}
    for path in CACHE_DIR.glob("*.json"):
        currency, start, end = path.stem.split("_")
        covered.setdefault(currency, []).append((int(start), int(end)))
        for v in json.loads(path.read_text(encoding="utf-8")):
            found[v["ServiceLineId"], v["SupplierCode"]] = v
    return found, covered


def is_covered(number: int, currency: str, covered: dict) -> bool:
    return any(a <= number <= b for a, b in covered.get(currency, []))


def plan_ranges(rows: list[dict], covered: dict, width: int) -> list[tuple[str, int, int, str]]:
    """Rangos (moneda, de, a, proveedor) que faltan para cubrir los vouchers de las filas."""
    pending: dict[str, dict[int, str]] = {}
    for r in rows:
        number = voucher_number(r["voucher"])
        if number and r["moneda"] and not is_covered(number, r["moneda"], covered):
            pending.setdefault(r["moneda"], {})[number] = r["proveedor"]
    ranges = []
    for currency, numbers in sorted(pending.items()):
        group: list[int] = []
        for number in sorted(numbers):
            if group and number >= group[0] + width:
                ranges.append((currency, group[0], group[-1], numbers[group[0]]))
                group = []
            group.append(number)
        ranges.append((currency, group[0], group[-1], numbers[group[0]]))
    return ranges


def open_session(allow_login: bool) -> ApiSession:
    session = ApiSession()
    if session.is_expired():
        if not allow_login:
            raise SystemExit("La sesión guardada venció. Con --login se inicia una sola.")
        session.login()

    def no_login(*_args):
        raise SystemExit("TourplanNX rechazó la sesión: no abro otra. Lo consultado quedó guardado.")

    session.login = no_login
    return session


def fetch(session, ranges: list, limit: int | None) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    queue, done, errors = list(ranges), 0, 0
    while queue and (limit is None or done < limit):
        currency, start, end, supplier = queue.pop(0)
        done += 1
        try:
            details = vouchers.get_voucher_range(session, supplier, start, end, currency)
        except Exception as exc:  # rango lento o rechazado: se parte en dos
            errors += 1
            print(f"{currency} {start}-{end}: ERROR {exc}", flush=True)
            if errors >= MAX_CONSECUTIVE_ERRORS:
                print(f"{errors} errores seguidos: se corta la consulta.")
                return
            if end - start >= MIN_SPLIT:
                middle = (start + end) // 2
                queue[:0] = [(currency, start, middle, supplier),
                             (currency, middle + 1, end, supplier)]
            continue
        errors = 0
        path = CACHE_DIR / f"{currency}_{start}_{end}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps([{k: v.get(k) for k in FIELDS} for v in details]),
                       encoding="utf-8")
        tmp.replace(path)
        print(f"[{done}] {currency} {start}-{end}: {len(details)} vouchers, "
              f"quedan {len(queue)} rangos", flush=True)


def classify(rows: list[dict], found: dict, covered: dict) -> None:
    for r in rows:
        number = voucher_number(r["voucher"])
        voucher = found.get((number, r["proveedor"]))
        if voucher is not None:
            r["estado"] = "ok" if vouchers.is_invoiced(voucher) else "pending"
        elif number and is_covered(number, r["moneda"], covered):
            r["estado"] = "revisar"
        else:
            r["estado"] = "sin_consultar"


def mark_repeated(rows: list[dict]) -> None:
    """Deja cada voucher pendiente en una sola fila: la del archivo con más pendientes."""
    pending = [r for r in rows if r["estado"] == "pending"]
    size = Counter(r["archivo"] for r in pending)
    seen = set()
    for r in sorted(pending, key=lambda r: (-size[r["archivo"]], r["archivo"], r["row_index"])):
        key = (r["proveedor"], voucher_number(r["voucher"]))
        if key in seen:
            r["estado"] = "repetido"
        seen.add(key)


def load_tracker(tracker: ProcessTracker, files: list[Path], rows: list[dict]) -> None:
    """Carga cada Excel completo con sus estados. No pisa archivos ya cargados."""
    for path in files:
        if tracker.count_rows(path.name):
            raise SystemExit(f"{path.name} ya tiene filas en el tracker: no se toca nada.")
    for path in files:
        records = get_data_rows(path, get_sheet_names(path)[0])
        mine = [r for r in rows if r["archivo"] == path.name]
        tracker.mark_file_pending(path.name, tracker.file_hash(path), len(records))
        tracker.init_rows(path.name, records)
        tracker.mark_rows_ok_bulk(path.name, [r["row_index"] for r in mine if r["estado"] == "ok"])
        tracker.mark_rows_skipped_bulk(
            path.name, [r["row_index"] for r in mine if r["estado"] in ("revisar", "repetido")])
        left = tracker.count_rows_by_status("pending", path.name)
        expected = sum(r["estado"] == "pending" for r in mine)
        if left != expected:
            raise SystemExit(f"{path.name}: quedaron {left} filas pendientes y se esperaban "
                             f"{expected}. NO correr el bot: vaciar el tracker y volver a cargar.")
        print(f"{path.name}: cargadas {len(records)} filas, {left} pendientes")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("excel", nargs="+", type=Path)
    parser.add_argument("--ancho", type=int, default=5000, help="números de voucher por consulta")
    parser.add_argument("--max-consultas", type=int, help="cortar después de N consultas")
    parser.add_argument("--solo-cache", action="store_true", help="no conectarse a TourplanNX")
    parser.add_argument("--login", action="store_true", help="si la sesión venció, iniciar una")
    parser.add_argument("--cargar", action="store_true", help="escribir en el tracker")
    args = parser.parse_args()

    rows = [r for path in args.excel for r in read_rows(path)]
    found, covered = load_cache()
    ranges = plan_ranges(rows, covered, args.ancho)
    print(f"{len(rows)} filas; faltan {len(ranges)} consultas")
    if ranges and not args.solo_cache:
        fetch(open_session(args.login), ranges, args.max_consultas)
        found, covered = load_cache()

    classify(rows, found, covered)
    mark_repeated(rows)
    columns = ["archivo", "row_index", "proveedor", "voucher", "moneda", "monto", "estado"]
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    write_csv(OUT_DIR / "reporte_vouchers.csv", columns, [[r[c] for c in columns] for r in rows])
    for name in sorted({r["archivo"] for r in rows}):
        print(f"{name}: {dict(Counter(r['estado'] for r in rows if r['archivo'] == name))}")

    missing = sum(r["estado"] == "sin_consultar" for r in rows)
    if not args.cargar:
        return 1 if missing else 0
    if missing:
        raise SystemExit(f"Faltan consultar {missing} filas: no se carga nada.")
    print(f"Cargando en {DB_CONNECTION} {DB_HOST}/{DB_DATABASE}")
    load_tracker(ProcessTracker(), args.excel, rows)
    print("Los cheques NO se cargan: no correr el bot hasta resolverlos.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
