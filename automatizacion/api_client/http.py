"""Cliente HTTP genérico para la API JSON interna de TourplanNX.

Usa urllib + http.cookiejar (stdlib) a propósito: el flujo completo (login,
cookie httpOnly, POST JSON) ya se probó en vivo con esta combinación sin
necesitar ninguna librería nueva (ver DECISIONS.md, hallazgo "TourplanNX es
100% operable vía su API JSON interna"). No agregar `requests` u otra
dependencia salvo que aparezca una necesidad real.
"""
import json
import time
import http.cookiejar
import urllib.request
import urllib.error

from config.settings import ENV
from utils.logger import log

from .exceptions import ApiHttpError, ApiUnmappedResponseError

API_BASE = ENV["URL"].rstrip("/") + "/"

DEFAULT_TIMEOUT = 30

# Pacing mínimo entre requests: el DOM rate-limita implícitamente por la velocidad
# humana/browser; un cliente HTTP puro puede disparar mucho más rápido de lo que el
# servidor espera. Ver plan, "Riesgos adicionales" #2.
MIN_REQUEST_INTERVAL_SECONDS = 0.3

_SECRET_KEYS = {"AuthTourplanPassword", "Password"}


def _redact(payload: dict) -> dict:
    """Copia payload reemplazando valores de claves sensibles, para poder loguear
    sin exponer la contraseña (ver plan, "Riesgos adicionales" #7)."""
    if isinstance(payload, dict):
        return {k: ("***" if k in _SECRET_KEYS else _redact(v)) for k, v in payload.items()}
    if isinstance(payload, list):
        return [_redact(v) for v in payload]
    return payload


class TourplanNXSession:
    """Wrapper fino sobre un http.cookiejar.CookieJar + urllib. Una instancia =
    una sesión (un cookie jar) — no compartir entre hilos/procesos concurrentes."""

    def __init__(self, cookie_jar: http.cookiejar.CookieJar | None = None):
        self.cookie_jar = cookie_jar if cookie_jar is not None else http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookie_jar))
        self._last_request_ts = 0.0

    def _pace(self) -> None:
        elapsed = time.monotonic() - self._last_request_ts
        if elapsed < MIN_REQUEST_INTERVAL_SECONDS:
            time.sleep(MIN_REQUEST_INTERVAL_SECONDS - elapsed)

    def post(self, path: str, payload: dict, timeout: int = DEFAULT_TIMEOUT) -> dict:
        """POST JSON a un path relativo a API_BASE (ej. 'system/login' o
        'tourplanservices/Services/Supplier.svc/json/GetSuppliers'). Devuelve el
        body ya parseado. Lanza ApiHttpError en cualquier status != 2xx y
        ApiUnmappedResponseError si el body no es JSON válido."""
        self._pace()
        url = API_BASE + path
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url, data=data,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        self._last_request_ts = time.monotonic()
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8-sig")
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8-sig", errors="replace")
            log.error("  [api_client] POST %s -> HTTP %s | request=%s | response=%s",
                       path, e.code, json.dumps(_redact(payload)), raw[:1000])
            raise ApiHttpError(f"{path} -> HTTP {e.code}", status=e.code, body=raw) from e

        try:
            return json.loads(raw) if raw else {}
        except json.JSONDecodeError as e:
            log.error("  [api_client] POST %s -> respuesta no-JSON | request=%s | response=%s",
                       path, json.dumps(_redact(payload)), raw[:1000])
            raise ApiUnmappedResponseError(f"{path}: respuesta no-JSON ({e})") from e
