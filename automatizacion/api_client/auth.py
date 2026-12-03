"""Login y ciclo de vida de la sesión de la API de TourplanNX.

Confirmado en vivo (2026-12-03, ver DECISIONS.md "Riesgo #4 cerrado"):

- Una sesión HTTP pura convive sin pisarse con una sesión Playwright del
  mismo usuario, hasta un tope de ~4 sesiones concurrentes para la cuenta
  PPROVEEDORES. Un login nuevo al tope falla limpio (LoginResult=
  "MaxUsersExceeded"), sin afectar a las sesiones ya activas.
- Pasar `OldLoginId` en el login invalida esa sesión referenciada COMO
  EFECTO SECUNDARIO, incluso si el login nuevo también falla. Por eso
  `login()` acá NUNCA pasa OldLoginId — ni distinto de None, ni el propio
  login_id anterior. Cada login es "fresco" a propósito.
- No existe endpoint de logout real (probados 3 paths, ninguno cierra
  sesión). La única forma sana de no gastar slots de más es reusar la
  cookie persistida mientras no haya expirado (ver session_store.py).
"""
import base64
import json
import time

from config.settings import ENV
from utils.logger import log

from .exceptions import MaxSessionsExceededError
from .exceptions import LoginError
from .http import TourplanNXSession
from .session_store import ApiSessionStore

SESSION_COOKIE_NAME = "TPT_|tourplannx"

# Margen de seguridad: relogear un poco antes de que el JWT expire de verdad, no
# esperar al rechazo 401 para enterarse a mitad de una corrida larga.
EXPIRY_MARGIN_SECONDS = 300


def _decode_jwt_exp(token: str) -> float | None:
    """Decodifica (sin validar firma) el campo 'exp' del JWT de sesión."""
    try:
        payload_b64 = token.split(".")[1]
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        exp = payload.get("exp")
        return float(exp) if exp is not None else None
    except Exception:
        return None


class ApiSession:
    """Una sesión autenticada contra TourplanNX. Pensada para vivir todo el
    tiempo que dure un proceso (CLI run o el proceso del monitor)."""

    def __init__(self):
        self.store = ApiSessionStore()
        self.http = TourplanNXSession(cookie_jar=self.store.load_jar())
        self.login_id: int | None = None
        self.token_exp: float | None = self._exp_from_jar()

    def _current_token(self) -> str | None:
        for cookie in self.http.cookie_jar:
            if cookie.name == SESSION_COOKIE_NAME:
                return cookie.value
        return None

    def _exp_from_jar(self) -> float | None:
        token = self._current_token()
        return _decode_jwt_exp(token) if token else None

    def is_expired(self) -> bool:
        if self.token_exp is None:
            return True
        return time.time() >= (self.token_exp - EXPIRY_MARGIN_SECONDS)

    def login(self, username: str = "", password: str = "") -> None:
        """Login SIEMPRE fresco: OldLoginId=None. No reintentar con el login_id
        propio ni ajeno — ver docstring del módulo."""
        username = username or ENV["USERNAME"]
        password = password or ENV["PASSWORD"]
        payload = {
            "commonParams": {
                "AuthTourplanUser": username,
                "AuthTourplanPassword": password,
            },
            "request": {
                "ComputerDetails": {
                    "ComputerName": "TPNX_ApiClient/1.0",
                    "AccountName": "#api_client",
                    "IsWebClient": False,
                },
                "Description": "TPNX 2.05.11.3.0[tpnx]",
                "OldLoginId": None,
                "RestrictedOk": True,
            },
        }
        body = self.http.post("system/login", payload)
        result = body.get("LoginResult")
        if result == "MaxUsersExceeded":
            raise MaxSessionsExceededError(
                "TourplanNX: máximo de sesiones concurrentes alcanzado para "
                f"{username} (LoginResult=MaxUsersExceeded)"
            )
        if result != "Ok":
            raise LoginError(f"Login API falló: LoginResult={result!r}")

        self.login_id = body.get("LoginId")
        self.token_exp = self._exp_from_jar()
        self.store.save(self.http.cookie_jar)
        log.info("  [api_client] Login OK (LoginId=%s)", self.login_id)

    def ensure_logged_in(self) -> None:
        """Reusa la cookie persistida si todavía es válida; solo loguea de nuevo
        si no hay sesión o si está por expirar."""
        if not self.is_expired():
            return
        self.login()

    def post(self, service_path: str, payload: dict) -> dict:
        """POST a un servicio bajo tourplanservices/Services/ (ej.
        'Supplier.svc/json/GetSuppliers'), asegurando sesión antes de llamar."""
        self.ensure_logged_in()
        return self.http.post(f"tourplanservices/Services/{service_path}", payload)
