"""Copia de los errores del bot a Centralog.

Un handler de logging manda cada log ERROR/CRITICAL (y las excepciones no
capturadas) al endpoint de ingest de Centralog. Se configura por variables de
entorno (CENTRALOG_ENDPOINT, CENTRALOG_API_KEY, etc.); sin ellas no hace nada.

Probar la conexión sin tocar TourplanNX (desde automatizacion/):
    python -m utils.error_reporting
"""
import logging
import os
import queue
import socket
import sys
import threading
import time
from pathlib import Path

import httpx
from centralog import CentralogClient, build_payload

# Un fallo en cadena puede loguear miles de errores iguales: por cada línea de código
# que reporta, se mandan como máximo MAX_PER_WINDOW eventos cada WINDOW segundos.
MAX_PER_WINDOW = 10
WINDOW = 600
QUEUE_SIZE = 200
FLUSH_TIMEOUT = 10.0

# Las excepciones de Playwright incluyen en su traza el texto que se intentó tipear.
_SECRET_VARS = ("LOGIN_PASSWORD", "DB_PASSWORD", "MONITOR_API_KEY",
                "MONITOR_ADMIN_KEY", "CENTRALOG_API_KEY")


class LoggedError(Exception):
    """Un log.error() que no tenía ninguna excepción asociada."""


def _redact(text: str) -> str:
    for var in _SECRET_VARS:
        secret = os.getenv(var)
        if secret:
            text = text.replace(secret, "***")
    return text


def _post(client: CentralogClient, payload: dict) -> httpx.Response:
    return httpx.post(
        client.endpoint,
        json=payload,
        headers={"Authorization": f"Bearer {client.api_key}", "Accept": "application/json"},
        timeout=client.timeout,
    )


class CentralogHandler(logging.Handler):
    """Envía en un thread aparte para no frenar el pipeline."""

    def __init__(self, client: CentralogClient):
        super().__init__(level=logging.ERROR)
        self.client = client
        self._queue: queue.Queue = queue.Queue(maxsize=QUEUE_SIZE)
        self._windows: dict[tuple, list] = {}  # (archivo, línea) -> [inicio, enviados, omitidos]
        threading.Thread(target=self._worker, name="centralog", daemon=True).start()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            key = (record.pathname, record.lineno)
            now = time.monotonic()
            window = self._windows.get(key)
            if window is None or now - window[0] > WINDOW:
                window = self._windows[key] = [now, 0, window[2] if window else 0]
            if window[1] >= MAX_PER_WINDOW:
                window[2] += 1
                return
            window[1] += 1
            omitted, window[2] = window[2], 0
            self._queue.put_nowait(self._payload(record, omitted))
        except queue.Full:
            pass
        except Exception:
            self.handleError(record)

    def _payload(self, record: logging.LogRecord, omitted: int) -> dict:
        # Dentro de un `except`, sys.exc_info() tiene la excepción aunque el
        # log.error() no haya pasado exc_info.
        exc = (record.exc_info or sys.exc_info())[1]
        message = record.getMessage()
        payload = build_payload(
            exc if exc is not None else LoggedError(message),
            environment=self.client.environment,
            release=self.client.release,
            level="error",
            context={
                "host": socket.gethostname(),
                "proceso": Path(sys.argv[0]).name,
                "thread": record.threadName,
                "funcion": record.funcName,
                "omitidos_por_limite": omitted,
            },
        )
        detail = payload["exception"]
        # Centralog agrupa por clase + archivo + línea: se usa la línea del log.error()
        # para que cada punto de falla del bot sea un grupo (y no uno interno de Playwright).
        detail["file"] = record.pathname
        detail["line"] = record.lineno
        detail["message"] = _redact(message)
        detail["trace"] = _redact(detail["trace"])
        return payload

    def _worker(self) -> None:
        while True:
            payload = self._queue.get()
            try:
                _post(self.client, payload)
            except Exception:
                pass  # reportar nunca puede romper el bot
            finally:
                self._queue.task_done()

    def flush(self) -> None:
        """Espera (con tope) a que salgan los pendientes: el bot termina con os._exit()."""
        deadline = time.monotonic() + FLUSH_TIMEOUT
        while self._queue.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.05)


def _install_excepthooks(logger: logging.Logger) -> None:
    previous_sys, previous_thread = sys.excepthook, threading.excepthook

    def sys_hook(exc_type, exc, tb):
        if not issubclass(exc_type, KeyboardInterrupt):
            logger.critical("Excepción no capturada: %s", exc, exc_info=(exc_type, exc, tb))
        previous_sys(exc_type, exc, tb)

    def thread_hook(args):
        if not issubclass(args.exc_type, SystemExit):
            logger.critical("Excepción no capturada en thread: %s", args.exc_value,
                            exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
        previous_thread(args)

    sys.excepthook, threading.excepthook = sys_hook, thread_hook


def install(logger: logging.Logger) -> None:
    client = CentralogClient()
    if not (client.enabled and client.endpoint and client.api_key):
        return
    logger.addHandler(CentralogHandler(client))
    _install_excepthooks(logger)


def send_test_event() -> int:
    client = CentralogClient()
    if not (client.enabled and client.endpoint and client.api_key):
        print("Centralog está desactivado: revisá CENTRALOG_ENDPOINT, CENTRALOG_API_KEY "
              "y CENTRALOG_ENABLED en el .env")
        return 1
    try:
        raise LoggedError(f"Evento de prueba de EuroTurBot desde {socket.gethostname()}")
    except LoggedError as exc:
        payload = build_payload(exc, environment=client.environment, release=client.release,
                                level="info")
    try:
        response = _post(client, payload)
    except httpx.HTTPError as exc:
        print(f"No se pudo conectar con {client.endpoint}: {exc}")
        return 1
    print(f"Centralog respondió {response.status_code}: {response.text[:300]}")
    return 0 if response.is_success else 1


if __name__ == "__main__":
    import config.settings  # noqa: F401 — carga automatizacion/.env

    sys.exit(send_test_event())
