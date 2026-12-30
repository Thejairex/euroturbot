import hashlib
import time
from pathlib import Path
from typing import Any

from config.settings import (
    BASE_DIR,
    DB_CONNECTION,
    DB_HOST,
    DB_PORT,
    DB_DATABASE,
    DB_USERNAME,
    DB_PASSWORD,
)
from core.references import invoice_reference


class ProcessTracker:
    def __init__(self, db_path: str | Path | None = None):
        self._db_type = "pgsql" if DB_CONNECTION == "pgsql" else "sqlite"

        if self._db_type == "pgsql":
            self._connect_pgsql()
        else:
            import sqlite3

            if db_path is None:
                db_path = BASE_DIR / "outputs" / "tracker.db"
            self.db_path = Path(db_path)
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path))
            self._conn.row_factory = sqlite3.Row

        self._init_db()

    def _connect_pgsql(self):
        """(Re)conecta a Postgres. Corridas largas (>6h) con huecos de minutos entre
        queries (esperas del navegador) pueden quedar sin tráfico el tiempo suficiente
        para que un firewall/NAT intermedio expire la conexión en silencio — ninguno de
        los dos lados se entera hasta el próximo intento de uso ("server closed the
        connection unexpectedly"). Se confirmó que Postgres no la cierra activamente
        (sin idle_in_transaction_session_timeout/statement_timeout configurados, sin
        restart del contenedor, sin entradas de log en el corte). keepalives fuerza
        probes TCP periódicos que (a) mantienen viva la conexión ante el NAT/firewall y
        (b) si igual muere, la detectan en ~40s en vez de recién en la próxima query real.
        Ver _with_reconnect para la tolerancia si aun así se cae."""
        import psycopg2
        import psycopg2.extras

        self._conn = psycopg2.connect(
            host=DB_HOST,
            port=int(DB_PORT),
            dbname=DB_DATABASE,
            user=DB_USERNAME,
            password=DB_PASSWORD,
            cursor_factory=psycopg2.extras.RealDictCursor,
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=4,
        )
        self._conn.autocommit = False

    def _is_connection_error(self, exc: Exception) -> bool:
        if self._db_type != "pgsql":
            return False
        import psycopg2
        return isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError))

    def _with_reconnect(self, fn):
        """Ejecuta `fn()` reconectando UNA vez si la conexión a Postgres se cayó
        (ej. 'server closed the connection unexpectedly', 'connection already closed').
        Cualquier trabajo sin commit en la transacción muerta se pierde — es el mismo
        comportamiento que ya tolera el pipeline (chunk/fila queda 'failed' y se
        reintenta en la próxima corrida vía reset_failed_to_pending)."""
        try:
            return fn()
        except Exception as e:
            if not self._is_connection_error(e):
                raise
            from utils.logger import log
            log.warning("  [DB] Conexión perdida (%s) — reconectando...", e)
            self._connect_pgsql()
            return fn()

    # ── Helpers de ejecución ──────────────────────────────────────────────────

    def _execute(self, sql: str, params=None):
        """Ejecuta SQL usando %s como placeholder (se convierte a ? en SQLite)."""
        if self._db_type == "sqlite":
            return self._conn.execute(sql.replace("%s", "?"), params or ())

        def run():
            cur = self._conn.cursor()
            cur.execute(sql, params or ())
            return cur
        return self._with_reconnect(run)

    def _executemany(self, sql: str, data):
        if self._db_type == "sqlite":
            return self._conn.executemany(sql.replace("%s", "?"), data)
        # PostgreSQL: psycopg2.executemany manda una sentencia por fila (un round-trip c/u),
        # inviable para archivos grandes contra una base remota (ej. init_rows de 593k filas
        # = ~10 min). execute_batch agrupa en lotes (page_size) → cientos de round-trips.
        import psycopg2.extras

        def run():
            cur = self._conn.cursor()
            psycopg2.extras.execute_batch(cur, sql, data, page_size=1000)
            return cur
        return self._with_reconnect(run)

    def _commit(self):
        """Commit con reconexión: si la conexión murió justo antes del commit, la
        transacción en curso se pierde (se retoma en la próxima corrida), pero no
        interrumpe el resto de la ejecución."""
        if self._db_type == "sqlite":
            self._conn.commit()
            return
        self._with_reconnect(lambda: self._conn.commit())

    def _fetchone(self, sql: str, params=None):
        return self._execute(sql, params).fetchone()

    def _fetchall(self, sql: str, params=None):
        return self._execute(sql, params).fetchall()

    # ── Inicialización del esquema ────────────────────────────────────────────

    def _init_db(self):
        stmts = [
            """
            CREATE TABLE IF NOT EXISTS processed_files (
                filename TEXT PRIMARY KEY,
                file_hash TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                total_rows INTEGER DEFAULT 0,
                ok_rows INTEGER DEFAULT 0,
                failed_rows INTEGER DEFAULT 0,
                error TEXT,
                started_at TEXT,
                finished_at TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS processed_rows (
                filename TEXT NOT NULL,
                row_index INTEGER NOT NULL,
                booking_reference TEXT,
                supplier_code TEXT,
                currency TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                error TEXT,
                processed_at TEXT,
                PRIMARY KEY (filename, row_index)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_rows_status ON processed_rows(filename, status)",
            "CREATE INDEX IF NOT EXISTS idx_rows_processed_at ON processed_rows(processed_at)",
            """
            CREATE TABLE IF NOT EXISTS processed_cheques (
                supplier_code TEXT NOT NULL,
                currency TEXT NOT NULL,
                reference TEXT,
                invoice_reference TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                payment_due_date TEXT,
                error TEXT,
                created_at TEXT,
                PRIMARY KEY (supplier_code, currency)
            )
            """,
        ]

        if self._db_type == "pgsql":
            cur = self._conn.cursor()
            for s in stmts:
                cur.execute(s)

            # Si las tablas ya existían sin PK (ej. creadas manualmente), las agrega.
            # La lógica condicional queda en PL/pgSQL para evitar fetches en Python.
            cur.execute("""
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.table_constraints
                        WHERE table_schema = 'public'
                          AND table_name = 'processed_files'
                          AND constraint_type = 'PRIMARY KEY'
                    ) THEN
                        ALTER TABLE processed_files ADD PRIMARY KEY (filename);
                    END IF;
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.table_constraints
                        WHERE table_schema = 'public'
                          AND table_name = 'processed_rows'
                          AND constraint_type = 'PRIMARY KEY'
                    ) THEN
                        ALTER TABLE processed_rows ADD PRIMARY KEY (filename, row_index);
                    END IF;
                END $$;
            """)

            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'processed_rows' AND table_schema = 'public'"
            )
            existing = {r["column_name"] for r in cur.fetchall()}

            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'processed_cheques' AND table_schema = 'public'"
            )
            existing_cheques = {r["column_name"] for r in cur.fetchall()}
        else:
            for s in stmts:
                self._conn.execute(s)
            existing = {
                r["name"]
                for r in self._conn.execute("PRAGMA table_info(processed_rows)")
            }
            existing_cheques = {
                r["name"]
                for r in self._conn.execute("PRAGMA table_info(processed_cheques)")
            }

        for col in ("supplier_code", "currency", "transaction_reference",
                    "product_cost", "supplier_name"):
            if col not in existing:
                self._execute(f"ALTER TABLE processed_rows ADD COLUMN {col} TEXT")

        for col in ("invoice_reference",):
            if col not in existing_cheques:
                self._execute(f"ALTER TABLE processed_cheques ADD COLUMN {col} TEXT")

        self._commit()

    # ── Utilidades ────────────────────────────────────────────────────────────

    @staticmethod
    def file_hash(filepath: str | Path) -> str:
        h = hashlib.sha256()
        with open(filepath, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()

    # ── Tracking de archivos ──────────────────────────────────────────────────

    def get_file_status(self, filename: str) -> dict | None:
        row = self._fetchone(
            "SELECT * FROM processed_files WHERE filename = %s", (filename,)
        )
        return dict(row) if row else None

    def mark_file_pending(self, filename: str, file_hash: str, total_rows: int):
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        if self._db_type == "pgsql":
            self._execute(
                "INSERT INTO processed_files "
                "(filename, file_hash, status, total_rows, started_at) "
                "VALUES (%s, %s, 'pending', %s, %s) "
                "ON CONFLICT (filename) DO UPDATE SET "
                "file_hash = EXCLUDED.file_hash, status = 'pending', "
                "total_rows = EXCLUDED.total_rows, started_at = EXCLUDED.started_at",
                (filename, file_hash, total_rows, now),
            )
        else:
            self._execute(
                "INSERT OR REPLACE INTO processed_files "
                "(filename, file_hash, status, total_rows, started_at) "
                "VALUES (%s, %s, 'pending', %s, %s)",
                (filename, file_hash, total_rows, now),
            )
        self._commit()

    def mark_file_processing(self, filename: str):
        self._execute(
            "UPDATE processed_files SET status = 'processing', started_at = %s "
            "WHERE filename = %s",
            (time.strftime("%Y-%m-%d %H:%M:%S"), filename),
        )
        self._commit()

    def mark_file_completed(self, filename: str, error: str | None = None):
        ok = self._fetchone(
            "SELECT COUNT(*) AS cnt FROM processed_rows "
            "WHERE filename = %s AND status = 'ok'",
            (filename,),
        )["cnt"]
        failed = self._fetchone(
            "SELECT COUNT(*) AS cnt FROM processed_rows "
            "WHERE filename = %s AND status = 'failed'",
            (filename,),
        )["cnt"]
        status = "failed" if error else "completed"
        self._execute(
            "UPDATE processed_files SET status = %s, ok_rows = %s, failed_rows = %s, "
            "error = %s, finished_at = %s WHERE filename = %s",
            (status, ok, failed, error, time.strftime("%Y-%m-%d %H:%M:%S"), filename),
        )
        self._commit()

    def is_file_pending(self, filename: str, file_hash: str) -> bool:
        row = self.get_file_status(filename)
        if row is None:
            return True
        if row["status"] == "completed":
            return False
        if row["file_hash"] != file_hash:
            return True
        return row["status"] in ("pending", "processing", "failed")

    def find_pending_files(self, input_dir: str | Path) -> list[Path]:
        files = sorted(Path(input_dir).glob("*.xlsx"))
        result = []
        for f in files:
            h = self.file_hash(f)
            if self.is_file_pending(f.name, h):
                result.append(f)
        return result

    # ── Tracking de filas ─────────────────────────────────────────────────────

    def init_rows(self, filename: str, rows: list[dict[str, Any]]):
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        data = [
            (
                filename,
                i,
                r.get("Voucher_Number", ""),
                (r.get("Supplier_Code") or "").strip(),
                (r.get("Service_Cost_Currency") or "").strip(),
                "pending",
                None,
                now,
                # product_cost y supplier_name: se guardan para poder reconstruir las
                # filas desde la base sin releer el Excel en corridas siguientes.
                str(r.get("ProductCost") or "").strip(),
                (r.get("Supplier_Name") or "").strip(),
            )
            for i, r in enumerate(rows)
        ]
        if self._db_type == "pgsql":
            self._executemany(
                "INSERT INTO processed_rows "
                "(filename, row_index, booking_reference, supplier_code, currency, "
                "status, error, processed_at, product_cost, supplier_name) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (filename, row_index) DO NOTHING",
                data,
            )
        else:
            self._executemany(
                "INSERT OR IGNORE INTO processed_rows "
                "(filename, row_index, booking_reference, supplier_code, currency, "
                "status, error, processed_at, product_cost, supplier_name) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                data,
            )
        self._commit()

    def get_pending_rows(self, filename: str) -> list:
        return self._fetchall(
            "SELECT * FROM processed_rows WHERE filename = %s AND status = 'pending' "
            "ORDER BY row_index",
            (filename,),
        )

    def get_distinct_suppliers(self, filename: str, statuses: list[str]) -> list[str]:
        """Códigos de proveedor distintos con al menos una fila en alguno de `statuses`."""
        placeholders = ",".join(["%s"] * len(statuses))
        rows = self._fetchall(
            f"SELECT DISTINCT supplier_code FROM processed_rows "
            f"WHERE filename = %s AND status IN ({placeholders}) "
            f"AND supplier_code IS NOT NULL AND supplier_code <> '' "
            f"ORDER BY supplier_code",
            (filename, *statuses),
        )
        return [r["supplier_code"] for r in rows]

    def get_row_indices_by_supplier(self, filename: str, supplier_code: str,
                                     statuses: list[str]) -> list[int]:
        """row_index de todas las filas de un proveedor en alguno de `statuses`."""
        placeholders = ",".join(["%s"] * len(statuses))
        rows = self._fetchall(
            f"SELECT row_index FROM processed_rows "
            f"WHERE filename = %s AND supplier_code = %s AND status IN ({placeholders})",
            (filename, supplier_code, *statuses),
        )
        return [r["row_index"] for r in rows]

    def count_rows(self, filename: str) -> int:
        """Cantidad total de filas registradas para un archivo (cualquier estado)."""
        row = self._fetchone(
            "SELECT COUNT(*) AS cnt FROM processed_rows WHERE filename = %s", (filename,)
        )
        return row["cnt"] if row else 0

    def get_all_records(self, filename: str) -> list[dict] | None:
        """Reconstruye las filas del Excel desde la base, con las claves del Excel y como
        lista indexada por row_index (posición == row_index).

        Permite saltarse el re-parseo del .xlsx cuando el archivo ya está cargado y sin
        cambios. Devuelve:
          - lista de dicts si hay filas reconstruibles,
          - None si las filas son pre-migración (product_cost nunca se guardó) → el caller
            debe releer el Excel para no cargar invoices con monto vacío,
          - [] si el archivo no tiene filas en la base.
        """
        rows = self._fetchall(
            "SELECT row_index, booking_reference, supplier_code, currency, "
            "product_cost, supplier_name FROM processed_rows "
            "WHERE filename = %s ORDER BY row_index",
            (filename,),
        )
        if not rows:
            return []
        if all(r["product_cost"] is None for r in rows):
            return None
        max_idx = max(r["row_index"] for r in rows)
        result: list[dict] = [
            {"Supplier_Code": "", "Supplier_Name": "", "Voucher_Number": "",
             "Service_Cost_Currency": "", "ProductCost": ""}
            for _ in range(max_idx + 1)
        ]
        for r in rows:
            result[r["row_index"]] = {
                "Supplier_Code": r["supplier_code"] or "",
                "Supplier_Name": r["supplier_name"] or "",
                "Voucher_Number": r["booking_reference"] or "",
                "Service_Cost_Currency": r["currency"] or "",
                "ProductCost": r["product_cost"] or "",
            }
        return result

    def mark_row_processing(self, filename: str, row_index: int):
        self._execute(
            "UPDATE processed_rows SET status = 'processing' "
            "WHERE filename = %s AND row_index = %s",
            (filename, row_index),
        )
        self._commit()

    def mark_rows_processing_bulk(self, filename: str, row_indices: list[int]):
        """Marca muchas filas como 'processing' en un solo lote. Evita el cuello de
        marcar fila-por-fila (un UPDATE+commit por fila) contra Postgres remoto, que en
        proveedores grandes tardaba ~100ms × N filas."""
        if not row_indices:
            return
        self._executemany(
            "UPDATE processed_rows SET status = 'processing' "
            "WHERE filename = %s AND row_index = %s",
            [(filename, idx) for idx in row_indices],
        )
        self._commit()

    def mark_row_ok(self, filename: str, row_index: int):
        self._execute(
            "UPDATE processed_rows SET status = 'ok', processed_at = %s "
            "WHERE filename = %s AND row_index = %s",
            (time.strftime("%Y-%m-%d %H:%M:%S"), filename, row_index),
        )
        self._commit()

    def mark_row_failed(self, filename: str, row_index: int, error: str):
        self._execute(
            "UPDATE processed_rows SET status = 'failed', error = %s, processed_at = %s "
            "WHERE filename = %s AND row_index = %s",
            (error, time.strftime("%Y-%m-%d %H:%M:%S"), filename, row_index),
        )
        self._commit()

    def mark_row_skipped(self, filename: str, row_index: int):
        self._execute(
            "UPDATE processed_rows SET status = 'skipped', processed_at = %s "
            "WHERE filename = %s AND row_index = %s",
            (time.strftime("%Y-%m-%d %H:%M:%S"), filename, row_index),
        )
        self._commit()

    def mark_rows_ok_bulk(self, filename: str, row_indices: list[int], reference: str | None = None):
        if not row_indices:
            return
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        if reference:
            self._executemany(
                "UPDATE processed_rows SET status = 'ok', processed_at = %s, transaction_reference = %s "
                "WHERE filename = %s AND row_index = %s",
                [(now, reference, filename, idx) for idx in row_indices],
            )
        else:
            self._executemany(
                "UPDATE processed_rows SET status = 'ok', processed_at = %s "
                "WHERE filename = %s AND row_index = %s",
                [(now, filename, idx) for idx in row_indices],
            )
        self._commit()

    def mark_rows_failed_bulk(self, filename: str, row_indices: list[int], error: str):
        if not row_indices:
            return
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        self._executemany(
            "UPDATE processed_rows SET status = 'failed', error = %s, processed_at = %s "
            "WHERE filename = %s AND row_index = %s",
            [(error, now, filename, idx) for idx in row_indices],
        )
        self._commit()

    def mark_rows_skipped_bulk(self, filename: str, row_indices: list[int]):
        if not row_indices:
            return
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        self._executemany(
            "UPDATE processed_rows SET status = 'skipped', processed_at = %s "
            "WHERE filename = %s AND row_index = %s",
            [(now, filename, idx) for idx in row_indices],
        )
        self._commit()

    def mark_row_disabled(self, filename: str, row_index: int, error: str | None = None):
        """Proveedor DELETED en TourplanNX (registro de solo lectura, INSERT nunca se
        habilita) — terminal, no se reintenta (a diferencia de 'failed')."""
        self._execute(
            "UPDATE processed_rows SET status = 'disabled', processed_at = %s, error = %s "
            "WHERE filename = %s AND row_index = %s",
            (time.strftime("%Y-%m-%d %H:%M:%S"), error, filename, row_index),
        )
        self._commit()

    def mark_rows_disabled_bulk(self, filename: str, row_indices: list[int], error: str | None = None):
        if not row_indices:
            return
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        self._executemany(
            "UPDATE processed_rows SET status = 'disabled', processed_at = %s, error = %s "
            "WHERE filename = %s AND row_index = %s",
            [(now, error, filename, idx) for idx in row_indices],
        )
        self._commit()

    def mark_row_pending(self, filename: str, row_index: int):
        self._execute(
            "UPDATE processed_rows SET status = 'pending', error = NULL "
            "WHERE filename = %s AND row_index = %s",
            (filename, row_index),
        )
        self._commit()

    def mark_rows_pending_bulk(self, filename: str, row_indices: list[int]):
        """Para filas que quedaron sin intentar por una razón NO error (ej. tope de
        MAX_CHUNKS_PER_SUPPLIER_PER_RUN alcanzado a mitad de un proveedor) — vuelven a
        'pending' explícitamente en vez de caer en 'failed' por default."""
        if not row_indices:
            return
        self._executemany(
            "UPDATE processed_rows SET status = 'pending', error = NULL "
            "WHERE filename = %s AND row_index = %s",
            [(filename, idx) for idx in row_indices],
        )
        self._commit()

    def reset_processing_to_pending(self, filename: str) -> int:
        cur = self._execute(
            "UPDATE processed_rows SET status = 'pending' "
            "WHERE filename = %s AND status = 'processing'",
            (filename,),
        )
        self._commit()
        return cur.rowcount

    def reset_failed_to_pending(self, filename: str) -> int:
        """Vuelve a 'pending' las filas 'failed' para reintentarlas (1 vez por ejecución)."""
        cur = self._execute(
            "UPDATE processed_rows SET status = 'pending', error = NULL "
            "WHERE filename = %s AND status = 'failed'",
            (filename,),
        )
        self._commit()
        return cur.rowcount

    def reset_skipped_to_pending(self, filename: str) -> int:
        """Vuelve a 'pending' las filas 'skipped' para reintentarlas (1 vez por ejecución)."""
        cur = self._execute(
            "UPDATE processed_rows SET status = 'pending', error = NULL "
            "WHERE filename = %s AND status = 'skipped'",
            (filename,),
        )
        self._commit()
        return cur.rowcount

    def reset_disabled_to_pending(self, filename: str | None = None) -> int:
        """Vuelve a 'pending' las filas 'disabled' (proveedor DELETED en TourplanNX).

        A diferencia de 'failed'/'skipped', esto NUNCA se hace automático al arrancar el
        pipeline (es terminal a propósito, para no volver a perder horas reintentando
        proveedores eliminados) — solo manual, vía este comando, para cuando un proveedor
        deja de estar DELETED o se detectó por error.

        `filename=None` resetea TODOS los archivos.
        """
        if filename:
            cur = self._execute(
                "UPDATE processed_rows SET status = 'pending', error = NULL "
                "WHERE filename = %s AND status = 'disabled'",
                (filename,),
            )
        else:
            cur = self._execute(
                "UPDATE processed_rows SET status = 'pending', error = NULL "
                "WHERE status = 'disabled'"
            )
        self._commit()
        return cur.rowcount

    def count_failed_rows(self, filename: str) -> int:
        """Cuenta las filas en estado 'failed' de un archivo."""
        row = self._fetchone(
            "SELECT COUNT(*) AS cnt FROM processed_rows "
            "WHERE filename = %s AND status = 'failed'",
            (filename,),
        )
        return row["cnt"] if row else 0

    def get_row(self, filename: str, row_index: int) -> dict | None:
        row = self._fetchone(
            "SELECT * FROM processed_rows WHERE filename = %s AND row_index = %s",
            (filename, row_index),
        )
        return dict(row) if row else None

    def get_rows_by_status(
        self, status: str, filename: str | None = None
    ) -> list[dict]:
        """Devuelve las filas con un estatus dado (ok/failed/skipped/pending/processing).

        Si filename es None, busca en todos los archivos. Read-only: no muta estado.
        """
        if filename is None:
            rows = self._fetchall(
                "SELECT * FROM processed_rows WHERE status = %s "
                "ORDER BY filename, row_index",
                (status,),
            )
        else:
            rows = self._fetchall(
                "SELECT * FROM processed_rows WHERE filename = %s AND status = %s "
                "ORDER BY row_index",
                (filename, status),
            )
        return [dict(r) for r in rows]

    def get_status_counts(self, filename: str | None = None) -> dict[str, int]:
        """{status: cantidad} en un solo query (más barato que count_rows_by_status por
        estado). Sin `filename`, agrega todos los archivos."""
        if filename is None:
            rows = self._fetchall(
                "SELECT status, COUNT(*) AS cnt FROM processed_rows GROUP BY status"
            )
        else:
            rows = self._fetchall(
                "SELECT status, COUNT(*) AS cnt FROM processed_rows WHERE filename = %s "
                "GROUP BY status",
                (filename,),
            )
        return {r["status"]: r["cnt"] for r in rows}

    def count_rows_by_status(self, status: str, filename: str | None = None) -> int:
        """Cuenta las filas con un estatus dado (opcionalmente acotado a un archivo)."""
        if filename is None:
            row = self._fetchone(
                "SELECT COUNT(*) AS cnt FROM processed_rows WHERE status = %s",
                (status,),
            )
        else:
            row = self._fetchone(
                "SELECT COUNT(*) AS cnt FROM processed_rows "
                "WHERE filename = %s AND status = %s",
                (filename, status),
            )
        return row["cnt"] if row else 0

    # ── Tracking de cheques (orden de pago) ───────────────────────────────────

    def _upsert_cheque(self, supplier_code, currency, reference, status,
                       payment_due_date=None, error=None, invoice_reference=None):
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        if self._db_type == "pgsql":
            self._execute(
                "INSERT INTO processed_cheques "
                "(supplier_code, currency, reference, invoice_reference, status, "
                "payment_due_date, error, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (supplier_code, currency) DO UPDATE SET "
                "reference = EXCLUDED.reference, invoice_reference = EXCLUDED.invoice_reference, "
                "status = EXCLUDED.status, "
                "payment_due_date = EXCLUDED.payment_due_date, error = EXCLUDED.error, "
                "created_at = EXCLUDED.created_at",
                (supplier_code, currency, reference, invoice_reference, status,
                 payment_due_date, error, now),
            )
        else:
            self._execute(
                "INSERT OR REPLACE INTO processed_cheques "
                "(supplier_code, currency, reference, invoice_reference, status, "
                "payment_due_date, error, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (supplier_code, currency, reference, invoice_reference, status,
                 payment_due_date, error, now),
            )
        self._commit()

    def mark_cheque_ok(self, supplier_code: str, currency: str, reference: str,
                       payment_due_date: str | None = None, invoice_reference: str | None = None):
        self._upsert_cheque(supplier_code, currency, reference, "ok", payment_due_date, None,
                            invoice_reference)

    def mark_cheque_failed(self, supplier_code: str, currency: str, reference: str,
                           error: str, payment_due_date: str | None = None,
                           invoice_reference: str | None = None):
        self._upsert_cheque(supplier_code, currency, reference, "failed", payment_due_date, error,
                            invoice_reference)

    def is_cheque_done(self, supplier_code: str, currency: str) -> bool:
        """True si ya existe un cheque 'ok' para ese proveedor+moneda (idempotencia)."""
        row = self._fetchone(
            "SELECT status FROM processed_cheques "
            "WHERE supplier_code = %s AND currency = %s",
            (supplier_code, currency),
        )
        return bool(row) and row["status"] == "ok"

    def get_cheques_summary(self) -> list[dict]:
        rows = self._fetchall(
            "SELECT supplier_code, currency, reference, invoice_reference, status, "
            "payment_due_date, error, created_at "
            "FROM processed_cheques ORDER BY supplier_code, currency"
        )
        return [dict(r) for r in rows]

    def count_cheques_missing_invoice_ref(self) -> int:
        """Cuenta cheques con reference tipo 'OP...' que aún no tienen invoice_reference."""
        row = self._fetchone(
            "SELECT COUNT(*) AS cnt FROM processed_cheques "
            "WHERE reference LIKE %s "
            "AND (invoice_reference IS NULL OR invoice_reference = '')",
            ("OP%",),
        )
        return row["cnt"] if row else 0

    def backfill_invoice_references(self) -> int:
        """Rellena invoice_reference de cheques existentes derivándolo de reference:
        'OP{row_index}{supplier_code}' -> 'INV{row_index}{supplier_code}'.

        Solo toca filas con reference 'OP...' e invoice_reference vacío (idempotente).
        """
        cur = self._execute(
            "UPDATE processed_cheques SET invoice_reference = 'INV' || substr(reference, 3) "
            "WHERE reference LIKE %s "
            "AND (invoice_reference IS NULL OR invoice_reference = '')",
            ("OP%",),
        )
        self._commit()
        return cur.rowcount

    def backfill_voucher_references(self, dry_run: bool = False) -> dict:
        """Precalcula transaction_reference para filas 'pending' sin ese valor,
        agrupando por (filename, supplier_code, currency) y replicando la agrupación real
        por chunks (chunk_records_for_invoice) que usa el pipeline al crear invoices.

        Es una PROYECCIÓN, no un valor garantizado: asume que todas las 'pending' de ese
        proveedor+moneda se procesan juntas en el mismo orden — puede diferir de lo que
        ocurra en la corrida real según qué esté 'pending' en ese momento. No toca filas
        'ok'/'failed'/'skipped' (para 'ok' históricas sin reference se validó que esta
        misma aproximación solo acierta ~52% contra el dato real — no se aplica ahí).
        """
        # Import diferido: core.pipeline importa ProcessTracker de este módulo (ciclo).
        from core.pipeline import chunk_records_for_invoice
        from config.settings import VOUCHER_CHUNK_SIZE, VOUCHER_MAX_RANGE_WIDTH, VOUCHER_MAX_GAP

        rows = self._fetchall(
            "SELECT filename, row_index, booking_reference, supplier_code, currency "
            "FROM processed_rows "
            "WHERE status = 'pending' "
            "AND (transaction_reference IS NULL OR transaction_reference = '') "
            "AND supplier_code IS NOT NULL AND supplier_code <> '' "
            "AND currency IS NOT NULL AND currency <> ''"
        )

        groups: dict[tuple, list[dict]] = {}
        for r in rows:
            key = (r["filename"], r["supplier_code"].strip(), r["currency"].strip())
            groups.setdefault(key, []).append({
                "row_index": r["row_index"],
                "voucher": r["booking_reference"] or "",
            })

        updates = []  # (reference, filename, row_index)
        n_chunks = 0
        for (filename, supplier_code, currency), records in groups.items():
            chunks = chunk_records_for_invoice(
                records, VOUCHER_CHUNK_SIZE, VOUCHER_MAX_RANGE_WIDTH, VOUCHER_MAX_GAP)
            for chunk in chunks:
                n_chunks += 1
                ref = invoice_reference(filename, chunk['records'][0]['row_index'], supplier_code)
                for rec in chunk["records"]:
                    updates.append((ref, filename, rec["row_index"]))

        result = {"rows_examined": len(rows), "groups": len(groups),
                  "chunks": n_chunks, "rows_to_update": len(updates)}
        if dry_run:
            return result

        self._executemany(
            "UPDATE processed_rows SET transaction_reference = %s "
            "WHERE filename = %s AND row_index = %s",
            updates,
        )
        self._commit()
        result["rows_updated"] = len(updates)
        return result

    # ── Gestión general ───────────────────────────────────────────────────────

    def get_summary(self) -> list[dict]:
        rows = self._fetchall(
            "SELECT filename, status, total_rows, ok_rows, failed_rows, error, "
            "started_at, finished_at "
            "FROM processed_files ORDER BY started_at DESC"
        )
        return [dict(r) for r in rows]

    def reset_file(self, filename: str):
        self._execute("DELETE FROM processed_rows WHERE filename = %s", (filename,))
        self._execute("DELETE FROM processed_files WHERE filename = %s", (filename,))
        self._commit()

    def reset_all(self):
        self._execute("DELETE FROM processed_rows")
        self._execute("DELETE FROM processed_files")
        self._execute("DELETE FROM processed_cheques")
        self._commit()

    def close(self):
        self._conn.close()
