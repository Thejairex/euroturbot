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

from .exceptions import ApiHttpError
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
            # El sufijo depende de la URL de TourplanNX (mayúsculas incluidas).
            if cookie.name.lower().startswith("tpt_|"):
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
        # Ya logueamos en este proceso pero no se puede leer el vencimiento: se
        # sigue con esa sesión (un 401 reloguea). Si no, cada request ocuparía un
        # cupo nuevo de los ~4 de la cuenta.
        if self.login_id is not None and self.token_exp is None:
            return
        self.login()

    def post(self, service_path: str, payload: dict, timeout: int | None = None) -> dict:
        """POST a un servicio bajo tourplanservices/Services/ (ej.
        'Supplier.svc/json/GetSuppliers'), asegurando sesión antes de llamar.

        `timeout` es opcional: si no se pasa, usa el default de TourplanNXSession
        (ver http.py). Algunos endpoints de solo lectura son genuinamente lentos
        para ciertos proveedores (ver vouchers.py: GetCreditorVoucherDetails no
        filtra por proveedor del lado servidor, así que un rango ancho escanea
        TODOS los vouchers de ese rango en TourplanNX) — el caller puede pedir un
        timeout mayor en vez de que ApiSession imponga uno fijo para todo.

        Confirmado en vivo (2026-12-04): el servidor puede rechazar un token con
        401 "Token Invalid" aunque su `exp` local todavía no haya vencido —
        probablemente evicted por el tope de sesiones concurrentes (ver
        MaxSessionsExceededError). `is_expired()` no detecta esto porque solo mira
        el JWT local. Ante un 401, se relogea una vez (fresco, sin OldLoginId) y
        se reintenta — si el reintento también falla, se deja propagar (fail-closed,
        no se asume éxito ni se reintenta en loop)."""
        self.ensure_logged_in()
        full_path = f"tourplanservices/Services/{service_path}"
        kwargs = {} if timeout is None else {"timeout": timeout}
        try:
            return self.http.post(full_path, payload, **kwargs)
        except ApiHttpError as e:
            if e.status != 401:
                raise
            log.warning("  [api_client] Token rechazado por el servidor (401) pese a no estar "
                        "expirado localmente — relogueando y reintentando una vez.")
            self.login()
            return self.http.post(full_path, payload, **kwargs)
