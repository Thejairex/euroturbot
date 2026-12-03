"""Persistencia de la cookie de sesión de la API entre corridas del proceso.

Mismo espíritu que core/session.py (que persiste storage_state.json de
Playwright), pero para el cookie jar de TourplanNXSession. Usa el formato
nativo de http.cookiejar (LWPCookieJar) en vez de JSON a mano.

Reusar una cookie persistida (si no expiró) evita loguear de nuevo en cada
corrida del CLI — importante porque cada login nuevo consume un slot de los
~4 disponibles para la cuenta PPROVEEDORES (ver DECISIONS.md, "Riesgo #4
cerrado"): loguear de más por repetir corridas achica el margen de la
cuenta compartida sin necesidad.
"""
import http.cookiejar

from config.settings import BASE_DIR

SESSION_DIR = BASE_DIR / "outputs" / "session"
_COOKIE_FILE = SESSION_DIR / "api_cookies.lwp"


class ApiSessionStore:
    def exists(self) -> bool:
        return _COOKIE_FILE.exists()

    def load_jar(self) -> http.cookiejar.LWPCookieJar:
        jar = http.cookiejar.LWPCookieJar(str(_COOKIE_FILE))
        if _COOKIE_FILE.exists():
            try:
                jar.load(ignore_discard=True, ignore_expires=True)
            except Exception:
                pass
        return jar

    def save(self, jar: http.cookiejar.CookieJar) -> None:
        SESSION_DIR.mkdir(parents=True, exist_ok=True)
        target = http.cookiejar.LWPCookieJar(str(_COOKIE_FILE))
        for cookie in jar:
            target.set_cookie(cookie)
        target.save(ignore_discard=True, ignore_expires=True)

    def clear(self) -> None:
        if _COOKIE_FILE.exists():
            _COOKIE_FILE.unlink()
