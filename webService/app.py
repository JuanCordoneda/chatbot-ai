from flask import Flask, render_template, request, jsonify, Response, stream_with_context, session, redirect, url_for, make_response, has_request_context
from functools import wraps
import requests
import os
import json
import re
import time
import secrets
import threading
from datetime import timedelta

app = Flask(__name__)

# El dev-server de Werkzeug escribe su propio header `Server:` (con versión de
# Werkzeug+Python) a nivel socket, después de la respuesta de la app: no se puede
# pisar desde after_request. Se parchea el handler para no filtrar la pila. En
# prod bajo gunicorn esto no aplica (gunicorn setea su propio Server).
try:
    from werkzeug.serving import WSGIRequestHandler as _WSGIHandler
    _WSGIHandler.server_version = "GROWI"
    _WSGIHandler.sys_version = ""
except Exception:
    pass


def _is_production() -> bool:
    """Producción = Railway (setea RAILWAY_ENVIRONMENT solo) o APP_ENV explícito.
    En dev/local no hay ninguna, así que los fallbacks de abajo siguen andando."""
    if os.environ.get("APP_ENV", "").strip().lower() in ("prod", "production"):
        return True
    return bool(os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("RAILWAY_PROJECT_ID"))


# SECRET_KEY: firma las cookies de sesión. En prod conviene setearla como
# variable de entorno; si falta, cae a una clave fija para no bloquear el arranque.
app.secret_key = os.environ.get("SECRET_KEY", "").strip() or "growi-secret-2026"

# Cookies de sesión: HttpOnly (default de Flask) y SameSite=Lax (corta el CSRF
# cross-site). El flag Secure quedó OPT-IN por env: detrás del proxy de Railway,
# forzarlo en prod fue el sospechoso de que la sesión se perdiera y hubiera que
# re-loguear. Se prende sólo con SESSION_COOKIE_SECURE=1 cuando esté confirmado.
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "").strip() in ("1", "true", "yes"),
    # La sesión dura 30 días de INACTIVIDAD, no 30 días desde el login. Cortarla
    # a las 24 hs echaba a todo el mundo en medio del día de trabajo.
    PERMANENT_SESSION_LIFETIME=timedelta(
        hours=int(os.environ.get("SESSION_HOURS", "720"))),
    # Refresco en cada request: el plazo cuenta desde la última pantalla abierta,
    # así el que usa el sistema todos los días no vuelve a ver el login nunca.
    SESSION_REFRESH_EACH_REQUEST=True,
)

# Cookie aparte de la sesión: guarda SOLO el usuario para precargar el campo del
# formulario de login. Va cifrada con Fernet (misma DB_ENCRYPTION_KEY que el
# resto) y HttpOnly. Sobrevive al logout y al vencimiento de la sesión.
#
# Antes guardaba también la contraseña, para que al vencer la sesión alcanzara
# con apretar Enter. Se sacó a propósito: la contraseña del login ES la del CRM
# de Growi, y el sistema ya no la guarda en ningún lado (ver _CREDENCIALES). Una
# cookie de 365 días con la credencial adentro era justamente el lugar donde más
# tiempo vivía. El navegador sigue ofreciendo autocompletar la contraseña, que es
# donde corresponde que esté esa decisión: en el cliente, no en nuestro server.
REMEMBER_USER_COOKIE = "GROWI_LAST_USER"
REMEMBER_USER_DAYS = 365

# Sello de sesión: las cookies viejas no lo traen (o traen otro valor), así que
# al subir este deploy todos quedan deslogueados una vez y vuelven a entrar.
# Para forzar otro logout masivo más adelante, subir el número.
#
# Se sube a 2 con el cambio de credenciales-en-memoria: las sesiones abiertas de
# antes no tienen su contraseña en el almacén (nunca la pidieron por esta vía) y
# quedarían sin poder operar contra el CRM hasta reloguear. Mejor un logout
# masivo limpio que un vendedor descubriéndolo al mandar una orden.
SESSION_STAMP = 2

# Recargar templates ante cambios sin reiniciar el proceso (dev / edición en caliente).
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.jinja_env.auto_reload = True


# ── Headers de seguridad ─────────────────────────────────────────────────────
# El CSP permite 'unsafe-inline' en script/style porque las plantillas usan
# onclick=/style= inline en todos lados (sacarlos es un refactor aparte). Aun
# así suma: frame-ancestors corta clickjacking, y se acota de dónde pueden
# venir scripts, fuentes y conexiones. La defensa anti-XSS real sigue siendo el
# autoescape de Jinja (ya verificado).
_CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline'",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src 'self' https://fonts.gstatic.com",
    # imágenes: thumbnails de IG (CDNs impredecibles) + data: (avatares/preview).
    "img-src 'self' data: https:",
    "connect-src 'self'",
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "form-action 'self'",
])


@app.after_request
def _security_headers(resp):
    resp.headers["Content-Security-Policy"] = _CSP
    resp.headers["X-Frame-Options"] = "DENY"            # clickjacking (compat viejos)
    resp.headers["X-Content-Type-Options"] = "nosniff"  # anti MIME-sniffing
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # El `Server` genérico lo fija el parche del dev-server de arriba (no se puede
    # pisar acá porque lo escribe el WSGI server tras la respuesta).
    # HSTS solo en prod (local es http; en http el browser la ignora igual).
    if _is_production():
        resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return resp

OPENAI_SERVICE_URL = os.environ.get("OPENAI_SERVICE_URL", "http://openai-service:8000")
WHATSAPP_SERVICE_URL = os.environ.get("WHATSAPP_SERVICE_URL", "http://whatsapp-service:8501")
# A qué WhatsApp se manda la tanda de comentarios. Es UN número para todos, por
# diseño: desde ahí se reenvía adonde haga falta. Si no se configura uno propio
# se usa el mismo que recibe las alertas del CRM.
REPARTO_WHATSAPP_TO = (os.environ.get("REPARTO_WHATSAPP_TO")
                       or os.environ.get("GROWI_ALERTA_WHATSAPP", "")).strip()
# Template que se usa SOLO para abrir la ventana de 24h de Meta (ver
# /api/activar-wa). Cualquiera aprobado sirve: lo único que importa es que
# llegue y se pueda responder. hello_world viene aprobado de fábrica.
WHATSAPP_TEMPLATE_ACTIVACION = os.environ.get("WHATSAPP_TEMPLATE_ACTIVACION", "hello_world")
WHATSAPP_TEMPLATE_IDIOMA = os.environ.get("WHATSAPP_TEMPLATE_IDIOMA", "en_US")
# Número DEL BOT (el emisor), en formato internacional sin "+". Se usa para el
# link wa.me que abre el chat con un "hola" ya escrito: es la forma más corta de
# abrir la ventana de 24h, un toque en vez de esperar un template y responderlo.
WHATSAPP_NUMERO_BOT = os.environ.get("WHATSAPP_NUMERO_BOT", "").strip().lstrip("+")

# Capa de datos multi-tenant. Opcional: si no está, se usa el login legacy.
try:
    from common import repository as _repo
except Exception:
    _repo = None

# Armado de las órdenes (mezcla de comentarios, normalización, fecha AR). Es el
# mismo módulo que usa el openAIService: una sola definición de "cómo se arma
# una orden" para los dos servicios.
from common import ordenes as _ordenes

# Login del ADMIN. Los vendedores YA NO tienen login local: entran con su email y
# password de Growi (ver _authenticate). Solo el admin conserva un login local
# nuestro. Se acepta un admin de la DB (role=admin) y, como fallback anti-lockout
# si la DB está caída, estas credenciales históricas.
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "growi-admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "growi2026")
LEGACY_ADMIN = {ADMIN_USERNAME: {"password": ADMIN_PASSWORD}}

GROWI_CRM_URL    = os.environ.get("GROWI_CRM_URL", "https://crm.growiagency.com")
GROWI_CRM_EMAIL  = os.environ.get("GROWI_CRM_EMAIL", "")
GROWI_CRM_PASSWORD = os.environ.get("GROWI_CRM_PASSWORD", "")
GROWI_IDVENDEDOR = os.environ.get("GROWI_IDVENDEDOR", "")
GROWI_IDVENTA    = os.environ.get("GROWI_IDVENTA", "32600")  # id del cliente en el CRM
DISPONIBLE       = float(os.environ.get("GROWI_DISPONIBLE", "150"))

# El CRM ata la sesión a la IP que se loguea; se rutea por un proxy de IP fija
# si está configurado (ver openAIService/modules/growi_client.py, misma idea).
# Admite varios separados por coma, con failover (ver common/proxy_pool.py).
try:
    from common.proxy_pool import ProxyPool, proxies_de
except Exception:
    # Mismo criterio que el import de `common.repository` de más arriba: correr
    # el webService suelto (sin el paquete común en el path) tiene que seguir
    # funcionando. Sin pool, se usa el primer proxy y listo.
    def proxies_de(p):
        return {"http": p, "https": p} if p else {}

    class ProxyPool:
        def __init__(self, raw="", cooldown=0):
            self._proxies = [x.strip() for x in (raw or "").split(",") if x.strip()]

        def candidatos(self):
            return self._proxies or [None]

        def marcar_muerto(self, p): pass

        def marcar_vivo(self, p): pass

from contextlib import contextmanager

try:
    from common.growi_trace import (trazar, contexto as traza_contexto,
                                    rechazo_local as traza_rechazo_local)
except Exception:
    # Mismo criterio que los imports de arriba: sin el paquete común el
    # webService tiene que seguir andando, solo que sin auditoría.
    @contextmanager
    def trazar(*a, **kw):
        class _Nada:
            def headers(self, *a, **kw): pass
            def respuesta(self, *a, **kw): pass
            def fallo(self, *a, **kw): pass
            def intento(self, *a, **kw): pass
            def via(self, *a, **kw): pass
            def datos(self, *a, **kw): pass
        yield _Nada()

    @contextmanager
    def traza_contexto(*a, **kw):
        yield {}

    @contextmanager
    def traza_rechazo_local(*a, **kw):
        yield

_GROWI_PROXY_URL = os.environ.get("GROWI_HTTP_PROXY", "")
_GROWI_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"
)
# Sesiones del CRM cacheadas POR CREDENCIAL ((crm_url, crm_email) -> {"session",
# "cfg"}), NO por account_id. Dos cuentas distintas pueden apuntar al MISMO
# usuario de Growi — pasa con la cuenta del admin y el fallback del .env, que
# comparten email —, y si cada una abre su propia sesión, cada login invalida el
# de la otra: la primera se encuentra deslogueada a mitad de un envío y el error
# sale como "credenciales rechazadas" cuando la contraseña está perfecta.
# Compartiendo la sesión por credencial, ese caso desaparece.
_growi_sessions = {}


def _mensaje_amigable(e):
    """Traduce errores del backend a un mensaje claro para el usuario, sin filtrar
    infraestructura interna (nombres de servicio, puertos, URLs internas)."""
    if isinstance(e, requests.exceptions.HTTPError) and e.response is not None:
        # Si el backend mandó un mensaje limpio en el body, lo usamos.
        try:
            body = e.response.json()
            msg = body.get("error") or body.get("mensaje") or body.get("detail")
            if msg and "http://" not in str(msg) and "https://" not in str(msg):
                return str(msg)
        except Exception:
            pass
        status = e.response.status_code
        if status == 400:
            return ("El link no es válido o el post no se pudo procesar. "
                    "Verificá que sea un link de un post público de Instagram.")
        if status == 404:
            return "No encontramos el post. Revisá que el link sea correcto."
        return "No pudimos procesar el post en este momento. Probá de nuevo en unos minutos."
    if isinstance(e, requests.exceptions.Timeout):
        return "El procesamiento tardó demasiado. Probá de nuevo."
    if isinstance(e, requests.exceptions.ConnectionError):
        return "No pudimos conectar con el servicio de generación. Probá de nuevo en unos minutos."
    return "Ocurrió un error inesperado. Probá de nuevo."


def _env_crm_cfg():
    """Config del CRM tomada del .env (fallback global, usado por el admin o cuando
    no hay DB)."""
    return {
        "crm_url": GROWI_CRM_URL,
        "crm_email": GROWI_CRM_EMAIL,
        "crm_password": GROWI_CRM_PASSWORD,
        "crm_idvendedor": GROWI_IDVENDEDOR,
        "crm_idventa": GROWI_IDVENTA,
        "crm_proxy": _GROWI_PROXY_URL,
        "crm_disponible": DISPONIBLE,
    }


# ── Contraseñas del CRM: en memoria, con respaldo CIFRADO en la cookie ─────────
#
# La contraseña de Growi del vendedor NO se guarda en disco: ni en la DB, ni en
# la cookie de "recordar usuario". Vive en la memoria de este proceso desde que
# la tipea al entrar hasta que se desloguea o vence la sesión.
#
# Pero la memoria muere con el proceso, y el proceso se reinicia por cualquier
# deploy o cambio de código (el contenedor corre `flask run --reload`). Eso
# echaba al vendedor en medio del día de trabajo, sin que hubiera pasado nada
# raro. Por eso, además de la memoria, la credencial viaja en la propia cookie
# de sesión CIFRADA con Fernet (`cred_blob`, misma DB_ENCRYPTION_KEY que el
# resto): cuando el proceso arranca de cero y no encuentra la clave en memoria,
# la repone desde ahí y la sesión sigue viva.
#
# Qué se acepta y qué no con esto:
#   - La cookie de sesión de Flask está FIRMADA, no cifrada: por eso el password
#     no va en claro adentro, va como blob Fernet. Con la cookie sola no se lee:
#     hace falta DB_ENCRYPTION_KEY, que está en el server.
#   - El costo real: quien ROBE la cookie ya podía operar como el vendedor, pero
#     ahora esa cookie también sobrevive a un reinicio nuestro. Se mitiga con lo
#     que ya está: HttpOnly, SameSite=Lax y SESSION_COOKIE_SECURE=1 en prod.
#   - Sigue sin haber contraseñas guardadas de nuestro lado: si se cae la base o
#     alguien se lleva un dump, no hay credenciales del CRM adentro.
#
# Efecto lateral bueno: si algún día esto corre con varios workers (gunicorn),
# cada worker puede reponer la credencial desde la cookie en vez de quedarse sin
# ella según a qué proceso caiga el request.
_CREDENCIALES = {}
_credenciales_lock = threading.Lock()

# Versión del blob cifrado. Si algún día cambia el contenido, subir esto invalida
# los emitidos con el formato viejo (y esos vendedores reloguean una vez).
_CRED_BLOB_V = 1


class CredencialAusente(RuntimeError):
    """No tenemos la contraseña del CRM de esta cuenta en memoria. No es un
    rechazo del CRM: es que el vendedor no está logueado (o se reinició el
    servicio) y hay que pedírsela de nuevo."""

    # Se levanta antes de mandar nada: la orden se puede guardar y reintentar
    # sin riesgo de duplicarla. Ver _seguro_de_reintentar.
    pre_envio = True


def _cred_ttl():
    return app.config["PERMANENT_SESSION_LIFETIME"].total_seconds()


def _purgar_credenciales(ahora):
    """Saca las vencidas. Se llama en cada acceso: son pocas (una por vendedor
    logueado) y así no hace falta un hilo de limpieza."""
    ttl = _cred_ttl()
    for k, v in list(_CREDENCIALES.items()):
        if ahora - v["ts"] > ttl:
            del _CREDENCIALES[k]


def _guardar_credencial(account_id, password):
    """Guarda la contraseña recién tipeada y devuelve la clave para la sesión.

    Además deja el respaldo cifrado en la sesión, que es lo que permite reponerla
    después de un reinicio del proceso."""
    clave = secrets.token_urlsafe(32)
    with _credenciales_lock:
        _purgar_credenciales(time.time())
        _CREDENCIALES[clave] = {"account_id": account_id, "password": password,
                                "ts": time.time()}
    if has_request_context():
        session["cred_blob"] = _cifrar_credencial(account_id, password)
    return clave


def _cifrar_credencial(account_id, password) -> str:
    """La credencial como blob Fernet para meterla en la cookie de sesión.

    Si falla el cifrado (falta la clave, cryptography rota) devuelve "" y no
    rompe nada: el sistema queda como estaba antes, o sea credencial solo en
    memoria y relogin después de un reinicio.
    """
    try:
        from common.crypto import encrypt as _encrypt
        return _encrypt(json.dumps({"v": _CRED_BLOB_V, "a": account_id,
                                    "p": password, "ts": int(time.time())}))
    except Exception as e:
        print(f"[login] no pude cifrar la credencial de sesión ({e})", flush=True)
        return ""


def _reponer_credencial(account_id):
    """Vuelve a poner en memoria la credencial a partir del blob de la cookie.

    Es el camino de después de un reinicio: la cookie sigue viva, la memoria
    está vacía. Devuelve la contraseña, o "" si el blob no está, no descifra
    (clave rotada), es de otra cuenta o ya venció.
    """
    if not has_request_context():
        return ""
    blob = session.get("cred_blob")
    if not blob:
        return ""
    try:
        from common.crypto import decrypt as _decrypt
        datos = json.loads(_decrypt(blob) or "{}")
    except Exception:
        return ""
    password = datos.get("p") or ""
    cuenta = datos.get("a")
    if datos.get("v") != _CRED_BLOB_V or not password:
        return ""
    # Mismo control que en memoria: una cookie de otra cuenta no presta su
    # contraseña.
    if account_id and cuenta != account_id:
        return ""
    try:
        emitido = float(datos.get("ts") or 0)
    except (TypeError, ValueError):
        return ""
    if time.time() - emitido > _cred_ttl():
        return ""

    clave = session.get("cred_key") or secrets.token_urlsafe(32)
    session["cred_key"] = clave
    # El blob se re-emite con fecha de hoy: si no, la sesión sería de 30 días
    # desde el LOGIN y no de 30 días de inactividad, que es la política (ver
    # PERMANENT_SESSION_LIFETIME + SESSION_REFRESH_EACH_REQUEST).
    session["cred_blob"] = _cifrar_credencial(cuenta, password)
    with _credenciales_lock:
        _purgar_credenciales(time.time())
        _CREDENCIALES[clave] = {"account_id": cuenta, "password": password,
                                "ts": time.time()}
    print(f"[login] credencial repuesta desde la cookie (cuenta {cuenta})", flush=True)
    return password


def _credencial_de_sesion(account_id):
    """La contraseña del CRM del vendedor logueado, o "" si no está disponible.

    Se valida que la entrada sea de ESTA cuenta: la clave sale de la cookie, y
    una cookie vieja de otra cuenta no puede terminar prestando su contraseña.
    Fuera de un request (hilos de fondo) no hay sesión y devuelve "" — a
    propósito: ya no hay operaciones automáticas contra el CRM.
    """
    if not has_request_context():
        return ""
    clave = session.get("cred_key")
    if not clave:
        # Sin clave en la cookie no hay nada en memoria que buscar, pero el blob
        # puede estar igual (sesión de antes de un reinicio).
        return _reponer_credencial(account_id)
    with _credenciales_lock:
        entry = _CREDENCIALES.get(clave)
        if entry and time.time() - entry["ts"] > _cred_ttl():
            del _CREDENCIALES[clave]
            entry = None
        if entry and account_id and entry["account_id"] != account_id:
            return ""
        if entry:
            return entry["password"]
    # No está en memoria: o se reinició el proceso, o se purgó. El blob cifrado
    # de la cookie la repone sin hacer reloguear al vendedor.
    return _reponer_credencial(account_id)


# El agente automático (ver la sección "Agente automático") opera sin el
# vendedor delante, con la contraseña que la cuenta dejó guardada al prenderlo.
# Solo la usa el código que corre DENTRO de `_como_agente(account_id)`: el resto
# del panel sigue sin tocar contraseñas guardadas, así que una cuenta con el
# agente prendido no queda "logueada para siempre" en el navegador.
import contextvars
_agente_cuenta = contextvars.ContextVar("agente_cuenta", default=None)


@contextmanager
def _como_agente(account_id):
    marca = _agente_cuenta.set(account_id)
    try:
        yield
    finally:
        _agente_cuenta.reset(marca)


def _credencial_del_agente(account_id):
    if account_id is None or _agente_cuenta.get() != account_id or _repo is None:
        return ""
    try:
        return _repo.password_del_agente(account_id)
    except Exception as e:
        print(f"[agente] no pude leer la contraseña guardada: {e!r}", flush=True)
        return ""


def _olvidar_credencial():
    """Borra la contraseña del vendedor que se está deslogueando: la de memoria
    y el respaldo cifrado de la cookie. Si quedara el blob, el logout no serviría
    de nada (la próxima visita la repondría)."""
    if not has_request_context():
        return
    session.pop("cred_blob", None)
    clave = session.pop("cred_key", None)
    if not clave:
        return
    with _credenciales_lock:
        _CREDENCIALES.pop(clave, None)


def _account_crm_cfg(account_id):
    """Credenciales del CRM de la cuenta (vendedor). Cae al .env global si no hay
    cuenta / DB. La URL siempre queda seteada.

    La contraseña NO viene de la DB (ya no se guarda): se toma del almacén en
    memoria de la sesión del vendedor. Si no está, `crm_password` queda vacía y
    el login contra el CRM falla con CredencialAusente, que el front traduce a
    "volvé a iniciar sesión".
    """
    if _repo is not None and account_id:
        try:
            cfg = _repo.get_account_crm_config(account_id)
            if cfg and cfg.get("crm_email"):
                cfg["crm_password"] = (_credencial_de_sesion(account_id)
                                       or _credencial_del_agente(account_id))
                cfg["crm_url"] = cfg.get("crm_url") or GROWI_CRM_URL
                # El proxy es infra COMPARTIDA (la IP de salida estable).
                # OJO: acá decía que el CRM tenía esa IP "en whitelist". Es
                # FALSO y confunde el diagnóstico: el CRM acepta el login desde
                # cualquier IP (verificado). Lo que hace es atar la sesión a la
                # IP del login, y Railway rota la suya entre requests: por eso
                # hace falta un proxy ESTABLE, no uno autorizado.
                # Si la cuenta del vendedor no lo tiene cargado, usamos el del .env;
                # sin esto sus pedidos salen directos y el CRM los bloquea (por eso
                # solo andaba el admin, que usa la config del .env).
                cfg["crm_proxy"] = cfg.get("crm_proxy") or _GROWI_PROXY_URL
                return cfg
        except Exception as e:
            print(f"[growi-web] no pude leer config de cuenta {account_id} ({e})", flush=True)
    return _env_crm_cfg()


class GrowiAuthError(RuntimeError):
    """El CRM no nos dejó entrar. Existe para que el front muestre el motivo en
    vez de un `401 Unauthorized` pelado.

    `pre_envio` dice si esto pasó ANTES de mandar la orden. Importa mucho: si el
    login falló, al envío no llegó nada y la orden se puede guardar para
    reintentarla sin riesgo. Si en cambio la sesión se cayó DESPUÉS de que el
    POST saliera, no sabemos si el CRM lo procesó, y ahí reintentar puede
    cobrarle dos veces al cliente. Por defecto False: el que sabe que es seguro
    tiene que decirlo explícitamente.

    `rechazo` distingue "el CRM dijo que esas credenciales no" (401/403/422) de
    "el CRM no pudo contestar" (429, 5xx): lo primero es la contraseña, lo
    segundo no es culpa del vendedor."""

    pre_envio = False
    rechazo = False


class GrowiApiError(RuntimeError):
    """El CRM contestó, pero con un error (4xx/5xx). El texto es el `message`
    que manda la API, que ya viene escrito en castellano para el usuario."""

    def __init__(self, status, mensaje, cuerpo=None):
        super().__init__(mensaje)
        self.status = status
        self.cuerpo = cuerpo


# ── CRM v2 ─────────────────────────────────────────────────────────────────────
# El 01/12/26 Growi reemplazó el CRM entero: las páginas PHP con cookie de sesión
# (login.php, trafico.php, traer_campanas.php, enviar_trafico.php…) ya no
# existen y todas las rutas devuelven la SPA nueva. Ahora hay una API REST en
# /api/v1 con login por JSON y token Bearer (vence a la hora; el CRM manda
# `expira_en`). Ya no hay x-growi-token ni sesión atada a la IP: el 401 es la
# única señal de sesión caída y significa que el request NO se procesó.
_API = "/api/v1"
# El panel de Growi manda una "huella" del navegador en cada request
# (plataforma|navegador|idioma). La mandamos igual que un Chrome de escritorio.
_GROWI_HUELLA = "MacIntel|Chrome 149|es-AR"
# Margen para renovar el token antes de que venza, en vez de comerse el 401.
_MARGEN_TOKEN = 60


# Cuántos logins contra el CRM llevamos por credencial, con su hora. Sirve para
# una sola cosa, pero importante: saber si cuando el CRM nos rebota veníamos de
# hacerle muchos logins seguidos (un throttle se ve igual que una contraseña
# mala). Sin este contador no hay forma de distinguir una cosa de la otra.
_LOGINS_RECIENTES = {}
_logins_lock = threading.Lock()
VENTANA_LOGINS = 600.0     # 10 minutos


def _anotar_login(clave):
    """Registra un login y devuelve cuántos van en los últimos 10 minutos."""
    ahora = time.time()
    with _logins_lock:
        hist = [t for t in _LOGINS_RECIENTES.get(clave, []) if ahora - t < VENTANA_LOGINS]
        hist.append(ahora)
        _LOGINS_RECIENTES[clave] = hist
        return len(hist)


def _mensaje_api(resp):
    """El motivo que da la API en un error (ver common/ordenes.py)."""
    try:
        d = resp.json()
    except Exception:
        d = None
    return _ordenes.mensaje_error_api(d, resp.status_code)


def _growi_login_with(cfg, account_id=None):
    """Abre una sesión autenticada contra el CRM con las credenciales dadas.

    Devuelve un requests.Session que ya lleva el Bearer en los headers, con
    `growi_expira` (epoch) y `growi_user` (el usuario que devolvió el login).
    Lanza GrowiAuthError si el CRM rechaza, CredencialAusente si no tenemos la
    contraseña y ConnectionError si no hay ruta por ningún proxy."""
    url = cfg.get("crm_url") or GROWI_CRM_URL
    # Sin contraseña no se intenta el login: el CRM contestaría "credenciales
    # inválidas" y el vendedor leería "revisá tu usuario y contraseña", que es
    # una causa equivocada. Lo que pasa es que su sesión no tiene la credencial
    # en memoria (se deslogueó, venció, o se reinició el servicio).
    if not cfg.get("crm_password"):
        raise CredencialAusente(
            "Tu sesión ya no tiene la contraseña de Growi. Volvé a iniciar "
            "sesión para poder cargar órdenes.")
    # El CRM nuevo no ata la sesión a la IP, pero el proxy sigue siendo la
    # salida conocida del sistema; se respeta igual, con failover.
    pool = ProxyPool(cfg.get("crm_proxy") or "")
    ultimo_error = None
    email = cfg.get("crm_email") or "(sin email)"
    logins = _anotar_login(_clave_sesion(cfg))

    for proxy in pool.candidatos():
        s = requests.Session()
        s.headers.update({"user-agent": _GROWI_USER_AGENT,
                          "accept": "application/json",
                          "x-growi-huella": _GROWI_HUELLA})
        s.proxies.update(proxies_de(proxy))
        try:
            r = s.post(f"{url}{_API}/auth/login",
                       json={"usuario": cfg.get("crm_email", ""),
                             "password": cfg.get("crm_password", "")},
                       timeout=(5, 15))
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            ultimo_error = e
            pool.marcar_muerto(proxy)
            print(f"[growi-web] proxy caído, pruebo el siguiente ({e.__class__.__name__})",
                  flush=True)
            continue
        pool.marcar_vivo(proxy)

        datos = {}
        if r.status_code == 200:
            try:
                datos = r.json() or {}
            except ValueError:
                datos = {}
        token = datos.get("token") if isinstance(datos, dict) else None
        if token:
            s.headers["authorization"] = f"Bearer {token}"
            try:
                vida = float(datos.get("expira_en") or 3600)
            except (TypeError, ValueError):
                vida = 3600.0
            s.growi_expira = time.time() + vida
            s.growi_user = datos.get("user") or {}
            return s

        detalle = (f"El CRM no dejó entrar a {email} "
                   f"(login → {r.status_code}: {_mensaje_api(r)}; "
                   f"{logins} login/s en los últimos 10 min).")
        print(f"[growi-web] {detalle}", flush=True)
        # Falla en el login: al envío no salió nada todavía, así que la orden
        # es segura de guardar y reintentar.
        err = GrowiAuthError(detalle)
        err.pre_envio = True
        err.rechazo = r.status_code in (401, 403, 422)
        raise err

    raise requests.exceptions.ConnectionError(
        f"No hay ruta hasta el CRM por ninguno de los proxies configurados "
        f"({ultimo_error.__class__.__name__ if ultimo_error else 'sin detalle'})"
    )


def _idvendedor_del_crm(account_id):
    """El ID de vendedor que el CRM le reconoce a esta cuenta: el id del usuario
    logueado (GET /auth/me). Devuelve "" si no se pudo averiguar; nunca lanza."""
    try:
        me = (_api("GET", "/auth/me", account_id=account_id) or {}).get("data") or {}
        return str(me.get("id") or "")
    except CredencialAusente:
        return ""
    except Exception as e:
        print(f"[cuenta {account_id}] no pude averiguar el idvendedor: {e!r}", flush=True)
        return ""


def _refrescar_idvendedor(account_id):
    """Guarda en la cuenta el idvendedor que dice el CRM. Silencioso ante
    cualquier error: que falle esto no puede impedirle a nadie entrar."""
    if _repo is None or not account_id:
        return
    try:
        idv = _idvendedor_del_crm(account_id)
        if idv:
            _repo.guardar_idvendedor(account_id, idv)
    except Exception as e:
        print(f"[login] no pude guardar el idvendedor de {account_id}: {e!r}", flush=True)


def _growi_validate_credentials(cfg):
    """Chequea las credenciales contra el CRM y distingue los dos "no" posibles:

      "ok"          → el login en Growi es posible (adentro);
      "invalid"     → el CRM nos rebotó: usuario o contraseña incorrectos;
      "unreachable" → no pudimos hablar con el CRM (caído, proxy, timeout,
                      throttle). NO es culpa del usuario, así que no lo tratamos
                      como pass errónea.
    """
    try:
        _growi_login_with(cfg)
        return "ok"
    except GrowiAuthError as e:
        if e.rechazo:
            print(f"[auth] credenciales rechazadas para {cfg.get('crm_email')}: {e}", flush=True)
            return "invalid"
        print(f"[auth] el CRM no pudo validar a {cfg.get('crm_email')}: {e}", flush=True)
        return "unreachable"
    except CredencialAusente:
        return "invalid"
    except Exception as e:
        print(f"[auth] no pude hablar con el CRM al validar credenciales ({e!r})", flush=True)
        return "unreachable"


# Un lock por credencial para abrir sesión. Sin esto, dos requests a la vez de
# la misma cuenta disparan dos logins simultáneos contra el CRM; con el lock, el
# segundo espera y reusa la sesión abierta.
_growi_sessions_lock = threading.Lock()
_growi_login_locks = {}


def _clave_sesion(cfg):
    """Identidad de una sesión del CRM: a qué CRM y con qué usuario. Dos cuentas
    con el mismo usuario de Growi comparten sesión."""
    return ((cfg.get("crm_url") or GROWI_CRM_URL).rstrip("/").lower(),
            (cfg.get("crm_email") or "").strip().lower())


def _lock_de_sesion(clave):
    with _growi_sessions_lock:
        lock = _growi_login_locks.get(clave)
        if lock is None:
            lock = _growi_login_locks[clave] = threading.Lock()
        return lock


def _abrir_sesion(cfg, account_id=None):
    """Loguea y guarda la sesión bajo su credencial. Devuelve la entrada."""
    entry = {"session": _growi_login_with(cfg, account_id=account_id), "cfg": cfg}
    _growi_sessions[_clave_sesion(cfg)] = entry
    return entry


def _token_por_vencer(entry):
    return getattr(entry["session"], "growi_expira", 0) - time.time() < _MARGEN_TOKEN


def _olvidar_sesion(cfg):
    _growi_sessions.pop(_clave_sesion(cfg), None)


def _olvidar_sesion_de_cuenta(account_id):
    """Tira la sesión cacheada de una cuenta. Se resuelve por credencial, así que
    hay que llamarla ANTES de cambiarle el email/password a la cuenta: después ya
    no se puede calcular la clave vieja."""
    try:
        _olvidar_sesion(_account_crm_cfg(account_id))
    except Exception as e:
        print(f"[growi-web] no pude invalidar la sesión de la cuenta {account_id} ({e})",
              flush=True)


def _get_growi_session(account_id):
    cfg = _account_crm_cfg(account_id)
    clave = _clave_sesion(cfg)
    entry = _growi_sessions.get(clave)
    if entry is not None and not _token_por_vencer(entry):
        return entry
    with _lock_de_sesion(clave):
        # Otro hilo pudo haberla abierto (o renovado) mientras esperábamos.
        entry = _growi_sessions.get(clave)
        if entry is None or _token_por_vencer(entry):
            entry = _abrir_sesion(cfg, account_id=account_id)
        return entry


def _crm_base(account_id=None):
    """URL base del CRM de la cuenta logueada. Cae al .env.

    has_request_context: también se llama desde hilos de fondo, donde tocar
    `session` explota.
    """
    if account_id is None:
        account_id = session.get("account_id") if has_request_context() else None
    if _repo is not None and account_id:
        try:
            cfg = _repo.get_account_crm_config(account_id)
            if cfg and cfg.get("crm_url"):
                return cfg["crm_url"]
        except Exception:
            pass
    return GROWI_CRM_URL


def _growi_sesion_caida(resp) -> bool:
    """¿La API nos rechazó el token? Es un 401 y nada más: el CRM nuevo no
    redirige al login, y un 401 lo corta el middleware de auth ANTES de tocar
    nada, así que reintentarlo (incluso el envío de órdenes) es seguro."""
    return resp.status_code == 401


def _respuesta_de_orden_valida(resp) -> bool:
    """True si el CRM ya nos contestó como CRM sobre una orden (trae
    `insertadas`). Si vino eso, el pedido se procesó: reintentarlo cargaría la
    orden dos veces. Es el cinturón de seguridad del reintento."""
    try:
        data = resp.json()
    except Exception:
        return False
    return isinstance(data, dict) and "insertadas" in data


# Solo se audita el ENVÍO DE ÓRDENES. El resto del tráfico al CRM (la hora del
# server, el listado de campañas, el login) son consultas de apoyo que se
# repiten todo el tiempo y no mueven plata: trazarlas llenaba la tabla de ruido.
_PATH_ENVIO_ORDENES = f"{_API}/trafico/enviar"


class _SinTraza:
    """Traza de mentira para las llamadas que no se auditan: mismo API, no hace
    nada. Evita llenar _growi_request de `if hay_traza`."""

    def headers(self, *a, **kw): pass
    def respuesta(self, *a, **kw): pass
    def fallo(self, *a, **kw): pass
    def intento(self, *a, **kw): pass
    def via(self, *a, **kw): pass
    def datos(self, *a, **kw): pass


@contextmanager
def _sin_traza():
    yield _SinTraza()


def _growi_request(method, path, account_id=None, **kwargs):
    """Request autenticado contra el CRM de la cuenta, reintentando con login
    fresco si el token no vale (401). account_id explícito o el de la sesión.

    `path` es la ruta completa (con /api/v1). Todo el tráfico al CRM pasa por
    acá, así que es también el único lugar donde hay que auditar: el envío de
    órdenes queda en `growi_calls` con lo que se mandó, lo que contestaron y
    cuántos relogins costó.
    """
    if account_id is None:
        account_id = session.get("account_id") if has_request_context() else None
    es_envio = path.split("?")[0] == _PATH_ENVIO_ORDENES
    # El envío de órdenes tiene su propio timeout: una tanda de 100+ comentarios
    # tarda bastante más que una consulta.
    timeout = kwargs.pop("timeout", (10, 60) if es_envio else 15)
    entry = _get_growi_session(account_id)
    traza = (
        trazar("enviar_trafico", method, f"{_crm_base(account_id)}{path}",
               payload=kwargs.get("json"), account_id=account_id,
               user_id=session.get("user_id") if has_request_context() else None,
               username=session.get("username") if has_request_context() else None)
        if es_envio else _sin_traza()
    )
    with traza as tr:
        tr.headers(kwargs.get("headers"))
        for intento in range(1, 4):
            tr.intento(intento)
            url = entry["cfg"].get("crm_url") or GROWI_CRM_URL
            tr.via(entry["cfg"].get("crm_proxy"))
            resp = entry["session"].request(
                method, f"{url}{path}", timeout=timeout, **kwargs
            )
            if not _growi_sesion_caida(resp):
                tr.respuesta(resp)
                return resp
            # Cinturón de seguridad: si igual vino la respuesta de una orden
            # procesada, no se reintenta (duplicaría la carga).
            if es_envio and _respuesta_de_orden_valida(resp):
                tr.respuesta(resp)
                return resp
            print(f"[growi-web] token rechazado (401) en intento {intento}/3 para "
                  f"{path} (cuenta {account_id}), relogueando", flush=True)
            _olvidar_sesion(entry["cfg"])
            entry = _abrir_sesion(_account_crm_cfg(account_id), account_id=account_id)
        # Cada relogin abrió bien (si no, _abrir_sesion habría levantado
        # GrowiAuthError) y el token nuevo se rechazó igual.
        raise GrowiAuthError(
            f"El CRM rechazó el token {intento} veces seguidas en {path}, aunque "
            "el login funciona. Puede que el usuario de Growi no tenga permiso "
            "para esa sección, o que la API haya vuelto a cambiar."
        )


def _api(method, path, account_id=None, **kwargs):
    """Atajo para la API del CRM: `path` sin el /api/v1, devuelve el JSON ya
    parseado y convierte cualquier error de la API en GrowiApiError con el
    mensaje que mandó el CRM."""
    resp = _growi_request(method, f"{_API}{path}", account_id=account_id, **kwargs)
    try:
        data = resp.json()
    except ValueError:
        raise GrowiApiError(resp.status_code,
                            f"El CRM respondió algo que no es JSON (HTTP {resp.status_code}) "
                            f"en {path.split('?')[0]}")
    if resp.status_code >= 400:
        raise GrowiApiError(resp.status_code, _mensaje_api(resp), data)
    return data


def _growi_relogin(account_id=None):
    """Tira la sesión guardada del CRM y abre una nueva."""
    if account_id is None:
        account_id = session.get("account_id")
    cfg = _account_crm_cfg(account_id)
    _olvidar_sesion(cfg)
    return _abrir_sesion(cfg, account_id=account_id)


def _authenticate_db_user(identifier, password):
    """Login local contra la DB, para CUALQUIER rol (admin y vendedor).
    El admin opera sobre varias cuentas (elige el vendedor con ?vendedor=<id>), así
    que su sesión va sin account_id; el vendedor queda atado a su cuenta para que
    las operaciones del CRM y el registro de uso salgan bajo ella."""
    if _repo is None:
        return None
    try:
        u = _repo.authenticate_user(identifier, password)
        if u:
            return {"user_id": u["id"],
                    "account_id": None if u["is_admin"] else u.get("account_id"),
                    "username": u["username"],
                    "is_admin": u["is_admin"]}
    except Exception as e:
        print(f"[auth] DB no disponible, pruebo fallback ({e})", flush=True)
    return None


def _authenticate_admin_fallback(identifier, password):
    """Fallback anti-lockout con las credenciales del .env (si la DB no está o el
    admin no existe todavía)."""
    adm = LEGACY_ADMIN.get(identifier)
    if adm and adm["password"] == password:
        return {"user_id": None, "account_id": None,
                "username": identifier, "is_admin": True}
    return None


# ── Rate limiting del login ──────────────────────────────────────────────────
# En memoria (el web-service es un proceso único). Frena la fuerza bruta / el
# credential stuffing: sin esto, cada intento además golpea EN VIVO al CRM de
# Growi (_authenticate_vendedor valida la password contra el CRM real).
LOGIN_MAX_ATTEMPTS = int(os.environ.get("LOGIN_MAX_ATTEMPTS", "8"))
LOGIN_WINDOW_SEC = int(os.environ.get("LOGIN_WINDOW_SEC", "300"))   # 5 min
_login_attempts: dict[str, list[float]] = {}
_login_lock = threading.Lock()

MSG_DEMASIADOS = ("Demasiados intentos fallidos. Esperá unos minutos antes de "
                  "volver a probar.")


def _login_rate_key() -> str:
    """Clave por IP + email: no bloquea a toda la oficina por un solo atacante,
    pero sí frena el barrido contra una cuenta o desde una IP."""
    fwd = request.headers.get("X-Forwarded-For", "")
    ip = (fwd.split(",")[0].strip() if fwd else "") or (request.remote_addr or "?")
    email = (request.form.get("username", "") or "").strip().lower()
    return f"{ip}|{email}"


def _login_throttled(key: str) -> bool:
    now = time.time()
    with _login_lock:
        # Purga oportunista para que el dict no crezca sin fin.
        if len(_login_attempts) > 5000:
            for k in [k for k, v in _login_attempts.items()
                      if not v or now - v[-1] > LOGIN_WINDOW_SEC]:
                _login_attempts.pop(k, None)
        hist = [t for t in _login_attempts.get(key, []) if now - t < LOGIN_WINDOW_SEC]
        _login_attempts[key] = hist
        return len(hist) >= LOGIN_MAX_ATTEMPTS


def _login_register_fail(key: str) -> None:
    with _login_lock:
        _login_attempts.setdefault(key, []).append(time.time())


def _login_reset(key: str) -> None:
    with _login_lock:
        _login_attempts.pop(key, None)


MSG_CREDENCIALES = "Usuario o contraseña incorrectos"
MSG_PENDIENTE = ("Tus credenciales de Growi son correctas, pero tu acceso todavía no "
                 "está habilitado. Enviamos tu solicitud al administrador para que la "
                 "verifique; vas a poder entrar en cuanto la apruebe.")
MSG_RECHAZADO = ("Tu acceso a la plataforma está restringido por el administrador. "
                 "Contactate con él si creés que es un error.")
MSG_CRM_CAIDO = ("No pudimos verificar tus credenciales con Growi en este momento. "
                 "Probá de nuevo en unos minutos.")


def _authenticate_vendedor(email, password):
    """Login del vendedor por credenciales de Growi. Valida la password EN VIVO
    contra el CRM y después mira la habilitación de su cuenta. Devuelve
    (dict_de_sesión|None, mensaje_de_error|None):

      - cuenta aprobada + credenciales válidas → entra;
      - cuenta pendiente o restringida        → no entra, con el mensaje del caso;
      - sin cuenta + credenciales válidas     → se autoregistra como PENDIENTE y
        queda a la espera de que el admin la apruebe desde el panel.
    """
    if _repo is None:
        return None, None
    try:
        acc = _repo.get_account_by_crm_email(email)
    except Exception as e:
        print(f"[auth] no pude buscar la cuenta por email ({e})", flush=True)
        return None, None

    cfg = {
        "crm_url": (acc.get("crm_url") if acc else None) or GROWI_CRM_URL,
        "crm_email": email,
        "crm_password": password,
        "crm_proxy": (acc.get("crm_proxy") if acc else None) or _GROWI_PROXY_URL or None,
    }
    # La solicitud de acceso se manda SOLO si el login en Growi es posible. Si el
    # CRM rebota las credenciales, es contraseña incorrecta y no se registra nada.
    check = _growi_validate_credentials(cfg)
    if check == "unreachable":
        return None, MSG_CRM_CAIDO
    if check != "ok":
        # Credenciales inválidas: no revelamos si la cuenta existe ni en qué estado
        # está; es el mismo mensaje que cualquier login fallido.
        return None, None

    if acc is None:
        # Primer ingreso: se autoregistra y espera la verificación del admin.
        try:
            nueva = _repo.create_pending_vendedor(
                crm_email=email,
                crm_url=GROWI_CRM_URL, crm_proxy=_GROWI_PROXY_URL or "")
            print(f"[auth] solicitud de acceso creada para {email} (cuenta {nueva['id']})", flush=True)
        except Exception as e:
            print(f"[auth] no pude registrar la solicitud de {email} ({e})", flush=True)
        return None, MSG_PENDIENTE

    estado = acc.get("status") or "approved"
    if estado == "pending":
        return None, MSG_PENDIENTE
    if estado == "rejected" or not acc.get("active"):
        return None, MSG_RECHAZADO

    # Credenciales válidas y cuenta habilitada. La password no se persiste de
    # nuestro lado: el llamador la mete en el almacén de la sesión —memoria del
    # proceso + blob cifrado en la cookie— (ver _guardar_credencial). Acá solo se
    # limpia la sesión cacheada vieja de esta cuenta, para que las próximas
    # operaciones usen la recién validada.
    _olvidar_sesion_de_cuenta(acc["id"])
    return {"user_id": None, "account_id": acc["id"],
            "username": acc.get("crm_email") or email, "is_admin": False}, None


def _authenticate(identifier, password):
    """Devuelve (dict de sesión|None, mensaje de error|None). Orden: usuario de la
    DB (admin o vendedor) → fallback anti-lockout del .env → vendedor por
    credenciales de Growi (que además resuelve el alta pendiente)."""
    user = _authenticate_db_user(identifier, password)
    if user:
        return user, None
    admin = _authenticate_admin_fallback(identifier, password)
    if admin:
        return admin, None
    user, error = _authenticate_vendedor(identifier.strip().lower(), password)
    return user, error


def _current_user():
    return {
        "user_id": session.get("user_id"),
        "account_id": session.get("account_id"),
        "username": session.get("username"),
        "is_admin": session.get("is_admin", False),
    }


def _tipo_producto(nombre):
    """Clasifica el nombre del producto del CRM en likes/views/shares/reposts/
    saves/reach (o None). Espeja _tipoProducto() del front para que lo registrado
    coincida con lo que la tirada automática consulta después."""
    n = (nombre or "").lower()
    if "like" in n or "me gusta" in n:
        return "likes"
    if any(k in n for k in ("view", "reproduc", "visualiz", "vista")):
        return "views"
    # Reposts antes que shares: en el CRM aparecen como "Reposteos"/"Repost" y
    # algunos nombres los mezclan con "compartir".
    if any(k in n for k in ("repost", "reposte", "requeteo")):
        return "reposts"
    if any(k in n for k in ("save", "guardad", "guardar")):
        return "saves"
    if any(k in n for k in ("reach", "alcance")):
        return "reach"
    # Followers no está en los rangos por cliente (RANGE_KEYS), así que el front
    # no lo clasifica; acá sí, para que el envío quede bien registrado en el uso.
    if any(k in n for k in ("follower", "seguidor")):
        return "followers"
    if "share" in n or "compart" in n:
        return "shares"
    return None


def _log_uso(action, post_url=None, client_ig_username=None, qty=None, product_type=None,
             account_id=None):
    """Registra una acción del vendedor logueado (o de la cuenta que se pasa, para
    el agente automático, que no tiene sesión). Silencioso ante cualquier error."""
    if _repo is None:
        return
    try:
        en_request = has_request_context()
        _repo.log_usage(
            account_id=account_id or (session.get("account_id") if en_request else None),
            user_id=session.get("user_id") if en_request and not account_id else None,
            action=action,
            client_ig_username=client_ig_username,
            post_url=post_url,
            qty=qty,
            product_type=product_type,
        )
    except Exception as e:
        print(f"[usage] no pude registrar '{action}' ({e})", flush=True)


@app.before_request
def _invalidar_sesiones_viejas():
    """Si la cookie no trae el sello actual, la sesión es de un deploy anterior:
    se limpia y el usuario vuelve a loguear (una sola vez por sello)."""
    if session.get("logged_in") and session.get("stamp") != SESSION_STAMP:
        session.clear()


# Rutas que se sirven aunque no haya sesión (o justamente para recuperarla).
# El link de aprobación del agente se abre desde Telegram: el token es el
# permiso, y funciona aunque la sesión del navegador esté a medias.
_SIN_SESION_CRM = {"login", "logout", "static", "ayuda_page", "ayuda_ordenes_page",
                   "agente_post_page"}


def _sesion_crm_perdida():
    """True si la cookie dice "logueado" pero ya no tenemos la contraseña del CRM.

    Pasa siempre que se reinicia el web-service: `_CREDENCIALES` vive en memoria
    del proceso y la cookie de Flask sobrevive 30 días. El vendedor entraba, veía
    la pantalla completa, cargaba el link, elegía comentarios y recién ahí
    reventaba. El admin no tiene account_id (opera con la config del .env), así
    que no se le pide credencial en memoria.
    """
    if not session.get("logged_in"):
        return False
    account_id = session.get("account_id")
    if not account_id:
        return False
    return not _credencial_de_sesion(account_id)


@app.before_request
def _exigir_sesion_crm():
    """Manda al login ANTES de servir la página si la sesión del CRM ya no sirve.

    Va en before_request y no en cada vista a propósito: el chequeo reactivo
    (401 con `relogin`) solo salta cuando algo toca el CRM, o sea después de que
    el vendedor ya cargó el link y laburó. Acá se corta en el primer request.
    """
    if request.endpoint in _SIN_SESION_CRM:
        return None
    # Las /api/ NO se tocan acá, a propósito, y esto es más sutil de lo que
    # parece. Cortarlas de entrada rompía dos cosas:
    #   1) /api/stream/<job_id> es el único endpoint sin @require_login, justo
    #      para que la reconexión sobreviva a un reinicio; atajarlo tiraba la
    #      tanda ya generada y los tokens ya pagados.
    #   2) _respuesta_relogin() limpia la sesión, así que un GET cualquiera
    #      dejaba sin cookie al POST /api/publicar que venía después: moría en
    #      require_login ("No autenticado") sin llegar al except que guarda la
    #      orden en "Órdenes que no entraron". Se perdía justo lo que el carve-out
    #      de POST quería salvar.
    # Las APIs ya tienen su camino: CredencialAusente → _respuesta_relogin →
    # el interceptor de app.js manda al login. Acá solo se ataja la NAVEGACIÓN.
    if request.path.startswith("/api/"):
        return None
    if request.method not in ("GET", "HEAD"):
        return None
    if not _sesion_crm_perdida():
        return None
    # Sin limpiar la sesión: de eso se encarga login(). Limpiarla acá dejaba a
    # las otras pestañas sin cookie, y sus 401 pasaban a ser "No autenticado"
    # pelados —sin la marca `relogin`—, así que nadie las llevaba al login.
    volver = request.full_path if request.query_string else request.path
    return redirect(url_for("login", motivo="sesion_crm", next=volver))


def require_login(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not session.get("logged_in"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "No autenticado"}), 401
            return redirect(url_for("login"))
        return fn(*a, **kw)
    return wrapper


def require_admin(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not session.get("logged_in"):
            return jsonify({"error": "No autenticado"}), 401
        if not session.get("is_admin"):
            return jsonify({"error": "Requiere permisos de administrador"}), 403
        return fn(*a, **kw)
    return wrapper


def _recordar_usuario(resp, username):
    """Deja el usuario cifrado en una cookie propia para precargar el login. Si
    algo falla al cifrar (falta la clave), no rompe el login: se sigue sin
    recordar.

    Solo el usuario: la contraseña es la del CRM de Growi y no se guarda en
    ningún lado (ver REMEMBER_USER_COOKIE). El formato del payload se mantiene
    por compatibilidad con las cookies ya emitidas.
    """
    try:
        from common.crypto import encrypt as _encrypt
        blob = _encrypt(json.dumps({"u": username}))
    except Exception as e:
        print(f"[login] no pude recordar el usuario ({e})", flush=True)
        return resp
    resp.set_cookie(
        REMEMBER_USER_COOKIE, blob,
        max_age=REMEMBER_USER_DAYS * 24 * 3600,
        httponly=True,           # el JS de la página no puede leerla
        samesite="Lax",
        secure=app.config["SESSION_COOKIE_SECURE"],
    )
    return resp


def _usuario_recordado():
    """El usuario guardado en la cookie, o "" si no hay / no descifra.

    Las cookies emitidas por versiones anteriores traen además la contraseña en
    la clave "p": se ignora deliberadamente, no se lee ni se devuelve. La cookie
    se reescribe sin ella en el próximo login.
    """
    blob = request.cookies.get(REMEMBER_USER_COOKIE, "")
    if not blob:
        return ""
    try:
        from common.crypto import decrypt as _decrypt
        return json.loads(_decrypt(blob) or "{}").get("u", "")
    except Exception:
        # Cookie vieja (formato anterior), corrupta o cifrada con otra clave.
        return ""


@app.route("/login", methods=["GET", "POST"])
def login():
    # Sesión sin la contraseña del CRM: no sirve para operar, así que no se lo
    # rebota a la home (de ahí lo devolvían acá y quedaba un ida y vuelta).
    #
    # Y NO se limpia acá, aunque tiente: borrar la cookie desde el GET del login
    # se la borra a TODO el navegador, o sea también a las otras pestañas que el
    # vendedor dejó abiertas con la tanda ya generada. Sus fetch pasan a contestar
    # "No autenticado" pelado —sin la marca `relogin`—, así que el interceptor de
    # app.js no las lleva a ningún lado: quedan colgadas, y el POST de publicar
    # deja de guardar la orden en "Órdenes que no entraron". El POST de más abajo
    # pisa todas las claves igual, así que la sesión muerta no sobrevive al login.
    if session.get("logged_in") and not _sesion_crm_perdida():
        return redirect(url_for("index"))
    error = None
    error_kind = "error"
    # Si venció la sesión, el campo de usuario ya viene cargado; la contraseña
    # la tipea siempre (o la completa el navegador, si él la guardó).
    username = _usuario_recordado()
    olvidar = False
    status = 200
    # Llegó redirigido porque se quedó sin la contraseña del CRM en memoria. Sin
    # este aviso, el login aparece de la nada en medio de una carga de órdenes y
    # parece que se rompió algo.
    if request.method == "GET" and request.args.get("motivo") == "sesion_crm":
        error = ("Tu sesión venció y hay que abrirla de nuevo contra Growi. "
                 "Si estabas cargando una orden, quedó guardada: la vas a "
                 "encontrar en 'Órdenes que no entraron'.")
        error_kind = "info"
    if request.method == "POST":
        rate_key = _login_rate_key()
        if _login_throttled(rate_key):
            # Ni intentamos autenticar: no gastamos un request contra el CRM.
            username = request.form.get("username", "").strip()
            error, error_kind, status = MSG_DEMASIADOS, "error", 429
        else:
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            user, auth_error = _authenticate(username, password)
            if user:
                _login_reset(rate_key)   # login OK: no arrastra intentos fallidos
                session.permanent = True  # dura PERMANENT_SESSION_LIFETIME, no muere al cerrar
                session["stamp"] = SESSION_STAMP
                session["logged_in"] = True
                session["user_id"] = user["user_id"]
                session["account_id"] = user["account_id"]
                session["username"] = user["username"]
                session["is_admin"] = user["is_admin"]
                # La contraseña del CRM va a la memoria del proceso y, cifrada,
                # a la cookie de sesión (`cred_blob`) para que un reinicio no lo
                # eche del sistema. Es lo único que le permite operar contra
                # Growi, y muere con el logout o el vencimiento de la sesión.
                if user["account_id"]:
                    session["cred_key"] = _guardar_credencial(user["account_id"], password)
                    _refrescar_password_agente(user["account_id"], password)
                else:
                    # El admin no tiene cuenta: que no le quede colgada la clave
                    # de la sesión anterior (ahora que el login ya no hace clear).
                    session.pop("cred_key", None)
                    session.pop("cred_blob", None)
                # Al entrar, dejamos anotado en la cuenta el ID de vendedor que
                # el CRM le reconoce. Así el envío de órdenes lo lee de la base y
                # no depende de volver a parsear las campañas justo cuando el
                # vendedor aprieta Publicar. Va acá y no en _authenticate para
                # que valga por cualquier vía de login (Growi o usuario local).
                if user["account_id"]:
                    _refrescar_idvendedor(user["account_id"])
                destino = (request.form.get("next") or "").strip()
                if not (destino.startswith("/") and not destino.startswith("//")):
                    destino = url_for("index")
                return _recordar_usuario(redirect(destino), username)
            # Solo cuenta como intento de fuerza bruta la credencial equivocada.
            # Pendiente / restringido / CRM caído son credenciales válidas o un
            # problema nuestro: no penalizan al usuario.
            if auth_error is None:
                _login_register_fail(rate_key)
                # La credencial guardada ya no sirve (la cambió en el CRM):
                # borramos la cookie para no precargar siempre el usuario viejo.
                olvidar = True
            # auth_error explica el caso (pendiente de habilitación / acceso
            # restringido); sin él es un login fallido común.
            error = auth_error or MSG_CREDENCIALES
            # "Pendiente" no es un error del usuario: se muestra como aviso.
            error_kind = "info" if error == MSG_PENDIENTE else "error"
    resp = make_response(render_template("login.html", error=error, error_kind=error_kind,
                                         username=username,
                                         next=(request.values.get("next") or "")), status)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    if olvidar:
        resp.delete_cookie(REMEMBER_USER_COOKIE, samesite="Lax")
    return resp


@app.route("/logout")
def logout():
    # Primero la credencial (necesita leer la clave de la sesión), después la
    # sesión. Al revés, la contraseña quedaría huérfana en memoria hasta vencer.
    _olvidar_credencial()
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
def index():
    if not session.get("logged_in"):
        return redirect(url_for("login"))
    resp = make_response(render_template(
        "index.html",
        is_admin=session.get("is_admin", False),
        username=session.get("username", ""),
        show_agente=_es_cuenta_facu_panel(),
    ))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp


@app.route("/followers")
def followers_page():
    """Generador de followers: pantalla propia, al lado del de comentarios."""
    if not session.get("logged_in"):
        return redirect(url_for("login"))
    resp = make_response(render_template(
        "followers.html",
        is_admin=session.get("is_admin", False),
        username=session.get("username", ""),
    ))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp


@app.route("/ayuda")
def ayuda_page():
    """Guía 1: cargar un cliente. PÚBLICA (sin login): es lo que se le manda a
    alguien que todavía no tiene usuario, y no muestra ningún dato real — las
    capturas son de clientes de demo."""
    return render_template(
        "ayuda.html",
        is_admin=session.get("is_admin", False),
        username=session.get("username", ""),
    )


@app.route("/ayuda-ordenes")
def ayuda_ordenes_page():
    """Guía 2: crear una orden. También pública. Va aparte de /ayuda porque son
    dos trabajos distintos: cargar el cliente una vez vs. laburar cada post."""
    return render_template(
        "ayuda-ordenes.html",
        is_admin=session.get("is_admin", False),
        username=session.get("username", ""),
    )


@app.route("/api/procesar", methods=["POST"])
@require_login
def procesar():
    data = request.get_json()
    post_url = data.get("url", "").strip()
    if not post_url:
        return jsonify({"error": "Falta el link de Instagram"}), 400

    # "Cargar más" manda los comentarios ya generados para que no se repitan.
    evitar = data.get("evitar", []) or []
    # Modo keyword: la tanda es N veces esta palabra (ver ai_generator).
    keyword = (data.get("keyword") or "").strip()

    # Registro de uso: solo la primera tanda (no cada "Cargar más").
    if not evitar:
        _log_uso("generar", post_url=post_url, client_ig_username=data.get("client"))

    try:
        resp = requests.post(
            f"{OPENAI_SERVICE_URL}/procesar_post",
            json={"url": post_url, "evitar": evitar, "keyword": keyword,
                  # Para imputar los tokens al vendedor que generó (panel de
                  # gasto). Va la cuenta de la SESIÓN, no ?vendedor=: el gasto
                  # es de quien aprieta el botón.
                  "account_id": session.get("account_id"),
                  "user_id": session.get("user_id")},
            timeout=30,
        )
        resp.raise_for_status()
        return jsonify(resp.json())
    except Exception as e:
        print(f"[procesar] error: {e!r}", flush=True)
        return jsonify({"error": _mensaje_amigable(e)}), 502


@app.route("/api/sugerir-keyword", methods=["GET"])
@require_login
def sugerir_keyword():
    """Sugerencia de palabra clave leída del caption del post. Nunca falla: sin
    sugerencia, el vendedor escribe la palabra a mano."""
    try:
        resp = requests.get(
            f"{OPENAI_SERVICE_URL}/sugerir_keyword",
            params={"url": (request.args.get("url") or "").strip()},
            timeout=12,
        )
        resp.raise_for_status()
        return jsonify(resp.json())
    except Exception as e:
        print(f"[sugerir-keyword] error: {e!r}", flush=True)
        return jsonify({"keyword": "", "caption": ""})


@app.route("/api/stream/<job_id>", methods=["GET"])
def stream(job_id):
    offset = request.args.get("offset", "0")
    progreso_offset = request.args.get("progreso_offset", "0")
    resets = request.args.get("resets", "0")

    def generate():
        try:
            with requests.get(
                f"{OPENAI_SERVICE_URL}/procesar_post/stream/{job_id}",
                params={"offset": offset, "progreso_offset": progreso_offset, "resets": resets},
                stream=True,
                timeout=300,
            ) as resp:
                for chunk in resp.iter_content(chunk_size=None):
                    if chunk:
                        yield chunk
        except Exception as e:
            import json
            print(f"[stream] error: {e!r}", flush=True)
            yield f"data: {json.dumps({'tipo': 'error', 'mensaje': _mensaje_amigable(e)})}\n\n".encode()

    return Response(stream_with_context(generate()), mimetype="text/event-stream")


@app.route("/api/cancelar/<job_id>", methods=["POST"])
@require_login
def cancelar(job_id):
    """El vendedor ya apretó "Publicar seleccionados": cortamos la generación
    que siga en curso para no gastar tokens de más."""
    try:
        resp = requests.post(
            f"{OPENAI_SERVICE_URL}/procesar_post/cancelar/{job_id}", timeout=10)
        return jsonify(resp.json()), resp.status_code
    except Exception as e:
        print(f"[cancelar] error: {e!r}", flush=True)
        return jsonify({"cancelado": False}), 502


def _es_error_de_red(e: Exception) -> bool:
    """True si no llegamos al CRM (proxy caído, DNS, timeout), en vez de que el
    CRM nos haya contestado que no."""
    return isinstance(e, (requests.exceptions.ConnectionError,
                          requests.exceptions.Timeout))


def _envio_pudo_haber_entrado(e: Exception) -> bool:
    """True si el POST llegó a salir y lo que falló fue esperar la respuesta.

    enviar_trafico.php NO es idempotente: si la orden entró y la reintentamos,
    se le cobra dos veces al cliente. En ese caso no se encola nada y lo mira un
    humano. Un ConnectTimeout/ProxyError, en cambio, es "nunca salió".
    """
    if isinstance(e, requests.exceptions.ReadTimeout):
        return True
    return not isinstance(e, (requests.exceptions.ConnectTimeout,
                              requests.exceptions.ProxyError,
                              requests.exceptions.ConnectionError))


def _seguro_de_reintentar(e: Exception) -> bool:
    """True si la orden se puede guardar para reintentarla sin riesgo de que se
    cargue dos veces.

    Dos familias, y hasta ahora solo se contemplaba la primera:

      1. No llegamos al CRM (proxy caído, DNS, connect timeout). El POST nunca
         salió.
      2. El CRM está bien pero NO ABRIMOS SESIÓN: el login falló, o no teníamos
         la contraseña en memoria. Acá tampoco salió nada — se frena antes de
         llegar a enviar_trafico.php.

    Faltaba la segunda, y es justo la que más se ve: un vendedor al que el CRM
    le rechaza la sesión perdía los comentarios ya generados y tenía que rehacer
    el post entero, aunque no se hubiera mandado absolutamente nada. En la
    pantalla de "Órdenes que no entraron" esas órdenes aparecían sin botón de
    reintentar, porque nunca se habían guardado.

    Lo que NO entra: que el POST haya salido y no sepamos si el CRM lo procesó
    (ReadTimeout, o la sesión cayéndose después de mandar). enviar_trafico.php no
    es idempotente y ahí reintentar le cobra dos veces al cliente.
    """
    if getattr(e, "pre_envio", False):
        return True
    return _es_error_de_red(e) and not _envio_pudo_haber_entrado(e)


@app.route("/api/publicar", methods=["POST"])
@require_login
def publicar():
    """Órdenes de COMENTARIOS.

    Salen por el mismo camino que el tráfico (`_enviar_ordenes_crm`): con las
    credenciales de la cuenta del vendedor, su idvendedor/idventa resueltos y la
    fecha en hora de Argentina. Antes esto se delegaba al openAIService, que
    mandaba con las credenciales globales del .env: la orden entraba al CRM de
    otra cuenta, así que el vendedor no la veía en su gestor y quedaba imputada
    a otro. El openAIService sigue generando los comentarios; lo único que se
    movió es el envío al CRM.
    """
    data = request.get_json()
    post_url    = data.get("url", "").strip()
    comentarios = data.get("comentarios", [])
    ordenes     = data.get("ordenes", [])
    cliente_ig  = data.get("client")

    if not post_url or not comentarios:
        return jsonify({"error": "Falta el link del post o los comentarios a publicar."}), 400
    if not ordenes:
        return jsonify({"error": "No hay ninguna orden para enviar."}), 400

    # Cada orden de comentarios usa su propia lista (verificados / no verificados)
    # y se baraja respetando los encabezados de género; si no trae, cae a la
    # lista global.
    ordenes_crm = [_ordenes.normalizar_orden(o, 0, comentarios) for o in ordenes]
    for o in ordenes_crm:
        if o.get("comentarios"):
            _ordenes.log_comentarios_debug(o.get("prod") or "comentarios", o["comentarios"])

    encolada = None
    try:
        crm, _, _ = _enviar_ordenes_crm(
            ordenes_crm,
            post_url=post_url,
            cliente_ig=cliente_ig,
            idventa_elegida=data.get("idventa"),
            account_id=session.get("account_id"),
            user_id=session.get("user_id"),
            username=session.get("username"),
        )
    except CredencialAusente as e:
        # Primero se guarda la orden (los comentarios ya están generados y no se
        # pueden perder por una sesión vencida), y recién después se manda al
        # login. Al volver, la reintenta de un click desde "Órdenes que no
        # entraron" en vez de rehacer el post.
        print(f"[publicar] sin credencial del CRM: {e}", flush=True)
        guardada = _encolar_pendiente(post_url, comentarios, ordenes_crm,
                                      cliente_ig, str(e),
                                      trace_id=getattr(e, "growi_trace_id", None))
        return _respuesta_relogin(
            "Tu sesión venció. Guardamos la orden con los comentarios ya "
            "generados: volvé a entrar y reintentala desde 'Órdenes que no "
            "entraron'." if guardada else None,
            encolada=bool(guardada),
            encolada_id=guardada.get("id") if guardada else None,
        )
    except Exception as e:
        print(f"[publicar] error: {e!r}", flush=True)
        error = _mensaje_de_error_de_envio(e)
        # No llegó a salir: en vez de perder los comentarios ya generados, la
        # orden queda guardada con su payload completo para que el vendedor la
        # reintente de un click.
        if _seguro_de_reintentar(e):
            encolada = _encolar_pendiente(post_url, comentarios, ordenes_crm,
                                          cliente_ig, error,
                                          trace_id=getattr(e, "growi_trace_id", None))
            if encolada:
                error = (f"{error}\n\nLa orden quedó guardada con los comentarios "
                         "ya generados: reintentala desde 'Órdenes que no "
                         "entraron'. No hace falta que la cargues de nuevo.")
        elif _envio_pudo_haber_entrado(e) and _es_error_de_red(e):
            error = ("Se cortó la conexión esperando la respuesta del CRM. "
                     "Revisá en Growi si la orden entró antes de volver a mandarla.")
        return jsonify({
            "informe": _ordenes.generar_informe(post_url, comentarios, error=error),
            "resultado": {
                "ok": False, "insertadas": 0, "messages": [], "warnings": [],
                "errors": [error],
                # Si el motivo es accionable, el front ofrece elegir otra
                # campaña y reintentar SOLO los comentarios (que ya están
                # generados) en vez de rehacer todo el flujo.
                "motivo": None if encolada else _motivo_de_error_de_envio(e),
                "encolada": bool(encolada),
                "encolada_id": encolada.get("id") if encolada else None,
            },
        })

    ok = bool(crm.get("success"))
    errores = list(crm.get("errors") or [])
    # Igual que en el tráfico: el consumo se anota con la orden ya aceptada.
    _registrar_uso_de_ordenes("publicar", ordenes_crm, crm,
                              post_url=post_url, cliente_ig=cliente_ig)
    return jsonify({
        "informe": _ordenes.generar_informe(
            post_url, comentarios, insertadas=crm.get("insertadas", 0),
            messages=crm.get("messages") or [], errors=errores, ok=ok),
        "resultado": {
            "ok": ok and not errores,
            "insertadas": crm.get("insertadas", 0),
            "duplicadas": crm.get("duplicadas", 0),
            "enviadas": crm.get("enviadas"),
            "messages": crm.get("messages") or [],
            "warnings": crm.get("warnings") or [],
            "errors": errores,
            "encolada": False,
            "encolada_id": None,
        },
    })


def _encolar_pendiente(post_url, comentarios, ordenes_crm, cliente_ig, error,
                       disponible=None, trace_id=None):
    """Guarda la orden en la cola de reintentos. Devuelve None si no hay DB, y
    en ese caso el vendedor ve el error de siempre: sin persistencia no podemos
    prometerle que se va a reenviar sola.

    Se guarda el account_id porque el reintento tiene que salir con las
    credenciales de ESA cuenta, no con las del .env."""
    if _repo is None:
        return None
    try:
        return _repo.encolar_orden(
            post_url,
            {"comentarios": comentarios, "ordenes": ordenes_crm,
             "disponible": disponible,
             # Con qué fila de auditoría se corresponde esta orden. Sin esto, el
             # mismo fallo se le muestra al vendedor dos veces: la fila de
             # `growi_calls` (sin botón) y la orden guardada (con botón).
             "trace_id": trace_id},
            account_id=session.get("account_id"),
            user_id=session.get("user_id"),
            client_ig_username=cliente_ig or "",
            error=error,
        )
    except Exception as e:
        print(f"[cola] no pude encolar la orden: {e!r}", flush=True)
        return None


def _mi_whatsapp() -> str:
    """A qué WhatsApp se le manda la tanda al que está logueado.

    El de SU cuenta. El del .env queda solo como respaldo para el admin de
    fallback (que no tiene cuenta) y para instalaciones viejas sin número
    cargado; si el vendedor tiene el suyo, ese manda siempre.
    """
    acc = session.get("account_id")
    if acc and _repo is not None:
        try:
            propio = _repo.get_wa_phone(acc)
            if propio:
                return propio
        except Exception as e:
            print(f"[wa] no pude leer el teléfono de la cuenta {acc}: {e!r}", flush=True)
    return REPARTO_WHATSAPP_TO


@app.route("/api/mi-whatsapp", methods=["GET", "POST"])
@require_login
def mi_whatsapp():
    """El vendedor carga y edita su propio número. No pasa por el admin: es un
    dato suyo y lo necesita la primera vez que reparte, no en un alta previa."""
    acc = session.get("account_id")
    if request.method == "GET":
        propio = ""
        if acc and _repo is not None:
            try:
                propio = _repo.get_wa_phone(acc)
            except Exception:
                propio = ""
        # `editable` distingue "todavía no cargó el suyo" de "no puede cargar
        # ninguno" (el admin de fallback no tiene cuenta a la que guardárselo).
        return jsonify({"telefono": propio, "editable": bool(acc),
                        "fallback": "" if propio else REPARTO_WHATSAPP_TO})

    if not acc:
        return jsonify({"error": "Tu usuario no tiene una cuenta asociada, "
                                 "así que no puedo guardar el número."}), 400
    d = request.get_json(silent=True) or {}
    try:
        n = _repo.set_wa_phone(acc, d.get("telefono", ""))
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    print(f"[wa] cuenta {acc} guardó su WhatsApp", flush=True)
    return jsonify({"telefono": n})


@app.route("/api/wa-estado", methods=["GET"])
@require_login
def wa_estado():
    """¿Está abierta la ventana de 24h? Y con qué número hay que hablarle al bot.

    `abierta: null` = no sabemos (el webhook no llega acá). Se muestra distinto
    de "cerrada" a propósito: afirmar un estado que no conocemos es lo que hizo
    que esto fuera tan difícil de diagnosticar.
    """
    destino = _mi_whatsapp()
    out = {"abierta": None, "numero_bot": WHATSAPP_NUMERO_BOT, "destino": destino}
    if not destino:
        out["motivo"] = "sin número cargado"
        return jsonify(out)
    try:
        r = requests.get(f"{WHATSAPP_SERVICE_URL}/estado-ventana",
                         params={"to": destino}, timeout=10)
        if r.ok:
            out.update(r.json())
    except Exception as e:
        print(f"[wa-estado] no pude consultar: {e!r}", flush=True)
    return jsonify(out)


@app.route("/api/activar-wa", methods=["POST"])
@require_login
def activar_wa():
    """Manda un TEMPLATE para poder abrir la ventana de 24h de Meta.

    Por qué hace falta: Meta solo entrega texto libre si el destinatario le
    escribió al bot en las últimas 24 horas. Con la ventana cerrada NO devuelve
    error — acepta el envío con HTTP 200 y descarta el mensaje después, avisando
    por webhook (que este proyecto no escucha). O sea: la tanda "sale bien" y no
    llega nada. Verificado en producción: 15 mensajes aceptados, cero entregados.

    Los templates sí atraviesan la ventana. Entonces: se manda uno, la persona
    lo responde, y con esa respuesta la ventana queda abierta por 24 horas.
    """
    destino = _mi_whatsapp()
    if not destino:
        return jsonify({"error": "Cargá tu número de WhatsApp primero."}), 400
    try:
        resp = requests.post(f"{WHATSAPP_SERVICE_URL}/send-template",
                             json={"to": destino,
                                   "template": WHATSAPP_TEMPLATE_ACTIVACION,
                                   "language": WHATSAPP_TEMPLATE_IDIOMA},
                             timeout=30)
        body = resp.json()
    except Exception as e:
        print(f"[activar-wa] falló: {e!r}", flush=True)
        return jsonify({"error": "No se pudo contactar al servicio de WhatsApp."}), 502
    if resp.status_code != 200:
        return jsonify({"error": body.get("message") or body.get("error")
                                 or "No se pudo mandar el mensaje de activación."}), 502
    return jsonify({"ok": True})


@app.route("/api/repartir-wa", methods=["POST"])
@require_login
def repartir_wa():
    """Manda el link del post + un mensaje por comentario al WhatsApp del vendedor.

    Llegan sueltos a propósito: desde ahí se reenvían con la selección múltiple
    de WhatsApp, que es lo que reemplaza al copiar-pegar de a uno.

    Van siempre al MISMO número (el del .env), sin importar qué vendedor apriete
    el botón. A dónde va cada tanda después lo decide quien recibe, en WhatsApp:
    el sistema no conoce ni guarda los destinos.
    """
    destino = _mi_whatsapp()
    if not destino:
        return jsonify({"error": "Cargá tu número de WhatsApp para poder "
                                 "recibir los comentarios."}), 400

    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    comentarios = [c for c in (data.get("comentarios") or []) if (c or "").strip()]
    if not comentarios:
        return jsonify({"error": "No hay comentarios para repartir."}), 400

    # Formato exacto del que ya se usa a mano en los grupos: un primer mensaje
    # "Comentarios" con el link, y después cada comentario solo, sin numerar ni
    # nada alrededor. Eso importa: lo que llega es lo que se reenvía al grupo, y
    # un "1." o un prefijo terminaría pegado adentro del comentario en el post.
    mensajes = ([f"Comentarios\n{url}"] if url else []) + comentarios

    try:
        resp = requests.post(f"{WHATSAPP_SERVICE_URL}/send-bulk",
                             json={"to": destino, "mensajes": mensajes},
                             # 20 mensajes con 1s de pausa y 20s de timeout cada
                             # uno: el techo real está bastante abajo de esto.
                             timeout=180)
    except Exception as e:
        print(f"[repartir-wa] no pude hablar con whatsapp-service: {e!r}", flush=True)
        return jsonify({"error": "No se pudo contactar al servicio de WhatsApp."}), 502

    try:
        body = resp.json()
    except Exception:
        return jsonify({"error": "Respuesta inesperada del servicio de WhatsApp."}), 502

    _log_uso("repartir_wa", post_url=url, client_ig_username=data.get("client"),
             qty=body.get("enviados"))
    return jsonify(body), resp.status_code


# ── Catálogo, cotización y reloj del CRM ───────────────────────────────────────
# Los endpoints de acá abajo mantienen la forma de respuesta que el front ya
# conocía de las páginas PHP viejas (obtener_productos_con_precios.php,
# obtenercostotrafico.php, obtener_demora.php, server_time_ar.php), pero ahora
# la arman a partir de la API nueva. Así el cambio de CRM no toca el front.

# Las redes sociales casi no cambian: se cachean una hora, compartidas.
_RRSS_CACHE = {"ts": 0.0, "lista": []}
_RRSS_TTL = 3600
# El catálogo es por red y por cuenta (cada usuario ve sus productos). 10 min:
# lo suficiente para que abrir el selector no le pegue al CRM cada vez, y lo
# bastante corto para que un producto nuevo aparezca en el día.
_CATALOGO_CACHE = {}
_CATALOGO_TTL = 600


def _redes(account_id=None):
    if _RRSS_CACHE["lista"] and time.time() - _RRSS_CACHE["ts"] < _RRSS_TTL:
        return _RRSS_CACHE["lista"]
    lista = (_api("GET", "/trafico/lookups/rrss", account_id=account_id) or {}).get("data") or []
    _RRSS_CACHE.update(ts=time.time(), lista=lista)
    return lista


def _catalogo(rrss_id, account_id=None, usar_cache=True):
    """Productos del CRM para una red: GET /trafico/lookups/productos."""
    if account_id is None:
        account_id = session.get("account_id") if has_request_context() else None
    rrss_id = int(rrss_id)
    clave = (account_id, rrss_id)
    hit = _CATALOGO_CACHE.get(clave)
    if usar_cache and hit and time.time() - hit[0] < _CATALOGO_TTL:
        return hit[1]
    lista = (_api("GET", f"/trafico/lookups/productos?rrss_id={rrss_id}",
                  account_id=account_id) or {}).get("data") or []
    _CATALOGO_CACHE[clave] = (time.time(), lista)
    return lista


# Precio de LISTA (lo que paga el cliente) de cada producto: sale de la
# calculadora de precios del panel de Growi. No es lo que se descuenta de la
# campaña —eso es la tarifa del catálogo de tráfico—, pero el vendedor lo
# necesita para cotizarle al cliente. Mismo TTL que el catálogo.
_VENTA_CACHE = {}


def _precios_de_lista(rrss_id, account_id=None, usar_cache=True):
    """{producto_id: {"precio": total, "cantidad": n, "unidad": str}} con el
    precio de lista por cada `cantidad` unidades. {} si el CRM no lo da (un
    perfil sin acceso a la calculadora): los precios de lista son un extra y no
    pueden tirar el selector de productos."""
    if account_id is None:
        account_id = session.get("account_id") if has_request_context() else None
    clave = (account_id, int(rrss_id))
    hit = _VENTA_CACHE.get(clave)
    if usar_cache and hit and time.time() - hit[0] < _CATALOGO_TTL:
        return hit[1]
    precios = {}
    try:
        d = (_api("GET", "/catalogo/calculadora/catalogo", account_id=account_id,
                  params={"rrss_id": int(rrss_id)}) or {}).get("data") or {}
        for cat in d.get("categorias") or []:
            for o in cat.get("opciones") or []:
                try:
                    cant = int(o.get("cantidad") or 1000)
                    precios[int(o["producto_id"])] = {
                        "precio": round(float(o.get("precio_unitario") or 0) * cant, 4),
                        "cantidad": cant,
                        "unidad": (o.get("unidad") or "").strip().lower() or "unidades",
                    }
                except (KeyError, TypeError, ValueError):
                    continue
    except CredencialAusente:
        raise
    except Exception as e:
        print(f"[precios] no pude leer los precios de lista de la red {rrss_id}: {e!r}",
              flush=True)
        return {}
    _VENTA_CACHE[clave] = (time.time(), precios)
    return precios


def _tarifa(p):
    """Lo que Growi descuenta de la campaña por este producto, como
    {"costo": x, "cantidad": n} (x por cada n unidades), o None si no tiene
    (los comentarios del equipo no cuestan)."""
    t = p.get("tarifa_interna") or {}
    try:
        return {"costo": round(float(t["costo"]), 4), "cantidad": int(t.get("cantidad") or 1000)}
    except (KeyError, TypeError, ValueError):
        return None


def _cotizar(producto_id, rrss_id, cantidad, account_id=None, venta_id=None):
    """GET /trafico/cotizar: costo, demora y rango de un producto. Es la misma
    cotización que usa el panel de Growi y la que después descuenta el CRM."""
    params = {"cantidad": int(cantidad), "producto_id": int(producto_id),
              "rrss_id": int(rrss_id), "partes": 1}
    if venta_id:
        params["venta_id"] = int(venta_id)
    return (_api("GET", "/trafico/cotizar", account_id=account_id, params=params)
            or {}).get("data") or {}


def _dt_ar(texto):
    """ISO del CRM ("2026-12-01T14:48:00-03:00" o "...000000Z") → datetime
    naive en hora de Argentina. None si no se puede leer."""
    from datetime import datetime, timezone, timedelta
    if not texto:
        return None
    try:
        dt = datetime.fromisoformat(str(texto).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone(timedelta(hours=-3))).replace(tzinfo=None)
    return dt


def _reloj_crm(account_id=None):
    """(ahora, min_programada) del CRM, en hora AR. min_programada es lo más
    temprano que acepta para una orden programada. (None, None) si no contesta."""
    try:
        d = (_api("GET", "/trafico/reloj", account_id=account_id) or {}).get("data") or {}
        return _dt_ar(d.get("ahora")), _dt_ar(d.get("min_programada"))
    except CredencialAusente:
        raise
    except Exception as e:
        print(f"[reloj] el CRM no me dio la hora ({e!r})", flush=True)
        return None, None


@app.route("/api/nombre_red", methods=["GET"])
@require_login
def nombre_red():
    red_id = str(request.args.get("red", "1"))
    try:
        red = next((r for r in _redes() if str(r.get("id")) == red_id), {})
        return jsonify({"nombres": {"red": red.get("nombre") or ""}})
    except CredencialAusente:
        raise    # que llegue al errorhandler y lo mande al login
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/costo_trafico", methods=["POST"])
@require_login
def costo_trafico():
    """Rango y costo de un producto: {cantmin, cantmax, costoTrafico, demora}.

    Sin cantidad solo se devuelve el rango (sale del catálogo, sin cotizar)."""
    data = request.get_json() or {}
    try:
        rrss = int(data.get("redsocial") or 1)
        producto = int(data.get("producto") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Producto o red social inválidos"}), 400
    try:
        cant = int(float(data.get("cant_solicitada") or 0))
    except (TypeError, ValueError):
        cant = 0
    try:
        p = next((x for x in _catalogo(rrss) if x.get("id") == producto), None)
        out = {"cantmin": (p or {}).get("cant_min"), "cantmax": (p or {}).get("cant_max"),
               "costoTrafico": None, "demora": None}
        if cant > 0:
            c = _cotizar(producto, rrss, cant)
            out.update(cantmin=c.get("cant_min", out["cantmin"]),
                       cantmax=c.get("cant_max", out["cantmax"]),
                       costoTrafico=None if c.get("sin_precio") else c.get("costo"),
                       demora=c.get("demora"))
        # Producto sin precio cargado en Growi: se puede mandar, lo valora un
        # administrador y no suma al total (igual que en el panel de Growi).
        out["sin_precio"] = bool(p) and _tarifa(p) is None and not p.get("escomentario")
        return jsonify(out)
    except CredencialAusente:
        raise
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/demora", methods=["GET"])
@require_login
def demora():
    """Demora estimada (minutos) de un producto. El front la pide por NOMBRE de
    red y de producto, como pedía obtener_demora.php; acá se traducen a ids."""
    red_nombre = (request.args.get("redsocial") or "").strip().casefold()
    prod_nombre = request.args.get("producto", "")
    try:
        red = next((r for r in _redes()
                    if str(r.get("nombre") or "").casefold() == red_nombre), None)
        rrss = int((red or {}).get("id") or request.args.get("rrss") or 1)
        p = _ordenes.buscar_producto({"prod": prod_nombre}, _catalogo(rrss))
        if not p:
            return jsonify({"demora": ""})
        c = _cotizar(p["id"], rrss, p.get("cant_min") or 1)
        d = c.get("demora")
        return jsonify({"demora": "" if d in (None, "") else str(d)})
    except CredencialAusente:
        raise
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/productos", methods=["GET"])
@require_login
def productos():
    """Catálogo de una red agrupado por categoría, con la forma que tenía
    obtener_productos_con_precios.php: {categoría: [{id, label, comentario,
    obscoment, precio, venta}]}. `comentario` = comentarios del equipo (los que
    generamos con IA); `obscoment` = comentarios de panel (1759 JAP, custom).
    `precio` = lo que Growi descuenta de la campaña ({costo, cantidad}, None
    si no cuesta); `venta` = precio de lista al cliente ({precio, cantidad,
    unidad}, None si el CRM no lo informa)."""
    try:
        rrss_id = int(request.args.get("rrss", "1"))
    except (TypeError, ValueError):
        return jsonify({"error": "Red social inválida"}), 400
    try:
        fresco = request.args.get("fresh") != "1"
        lista = _precios_de_lista(rrss_id, usar_cache=fresco)
        grupos = {}
        for p in _catalogo(rrss_id, usar_cache=fresco):
            grupos.setdefault(p.get("categoria") or "Otros", []).append({
                "id": p.get("id"),
                "label": p.get("nombre") or "",
                "comentario": bool(p.get("escomentario")),
                "obscoment": bool(p.get("comentarios_en_observacion")),
                "cantmin": p.get("cant_min"),
                "cantmax": p.get("cant_max"),
                "precio": _tarifa(p),
                "venta": lista.get(p.get("id")),
            })
        return jsonify(grupos)
    except CredencialAusente:
        raise    # que llegue al errorhandler y lo mande al login
    except Exception as e:
        print(f"[growi-web] productos falló: {e!r}", flush=True)
        return jsonify({"error": str(e)}), 500


@app.route("/api/server_time_ar", methods=["GET"])
@require_login
def server_time_ar():
    try:
        ahora, _ = _reloj_crm()
        if ahora is None:
            raise RuntimeError("sin hora del CRM")
        return jsonify({"ymdhmAR": ahora.strftime("%Y-%m-%d %H:%M")})
    except Exception as e:
        # Un reloj NO puede mandar a nadie al login. Esto es una consulta
        # auxiliar del envío de tráfico: el front la pide y una línea después
        # postea /api/enviar_trafico, en el mismo click. Cuando acá salía un 401
        # con `relogin`, el interceptor navegaba al login en el acto y el POST
        # nunca llegaba a guardar la orden en "Órdenes que no entraron".
        print(f"[server_time_ar] el CRM no me dio la hora ({e!r}); uso la AR local",
              flush=True)
        return jsonify({"ymdhmAR": _ordenes.ahora_ar_texto(), "fallback": True})


class OrdenInvalida(RuntimeError):
    """La orden no se puede traducir al CRM (producto que ya no existe, una
    lista de comentarios vacía). Se frena antes de mandar, con un mensaje que
    el vendedor puede accionar; reintentarla igual no la arreglaría."""

    motivo = None


class CuentaSinCRM(RuntimeError):
    """La cuenta no tiene su propio CRM configurado, así que no sabemos a nombre
    de quién cargar la orden. Es un error a propósito: el fallback al .env
    mandaba la orden al CRM del dueño de la agencia, donde el vendedor no la veía
    y quedaba imputada a otro.

    `motivo` es para el front: "sin_campania" es el único caso que el vendedor
    puede resolver solo (eligiendo otra campaña y reintentando). El resto
    necesita que el admin le complete la ficha, y ofrecerle un botón de
    reintentar ahí sería mandarlo a chocar contra la misma pared.
    """

    def __init__(self, mensaje, motivo=None):
        super().__init__(mensaje)
        self.motivo = motivo


class SaldoInsuficiente(RuntimeError):
    """La campaña de la que salen los fondos no tiene con qué pagar esta orden.

    Se levanta ANTES de mandar nada: el CRM la rebotaría igual, pero lo hacía
    con un error suyo, ilegible, y recién después de que el vendedor esperara el
    round-trip. Peor: la orden entraba parcial (algunas líneas sí y otras no) y
    quedaba plata descontada por un envío que el vendedor daba por fallido.

    NO lleva `pre_envio = True` a propósito, aunque el POST efectivamente nunca
    salga: eso la encolaría, y la cola la reintentaría contra la MISMA campaña
    sin saldo hasta agotar los reintentos. Este error no se arregla esperando,
    se arregla eligiendo otra campaña o cargándole plata a esta. Por eso viaja
    con motivo="sin_saldo" y el front ofrece el selector de campañas.
    """

    motivo = "sin_saldo"

    def __init__(self, mensaje, *, saldo=None, costo=None, idventa=None):
        super().__init__(mensaje)
        self.saldo = saldo
        self.costo = costo
        self.idventa = idventa


def _cuenta_tiene_crm_propio(account_id) -> bool:
    """¿Esta cuenta tiene credenciales de CRM propias en la DB?

    Sin DB (_repo None) no hay multi-tenant: el .env ES la configuración válida y
    el sistema funciona como siempre. Con DB, en cambio, que una cuenta no tenga
    email de CRM significa que está a medio dar de alta, y mandar por el .env es
    justamente el bug que estamos arreglando.
    """
    if _repo is None:
        return True
    try:
        cfg = _repo.get_account_crm_config(account_id)
    except Exception as e:
        print(f"[growi-web] no pude leer la config de la cuenta {account_id}: {e!r}", flush=True)
        return False
    return bool(cfg and cfg.get("crm_email"))


def _enviar_ordenes_crm(ordenes, *, post_url="", cliente_ig="", **kw):
    """Envía y, si la orden se rebota ANTES de salir, deja igual la fila de
    auditoría.

    `trazar` solo cubre el round-trip HTTP, así que los rebotes de acá — la
    cuenta sin campaña activa, sin idvendedor, sin CRM propio, el proxy que ni
    conecta — no quedaban registrados en ningún lado: no están en el CRM porque
    nunca llegaron, y tampoco en `growi_calls`. El vendedor veía el error una
    vez en pantalla y después no había forma de saber cuántas órdenes se habían
    rebotado ni por qué.
    """
    with traza_rechazo_local(
            "enviar_trafico", f"{_crm_base(kw.get('account_id'))}{_PATH_ENVIO_ORDENES}",
            origen=kw.get("origen") or "web", account_id=kw.get("account_id"),
            user_id=kw.get("user_id"), username=kw.get("username"),
            post_url=post_url, client_ig_username=cliente_ig,
            # QUÉ se rebotó, no solo que se rebotó. Sin las órdenes la fila dice
            # "falló" y nada más, y reconstruir el reclamo obliga a que el
            # vendedor se acuerde de lo que había cargado.
            payload={
                "idventa_elegida": kw.get("idventa_elegida") or None,
                "cantidad_ordenes": len(ordenes),
                "ordenes": ordenes,
            }):
        return _enviar_ordenes_crm_impl(ordenes, post_url=post_url,
                                        cliente_ig=cliente_ig, **kw)


def _recordar_campana_del_cliente(account_id, cliente_ig, fondos):
    """Deja preseteada en la ficha del cliente la campaña con la que la orden
    ENTRÓ, si no es la que ya tenía.

    El problema que arregla: la campaña asignada a mano se vence (se queda sin
    saldo, o el CRM deja de listarla) y a partir de ahí todos los envíos de ese
    cliente rebotan. El vendedor elige otra en el momento y sale, pero la ficha
    sigue apuntando a la vieja, así que el siguiente envío vuelve a rebotar.
    Guardando la elección, el rebote pasa a ser uno solo y no una serie.

    Solo se guarda lo que es decisión sobre ESE cliente:
      - "elegida" con cambio_real: el vendedor mandó una campaña distinta de la
        que le tocaba. La preselección del paso de órdenes NO cuenta: manda la
        misma que ya resolvía sola, y guardarla convertiría en fijo a un cliente
        que hoy sigue solo la última campaña de su perfil.
      - "auto" con el preseteo vencido: la asignada ya no existe y se usó la
        última del perfil; se repisa para que la ficha no siga mostrando una
        campaña muerta.
    La campaña por defecto de la cuenta no se pinea: no es del cliente, y
    fijársela lo dejaría atado a ella cuando aparezca una campaña suya.

    Se llama DESPUÉS de que el CRM aceptó: preseteamos campañas que sabemos que
    funcionan, no las que estamos por probar.
    """
    if _repo is None or account_id is None:
        return
    ig = (cliente_ig or "").strip().lstrip("@").lower()
    idventa = (fondos.get("idventa") or "").strip()
    if not ig or not idventa:
        return
    origen = fondos.get("origen")
    cambio = ((origen == "elegida" and fondos.get("cambio_real"))
              or (origen == "auto" and fondos.get("pin_vencido")))
    if not cambio:
        return
    try:
        if _repo.fijar_venta_de_cliente(account_id, ig, idventa,
                                        fondos.get("idvendedor")):
            print(f"[fondos] @{ig}: queda preseteada la campaña #{idventa} "
                  f"({origen})", flush=True)
    except Exception as e:
        # Que no se caiga un envío que YA entró por no poder guardar la
        # preferencia: como mucho el próximo vuelve a resolverla sola.
        print(f"[fondos] no pude presetear la campaña #{idventa} de @{ig}: {e!r}", flush=True)


def _interpretar_envio(resp, idventa):
    """La respuesta de POST /trafico/enviar, interpretada en common/ordenes.py.
    El pedido de confirmación por saldo se convierte en SaldoInsuficiente, que
    el front ya sabe resolver (elegir otra campaña)."""
    try:
        data = resp.json()
    except ValueError:
        # El CRM contestó algo que no es JSON (una página de error, por
        # ejemplo). No lo damos por bueno en silencio.
        raise RuntimeError(
            f"El CRM respondió algo inesperado (no es JSON, HTTP {resp.status_code}): "
            f"{resp.text[:200]}")
    try:
        crm = _ordenes.interpretar_envio(resp.status_code, data)
    except ValueError as e:
        raise RuntimeError(str(e))
    if crm.get("en_espera"):
        raise SaldoInsuficiente(
            f"La campaña #{idventa} no tiene saldo para toda la orden "
            f"(faltan ${crm['en_espera']['faltante']:.2f}): parte quedaría En "
            "Espera hasta que un supervisor la libere. No mandamos nada. Elegí "
            "otra campaña con saldo o cargale plata a esta y reintentá.",
            idventa=idventa)
    return crm


def _a_ordenes_api(ordenes, account_id):
    """Traduce la tanda a la forma del CRM nuevo (ver common/ordenes.py). El
    catálogo de cada red se pide fresco: es lo que dice qué producto es de
    comentarios y cuál no, y mandar con un catálogo viejo cargaría otra cosa."""
    ahora, minimo = _reloj_crm(account_id)
    if ahora is None:
        ahora = _ordenes._parse_fecha(_ordenes.ahora_ar_texto())
    catalogos, salida = {}, []
    for o in ordenes:
        try:
            rrss = int(o.get("redsocial_id") or o.get("redsocialId") or 1)
        except (TypeError, ValueError):
            rrss = 1
        if rrss not in catalogos:
            catalogos[rrss] = _catalogo(rrss, account_id, usar_cache=False)
        try:
            salida.extend(_ordenes.a_formato_api(o, catalogos[rrss], ahora=ahora,
                                                 min_programada=minimo))
        except ValueError as e:
            raise OrdenInvalida(str(e))
    if not salida:
        raise OrdenInvalida("No quedó ninguna orden para mandar: las listas de "
                            "comentarios vinieron vacías.")
    return salida


def _costo_de(api_ordenes, idventa, account_id, declarado):
    """Cuánto le va a descontar el CRM a la campaña por esta tanda.

    El costo venía tal cual del navegador; con las devtools abiertas cualquiera
    podía mandar `costo: 0`. Ahora el CRM calcula el costo él mismo al insertar,
    así que esto ya no es una defensa: sirve para cortar ANTES de mandar cuando
    la campaña no alcanza (con un mensaje claro). Si alguna cotización falla se
    usa lo que dijo el front: no frenamos a nadie por una consulta auxiliar."""
    total = 0.0
    for o in api_ordenes:
        try:
            c = _cotizar(o["producto_id"], o["rrss_id"], o["cantidad"],
                         account_id=account_id, venta_id=idventa)
            total += float(c.get("costo") or 0)
        except CredencialAusente:
            raise
        except Exception as e:
            print(f"[precio] no pude cotizar el producto {o.get('producto_id')} "
                  f"x{o.get('cantidad')} ({e!r}); uso el costo del front", flush=True)
            return declarado
    return total


def _enviar_ordenes_crm_impl(ordenes, *, post_url="", cliente_ig="", idventa_elegida="",
                             disponible=None, account_id=None, user_id=None,
                             username=None, origen="web"):
    """Manda al CRM órdenes YA normalizadas (forma de normalizar_orden).

    Es el ÚNICO camino de salida de órdenes del panel: lo usan tanto el tráfico
    (followers, likes…) como los comentarios. Que sea uno solo es el punto: los
    comentarios salían por un cliente aparte con las credenciales globales del
    .env, y por eso aparecían cargados a nombre de otro vendedor y en otra
    campaña.

    Devuelve (data, texto, status) con la respuesta del CRM ya interpretada
    (ver _interpretar_envio). Las excepciones suben tal cual para que quien
    llama decida (el envío del panel las muestra; el reintento las encola).
    """
    # Antes de nada: ¿sabemos a nombre de quién va esta orden? Si la cuenta no
    # tiene CRM propio, la config cae al .env y la orden termina cargada en el
    # CRM del dueño de la agencia. Preferimos no mandar y decirlo.
    if account_id is not None and not _cuenta_tiene_crm_propio(account_id):
        raise CuentaSinCRM(
            "Tu cuenta todavía no tiene el CRM de Growi configurado, así que la "
            "orden no se puede cargar a tu nombre. Avisale al admin antes de "
            "volver a mandarla."
        )
    if account_id is None:
        # Admin operando sin cuenta elegida (o instalación sin DB): el .env es la
        # configuración legítima acá. Se deja dicho en el log para que, si
        # aparece una orden a nombre del dueño, se sepa de dónde salió.
        print("[growi-web] envío SIN account_id: sale con las credenciales del "
              ".env (admin o modo legacy)", flush=True)

    # De qué campaña salen los FONDOS: la elegida en el envío, la asignada al
    # cliente, la última de su propio perfil o la de por defecto. A nombre de
    # quién va ya no se manda: el CRM nuevo lo saca del token.
    fondos = resolver_venta(account_id, cliente_ig, idventa_elegida=idventa_elegida,
                            refrescar=True)
    idventa, idvendedor = fondos["idventa"], fondos["idvendedor"]
    print(f"[fondos] @{cliente_ig or '—'} → idventa {idventa} "
          f"({fondos['origen']}: {fondos['detalle']}, saldo {fondos['saldo']})", flush=True)
    try:
        idventa_num = int(str(idventa).strip())
    except (TypeError, ValueError):
        idventa_num = 0
    if idventa_num <= 0:
        raise CuentaSinCRM(
            "No pudimos determinar de qué campaña sale esta orden. Elegí una "
            "campaña y reintentá; si sigue igual, pedile al admin que revise tu "
            "ficha.",
            motivo="sin_campania",
        )

    api_ordenes = _a_ordenes_api(ordenes, account_id)
    declarado = 0.0
    for o in ordenes:
        try:
            declarado += float(o.get("costo") or 0)
        except (TypeError, ValueError):
            pass
    costo_total = _costo_de(api_ordenes, idventa_num, account_id, declarado)

    # ¿Alcanza la plata? Contra el saldo REAL leído del CRM recién ahora
    # (fondos["saldo"], con refrescar=True). Una tanda de puros comentarios da
    # costo 0 y pasa aunque la campaña esté en cero.
    saldo_real = fondos["saldo"]
    if saldo_real is not None and costo_total > 0 and costo_total > float(saldo_real) + 1e-6:
        print(f"[fondos] CORTE por saldo: campaña {idventa} tiene "
              f"${float(saldo_real):.4f} y la orden cuesta ${costo_total:.4f}", flush=True)
        falta = costo_total - float(saldo_real)
        raise SaldoInsuficiente(
            f"La campaña #{idventa} no tiene saldo para esta orden: "
            f"cuesta ${costo_total:.2f} y quedan ${float(saldo_real):.2f} "
            f"(faltan ${falta:.2f}). No mandamos nada. Elegí otra campaña con "
            "saldo o cargale plata a esta y reintentá.",
            saldo=float(saldo_real), costo=costo_total, idventa=idventa,
        )

    payload = {"venta_id": idventa_num, "ordenes": api_ordenes, "origen": "panel"}

    # El contexto le pone nombre y apellido a la traza: de qué post, de qué
    # cliente y de qué campaña salió la plata. Sin esto, la fila del envío es un
    # POST anónimo y no se puede reconstruir un reclamo días después.
    with traza_contexto(origen=origen, account_id=account_id, user_id=user_id,
                        username=username, post_url=post_url,
                        client_ig_username=cliente_ig,
                        idventa=idventa, idvendedor=idvendedor,
                        costo=round(costo_total, 6)):
        resp = _growi_request("POST", _PATH_ENVIO_ORDENES, account_id=account_id,
                              json=payload)
        print(f"[enviar_trafico] respuesta CRM ({resp.status_code}): {resp.text[:2000]}", flush=True)
        data = _interpretar_envio(resp, idventa)
        # Cuántas órdenes le llegaron al CRM: un comentario con bloques de
        # género son varias. El front compara las insertadas contra ESTO, no
        # contra sus tarjetas, para que una mitad caída no pase inadvertida.
        data["enviadas"] = len(api_ordenes)
        # La orden entró con ESTA campaña: si es otra que la que tenía la ficha,
        # queda preseteada para los próximos envíos del cliente.
        if data.get("success"):
            _recordar_campana_del_cliente(account_id, cliente_ig, fondos)
        return data, resp.text, resp.status_code


def _respuesta_relogin(mensaje=None, **extra):
    """401 que le dice al front que mande al vendedor de vuelta al login.

    Cuando falta la contraseña del CRM en memoria, la sesión de Flask sigue
    perfectamente válida: `logged_in` está puesto y `require_login` deja pasar.
    Por eso el vendedor veía "volvé a iniciar sesión" y no pasaba nada — no había
    nada que lo llevara ahí: se marca `relogin` para que el front redirija en vez
    de pintar el mensaje en un cartel que no se puede accionar.

    NO se limpia la sesión, aunque antes sí se hacía. Limpiarla acá era lo que
    convertía este 401 en pérdida de trabajo: el request siguiente del mismo
    click (el POST de publicar / enviar_trafico) llegaba SIN cookie, moría en
    require_login con "No autenticado" y no alcanzaba el `except CredencialAusente`
    que guarda la orden en "Órdenes que no entraron". Y de paso le borraba la
    sesión a las otras pestañas, cuyos 401 pasaban a ser "No autenticado" pelados,
    sin esta marca, así que nadie las llevaba al login. La sesión sigue siendo una
    identidad válida: lo que falta es la contraseña del CRM, y de eso ya se
    ocupan _sesion_crm_perdida() al navegar y CredencialAusente al operar. El
    POST del login pisa todas las claves cuando el vendedor vuelve a entrar.
    """
    return jsonify({
        "error": mensaje or ("Tu sesión ya no tiene la contraseña de Growi. "
                             "Volvé a iniciar sesión para poder cargar órdenes."),
        "relogin": True,
        **extra,
    }), 401


@app.errorhandler(CredencialAusente)
def _manejar_credencial_ausente(e):
    """Red de contención: cualquier endpoint que toque el CRM sin la credencial
    en memoria manda al login, sin tener que acordarse de capturarlo uno por uno
    (son más de veinte los que hablan con el CRM)."""
    print(f"[auth] sin credencial del CRM en la sesión: {e}", flush=True)
    return _respuesta_relogin(str(e))


def _motivo_de_error_de_envio(e):
    """Código de motivo para el front (o None si no hay ninguno accionable).

    Los dos de hoy los resuelve el vendedor solo, eligiendo otra campaña y
    reintentando SOLO lo que falló, sin volver a generar los comentarios:
    "sin_campania" (no se pudo resolver de dónde sale la plata) y "sin_saldo"
    (se resolvió, pero la campaña no llega a cubrir la orden).
    """
    return getattr(e, "motivo", None)


def _mensaje_de_error_de_envio(e):
    """Traduce una excepción del envío a un mensaje para el vendedor.

    CuentaSinCRM y GrowiAuthError ya vienen escritos para él y dicen qué hacer.
    Los de red se resumen sin volcarle el traceback con la IP y el puerto del
    proxy, que es lo que se veía antes en pantalla.
    """
    if isinstance(e, (CuentaSinCRM, SaldoInsuficiente, OrdenInvalida, GrowiApiError)):
        return str(e)
    if isinstance(e, CredencialAusente):
        # No es un rechazo del CRM: no tenemos su contraseña en memoria. El texto
        # ya está escrito para el vendedor y dice exactamente qué hacer.
        return str(e)
    if isinstance(e, GrowiAuthError):
        # El texto de GrowiAuthError está escrito para el admin (menciona la
        # ruta del CRM y el proxy). Al vendedor se le dice lo que le sirve; el
        # detalle técnico ya quedó en el log.
        print(f"[envío] login rechazado por el CRM: {e}", flush=True)
        return ("Growi no está aceptando tu sesión. Probá cerrar sesión y volver "
                "a entrar; si sigue igual, avisale al administrador.")
    if _envio_pudo_haber_entrado(e) and _es_error_de_red(e):
        return ("Se cortó la conexión esperando la respuesta del CRM. "
                "Revisá en Growi si la orden entró antes de volver a mandarla.")
    if _es_error_de_red(e):
        return ("No se puede conectar con el CRM de Growi en este momento. "
                "Es un problema de conexión, no de tus datos: probá de nuevo "
                "en unos minutos.")
    print(f"[envío] error no contemplado: {e!r}", flush=True)
    return ("No pudimos enviar la orden al CRM. Si vuelve a pasar, avisale al "
            "administrador.")


def _registrar_uso_de_ordenes(accion, ordenes, crm, *, post_url=None, cliente_ig=None,
                              account_id=None):
    """Registra el consumo de una tanda YA ENVIADA.

    Solo si el CRM la aceptó: `used_quantities` no distingue envíos buenos de
    fallidos, así que grabar antes de tiempo le quema al vendedor esa cantidad
    para siempre. Si el CRM aceptó solo una parte, tampoco registramos: no
    sabemos CUÁL entró, y marcar de más es peor que marcar de menos (con marcar
    de menos, como mucho se repite un número).
    """
    if not crm or not crm.get("success"):
        print(f"[uso] la tanda no entró completa; no registro consumo ({accion})", flush=True)
        return
    insertadas = crm.get("insertadas")
    # Contra lo que le llegó al CRM (un comentario con dos géneros son dos
    # órdenes), no contra las tarjetas: si no, entraba una mitad y se anotaba
    # todo. Las duplicadas que descartó el CRM ya estaban cargadas: cuentan.
    enviadas = crm.get("enviadas") or len(ordenes)
    if insertadas is not None and insertadas + (crm.get("duplicadas") or 0) < enviadas:
        print(f"[uso] el CRM tomó {insertadas} de {enviadas} órdenes; "
              f"no registro consumo para no quemar cantidades que no salieron", flush=True)
        return
    for o in ordenes:
        try:
            qty = int(float(o.get("cantidad") or 0)) or None
        except (TypeError, ValueError):
            qty = None
        _log_uso(accion, post_url=post_url, client_ig_username=cliente_ig,
                 qty=qty, product_type=_tipo_producto(o.get("prod") or ""),
                 account_id=account_id)


@app.route("/api/enviar_trafico", methods=["POST"])
@require_login
def enviar_trafico():
    data = request.get_json()
    ordenes = data.get("ordenes", [])
    if not ordenes:
        return jsonify({"error": "Sin órdenes"}), 400

    cliente_ig = data.get("client")

    try:
        crm, texto, status = _enviar_ordenes_crm(
            ordenes,
            post_url=data.get("url"),
            cliente_ig=cliente_ig,
            idventa_elegida=data.get("idventa"),
            disponible=data.get("disponible"),
            account_id=session.get("account_id"),
            user_id=session.get("user_id"),
            username=session.get("username"),
        )
    except CredencialAusente as e:
        # Igual que en /api/publicar: la orden se guarda antes de mandarlo al
        # login, así no pierde lo que había cargado por una sesión vencida.
        print(f"[enviar_trafico] sin credencial del CRM: {e}", flush=True)
        guardada = _encolar_pendiente(data.get("url"), [], ordenes, cliente_ig,
                                      str(e), disponible=data.get("disponible"),
                                      trace_id=getattr(e, "growi_trace_id", None))
        return _respuesta_relogin(
            "Tu sesión venció. Guardamos la orden: volvé a entrar y reintentala "
            "desde 'Órdenes que no entraron'." if guardada else None,
            encolada=bool(guardada),
            encolada_id=guardada.get("id") if guardada else None,
        )
    except Exception as e:
        print(f"[enviar_trafico] error: {e!r}", flush=True)
        error = _mensaje_de_error_de_envio(e)
        # Igual que en /api/publicar: si el envío no llegó a salir, la orden se
        # guarda en vez de perderse. Acá no hay comentarios generados por IA de
        # por medio, pero el vendedor igual armó la orden a mano, y hasta ahora
        # un login rebotado se la borraba y lo dejaba sin nada que reintentar.
        encolada = None
        if _seguro_de_reintentar(e):
            encolada = _encolar_pendiente(data.get("url"), [], ordenes,
                                          cliente_ig, error,
                                          disponible=data.get("disponible"),
                                          trace_id=getattr(e, "growi_trace_id", None))
            if encolada:
                error = (f"{error}\n\nLa orden quedó guardada: reintentala desde "
                         "'Órdenes que no entraron'.")
        return jsonify({"error": error,
                        "motivo": None if encolada else _motivo_de_error_de_envio(e),
                        "encolada": bool(encolada),
                        "encolada_id": encolada.get("id") if encolada else None}), 500

    # El consumo se registra RECIÉN ACÁ, con la orden ya aceptada. Antes se
    # grababa antes de mandar: si el CRM rechazaba o se caía la red, la cantidad
    # quedaba igual marcada como usada y la tirada automática no volvía a
    # proponerla nunca más para ese cliente. Se quemaban números con cada fallo.
    _registrar_uso_de_ordenes("enviar_trafico", ordenes, crm,
                              post_url=data.get("url"), cliente_ig=cliente_ig)
    # Lo interpretado, no el texto crudo: el front lee success/insertadas/
    # errors, que es la forma vieja, y la API nueva contesta con otra.
    return jsonify({k: v for k, v in crm.items() if k != "raw"})


# ── Menú de admin self-serve (TAREA 3) ──────────────────────────────────────────

def _repo_error_response(fn):
    """Traduce RepoError (validación de negocio) a 400 con mensaje claro."""
    @wraps(fn)
    def wrapper(*a, **kw):
        if _repo is None:
            return jsonify({"error": "Base de datos no disponible"}), 503
        try:
            return fn(*a, **kw)
        except _repo.RepoError as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            print(f"[admin] error: {e!r}", flush=True)
            return jsonify({"error": "Error interno"}), 500
    return wrapper


@app.route("/admin")
@require_admin
def admin_page():
    resp = make_response(render_template("admin.html", username=session.get("username", ""),
                                         is_admin=True, account_id=session.get("account_id") or ""))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return resp


@app.route("/mis-clientes")
@require_login
def mis_clientes_page():
    """Los VENDEDORES gestionan SOLO sus propios clientes: misma UI que el admin
    pero en modo acotado (sin selector de vendedor ni pestañas de usuarios/
    vendedores/uso). El scoping a su cuenta lo garantiza _target_account_id."""
    resp = make_response(render_template("admin.html", username=session.get("username", ""),
                                         is_admin=False, account_id=session.get("account_id") or "",
                                         show_fac_u_usage=_es_cuenta_facu_panel()))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return resp


def _cuenta_es_facu(account_id):
    """Comprueba la cuenta dueña de las funciones premium exclusivas de Facu."""
    if not account_id or _repo is None:
        return False
    try:
        cuenta = _repo.get_vendedor(int(account_id)) or {}
        slug_facu = os.environ.get("CROW_FACU_ACCOUNT_SLUG", "growi-facu").strip().lower()
        return (cuenta.get("slug") or "").strip().lower() == slug_facu
    except Exception as e:
        print(f"[cuenta] no pude identificar la cuenta de Facu ({e})", flush=True)
        return False


def _es_cuenta_facu_panel():
    """La pestaña de consumo personal solo se habilita para la cuenta de Facu."""
    return not session.get("is_admin") and _cuenta_es_facu(session.get("account_id"))


@app.route("/api/mi-consumo-tokens", methods=["GET"])
@require_login
def mi_consumo_tokens():
    """Resumen de consumo de IA de Facu, limitado a la cuenta de la sesión."""
    if session.get("is_admin") or not _es_cuenta_facu_panel():
        return jsonify({"error": "No disponible"}), 404
    if _repo is None:
        return jsonify({"error": "El registro de consumo no está disponible"}), 503
    try:
        datos = _repo.resumen_tokens(dias=30, account_id=int(session["account_id"]))
        return jsonify(datos or {"dias": 30, "llamadas": 0, "costo_usd": 0,
                                 "input_tokens": 0, "output_tokens": 0,
                                 "por_kind": [], "por_publicacion": []})
    except Exception as e:
        print(f"[tokens] no pude traer el consumo de Facu ({e!r})", flush=True)
        return jsonify({"error": "No pude calcular tu consumo de IA"}), 500


def _target_account_id():
    """Cuenta sobre la que se opera. El VENDEDOR (no admin) siempre trabaja sobre
    SU propia cuenta: ignora el ?vendedor, así no puede tocar clientes de otras
    cuentas. El ADMIN elige la cuenta por query string (?vendedor=<id>) o el body."""
    if not session.get("is_admin"):
        acc = session.get("account_id")
        if acc:
            return acc
        raise _repo.RepoError("Cuenta no disponible")
    raw = (request.args.get("vendedor")
           or (request.get_json(silent=True) or {}).get("account_id")
           or (request.get_json(silent=True) or {}).get("vendedor"))
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise _repo.RepoError("Falta indicar el vendedor")


# --- Vendedores (cuentas) ---
@app.route("/api/admin/vendedores", methods=["GET"])
@require_admin
@_repo_error_response
def admin_vendedores_list():
    vendedores = _repo.list_vendedores()
    for vendedor in vendedores:
        agente = _repo.get_auto_agente(vendedor["id"])
        clientes_activos = [
            c for c in _repo.list_clients(vendedor["id"])
            if c.get("status") == "active"
        ]
        perfiles = (set(agente["perfiles_ig"])
                    if agente and agente.get("perfiles_ig") is not None else None)
        vendedor["agente_auto"] = {
            "configurado": agente is not None,
            "activo": bool(agente and agente.get("activo")),
            "perfiles_ig": [c["ig_username"] for c in clientes_activos
                            if perfiles is None or c["ig_username"] in perfiles],
        }
    return jsonify({"vendedores": vendedores})


@app.route("/api/admin/vendedores", methods=["POST"])
@require_admin
@_repo_error_response
def admin_vendedores_create():
    d = request.get_json(silent=True) or {}
    v = _repo.create_vendedor(
        name=d.get("name", ""),
        crm_email=d.get("crm_email", ""),
        crm_url=d.get("crm_url", ""),
        crm_idvendedor=d.get("crm_idvendedor", ""),
        crm_idventa=d.get("crm_idventa", ""),
        crm_proxy=d.get("crm_proxy", ""),
        crm_disponible=d.get("crm_disponible", ""),
    )
    return jsonify({"vendedor": v}), 201


@app.route("/api/admin/vendedores/<int:account_id>", methods=["PATCH"])
@require_admin
@_repo_error_response
def admin_vendedores_update(account_id):
    d = request.get_json(silent=True) or {}
    # Campos presentes en el body se actualizan; ausentes quedan igual.
    # crm_password no está en la lista a propósito: el admin no carga ni cambia
    # la contraseña de Growi de nadie. Si viene en el body, se ignora.
    kwargs = {k: d[k] for k in (
        "name", "active", "crm_email", "crm_url",
        "crm_idvendedor", "crm_idventa", "crm_proxy", "crm_disponible",
    ) if k in d}
    # Si cambiaron credenciales, la sesión CRM cacheada quedó vieja. Se invalida
    # ANTES (con el email viejo, que es la clave con la que está guardada) y
    # DESPUÉS (por si el email no cambió y la entrada es la misma).
    _olvidar_sesion_de_cuenta(account_id)
    v = _repo.update_vendedor(account_id, **kwargs)
    _olvidar_sesion_de_cuenta(account_id)
    return jsonify({"vendedor": v})


@app.route("/api/admin/vendedores/<int:account_id>/estado", methods=["PATCH"])
@require_admin
@_repo_error_response
def admin_vendedores_estado(account_id):
    """Resuelve una solicitud de acceso: {"status": "approved"|"rejected"}. Es lo
    que el admin toca en el panel cuando le llega un vendedor nuevo."""
    d = request.get_json(silent=True) or {}
    v = _repo.set_vendedor_status(account_id, (d.get("status") or "").strip())
    _olvidar_sesion_de_cuenta(account_id)
    return jsonify({"vendedor": v})


# --- Usuarios / logins (scoped al vendedor elegido: ?vendedor=<account_id>) ---
# Cada usuario es un login propio = un asiento. Sin esto no se pueden dar de alta
# ni de baja vendedores desde el panel (había que tocar código y redeployar).
@app.route("/api/admin/usuarios", methods=["GET"])
@require_admin
@_repo_error_response
def admin_usuarios_list():
    return jsonify({"usuarios": _repo.list_users(_target_account_id())})


@app.route("/api/admin/usuarios", methods=["POST"])
@require_admin
@_repo_error_response
def admin_usuarios_create():
    d = request.get_json(silent=True) or {}
    u = _repo.create_user(
        _target_account_id(),
        username=d.get("username", ""),
        password=d.get("password", ""),
        role=d.get("role", "vendedor"),
    )
    return jsonify({"usuario": u}), 201


@app.route("/api/admin/usuarios/<int:user_id>", methods=["PATCH"])
@require_admin
@_repo_error_response
def admin_usuarios_update(user_id):
    d = request.get_json(silent=True) or {}
    u = _repo.update_user(
        _target_account_id(), user_id,
        active=d.get("active"),
        role=d.get("role"),
        password=d.get("password"),
    )
    return jsonify({"usuario": u})


# --- Clientes (scoped al vendedor elegido: ?vendedor=<account_id>) ---
# ── Campañas / ventas del CRM (de dónde salen los fondos) ───────────────────────
# GET /trafico/campanas es el listado del paso 1 del tráfico en el panel de
# Growi: paginado, acotado al usuario logueado, y con `antiguas=1` suma las
# viejas. Se traduce a la misma forma que salía del HTML de traer_campanas.php,
# que es la que consume el resto del sistema (front incluido).
_CAMPANAS_POR_PAGINA = 100
_CAMPANAS_MAX_PAGINAS = 20


def _venta_de_campana(c):
    vend = c.get("vendedor") or {}
    fecha = _dt_ar(c.get("fecha"))
    return {
        "idventa": str(c.get("venta_id") or "").strip(),
        "idvendedor": str(vend.get("id") or "").strip(),
        "nombre": (c.get("nombre") or "").strip(),
        "correo": "",
        "vendedor": " ".join(x for x in (vend.get("nombre"), vend.get("apellido")) if x),
        "estado": (c.get("estado_venta") or "").strip(),
        "disponible": "" if c.get("disponible") is None else str(c.get("disponible")),
        "monto": "" if c.get("monto") is None else str(c.get("monto")),
        # En hora AR y con el formato de antes: el front corta los primeros 10
        # caracteres para mostrar el día, y _ultima_campana compara como texto.
        "fecha": fecha.strftime("%Y-%m-%d %H:%M:%S") if fecha else "",
    }


def _campanas_crm(account_id, antiguas):
    ventas, vistos, pagina = [], set(), 1
    while True:
        params = {"per_page": _CAMPANAS_POR_PAGINA, "page": pagina, "dir": "desc"}
        if antiguas:
            params["antiguas"] = 1
        d = _api("GET", "/trafico/campanas", account_id=account_id, params=params,
                 timeout=60) or {}
        for c in d.get("data") or []:
            v = _venta_de_campana(c)
            if v["idventa"] and v["idventa"] not in vistos:
                vistos.add(v["idventa"])
                ventas.append(v)
        ultima = int((d.get("meta") or {}).get("last_page") or 1)
        if pagina >= ultima or pagina >= _CAMPANAS_MAX_PAGINAS:
            return ventas
        pagina += 1


def _venta_saldo(v):
    try:
        return float(v.get("disponible") or 0)
    except (TypeError, ValueError):
        return 0.0


# A qué perfil de IG pertenece cada campaña. El nombre del CRM no sirve para
# agrupar ("Peter J Fouernier" / "Peter Fournier" / "Peter Fouernier" son la misma
# persona), pero la venta trae el cliente_url, que es el perfil real. Una
# campaña no cambia de perfil, así que se cachea sin vencimiento.
_VENTA_IG_CACHE = {}
_IG_URL_RE = re.compile(r"instagram\.com/+([^/?#\s]+)", re.I)


def _ig_de_url(url):
    m = _IG_URL_RE.search(url or "")
    return m.group(1).strip().lower() if m else ""


def _venta_ig_username(account_id, idventa):
    key = (account_id, str(idventa))
    if key in _VENTA_IG_CACHE:
        return _VENTA_IG_CACHE[key]
    ig = ""
    try:
        d = (_api("GET", f"/ventas/{int(idventa)}", account_id=account_id, timeout=20)
             or {}).get("data") or {}
        ig = _ig_de_url(d.get("cliente_url"))
    except Exception as e:
        print(f"[ventas] no pude resolver el perfil de la campaña {idventa}: {e!r}", flush=True)
    _VENTA_IG_CACHE[key] = ig
    return ig


def _precargar_ig_de_ventas(account_id, pendientes):
    """Llena el caché de perfiles leyendo el listado de ventas de a 100, en vez
    de pedir una por una: son ~3 pedidos contra ~270. Corta apenas tiene todas
    las que faltan.

    Devuelve True si leyó el listado ENTERO. Ahí, las que siguen faltando no
    las va a encontrar tampoco GET /ventas/{id}: son campañas viejas que la API
    nueva no expone (dan 404), y pedirlas de a una eran ~80 pedidos al pedo."""
    faltan = set(pendientes)
    pagina = 1
    while faltan and pagina <= 10:
        try:
            d = _api("GET", "/ventas", account_id=account_id, timeout=60,
                     params={"per_page": 100, "page": pagina}) or {}
        except Exception as e:
            print(f"[ventas] no pude leer el listado de ventas ({e!r}); sigo de a una",
                  flush=True)
            return False
        for v in d.get("data") or []:
            vid = str(v.get("id") or "")
            if vid:
                _VENTA_IG_CACHE[(account_id, vid)] = _ig_de_url(v.get("cliente_url"))
                faltan.discard(vid)
        meta = d.get("meta") or d
        if pagina >= int(meta.get("last_page") or 1):
            return True
        pagina += 1
    return not faltan


def _agregar_ig_a_ventas(account_id, ventas):
    """Completa el @usuario de cada campaña: primero en bloque desde el listado
    de ventas, y las que no aparezcan ahí, de a una y en paralelo."""
    from concurrent.futures import ThreadPoolExecutor
    pendientes = [v["idventa"] for v in ventas if (account_id, v["idventa"]) not in _VENTA_IG_CACHE]
    if len(pendientes) > 5:
        completo = _precargar_ig_de_ventas(account_id, pendientes)
        pendientes = [i for i in pendientes if (account_id, i) not in _VENTA_IG_CACHE]
        if completo:
            for i in pendientes:
                _VENTA_IG_CACHE[(account_id, i)] = ""
            pendientes = []
    if pendientes:
        with ThreadPoolExecutor(max_workers=5) as pool:
            list(pool.map(lambda i: _venta_ig_username(account_id, i), pendientes))
    for v in ventas:
        v["ig_username"] = _VENTA_IG_CACHE.get((account_id, v["idventa"]), "")
    return ventas


# Listado de campañas por cuenta. TTL corto: el saldo cambia con cada envío.
_VENTAS_CACHE = {}
_VENTAS_TTL = 300


def _traer_ventas(account_id, usar_cache=True):
    entry = _VENTAS_CACHE.get(account_id)
    if usar_cache and entry and (time.time() - entry[0]) < _VENTAS_TTL:
        return entry[1]

    activas = _campanas_crm(account_id, antiguas=False)
    ids_activas = {v["idventa"] for v in activas}
    por_id = {v["idventa"]: v for v in _campanas_crm(account_id, antiguas=True)}
    for v in activas:
        por_id.setdefault(v["idventa"], v)
    ventas = list(por_id.values())
    for v in ventas:
        v["activa"] = v["idventa"] in ids_activas
    _agregar_ig_a_ventas(account_id, ventas)
    ventas.sort(key=lambda v: (not v["activa"], -_venta_saldo(v)))
    _VENTAS_CACHE[account_id] = (time.time(), ventas)
    return ventas


def _ultima_campana(ventas, ig_username):
    """La campaña MÁS RECIENTE del perfil. Se prefiere entre las activas; si el
    cliente no tiene ninguna activa, se cae a la última histórica."""
    ig = (ig_username or "").strip().lstrip("@").lower()
    if not ig:
        return None
    propias = [v for v in ventas if v.get("ig_username") == ig]
    if not propias:
        return None
    activas = [v for v in propias if v.get("activa")]
    pool = activas or propias
    return max(pool, key=lambda v: (v.get("fecha") or "", _venta_saldo(v)))


def resolver_venta(account_id, ig_username, idventa_elegida=None, refrescar=False):
    """De dónde sale la plata para este cliente, en orden:
       0) la campaña elegida a mano en el envío (posts sin cliente),
       1) la campaña asignada a mano en Mis clientes,
       2) la ÚLTIMA campaña de su propio perfil de IG (lo normal),
       3) la campaña por defecto de la cuenta / .env — solo si no hay match.
    Devuelve dict con idventa, idvendedor, origen, detalle y saldo (None si no
    se pudo leer la campaña)."""
    ig = (ig_username or "").strip().lstrip("@").lower()
    cfg = _account_crm_cfg(account_id)

    # Los valores del .env son los del DUEÑO de la agencia. Para una cuenta de
    # vendedor no son un "default razonable": son los datos de otra persona, y
    # usarlos carga la orden a su nombre y la descuenta de SU campaña, aunque la
    # sesión del CRM sea la correcta. Por eso solo se aceptan cuando no hay
    # cuenta (admin operando sin vendedor elegido, o instalación sin DB).
    if account_id is None:
        env_venta, env_vendedor = GROWI_IDVENTA, GROWI_IDVENDEDOR
    else:
        env_venta, env_vendedor = "", ""

    # El idvendedor de la CUENTA manda. Se guarda al loguearse (ver
    # _refrescar_idvendedor) leyéndolo del propio CRM, así que es su valor real y
    # no depende de que el parseo de campañas funcione justo en el envío. El de
    # la campaña queda como respaldo: son el mismo número, porque el listado de
    # campañas está acotado al vendedor logueado.
    idvendedor_cuenta = (cfg.get("crm_idvendedor") or "").strip()

    default = {
        "idventa": cfg.get("crm_idventa") or env_venta,
        "idvendedor": idvendedor_cuenta or env_vendedor,
        "origen": "default",
        "detalle": "campaña por defecto de la cuenta",
        "saldo": None,
        # "la campaña que el cliente tenía asignada ya no está en el CRM". Lo lee
        # el envío para repisar el preseteo con la campaña que sí funcionó.
        "pin_vencido": False,
    }

    # refrescar=True lo usa el ENVÍO: el saldo va cacheado 5 minutos, y mandarle
    # al CRM un `disponible` viejo hace que el `resto` de la segunda orden de la
    # tanda salga mal. Para las pantallas, el caché sigue estando bien.
    ventas = []
    try:
        ventas = _traer_ventas(account_id, usar_cache=not refrescar)
    except Exception as e:
        print(f"[fondos] no pude leer las campañas ({e!r}); uso la de por defecto", flush=True)

    # La campaña que la ficha del cliente tiene asignada hoy. Se lee una sola vez:
    # la usan tanto la regla 1 como la comparación de la regla 0.
    cli, manual = None, ""
    if _repo is not None and ig:
        try:
            cli = _repo.get_client_by_ig_username(ig, account_id)
        except Exception:
            cli = None
        manual = (cli or {}).get("crm_idventa") or ""

    # 0) Elegida a mano en este envío. Se valida contra las campañas de la cuenta
    #    para que nadie pueda descontarle a una venta que no es suya.
    elegida = str(idventa_elegida or "").strip()
    if elegida:
        v = next((x for x in ventas if x["idventa"] == elegida), None)
        if v:
            # ¿Es un cambio DE VERDAD o el front mandó de vuelta la que ya
            # correspondía? El paso de órdenes preselecciona la campaña resuelta,
            # así que casi todos los envíos llegan con `idventa`; sin esta
            # comparación, "elegida" no distingue al vendedor cambiando la
            # campaña de la preselección automática, y terminaríamos pineándole
            # una campaña a cada cliente que hoy resuelve solo.
            ya_tenia = manual or ((_ultima_campana(ventas, ig) or {}).get("idventa") or "")
            return {
                "idventa": v["idventa"],
                "idvendedor": idvendedor_cuenta or v["idvendedor"] or default["idvendedor"],
                "origen": "elegida",
                "detalle": f"campaña #{v['idventa']} ({v['nombre']}) elegida en el envío",
                "saldo": _venta_saldo(v),
                "pin_vencido": False,
                # ya_tenia vacío = el cliente no tiene campaña asignada y su
                # perfil tampoco tiene ninguna: la elección del vendedor es lo
                # único que hay, y guardarla evita caer en la de por defecto.
                "cambio_real": elegida != ya_tenia,
            }
        print(f"[fondos] la campaña elegida #{elegida} no es de esta cuenta; sigo con la resolución normal", flush=True)

    # 1) Asignación manual: manda siempre, pero solo si la campaña sigue existiendo.
    pin_vencido = False
    if manual:
        v = next((x for x in ventas if x["idventa"] == manual), None)
        if v or not ventas:
            return {
                "idventa": manual,
                "idvendedor": (idvendedor_cuenta or (v or {}).get("idvendedor")
                               or (cli or {}).get("crm_idvendedor") or default["idvendedor"]),
                "origen": "manual",
                "detalle": f"campaña #{manual} asignada al cliente",
                "saldo": _venta_saldo(v) if v else None,
                "pin_vencido": False,
            }
        pin_vencido = True
        print(f"[fondos] la campaña #{manual} de @{ig} ya no existe; busco la última", flush=True)

    # 2) Última campaña del propio perfil.
    v = _ultima_campana(ventas, ig)
    if v:
        return {
            "idventa": v["idventa"],
            "idvendedor": idvendedor_cuenta or v["idvendedor"] or default["idvendedor"],
            "origen": "auto",
            "detalle": f"última campaña de @{ig} (#{v['idventa']}, {v['nombre']})",
            "saldo": _venta_saldo(v),
            "pin_vencido": pin_vencido,
        }

    # 3) Sin similitudes: la de por defecto.
    return {**default, "pin_vencido": pin_vencido}


@app.route("/api/ventas", methods=["GET"])
@require_login
def ventas_crm():
    """Campañas del CRM de la cuenta logueada, con su saldo disponible y el perfil
    de IG al que pertenecen. El front las usa para asignarle a cada cliente de qué
    campaña salen sus fondos, y para poder ir cambiando entre las suyas.

    Trae SIEMPRE activas + antiguas: cada campaña viene marcada con "activa", para
    que se vea el saldo remanente de las viejas sin perder de vista cuál es la
    vigente. ?ig=<usuario> filtra las de un perfil."""
    try:
        account_id = _target_account_id() if session.get("is_admin") else session.get("account_id")
    except Exception:
        account_id = session.get("account_id")

    try:
        ventas = _traer_ventas(account_id, usar_cache=request.args.get("fresh") != "1")
        ig = (request.args.get("ig") or "").strip().lstrip("@").lower()
        if ig:
            ventas = [v for v in ventas if v["ig_username"] == ig]
        return jsonify({"ventas": ventas})
    except Exception as e:
        print(f"[ventas] error leyendo /trafico/campanas: {e!r}", flush=True)
        return jsonify({"error": _mensaje_amigable(e), "ventas": []}), 502


@app.route("/api/venta-resuelta", methods=["GET"])
@require_login
def venta_resuelta():
    """De qué campaña saldría la plata para este cliente, y cuánto le queda.

    Es la MISMA resolución que hace el envío (resolver_venta), expuesta para que
    el paso de órdenes pueda mostrar de antemano la campaña asignada y su saldo.
    Antes el front solo sabía la campaña cuando el vendedor la elegía a mano, así
    que a un cliente con campaña asignada y sin plata no había forma de avisarle
    hasta que el envío ya había rebotado.

    ?ig= vacío es válido: es el post sin cliente, y ahí la resolución cae en la
    campaña por defecto (o en ninguna).
    """
    try:
        account_id = _target_account_id() if session.get("is_admin") else session.get("account_id")
    except Exception:
        account_id = session.get("account_id")

    ig = (request.args.get("ig") or "").strip().lstrip("@").lower()
    try:
        # Sin refrescar: esto corre al abrir el paso de órdenes y el caché de 5
        # minutos alcanza para mostrarlo. El número que MANDA es el que relee el
        # envío con refrescar=True; este es el aviso temprano.
        fondos = resolver_venta(account_id, ig)
        return jsonify({
            "idventa": fondos["idventa"],
            "origen":  fondos["origen"],
            "detalle": fondos["detalle"],
            "saldo":   fondos["saldo"],
        })
    except Exception as e:
        print(f"[fondos] no pude resolver la campaña de @{ig or '—'}: {e!r}", flush=True)
        return jsonify({"error": _mensaje_amigable(e)}), 502


@app.route("/api/admin/clients", methods=["GET"])
@require_login
@_repo_error_response
def admin_clients_list():
    clients = _repo.list_clients(_target_account_id())
    # El genérico no pertenece a ninguna cuenta a los fines del panel: es del
    # sistema, se aplica a los posts sin cliente de TODOS los vendedores y solo
    # el admin lo ve (marcado como reservado, sin borrar/pausar/renombrar).
    if session.get("is_admin"):
        for c, extra in ((_repo.get_generic_client(), _SISTEMA[_repo.GENERIC_IG]),
                         (_repo.get_keyword_client(), _SISTEMA[_repo.KEYWORD_IG])):
            if c:
                clients = clients + [{**c, "reserved": True, **extra}]
    return jsonify({"clients": clients})


# Textos de las fichas del sistema (las dos las edita solo el admin). Viven acá
# y no en el JS para que la ficha nueva no obligue a tocar el front.
_SISTEMA = {
    "__generico__": {
        "display_name": "Genéricos (posts sin cliente)",
        "system_icon": "🌐",
        "system_desc": "Se aplica a todo post que no sea de un cliente cargado, en todos los vendedores",
        "system_title": "Prompt de los posts sin cliente",
        "system_sub": "Es el prompt que se usa en TODOS los vendedores cuando el post no es de un cliente cargado. Se edita solo desde acá.",
    },
    "__keyword__": {
        "display_name": "Palabra clave (modo keyword)",
        "system_icon": "🔑",
        "system_desc": "Los comentarios que son una sola palabra repetida (CLAUDE / Claude / claude), en todos los vendedores",
        "system_title": "Prompt del modo palabra clave",
        "system_sub": "Es el prompt que se usa cuando el vendedor activa \"Comentarios de palabra clave\". No se le suma el genérico ni el prompt del cliente: es autónomo. Usá {keyword} donde va la palabra.",
    },
}


@app.route("/api/admin/clients", methods=["POST"])
@require_login
@_repo_error_response
def admin_clients_create():
    d = request.get_json(silent=True) or {}
    c = _repo.create_client(
        _target_account_id(),
        ig_username=d.get("ig_username", ""),
        display_name=d.get("display_name", ""),
        prompt=d.get("prompt", ""),
        status=d.get("status", "active"),
        gender=d.get("gender"),
        quality=d.get("quality"),
        ranges=d.get("ranges"),
        crm_idventa=d.get("crm_idventa"),
        crm_idvendedor=d.get("crm_idvendedor"),
        keyword_mode=d.get("keyword_mode"),
        prompt_standalone=d.get("prompt_standalone"),
    )
    return jsonify({"client": c}), 201


@app.route("/api/admin/clients/<int:client_id>", methods=["PATCH"])
@require_login
@_repo_error_response
def admin_clients_update(client_id):
    d = request.get_json(silent=True) or {}
    # Las fichas del sistema (genérico y keyword) se editan por su propio camino:
    # solo el prompt y los ajustes, nunca el @usuario ni el estado.
    sistema = {c["id"]: c["ig_username"]
               for c in (_repo.get_generic_client(), _repo.get_keyword_client()) if c}
    if client_id in sistema:
        if not session.get("is_admin"):
            return jsonify({"error": "Requiere permisos de administrador"}), 403
        c = _repo.update_system_client(
            sistema[client_id],
            prompt=d.get("prompt"),
            gender=d.get("gender"), gender_set=("gender" in d),
            quality=d.get("quality"), quality_set=("quality" in d),
            ranges=d.get("ranges"), ranges_set=("ranges" in d),
        )
        return jsonify({"client": {**c, "reserved": True,
                                   **_SISTEMA.get(sistema[client_id], {})}})
    c = _repo.update_client(
        _target_account_id(), client_id,
        display_name=d.get("display_name"),
        prompt=d.get("prompt"),
        status=d.get("status"),
        ig_username=d.get("ig_username"),
        gender=d.get("gender"),
        gender_set=("gender" in d),
        quality=d.get("quality"),
        quality_set=("quality" in d),
        ranges=d.get("ranges"),
        ranges_set=("ranges" in d),
        crm_idventa=d.get("crm_idventa"),
        crm_idvendedor=d.get("crm_idvendedor"),
        keyword_mode=d.get("keyword_mode"),
        keyword_mode_set=("keyword_mode" in d),
        prompt_standalone=d.get("prompt_standalone"),
        prompt_standalone_set=("prompt_standalone" in d),
    )
    return jsonify({"client": c})


@app.route("/api/admin/clients/<int:client_id>", methods=["DELETE"])
@require_login
@_repo_error_response
def admin_clients_delete(client_id):
    sistema = [c["id"] for c in (_repo.get_generic_client(), _repo.get_keyword_client()) if c]
    if client_id in sistema:
        return jsonify({"error": "Es una ficha del sistema y no se puede borrar"}), 400
    ok = _repo.delete_client(_target_account_id(), client_id)
    return jsonify({"deleted": ok})


# ── Pedidos de ajuste de prompt ──────────────────────────────────────────────
# El vendedor deja el pedido escrito (texto plano, sin IA: no gasta tokens) y el
# admin lo resuelve desde /admin con el asistente de IA, que es admin-only.

@app.route("/api/prompt-requests", methods=["POST"])
@require_login
@_repo_error_response
def prompt_requests_create():
    d = request.get_json(silent=True) or {}
    try:
        client_id = int(d.get("client_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "Falta indicar el cliente"}), 400
    p = _repo.create_prompt_request(
        _target_account_id(), client_id,
        user_id=session.get("user_id"),
        username=session.get("username", ""),
        text=d.get("text", ""),
    )
    return jsonify({"request": p}), 201


@app.route("/api/prompt-requests", methods=["GET"])
@require_login
@_repo_error_response
def prompt_requests_list():
    # El admin ve la cola de TODAS las cuentas; el vendedor solo la suya.
    account_id = None if session.get("is_admin") else session.get("account_id")
    status = (request.args.get("status") or "").strip() or None
    return jsonify({"requests": _repo.list_prompt_requests(account_id, status)})


@app.route("/api/prompt-requests/<int:request_id>", methods=["PATCH"])
@require_admin
@_repo_error_response
def prompt_requests_update(request_id):
    d = request.get_json(silent=True) or {}
    p = _repo.set_prompt_request_status(
        request_id, (d.get("status") or "").strip(),
        resolved_by=session.get("username", ""),
    )
    return jsonify({"request": p})


# ── Cola de órdenes pendientes de envío al CRM ───────────────────────────────

@app.route("/api/ordenes-pendientes", methods=["GET"])
@require_login
@_repo_error_response
def ordenes_pendientes_list():
    """Órdenes que no pudieron salir al CRM y su estado en la cola de reintentos.

    Sin esta vista, una orden que queda en 'revisar' o 'fallida' es invisible:
    el worker deja de tocarla y nadie se entera hasta que el cliente reclama.
    """
    # El admin ve la cola de TODAS las cuentas; el vendedor solo la suya.
    account_id = None if session.get("is_admin") else session.get("account_id")
    estados = [e for e in (request.args.get("estados") or "").split(",") if e]
    return jsonify({
        "ordenes": _repo.list_pending_orders(account_id, estados or None),
        "conteo": _repo.contar_ordenes_en_cola(),
    })


@app.route("/api/ordenes-pendientes/<int:orden_id>/cancelar", methods=["POST"])
@require_login
@_repo_error_response
def ordenes_pendientes_cancelar(orden_id):
    """Baja manual: el vendedor ya la cargó a mano en Growi, o no la quiere más."""
    account_id = None if session.get("is_admin") else session.get("account_id")
    ok = _repo.cancelar_orden(orden_id, account_id)
    if not ok:
        return jsonify({"error": "No se pudo cancelar (ya salió, o la está enviando el worker)"}), 400
    return jsonify({"ok": True})


# ── Trazabilidad del CRM: qué le mandamos a Growi y qué contestó ─────────────

@app.route("/api/growi-calls", methods=["GET"])
@require_login
@_repo_error_response
def growi_calls_list():
    """Últimas llamadas al CRM. El admin ve todas; el vendedor, solo las suyas.

    Es la respuesta a "mandé la orden y no entró": acá está el payload exacto,
    la respuesta cruda del CRM y el status, sin depender de logs rotados.
    """
    account_id = None if session.get("is_admin") else session.get("account_id")
    return jsonify({
        "calls": _repo.list_growi_calls(
            account_id,
            operacion=(request.args.get("operacion") or "").strip() or None,
            solo_errores=request.args.get("errores") == "1",
            q=(request.args.get("q") or "").strip() or None,
            trace_id=(request.args.get("trace_id") or "").strip() or None,
            limite=request.args.get("limite", 200),
        ),
        "resumen": _repo.growi_calls_resumen(account_id),
    })


@app.route("/api/ordenes-pendientes/<int:orden_id>/reintentar", methods=["POST"])
@require_login
@_repo_error_response
def ordenes_pendientes_reintentar(orden_id):
    """Reintento manual de una orden que quedó frenada en la cola.

    Solo la cola: `pending_orders` guarda el payload completo (comentarios
    incluidos), así que reenviarla es reusar el envío original. Los envíos
    rebotados que NO llegaron a encolarse tienen solo la traza de auditoría —
    de esos no quedaron los comentarios, y por eso no se pueden reintentar desde
    el historial.

    El envío sale ACÁ, sincrónico. Antes se devolvía la orden a la cola y la
    despachaba el worker de fondo; ese worker ya no existe, porque reintentar
    necesita loguearse al CRM y la contraseña del vendedor solo está en memoria
    mientras él está logueado. Este request es justamente ese momento.

    El claim atómico contra el envío duplicado sigue estando: lo hace
    `tomar_orden_puntual` antes de mandar nada.
    """
    # El reintento sale con la contraseña del que está logueado, y solo tenemos
    # la suya: el admin ya no puede reintentar la orden de un vendedor por él.
    # Se corta acá, ANTES del claim, para no dejarle la orden marcada 'enviando'
    # a alguien que no la puede mandar. Que la reintente su dueño, que es quien
    # tiene la credencial.
    account_id = None if session.get("is_admin") else session.get("account_id")
    if account_id is None:
        propietario = _repo.get_pending_order_account(orden_id)
        if propietario != session.get("account_id"):
            return jsonify({"error": "Esta orden la tiene que reintentar el "
                                     "vendedor: sale con su usuario de Growi y "
                                     "su contraseña no la guarda el sistema."}), 403

    orden = _repo.tomar_orden_puntual(orden_id, account_id)
    if not orden:
        return jsonify({"error": "No se pudo reintentar (ya salió, o hay un "
                                 "envío en curso)"}), 400

    try:
        crm = _reenviar_orden_de_cola(orden)
    except Exception as e:
        # Reintentable=False salvo que sepamos que NO salió: si el POST pudo
        # haber entrado, la orden queda a revisión y no se vuelve a mandar sola.
        _repo.reprogramar_orden(orden_id, f"{e.__class__.__name__}: {e}",
                                reintentable=False)
        print(f"[reintento] orden {orden_id} falló: {e!r}", flush=True)
        return jsonify({"error": _mensaje_de_error_de_envio(e)}), 502

    if crm and crm.get("success"):
        _repo.marcar_orden_enviada(orden_id)
        return jsonify({"ok": True, "insertadas": crm.get("insertadas", 0)})

    errores = "; ".join((crm or {}).get("errors") or []) or "el CRM rechazó la orden"
    _repo.reprogramar_orden(orden_id, errores, reintentable=False)
    return jsonify({"error": errores}), 502


# Motivos en criollo para la pantalla del vendedor. Se buscan como subcadena
# sobre el error y el cuerpo que contestó el CRM, en orden: el primero que
# engancha manda. Lo que no engancha con nada cae en "el CRM la rechazó", que es
# honesto: preferimos eso antes que inventarle una causa.
_MOTIVOS_ENVIO = (
    ("sin_campania",  ("no pudimos determinar la campaña", "no pudimos determinar el id",
                       "cuentasincrm", "elegí una campaña"),
     "No había una campaña activa a la que cargarle la orden"),
    ("sin_crm",       ("todavía no tiene el crm",),
     "Tu cuenta no tiene el CRM configurado"),
    # Va ANTES de "sesion": su texto contiene la palabra "sesión" y si no,
    # quedaría clasificado como "el CRM cortó la sesión", que manda a revisar la
    # contraseña cuando lo único que hay que hacer es volver a entrar.
    ("sin_credencial", ("credencialausente", "ya no tiene la contraseña"),
     "Tu sesión venció: volvé a entrar y reintentala"),
    ("saldo",         ("saldo", "disponible", "insuficiente"),
     "No alcanzaba el saldo de la campaña"),
    # También va ANTES de "sesion": el CRM redacta este rechazo diciendo que "la
    # sesión se renovó sola", así que matchea la aguja "sesión" y quedaba
    # clasificado como sesión caída — mandando a revisar un login que estaba
    # perfecto. Es el token de escritura, y el envío lo reintenta solo.
    ("token",         ("token_caducado", "permiso de escritura"),
     "El CRM caducó el permiso para cargar y rechazó la orden"),
    # "401" pelado matcheaba cualquier id o monto que lo tuviera adentro (una
    # campaña 33401, $4.0140) y disfrazaba de sesión caída un rechazo común. El
    # 401 de verdad llega como "401 Client Error: Unauthorized".
    ("sesion",        ("unauthorized", "login", "growiautherror", "sesión"),
     "El CRM cortó la sesión"),
    ("red",           ("timeout", "connection", "proxy", "growiunavailable",
                       "no se pudo conectar", "conexión", "conexion"),
     "No había conexión con el CRM"),
)


def _motivo_envio_criollo(*textos) -> tuple:
    """(codigo, texto) del motivo de un envío fallido, para mostrarle al vendedor."""
    plano = " ".join(t for t in textos if t).lower()
    for codigo, agujas, criollo in _MOTIVOS_ENVIO:
        if any(a in plano for a in agujas):
            return codigo, criollo
    return "rechazado", "El CRM rechazó la orden"


# Errores que se levantan ANTES de que el POST salga. Se buscan como subcadena
# sobre el error guardado en la traza: cuando el envío se frenó por uno de estos,
# a enviar_trafico.php no llegó nada y reenviarlo no puede duplicar la orden.
_ERRORES_PRE_ENVIO = (
    "growiautherror", "credencialausente", "cuentasincrm",
    "connecttimeout", "proxyerror", "connectionerror",
)


def _insertadas_de_traza(call) -> int:
    """Cuántas órdenes dijo el CRM que insertó en esa llamada. -1 si no se sabe.

    Es el dato que decide si un rebote se puede remandar: si el CRM llegó a
    insertar aunque sea una, reenviar la tanda la carga de nuevo y se le cobra
    dos veces al cliente.
    """
    cuerpo = call.get("response_snippet") or ""
    if not cuerpo:
        return -1
    try:
        data = json.loads(cuerpo)
    except Exception:
        # El snippet son los primeros 300 caracteres: si el JSON venía más
        # largo, no parsea y no podemos afirmar nada.
        m = re.search(r'"insertadas"\s*:\s*(\d+)', cuerpo)
        return int(m.group(1)) if m else -1
    return int(data.get("insertadas") or 0) if isinstance(data, dict) else -1


def _tecnico_de_traza(call) -> str:
    """El texto crudo del fallo, que es lo primero que pide el admin cuando le
    reenvían la captura.

    Antes era `error or "HTTP <status>"`, y justo en el caso más común —el CRM
    contestando 200 con success:false— no había error, así que el detalle
    técnico decía `HTTP 200` y nada más. El motivo estaba en el cuerpo, la
    pantalla ya lo leía para elegir el cartel… y no lo mostraba. Diagnosticar un
    rebote obligaba a entrar al panel de trazas fila por fila.
    """
    if call.get("error"):
        return call["error"]
    http = f"HTTP {call.get('status_code') or '—'}"
    cuerpo = call.get("response_snippet") or ""
    if not cuerpo:
        return http
    try:
        d = json.loads(cuerpo)
        dicho = "; ".join(str(x) for x in
                          ((d.get("errors") or d.get("warnings") or [])
                           if isinstance(d, dict) else []))
    except Exception:
        # El snippet son los primeros 300 caracteres, y el mensaje del CRM es más
        # largo que eso: el caso NORMAL acá es un JSON cortado a la mitad. Por eso
        # la comilla de cierre es opcional — exigirla dejaba el detalle en un
        # "HTTP 200" pelado justo en el rechazo más común.
        m = re.search(r'"(?:errors|warnings)"\s*:\s*\[\s*"(.+?)(?:"|$)', cuerpo, re.S)
        dicho = m.group(1) if m else ""
        if dicho:
            try:
                # Viene con los \uXXXX del JSON. Se desescapa releyéndolo como
                # string JSON; si el recorte partió un escape al medio, queda
                # crudo antes que perder el mensaje.
                dicho = json.loads('"' + dicho.rstrip("\\") + '"')
            except Exception:
                pass
    return f"{http} · {dicho}" if dicho else http


def _reintento_de_traza(call):
    """(se_puede_reintentar, hay_que_avisar_de_duplicado) para un envío rebotado.

    Tres situaciones:
      - El CRM contestó y dijo que insertó 0  → seguro: rechazó la tanda entera.
      - El fallo fue antes de mandar          → seguro: nunca salió.
      - Cualquier otra cosa                   → pudo haber entrado. Se deja
        reintentar, pero avisando: el vendedor es el único que puede mirar en
        Growi si la orden está o no.

    Y un caso donde NO se ofrece el botón: si el CRM insertó al menos una. Ahí
    reenviar duplica seguro, y no hay forma de mandar "solo las que faltaron"
    porque el CRM no dice cuáles entraron.
    """
    if not call.get("ordenes_guardadas"):
        return False, False          # sin órdenes guardadas no hay qué reenviar
    insertadas = _insertadas_de_traza(call)
    if insertadas > 0:
        return False, False
    if insertadas == 0:
        return True, False
    error = (call.get("error") or "").lower()
    if any(p in error for p in _ERRORES_PRE_ENVIO):
        return True, False
    return True, True


@app.route("/api/mis-envios-fallidos", methods=["GET"])
@require_login
@_repo_error_response
def mis_envios_fallidos():
    """Los envíos del vendedor que NO entraron, con el motivo en criollo.

    Junta las dos fuentes porque para el vendedor son la misma cosa: la
    auditoría de lo que el CRM rechazó (`growi_calls` con ok=false, que incluye
    los rebotes que nunca llegaron a salir) y las órdenes que quedaron en la
    cola esperando revisión (`pending_orders`). En el CRM de Growi ninguna de
    las dos aparece — justamente porque no entraron — así que esta pantalla es
    el único lugar donde el vendedor puede verlas.
    """
    account_id = None if session.get("is_admin") else session.get("account_id")
    items = []

    # Las órdenes que quedaron guardadas van primero: de paso se juntan los
    # trace_id que ya están representados por una orden reintentable, para no
    # listar además su fila de auditoría. Son el MISMO fallo, y mostrarlo dos
    # veces —una con botón y otra sin— hace parecer que rebotó dos órdenes.
    pendientes = _repo.list_pending_orders(account_id, estados=["revisar", "fallida"])
    ya_listados = {(o.get("payload") or {}).get("trace_id")
                   for o in pendientes} - {None}

    for c in _repo.list_growi_calls(account_id, solo_errores=True, limite=50):
        if c.get("trace_id") and c["trace_id"] in ya_listados:
            continue
        codigo, criollo = _motivo_envio_criollo(c.get("error"), c.get("response_snippet"))
        # La traza del envío guarda las órdenes COMPLETAS, con sus comentarios
        # adentro, así que un rebote se puede remandar tal cual sin regenerar
        # nada. (Acá decía que los comentarios "nunca se persistieron" y por eso
        # no había botón: es falso, están en request_payload.ordenes.)
        reintentable, aviso = _reintento_de_traza(c)
        items.append({
            "id": c["id"], "tipo": "envio", "fecha": c.get("created_at"),
            "motivo": codigo, "detalle": criollo,
            "post_url": c.get("post_url"), "cliente": c.get("client_ig_username"),
            "idventa": c.get("idventa"), "costo": c.get("costo"),
            "tecnico": _tecnico_de_traza(c),
            "ordenes": c.get("ordenes_guardadas") or 0,
            "reintentable": reintentable,
            "aviso_duplicado": aviso,
        })

    # "revisar" = el envío pudo haber entrado, ojo con reintentar; "fallida" = no
    # salió. Las "pendiente"/"enviando" no van: hay un envío en curso o recién
    # reclamado, y mostrarlo como fallo asusta al vendedor al pedo.
    for o in pendientes:
        codigo, criollo = _motivo_envio_criollo(o.get("ultimo_error"))
        items.append({
            "id": o["id"], "tipo": "cola", "fecha": o.get("created_at"),
            "motivo": codigo, "detalle": criollo,
            "post_url": o.get("post_url"), "cliente": o.get("client_ig_username"),
            "idventa": None, "costo": None,
            "tecnico": o.get("ultimo_error") or "",
            # La cola sí guarda el payload completo, así que reintentar es
            # reenviar el envío original sin regenerar nada.
            "reintentable": True,
            # 'revisar' es el estado en que el envío PUDO haber entrado (se cortó
            # esperando la respuesta). Ahí el front pide confirmación antes de
            # reenviar: la orden duplicada se la cobran al cliente.
            "aviso_duplicado": o.get("estado") == "revisar",
        })

    items.sort(key=lambda i: i.get("fecha") or "", reverse=True)
    return jsonify({"envios": items, "total": len(items)})


@app.route("/api/growi-calls/<int:call_id>/reintentar", methods=["POST"])
@require_login
@_repo_error_response
def growi_call_reintentar(call_id):
    """Vuelve a mandar un envío que rebotó, reusando las órdenes de su traza.

    Antes esto no existía: de un rebote quedaba la traza y el vendedor tenía que
    rehacer el post entero. Pero la traza guarda las órdenes COMPLETAS (con sus
    comentarios), así que reenviar es mandar exactamente lo mismo.

    Sale con las credenciales del que está logueado y por el camino normal, así
    que resuelve campaña y precio como cualquier envío. El único caso que no se
    ofrece es aquel en que el CRM ya insertó algo: ahí reenviar duplica y no hay
    forma de mandar "solo lo que faltó".
    """
    account_id = None if session.get("is_admin") else session.get("account_id")
    call = _repo.get_growi_call(call_id, account_id)
    if not call:
        return jsonify({"error": "No existe ese envío"}), 404

    # Mismo criterio que pinta el botón: si acá no da, es que el listado se
    # desactualizó (o alguien llamó al endpoint a mano).
    reintentable, _ = _reintento_de_traza(call)
    if not reintentable:
        insertadas = _insertadas_de_traza(call)
        if insertadas > 0:
            return jsonify({"error": f"Ese envío ya cargó {insertadas} orden/es en "
                                     "el CRM. Reenviarlo se las cobraría dos veces "
                                     "al cliente."}), 409
        return jsonify({"error": "De ese envío no quedaron las órdenes guardadas, "
                                 "así que no hay nada que reenviar."}), 400

    payload = call.get("request_payload") or {}
    ordenes = [_ordenes.normalizar_orden(o, 0, o.get("comentarios") or [])
               for o in (payload.get("ordenes") or [])]
    if not ordenes:
        return jsonify({"error": "Ese envío no tiene órdenes que reenviar"}), 400

    # La cuenta es la del envío original, no la del que aprieta el botón: si el
    # admin reintenta el rebote de un vendedor, la orden tiene que seguir siendo
    # de ese vendedor. Pero la contraseña que se usa es la del que está logueado,
    # así que un admin no puede reintentar por otro (no tenemos su credencial).
    dueño = call.get("account_id")
    if account_id is None and dueño != session.get("account_id"):
        return jsonify({"error": "Este envío lo tiene que reintentar el vendedor: "
                                 "sale con su usuario de Growi."}), 403

    try:
        crm, _, _ = _enviar_ordenes_crm(
            ordenes,
            post_url=call.get("post_url") or "",
            cliente_ig=call.get("client_ig_username") or "",
            idventa_elegida=payload.get("idventa_elegida") or call.get("idventa"),
            account_id=dueño,
            user_id=call.get("user_id"),
            username=call.get("username"),
            origen="reintento",
        )
    except Exception as e:
        print(f"[reintento-traza] envío {call_id} falló: {e!r}", flush=True)
        return jsonify({"error": _mensaje_de_error_de_envio(e)}), 502

    if crm and crm.get("success"):
        return jsonify({"ok": True, "insertadas": crm.get("insertadas", 0)})
    errores = "; ".join((crm or {}).get("errors") or [])
    return jsonify({"error": errores or "El CRM rechazó la orden otra vez, sin "
                                        "decir el motivo."}), 502


@app.route("/api/growi-calls/<int:call_id>", methods=["GET"])
@require_login
@_repo_error_response
def growi_call_detail(call_id):
    """Detalle con los cuerpos completos (request y response)."""
    account_id = None if session.get("is_admin") else session.get("account_id")
    call = _repo.get_growi_call(call_id, account_id)
    if not call:
        return jsonify({"error": "No existe esa llamada"}), 404
    return jsonify({"call": call})


# ── Asistente de IA para reescribir prompts (ADMIN ONLY) ─────────────────────
# Está deliberadamente detrás de @require_admin: si cada vendedor pudiera pedirle
# a Claude que le reescriba el prompt, el consumo de tokens se dispara. Los
# vendedores piden por escrito (arriba) y el admin es el único que dispara la IA.

# El prompt final que ve el motor son DOS CAPAS: el genérico (reglas de oficio
# comunes a todos los clientes) + el prompt del cliente (solo lo propio). Ver
# openAIService/modules/ai_generator.py. El asistente escribe SOLO la capa del
# cliente: si repitiera las reglas base, un arreglo global en el genérico volvería
# a quedar pisado cliente por cliente, que es justo lo que queremos evitar.
_AI_SYSTEM = """Sos un asistente que edita prompts de generación de comentarios
de Instagram para una agencia de engagement.

El prompt que finalmente ve el modelo se arma en dos capas:
1. REGLAS GENERALES: valen para todos los clientes (largos, mayúsculas, emojis,
   cómo no sonar a bot). Se editan en otro lado, NO son tu salida.
2. INSTRUCCIONES DEL CLIENTE: lo propio de esta cuenta. ESTO es lo que escribís.

Recibís las reglas generales (como contexto), las instrucciones actuales del
cliente y un PEDIDO en castellano rioplatense. Devolvés las INSTRUCCIONES DEL
CLIENTE completas y ya modificadas.

Reglas:
- Devolvé SOLO el texto de las instrucciones del cliente. Sin explicaciones, sin
  comentarios, sin markdown de code fence, sin encabezados tipo "Prompt nuevo:".
- NO repitas ni reformules las reglas generales: ya se aplican solas. Escribí
  únicamente lo específico de este cliente.
- Si el pedido contradice a propósito una regla general (ej: "para este cliente
  todo en minúscula"), SÍ escribilo: la capa del cliente tiene prioridad.
- Aplicá el pedido y NADA más: conservá intacto todo lo que no se pidió cambiar
  (rubro, personajes, @menciones permitidas, tono, idioma, ejemplos).
- Si las instrucciones del cliente vienen vacías, escribí solo lo que el pedido
  necesite; no rellenes con generalidades.
- Mantené el mismo idioma en que están escritas las instrucciones.
"""

# Cuando lo que se edita es el genérico mismo no hay capa de arriba: ahí sí se
# escribe el prompt completo.
_AI_SYSTEM_GENERIC = """Sos un asistente que edita el PROMPT GENERAL de una
agencia de engagement: las reglas de generación de comentarios de Instagram que
aplican a TODOS los clientes (largos, mayúsculas, emojis, cómo no sonar a bot).

Recibís el prompt general actual y un PEDIDO en castellano rioplatense sobre qué
cambiar. Devolvés el prompt general completo y ya modificado.

Reglas:
- Devolvé SOLO el texto del prompt. Sin explicaciones, sin comentarios, sin
  markdown de code fence, sin encabezados tipo "Prompt nuevo:".
- Aplicá el pedido y NADA más: conservá intacto todo lo que no se pidió cambiar.
- Escribí reglas GENERALES: nada de un cliente puntual, su rubro o sus @menciones.
- Mantené el prompt en el mismo idioma en que está escrito.
"""


# El prompt del modo keyword tampoco tiene capa de arriba, pero no es un prompt
# de "cómo comentar": es un prompt de una sola palabra repetida. Con el asistente
# del genérico, los pedidos terminaban agregándole reglas de largos y emojis.
_AI_SYSTEM_KEYWORD = """Sos un asistente que edita el PROMPT DEL MODO PALABRA
CLAVE de una agencia de engagement. Ese modo genera comentarios que son SOLO una
palabra clave repetida (CLAUDE / Claude / claude), variando mayúsculas y
minúsculas, como los que deja la gente para que el bot del creador le mande un
recurso.

Recibís el prompt actual y un PEDIDO en castellano rioplatense sobre qué
cambiar. Devolvés el prompt completo y ya modificado.

Reglas:
- Devolvé SOLO el texto del prompt. Sin explicaciones, sin comentarios, sin
  markdown de code fence, sin encabezados tipo "Prompt nuevo:".
- Aplicá el pedido y NADA más: conservá intacto todo lo que no se pidió cambiar.
- NO agregues reglas de comentarios normales (largos variados, emojis, slang,
  personalidades, comentar el contenido del post): en este modo cada comentario
  es únicamente la palabra clave.
- Conservá el marcador {keyword}: es donde el sistema mete la palabra de la tanda.
- Mantené el prompt en el mismo idioma en que está escrito.
"""


def _anthropic_client():
    """Cliente de Anthropic para el asistente. None si falta la API key."""
    key = (os.environ.get("ANTHROPIC_API_KEY") or "").strip()
    if not key:
        return None
    try:
        import anthropic
    except ImportError:
        print("[prompt-ai] falta el paquete 'anthropic' en webService", flush=True)
        return None
    return anthropic.Anthropic(api_key=key, max_retries=3)


# ── Sesiones de Instagram del scraper ─────────────────────────────────────────
#
# El panel no habla con Instagram ni toca la tabla: se lo pide al openAIService,
# que es donde vive todo lo que sabe de Instagram. Acá solo está el control de
# acceso (solo admin) y la traducción del error a algo legible.

def _ig_sesiones(metodo: str, ruta: str = "", payload=None, timeout: int = 45):
    from common.interno import token as _token_interno
    r = requests.request(
        metodo,
        f"{OPENAI_SERVICE_URL}/admin/ig-sesiones{ruta}",
        json=payload,
        headers={"X-Interno": _token_interno()},
        timeout=timeout,
    )
    return jsonify(r.json()), r.status_code


@app.route("/api/admin/ig-sesiones", methods=["GET"])
@require_admin
def admin_ig_sesiones_list():
    try:
        return _ig_sesiones("GET")
    except Exception as e:
        print(f"[ig-sesiones] error listando: {e!r}", flush=True)
        return jsonify({"error": _mensaje_amigable(e)}), 502


@app.route("/api/admin/ig-sesiones", methods=["POST"])
@require_admin
def admin_ig_sesiones_alta():
    """Alta o renovación de una cuenta de Instagram para el scraper.

    Reemplaza al ritual de renovar la cookie: exportarla de una Mac con la
    sesión abierta, con Acceso Total al Disco y el CLI de Railway logueado. Un
    sábado eso significó horas sin scrapear. Desde acá se puede hacer desde el
    celular.

    Probar la sesión contra Instagram tarda: por eso el timeout es largo. La
    espera es del admin que la está cargando, no de un vendedor generando.
    """
    d = request.get_json(silent=True) or {}
    cookies = d.get("cookies") or {}
    if not isinstance(cookies, dict) or not (cookies.get("sessionid") or "").strip():
        return jsonify({"error": "Falta el sessionid: sin eso no hay sesión."}), 400
    try:
        return _ig_sesiones("POST", payload={
            "cookies": cookies,
            "username": (d.get("username") or "").strip(),
            "creada_por": session.get("username", ""),
        }, timeout=60)
    except Exception as e:
        print(f"[ig-sesiones] error guardando: {e!r}", flush=True)
        return jsonify({"error": _mensaje_amigable(e)}), 502


@app.route("/api/admin/ig-sesiones/login", methods=["POST"])
@require_admin
def admin_ig_sesiones_login():
    """Renovar una cuenta con usuario y contraseña, para cuando no hay una Mac a
    mano. La contraseña pasa de largo hacia el openAIService: no se guarda ni se
    loguea acá. El timeout cubre login + prueba contra Instagram."""
    d = request.get_json(silent=True) or {}
    try:
        return _ig_sesiones("POST", "/login", payload={
            "username": (d.get("username") or "").strip(),
            "password": d.get("password") or "",
            "creada_por": session.get("username", ""),
        }, timeout=90)
    except Exception as e:
        print(f"[ig-sesiones] error en login: {type(e).__name__}", flush=True)
        return jsonify({"error": _mensaje_amigable(e)}), 502


@app.route("/api/admin/ig-sesiones/login/codigo", methods=["POST"])
@require_admin
def admin_ig_sesiones_login_codigo():
    d = request.get_json(silent=True) or {}
    try:
        return _ig_sesiones("POST", "/login/codigo", payload={
            "login_id": d.get("login_id") or "",
            "codigo": d.get("codigo") or "",
            "username": (d.get("username") or "").strip(),
            "creada_por": session.get("username", ""),
        }, timeout=90)
    except Exception as e:
        print(f"[ig-sesiones] error con el código: {type(e).__name__}", flush=True)
        return jsonify({"error": _mensaje_amigable(e)}), 502


@app.route("/api/admin/ig-sesiones/remoto", methods=["POST"])
@require_admin
def admin_ig_sesiones_remoto_abrir():
    """Navegador del server manejado a mano desde el celular (ig_remoto): para
    cuando Instagram pide captcha o «confirmá que sos una persona»."""
    d = request.get_json(silent=True) or {}
    try:
        return _ig_sesiones("POST", "/remoto", payload={"username": (d.get("username") or "").strip()},
                            timeout=75)
    except Exception as e:
        print(f"[ig-sesiones] error abriendo el navegador: {type(e).__name__}", flush=True)
        return jsonify({"error": _mensaje_amigable(e)}), 502


@app.route("/api/admin/ig-sesiones/remoto/<rid>", methods=["POST", "DELETE"])
@require_admin
def admin_ig_sesiones_remoto_accion(rid):
    # El texto que se tipea puede ser la contraseña: pasa de largo, no se loguea.
    d = request.get_json(silent=True) or {}
    try:
        if request.method == "DELETE":
            return _ig_sesiones("DELETE", f"/remoto/{rid}", timeout=15)
        return _ig_sesiones("POST", f"/remoto/{rid}", payload={
            "orden": d.get("orden") or {"tipo": "mirar"},
            "creada_por": session.get("username", ""),
        }, timeout=60)
    except Exception as e:
        print(f"[ig-sesiones] error en el navegador: {type(e).__name__}", flush=True)
        return jsonify({"error": _mensaje_amigable(e)}), 502


@app.route("/api/admin/ig-sesiones/<int:sesion_id>", methods=["PATCH", "DELETE"])
@require_admin
def admin_ig_sesiones_editar(sesion_id):
    try:
        if request.method == "DELETE":
            return _ig_sesiones("DELETE", f"/{sesion_id}")
        return _ig_sesiones("PATCH", f"/{sesion_id}",
                            payload=request.get_json(silent=True) or {})
    except Exception as e:
        print(f"[ig-sesiones] error editando: {e!r}", flush=True)
        return jsonify({"error": _mensaje_amigable(e)}), 502


@app.route("/api/admin/ig-sesiones/probar", methods=["POST"])
@require_admin
def admin_ig_sesiones_probar():
    try:
        return _ig_sesiones("POST", "/probar", payload={}, timeout=60)
    except Exception as e:
        print(f"[ig-sesiones] error probando: {e!r}", flush=True)
        return jsonify({"error": _mensaje_amigable(e)}), 502


@app.route("/api/admin/prompt-ai", methods=["POST"])
@require_admin
def prompt_ai():
    """Reescribe un prompt según una instrucción en castellano.

    NO guarda nada: devuelve la propuesta para que el admin la revise en el
    editor y recién ahí apriete Guardar. Así una instrucción mal entendida
    nunca pisa el prompt en producción.
    """
    d = request.get_json(silent=True) or {}
    instruccion = (d.get("instruction") or "").strip()
    actual = d.get("prompt") or ""
    if not instruccion:
        return jsonify({"error": "Escribí qué querés cambiar"}), 400
    if len(instruccion) > 4000:
        return jsonify({"error": "El pedido es demasiado largo"}), 400

    client = _anthropic_client()
    if client is None:
        return jsonify({"error": "El asistente no está configurado "
                                 "(falta ANTHROPIC_API_KEY en el web-service)"}), 503

    # Editando el genérico no hay capa de arriba; editando un cliente, sí: se le
    # pasa el genérico como contexto para que NO lo repita.
    es_generico = bool(d.get("is_generic"))
    nombre = (d.get("client_name") or "").strip()
    if es_generico:
        sistema = (_AI_SYSTEM_KEYWORD
                   if (d.get("system_key") or "") == "__keyword__"
                   else _AI_SYSTEM_GENERIC)
        user_msg = (
            f"PROMPT GENERAL ACTUAL:\n<<<\n{actual}\n>>>\n\n"
            f"PEDIDO:\n<<<\n{instruccion}\n>>>\n\n"
            "Devolvé el prompt general completo ya modificado, sin nada alrededor."
        )
    else:
        # Cliente con "usar solo este prompt": no se le manda el genérico al
        # generar, así que tampoco va acá. Pasárselo haría lo contrario de lo
        # que hace falta: el asistente sacaría del prompt lo que "ya viene de
        # las reglas generales", justo en el único cliente donde no viene.
        solo = bool(d.get("standalone"))
        base = ""
        if _repo is not None and not solo:
            try:
                base = _repo.get_generic_prompt() or ""
            except Exception as e:
                print(f"[prompt-ai] no pude leer el prompt genérico ({e})", flush=True)
        sistema = _AI_SYSTEM
        contexto = f"Cliente: {nombre}\n\n" if nombre else ""
        if solo:
            contexto += ("Este cliente NO recibe las reglas generales de la agencia: su "
                         "prompt va solo. El idioma, el tono, los personajes y los temas "
                         "tienen que estar escritos acá adentro; no des nada por "
                         "sobreentendido. Lo único que agrega la herramienta por su cuenta "
                         "es un piso de oficio (que cada comentario parezca de una persona "
                         "distinta, que reaccione a algo concreto del post, nada de "
                         "\"great content\", largos mezclados): ESO no hace falta que lo "
                         "repitas.\n\n")
        bloque_base = (f"REGLAS GENERALES (contexto: ya se aplican solas, NO las repitas "
                       f"en tu salida):\n<<<\n{base}\n>>>\n\n") if base.strip() else ""
        user_msg = (
            f"{contexto}{bloque_base}"
            f"INSTRUCCIONES ACTUALES DEL CLIENTE:\n<<<\n{actual}\n>>>\n\n"
            f"PEDIDO:\n<<<\n{instruccion}\n>>>\n\n"
            "Devolvé las instrucciones del cliente completas y ya modificadas, "
            "sin nada alrededor."
        )
    try:
        resp = client.messages.create(
            model="claude-opus-5",
            max_tokens=16000,
            system=sistema,
            messages=[{"role": "user", "content": user_msg}],
            # Igual que en ai_generator: el SDK pineado (anthropic 0.54.0) no
            # expone estos kwargs, así que van por extra_body.
            extra_body={"output_config": {"effort": "high"}},
        )
    except Exception as e:
        print(f"[prompt-ai] error llamando a Claude: {e!r}", flush=True)
        return jsonify({"error": "No pude generar la propuesta. Probá de nuevo."}), 502

    # Opus 5 puede rechazar por políticas: devuelve 200 con stop_reason refusal
    # y content vacío. Sin este chequeo, el front pisaría el prompt con "".
    if getattr(resp, "stop_reason", None) == "refusal":
        return jsonify({"error": "El asistente no puede procesar ese pedido. "
                                 "Reformulalo o editá el prompt a mano."}), 422

    texto = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
    if not texto:
        return jsonify({"error": "El asistente devolvió una respuesta vacía. Probá de nuevo."}), 502
    # Por si igual devuelve el prompt envuelto en un code fence.
    if texto.startswith("```"):
        texto = re.sub(r"^```[a-zA-Z]*\n?", "", texto)
        texto = re.sub(r"\n?```$", "", texto).strip()
    return jsonify({"prompt": texto})


# ── Envío de followers (pantalla /followers) ────────────────────────────────
# La orden en sí sale por /api/enviar_trafico, igual que cualquier otro producto;
# acá solo va lo propio de la pantalla: resolver el @usuario del link y listar
# los clientes de la cuenta para saber de qué campaña salen los fondos.


def _followers_clients():
    """Clientes para el selector de la pantalla. El vendedor ve los suyos; el
    ADMIN ve los de TODOS los vendedores (necesita poder probar cualquiera), con
    el nombre del vendedor al lado para saber de quién es cada uno."""
    if _repo is None:
        return []
    if session.get("is_admin"):
        clients = _repo.list_clients()
        nombres = {v["id"]: v.get("name") or "" for v in _repo.list_vendedores()}
        for c in clients:
            c["vendedor"] = nombres.get(c.get("account_id"), "")
        return [c for c in clients if not c.get("reserved")]
    acc = session.get("account_id")
    if not acc:
        return []
    return [c for c in _repo.list_clients(acc) if not c.get("reserved")]


@app.route("/api/followers/clientes", methods=["GET"])
@require_login
def followers_clientes():
    try:
        return jsonify({"clients": _followers_clients()})
    except Exception as e:
        print(f"[followers] no pude listar clientes: {e!r}", flush=True)
        return jsonify({"error": "No pude traer tus clientes", "clients": []}), 502


@app.route("/api/uso", methods=["GET"])
@require_admin
def uso():
    """Contador de acciones por cuenta y, dentro de cada una, por usuario.
    El desglose por usuario es lo que sostiene el cobro por asiento."""
    if _repo is None:
        return jsonify({"vendedores": []})
    try:
        filas = _repo.usage_counts_all_accounts()
        for f in filas:
            try:
                f["usuarios"] = _repo.usage_counts_by_user(f["account_id"])
            except Exception as e:
                print(f"[uso] no pude desglosar la cuenta {f.get('account_id')} ({e})", flush=True)
                f["usuarios"] = []
        return jsonify({"vendedores": filas})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _fecha_arg(nombre):
    """Lee un ?desde=/?hasta= en formato YYYY-MM-DD. Una fecha mal escrita se
    ignora (se cae al default del repo) en vez de tirar un 400: el panel no
    puede quedar en blanco porque el navegador mandó otro formato."""
    from datetime import datetime
    v = (request.args.get(nombre) or "").strip()
    if not v:
        return None
    try:
        return datetime.strptime(v, "%Y-%m-%d")
    except ValueError:
        print(f"[tokens] fecha {nombre}={v!r} inválida, la ignoro", flush=True)
        return None


@app.route("/api/tokens", methods=["GET"])
@require_admin
def tokens():
    """Gasto de IA (tokens y dólares) por vendedor, por rango de fechas y con el
    corte mensual. A diferencia de /api/uso, que cuenta acciones, acá se ve la
    plata: qué cuenta consume, con qué usuario adentro, y cuánto se va en
    reintentos.

    ?desde/?hasta son YYYY-MM-DD y ambos INCLUSIVOS (es lo que espera quien elige
    "del 1 al 31 de agosto"). Adentro `hasta` se convierte en exclusivo.
    """
    vacio = {"vendedores": [], "total": {}, "sin_atribuir": {}}
    if _repo is None:
        return jsonify(vacio)
    from datetime import timedelta
    desde = _fecha_arg("desde")
    hasta = _fecha_arg("hasta")
    if hasta is not None:
        hasta = hasta + timedelta(days=1)
    try:
        datos = _repo.gasto_por_vendedor(desde=desde, hasta=hasta) or dict(vacio)
    except Exception as e:
        print(f"[tokens] no pude calcular el gasto: {e!r}", flush=True)
        return jsonify({"error": "No pude calcular el gasto de IA"}), 500

    # Lo que Anthropic facturó de verdad, para contrastar con nuestro estimado.
    # Nunca puede tumbar el endpoint: el gasto por vendedor ya está calculado y
    # es lo que el admin vino a ver.
    try:
        import anthropic_costs
        datos["facturado"] = anthropic_costs.facturado(datos["desde"],
                                                       _rango_exclusivo(datos["hasta"]))
    except Exception as e:
        print(f"[tokens] no pude traer el facturado: {e!r}", flush=True)
        datos["facturado"] = {"disponible": False, "motivo": "no se pudo consultar"}
    return jsonify(datos)


def _rango_exclusivo(hasta_inclusivo: str) -> str:
    """El panel habla en fechas inclusivas y la API de costos en exclusivas."""
    from datetime import datetime, timedelta as _td
    return (datetime.strptime(hasta_inclusivo, "%Y-%m-%d") + _td(days=1)).strftime("%Y-%m-%d")


@app.route("/api/sesion-viva", methods=["GET"])
@require_login
def sesion_viva():
    """¿Esta sesión todavía sirve para operar contra el CRM?

    Existe por el caso que el redirect al abrir la página NO cubre: el vendedor
    deja el panel abierto toda la jornada, el servicio se reinicia de noche, y a
    la mañana no recarga — pega el link y genera. Como nunca navega, el guard de
    _exigir_sesion_crm no llega a correr, y se enteraba recién en el paso de
    órdenes, con los comentarios ya generados y los tokens ya gastados.

    Es una consulta barata (mira el diccionario en memoria, no toca el CRM) que
    sesion.js dispara cuando la pestaña vuelve al foco.
    """
    if _sesion_crm_perdida():
        return _respuesta_relogin()
    return jsonify({"ok": True})


@app.route("/api/cantidades_usadas", methods=["GET"])
@require_login
def cantidades_usadas():
    """Cantidades ya enviadas para un cliente y tipo de producto. El front las usa
    para no repetir nunca un número en la tirada automática."""
    if _repo is None:
        return jsonify({"usadas": []})
    try:
        usadas = _repo.used_quantities(
            session.get("account_id"),
            request.args.get("client", ""),
            request.args.get("tipo", ""),
        )
        return jsonify({"usadas": usadas})
    except Exception as e:
        print(f"[cantidades_usadas] {e!r}", flush=True)
        return jsonify({"usadas": []})


@app.route("/api/me", methods=["GET"])
@require_login
def me():
    """Info del usuario logueado (para que el front muestre nombre/rol)."""
    return jsonify(_current_user())


def _reenviar_orden_de_cola(orden):
    """Reintento de una orden encolada, con las credenciales de SU cuenta.

    Todo va con account_id explícito (`_growi_request` y `resolver_venta` ya
    están preparados para eso) en vez de leerlo de la sesión: la orden puede ser
    de una cuenta distinta a la del que dispara el reintento (el admin reintenta
    órdenes ajenas), y con la sesión saldría cargada en el CRM equivocado.
    """
    payload = orden.get("payload") or {}

    # Sin cuenta no hay reintento automático. Un reenvío desatendido que no sabe
    # de quién es la orden terminaría cargándola con las credenciales del .env,
    # en el CRM equivocado. Va a revisión y la reenvía un humano desde el panel.
    if orden.get("account_id") is None:
        raise CuentaSinCRM(
            f"La orden {orden.get('id')} no tiene cuenta asociada: no se puede "
            "reenviar sola sin arriesgar cargarla en el CRM equivocado."
        )

    # Las órdenes encoladas por versiones viejas quedaron guardadas con la forma
    # del frontend (link/productoNombre) en vez de la del CRM (url/prod).
    # normalizar_orden respeta las que ya vienen en forma de CRM, así que se
    # puede aplicar a todas sin miedo a tocar las nuevas.
    ordenes = [_ordenes.normalizar_orden(o, 0, payload.get("comentarios") or [])
               for o in (payload.get("ordenes") or [])]

    crm, _, _ = _enviar_ordenes_crm(
        ordenes,
        post_url=orden.get("post_url") or "",
        cliente_ig=orden.get("client_ig_username") or "",
        disponible=payload.get("disponible"),
        account_id=orden.get("account_id"),
        user_id=orden.get("user_id"),
        # origen="cola": en el panel de auditoría hay que poder distinguir un
        # reintento de la cola de un vendedor apretando Publicar dos veces.
        origen="cola",
    )
    return crm


def _arrancar_cola():
    """El worker de reintentos automáticos está APAGADO y no se arranca.

    Reintentar solo exige loguearse al CRM sin el vendedor delante, y para eso
    hacía falta tener su contraseña guardada. Como ya no se guarda (vive en
    memoria mientras él está logueado), un reintento de fondo no tendría con qué
    autenticarse: fallaría siempre y llenaría la cola de intentos muertos.

    Las órdenes que no entran NO se pierden: quedan en `pending_orders` y el
    vendedor las ve en "Órdenes que no entraron", con el botón de reintentar
    (POST /api/ordenes-pendientes/<id>/reintentar). Ese reintento corre dentro de
    su request, así que tiene su credencial en memoria y sale con sus datos.

    Queda el rescate de las que quedaron colgadas en 'enviando' por un reinicio:
    sin eso, esas filas no las mira nadie —el claim solo busca 'pendiente'— y el
    vendedor no las vería ni podría reintentarlas a mano.
    """
    if os.environ.get("WERKZEUG_RUN_MAIN") == "false" or _repo is None:
        return
    try:
        _repo.revisar_ordenes_colgadas()
    except Exception as e:
        print(f"[cola] no pude revisar las órdenes colgadas: {e!r}", flush=True)
    print("[cola] reintento automático desactivado: las órdenes fallidas las "
          "reintenta el vendedor desde la pantalla", flush=True)


_arrancar_cola()


# ══ Agente automático ══════════════════════════════════════════════════════════
#
# Hace solo lo que hace el vendedor con cada post de sus clientes: mira los
# perfiles cada AGENTE_CADA_MIN minutos y, cuando aparece un post o reel nuevo,
# lo genera (el mismo /procesar_post del openAIService), arma las órdenes con
# las reglas del front (common/auto_ordenes.py) y le manda un link por Telegram
# para que dé el OK. Si no contesta en `espera_min`, hace lo que diga su config
# ("mandar" o "descartar").
#
# Sale por el MISMO camino de envío que el panel (_enviar_ordenes_crm), con la
# contraseña que la cuenta dejó guardada al prender el agente (_como_agente).
#
# Apagado salvo AGENTE_AUTO=1: un docker local apuntando a una copia de la base
# de prod no puede ponerse a mandar órdenes de verdad.

from common import auto_ordenes as _auto

AGENTE_AUTO = os.environ.get("AGENTE_AUTO", "0").strip() == "1"
AGENTE_CADA_MIN = int(os.environ.get("AGENTE_CADA_MIN", "15"))
# De qué hora a qué hora (AR) se miran los perfiles. Lo publicado de noche se
# agarra en la primera vuelta de la mañana.
AGENTE_DESDE_H = int(os.environ.get("AGENTE_DESDE_H", "8"))
AGENTE_HASTA_H = int(os.environ.get("AGENTE_HASTA_H", "24"))
# Un post más viejo que esto ya no se trabaja solo (ej: el agente estuvo caído
# un día): se marca visto y listo.
AGENTE_MAX_HORAS = int(os.environ.get("AGENTE_MAX_HORAS", "12"))
# Cuánto se espera a que el openAIService termine de generar un post.
AGENTE_GEN_TIMEOUT = int(os.environ.get("AGENTE_GEN_TIMEOUT", "420"))
# De dónde se sacan los posts nuevos: "meta" = API oficial (Business Discovery,
# common/meta_ig.py), sin cookies ni cuentas nuestras; "ig" = las sesiones del
# scraper del openAIService. Por defecto Meta: mirar perfiles cada 15 min con
# las cuentas del scraper arriesga que Instagram las frene, y con ellas el
# generador de todos los vendedores.
AGENTE_FUENTE = os.environ.get("AGENTE_FUENTE", "meta").strip().lower()


def _ahora_ar():
    from datetime import datetime, timezone as _tz
    return datetime.now(_tz(timedelta(hours=-3))).replace(tzinfo=None)


def _utc_ahora():
    from datetime import datetime, timezone as _tz
    return datetime.now(_tz.utc)


def _url_base_publica():
    """La URL del panel para los links de Telegram. Railway expone el dominio
    público en RAILWAY_PUBLIC_DOMAIN; AGENTE_URL_BASE lo pisa."""
    base = os.environ.get("AGENTE_URL_BASE", "").strip().rstrip("/")
    if base:
        return base
    dom = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip()
    return f"https://{dom}" if dom else "http://localhost:8502"


def _refrescar_password_agente(account_id, password):
    """En cada login: si la cuenta tiene el agente prendido, la contraseña
    guardada pasa a ser la que acaba de tipear (la cambió en Growi → el agente
    no se queda con la vieja)."""
    if _repo is None or not account_id or not password:
        return
    try:
        ag = _repo.get_auto_agente(account_id)
        if ag and ag["activo"]:
            _repo.guardar_auto_agente(account_id, password=password)
    except Exception as e:
        print(f"[agente] no pude refrescar la contraseña guardada: {e!r}", flush=True)


def _agente_chats(account_id):
    """(chat al que se avisa, chats que pueden apretar los botones).

    El aviso va al Telegram que vinculó la cuenta y, si no vinculó ninguno, al
    chat del admin (TELEGRAM_ALERTA_CHAT_ID): así el arranque lo supervisa el
    admin sin tocar nada. Los botones se aceptan de esos dos chats y de ningún
    otro, aunque alguien reenvíe el mensaje."""
    from common import aviso
    ag = (_repo.get_auto_agente(account_id) if _repo is not None else None) or {}
    propio = str(ag.get("tg_chat_id") or "").strip()
    admin = str(aviso.TELEGRAM_CHAT or "").strip()
    return (propio or admin), {c for c in (propio, admin) if c}


def _agente_avisar(account_id, texto, post_id=None, link=None):
    """Manda el aviso. Con `post_id` el mensaje lleva los botones Mandar /
    Descartar (y `link`, el de la página con los comentarios)."""
    from common import aviso
    chat, _ = _agente_chats(account_id)
    ag = (_repo.get_auto_agente(account_id) if _repo is not None else None) or {}
    if not ag.get("tg_chat_id"):
        texto = f"[cuenta {account_id}]\n{texto}"
    if not (chat and aviso.TELEGRAM_TOKEN):
        aviso.a_chat(chat, texto, etiqueta="agente")   # sin bot: queda en el log
        return
    params = {"chat_id": chat, "text": texto, "disable_web_page_preview": True}
    if post_id:
        fila = [{"text": "✅ Mandar", "callback_data": f"m:{post_id}"},
                {"text": "❌ Descartar", "callback_data": f"d:{post_id}"}]
        teclado = [fila]
        if link:
            teclado.append([{"text": "👀 Ver comentarios", "url": link}])
        params["reply_markup"] = {"inline_keyboard": teclado}
    if aviso.telegram_api("sendMessage", **params) is None:
        print(f"[agente] no salió el aviso por Telegram: {texto[:200]}", flush=True)


def _resumen_ordenes(ordenes):
    """Texto corto de lo armado, para Telegram."""
    lineas = []
    for o in ordenes.get("comentarios") or []:
        cuando = "ahora" if o.get("cuando") == "ahora" else o.get("fechaProgramada")
        lineas.append(f"• {o['cantidad']} {o['productoNombre'].lower()} ({cuando})")
    tot = {}
    for o in ordenes.get("trafico") or []:
        k = o.get("prod") or "?"
        tot[k] = tot.get(k, 0) + int(o.get("cantidad") or 0)
    for prod, cant in tot.items():
        lineas.append(f"• {cant:,} {prod}".replace(",", "."))
    return "\n".join(lineas) or "• (nada)"


# ── Generación (openAIService) ──────────────────────────────────────────────

def _agente_generar(url, account_id):
    """Corre /procesar_post y espera a que termine. Devuelve el job o levanta."""
    r = requests.post(f"{OPENAI_SERVICE_URL}/procesar_post",
                      json={"url": url, "account_id": account_id,
                            "automatic_agent": True}, timeout=60)
    d = r.json() if r.content else {}
    if r.status_code >= 400 or not d.get("job_id"):
        raise RuntimeError(d.get("error") or f"openAIService respondió {r.status_code}")
    job_id = d["job_id"]
    limite = time.time() + AGENTE_GEN_TIMEOUT
    while time.time() < limite:
        time.sleep(5)
        e = requests.get(f"{OPENAI_SERVICE_URL}/procesar_post/estado/{job_id}", timeout=30)
        if e.status_code == 404:
            raise RuntimeError("el openAIService perdió el job (¿se reinició?)")
        job = e.json()
        if job.get("done"):
            if job.get("error"):
                raise RuntimeError(job["error"])
            return job
    raise RuntimeError(f"la generación tardó más de {AGENTE_GEN_TIMEOUT // 60} min")


# ── Armado ──────────────────────────────────────────────────────────────────

def _agente_armar(post, job, ag):
    """Arma las órdenes del post con la meta y los comentarios del job, las
    cotiza y deja el post pendiente del OK."""
    account_id = post["account_id"]
    meta = job.get("meta") or {}
    cliente_ig = (meta.get("owner_username") or post["client_ig_username"]).lower()
    url = post["url"]
    ahora = _ahora_ar()

    ordenes = {"comentarios": [], "trafico": []}
    if not meta.get("sin_comentarios"):
        ordenes["comentarios"] = _auto.ordenes_de_comentarios(
            job.get("comentarios") or [], meta.get("objetivos") or {},
            meta.get("gender"), url, ahora)

    with _como_agente(account_id):
        catalogo = _catalogo(1, account_id, usar_cache=False)
        usadas = {t: set(_repo.used_quantities(account_id, cliente_ig, t))
                  for t in _auto.RANGE_KEYS}
        ordenes["trafico"] = _auto.ordenes_de_rangos(
            meta.get("ranges") or {}, catalogo, usadas, url, ahora,
            bajon=meta.get("bajon"))
        # Comentarios de panel (1759 JAP): con los generados que sobraron
        # después de verificados y comunes. Van con el tráfico porque en el CRM
        # son un producto de tráfico más (con su costo).
        panel = _auto.orden_de_panel(
            _auto.sobrantes(job.get("comentarios") or [], ordenes["comentarios"]),
            meta.get("objetivos") or {},
            ((meta.get("ranges") or {}).get("comentarios") or {}).get("panel"),
            catalogo, url)
        if panel:
            ordenes["trafico"].append(panel)
            if panel["_faltan"]:
                print(f"[agente] @{cliente_ig}: panel con {panel['cantidad']} comentarios, "
                      f"faltaron {panel['_faltan']} (no sobraron más)", flush=True)
        costo = 0.0
        for o in ordenes["trafico"]:
            try:
                c = _cotizar(o["producto_id"], 1, o["cantidad"], account_id=account_id)
                o["costo"] = float(c.get("costo") or 0)
                costo += o["costo"]
            except Exception as e:
                print(f"[agente] no pude cotizar {o.get('prod')}: {e!r}", flush=True)
        try:
            fondos = resolver_venta(account_id, cliente_ig, refrescar=True)
        except Exception as e:
            fondos = {"idventa": "", "saldo": None, "detalle": f"no se pudo leer ({e})"}

    if not ordenes["comentarios"] and not ordenes["trafico"]:
        raise RuntimeError("la ficha del cliente no tiene cantidades de comentarios "
                           "ni rangos de tráfico: no hay nada que mandar")

    vence = _utc_ahora() + timedelta(minutes=ag["espera_min"])
    supera_tope = False
    if ag.get("tope_diario_usd") is not None:
        gastado = _repo.gasto_auto_hoy(account_id)
        supera_tope = gastado + costo > float(ag["tope_diario_usd"]) + 1e-6
    # Pasado el tope (o si el vencimiento es "descartar") igual se deja plazo;
    # lo que cambia es qué pasa al vencer: ver _agente_vencido.
    token = secrets.token_urlsafe(24)
    meta_chica = {k: meta.get(k) for k in ("owner_username", "caption", "is_video",
                                           "objetivos", "bajon", "gender",
                                           "cliente_asignado")}
    meta_chica["caption"] = (meta_chica.get("caption") or "")[:600]
    meta_chica["campana"] = {"idventa": fondos.get("idventa"), "saldo": fondos.get("saldo"),
                             "detalle": fondos.get("detalle")}
    meta_chica["supera_tope"] = supera_tope
    _repo.actualizar_auto_post(
        post["id"], desde=("generando",), estado="pendiente", token=token,
        comentarios=job.get("comentarios") or [], meta=meta_chica, ordenes=ordenes,
        costo=round(costo, 4), vence_at=vence, error="")

    link = f"{_url_base_publica()}/agente/p/{token}"
    if supera_tope:
        al_vencer = "pasa el tope diario: NO sale solo, solo con tu OK"
    elif ag["si_no_contesta"] == "mandar":
        al_vencer = f"si no contestás en {ag['espera_min']} min, sale solo"
    else:
        al_vencer = f"si no contestás en {ag['espera_min']} min, se descarta"
    saldo = fondos.get("saldo")
    _agente_avisar(account_id, (
        f"📸 @{cliente_ig} subió {'un reel' if post['es_video'] else 'un post'}\n{url}\n\n"
        f"{_resumen_ordenes(ordenes)}\n"
        f"Costo tráfico: ${costo:.2f}"
        + (f" · campaña #{fondos.get('idventa')} (saldo ${float(saldo):.2f})"
           if saldo is not None else "")
        + f"\n\n({al_vencer})"), post_id=post["id"], link=link)


def _agente_procesar_post(post, cliente, ag):
    try:
        if cliente.get("keyword_mode"):
            raise RuntimeError("el cliente trabaja con palabra clave: este post "
                               "va a mano")
        job = _agente_generar(post["url"], post["account_id"])
        _agente_armar(post, job, ag)
    except Exception as e:
        print(f"[agente] post {post['shortcode']} de @{cliente['ig_username']}: {e!r}",
              flush=True)
        _repo.actualizar_auto_post(post["id"], desde=("generando",), estado="error",
                                   error=str(e))
        _agente_avisar(post["account_id"],
                       f"⚠️ @{cliente['ig_username']} subió {post['url']} y no lo "
                       f"pude armar: {e}\nCargalo a mano desde el panel.")


# ── Revisión de perfiles ────────────────────────────────────────────────────

def _agente_ultimos_posts(username):
    if AGENTE_FUENTE != "ig":
        from common import meta_ig
        return meta_ig.ultimos_posts(username)
    from common.interno import token as _token_interno
    r = requests.get(f"{OPENAI_SERVICE_URL}/interno/ig/ultimos_posts",
                     params={"username": username},
                     headers={"X-Interno": _token_interno()}, timeout=60)
    d = r.json() if r.content else {}
    if "posts" not in d:
        raise RuntimeError(d.get("error") or f"HTTP {r.status_code}")
    return d["posts"]


_agente_ciego_avisado = {}


def _agente_revisar_cuenta(ag):
    import random as _random
    from datetime import datetime, timezone as _tz
    account_id = ag["account_id"]
    activado = datetime.fromisoformat(ag["activado_at"]) if ag.get("activado_at") else _utc_ahora()
    if activado.tzinfo is None:
        activado = activado.replace(tzinfo=_tz.utc)
    viejo = _utc_ahora() - timedelta(hours=AGENTE_MAX_HORAS)
    perfiles = ag.get("perfiles_ig")
    incluidos = set(perfiles) if perfiles is not None else None
    clientes = [c for c in _repo.list_clients(account_id)
                if c.get("status") == "active"
                and (incluidos is None or c["ig_username"] in incluidos)]
    errores = []
    for c in clientes:
        ig = c["ig_username"]
        try:
            posts = _agente_ultimos_posts(ig)
        except Exception as e:
            errores.append(f"@{ig}: {e}")
            # Token vencido, sin configurar o rate limit: los demás perfiles
            # van a dar lo mismo, y seguir pidiendo empeora el rate limit.
            if getattr(e, "motivo", "") in ("token", "config", "rate_limit"):
                break
            continue
        finally:
            # Espaciado entre perfiles: con las cookies del scraper, 20 pedidos
            # seguidos desde la misma cuenta son lo que dispara un checkpoint.
            # La API de Meta no lo necesita.
            time.sleep(_random.uniform(3, 8) if AGENTE_FUENTE == "ig" else 0.3)
        ya = _repo.shortcodes_vistos(account_id, [p["shortcode"] for p in posts])
        for p in sorted(posts, key=lambda x: x.get("taken_at") or 0):
            if p["shortcode"] in ya:
                continue
            tomado = (datetime.fromtimestamp(p["taken_at"], _tz.utc)
                      if p.get("taken_at") else None)
            nuevo = tomado is not None and tomado >= activado and tomado >= viejo
            fila = _repo.crear_auto_post(account_id, ig, p["shortcode"], p["url"],
                                         taken_at=tomado, es_video=p.get("es_video"),
                                         estado="generando" if nuevo else "visto")
            if fila is None or not nuevo:
                continue
            print(f"[agente] post nuevo de @{ig}: {p['url']}", flush=True)
            _agente_procesar_post(fila, c, ag)
    _repo.guardar_auto_agente(account_id, ultimo_error="\n".join(errores))
    ciego = errores and (len(errores) == len(clientes)
                         or any(x in errores[-1] for x in ("token", "META_IG", "rate limit")))
    if ciego:
        # No es un cliente: es la fuente (token de Meta o sesión de Instagram).
        # Se avisa al admin una vez por hora, no en cada vuelta.
        if time.time() - _agente_ciego_avisado.get(account_id, 0) > 3600:
            _agente_ciego_avisado[account_id] = time.time()
            from common import aviso
            donde = ("el token de Meta (META_IG_TOKEN)" if AGENTE_FUENTE != "ig"
                     else "las sesiones en /admin → Instagram")
            aviso.enviar(f"El agente de la cuenta {account_id} no puede leer los "
                         f"perfiles ({errores[-1]}). Revisá {donde}.", etiqueta="agente")
    if errores:
        print(f"[agente] cuenta {account_id}: {len(errores)} perfil(es) sin leer: "
              f"{errores[:3]}", flush=True)


# ── Envío ───────────────────────────────────────────────────────────────────

def _agente_enviar(post, decidido_por):
    """Manda lo armado. Comentarios y tráfico van por separado, como en el
    panel, y cada parte que ya entró no se vuelve a mandar en un reintento."""
    account_id = post["account_id"]
    if not _cuenta_es_facu(account_id):
        print(f"[agente] post {post.get('id')} bloqueado: la automatización es exclusiva de Facu",
              flush=True)
        return None
    if not _repo.actualizar_auto_post(post["id"], desde=("pendiente", "error"),
                                      estado="enviando", decidido_por=decidido_por,
                                      enviado_at=_utc_ahora()):
        return None   # otro (el OK o el vencimiento) ya lo tomó
    ordenes = post.get("ordenes") or {}
    previo = post.get("resultado") or {}
    cliente_ig = ((post.get("meta") or {}).get("owner_username")
                  or post["client_ig_username"])
    resultado, quizas_entro = dict(previo), False

    partes = [("comentarios", [_ordenes.normalizar_orden(o, 0, [])
                               for o in ordenes.get("comentarios") or []]),
              ("trafico", ordenes.get("trafico") or [])]
    with _como_agente(account_id):
        for nombre, lista in partes:
            if not lista or (previo.get(nombre) or {}).get("ok"):
                continue
            try:
                crm, _, _ = _enviar_ordenes_crm(lista, post_url=post["url"],
                                                cliente_ig=cliente_ig,
                                                account_id=account_id, origen="agente")
                ok = bool(crm.get("success")) and not crm.get("errors")
                _registrar_uso_de_ordenes(f"agente_{nombre}", lista, crm,
                                          post_url=post["url"], cliente_ig=cliente_ig,
                                          account_id=account_id)
                resultado[nombre] = {
                    "ok": ok,
                    "detalle": _ordenes.resumen_envio(crm) if ok
                    else " | ".join(crm.get("errors") or ["el CRM no la aceptó"])}
            except Exception as e:
                print(f"[agente] envío de {nombre} del post {post['id']}: {e!r}", flush=True)
                if _envio_pudo_haber_entrado(e) and _es_error_de_red(e):
                    quizas_entro = True
                resultado[nombre] = {"ok": False, "detalle": _mensaje_de_error_de_envio(e)}

    todo_ok = all((resultado.get(n) or {}).get("ok") for n, l in partes if l)
    estado = "enviado" if todo_ok else ("revisar" if quizas_entro else "error")
    error = "" if todo_ok else " · ".join(
        f"{n}: {r['detalle']}" for n, r in resultado.items() if not r.get("ok"))
    _repo.actualizar_auto_post(post["id"], estado=estado, resultado=resultado,
                               error=error)
    link = f"{_url_base_publica()}/agente/p/{post['token']}"
    if todo_ok:
        texto = (f"✅ Mandado ({'por vos' if decidido_por in ('vendedor', 'telegram') else 'solo, sin respuesta'}): "
                 f"@{cliente_ig} {post['url']}\n"
                 + "\n".join(f"{n}: {r['detalle']}" for n, r in resultado.items()))
    elif estado == "revisar":
        texto = (f"❓ Se cortó mandando @{cliente_ig} {post['url']}: revisá en Growi si "
                 f"entró ANTES de volver a mandarlo.\n{error}\n{link}")
    else:
        texto = (f"❌ No entró @{cliente_ig} {post['url']}\n{error}\n"
                 f"Podés reintentar desde {link}")
    _agente_avisar(account_id, texto)
    return {"estado": estado, "resultado": resultado, "error": error}


def _agente_vencido(post):
    ag = _repo.get_auto_agente(post["account_id"]) or {}
    supera = (post.get("meta") or {}).get("supera_tope")
    if ag.get("activo") and ag.get("si_no_contesta") == "mandar" and not supera:
        _agente_enviar(post, "vencido")
        return
    if supera:
        # Pasado el tope no sale solo, pero tampoco se tira: queda esperando
        # el OK sin plazo.
        _repo.actualizar_auto_post(post["id"], desde=("pendiente",), vence_at=None)
        return
    motivo = "agente apagado" if not ag.get("activo") else "vencido"
    if _repo.actualizar_auto_post(post["id"], desde=("pendiente",), estado="descartado",
                                  decidido_por=motivo):
        _agente_avisar(post["account_id"],
                       f"🗑 Descartado sin respuesta: {post['url']}")


# ── Vinculación de Telegram ─────────────────────────────────────────────────

_tg_offset = {"n": None}
_tg_bot = {"user": None}


def _tg_bot_user():
    if not _tg_bot["user"]:
        from common import aviso
        me = aviso.telegram_api("getMe") or {}
        _tg_bot["user"] = me.get("username") or None
    return _tg_bot["user"] or ""


def _hay_bot_telegram():
    from common import aviso
    return bool(aviso.TELEGRAM_TOKEN)


def _agente_telegram():
    """Lo que le llega al bot: los /start <código> de vinculación y los toques
    en los botones Mandar / Descartar. Long polling: espera hasta 20 s a que
    pase algo, así un botón responde en segundos y no en la próxima vuelta."""
    from common import aviso
    if not aviso.TELEGRAM_TOKEN:
        return False
    params = {"timeout": 20, "allowed_updates": ["message", "callback_query"]}
    if _tg_offset["n"] is not None:
        params["offset"] = _tg_offset["n"]
    for u in aviso.telegram_api("getUpdates", _timeout=35, **params) or []:
        _tg_offset["n"] = u["update_id"] + 1
        try:
            if u.get("callback_query"):
                _agente_boton(u["callback_query"])
            elif u.get("message"):
                _agente_vincular(u["message"])
        except Exception as e:
            print(f"[agente] no pude procesar un update de Telegram: {e!r}", flush=True)
    return True


def _agente_vincular(msg):
    from common import aviso
    texto = (msg.get("text") or "").strip()
    if not texto.startswith("/start"):
        return
    chat = (msg.get("chat") or {}).get("id")
    esperando = {a["tg_codigo"]: a["account_id"]
                 for a in _repo.auto_agentes_esperando_telegram() if a["tg_codigo"]}
    acc = esperando.get(texto[len("/start"):].strip())
    if acc is None:
        # Sin código (o uno viejo): se le dice su número de chat. Es lo que va
        # en TELEGRAM_ALERTA_CHAT_ID para que los avisos le lleguen al admin.
        aviso.a_chat(str(chat), f"Hola 👋 Tu número de chat es {chat}.\n"
                                "Para recibir los posts del agente, vinculá este chat "
                                "desde la página Agente del panel.", etiqueta="agente")
        print(f"[agente] /start sin código desde el chat {chat}", flush=True)
        return
    _repo.guardar_auto_agente(acc, tg_chat_id=str(chat), tg_codigo=None)
    aviso.a_chat(str(chat), "✅ Listo: acá te van a llegar los posts nuevos de "
                            "tus clientes para que des el OK.", etiqueta="agente")
    print(f"[agente] cuenta {acc}: Telegram vinculado (chat {chat})", flush=True)


def _agente_boton(cq):
    """Un toque en ✅ Mandar / ❌ Descartar."""
    from common import aviso

    def responder(txt):
        aviso.telegram_api("answerCallbackQuery", callback_query_id=cq["id"], text=txt)

    accion, _, pid = (cq.get("data") or "").partition(":")
    msg = cq.get("message") or {}
    chat = str((msg.get("chat") or {}).get("id") or "")
    try:
        post = _repo.get_auto_post(int(pid))
    except (TypeError, ValueError):
        post = None
    if post is None or accion not in ("m", "d"):
        responder("Ese post ya no existe.")
        return
    _, permitidos = _agente_chats(post["account_id"])
    if chat not in permitidos:
        print(f"[agente] botón desde un chat no autorizado ({chat}) para el post "
              f"{post['id']}", flush=True)
        responder("Este chat no puede aprobar órdenes.")
        return
    if post["estado"] not in ("pendiente", "error") or not post.get("ordenes"):
        responder(f"Ya está {post['estado']}.")
        return
    # Los botones se sacan antes de mandar: un segundo toque no tiene que
    # encontrar nada (igual el claim de la base no dejaría duplicar).
    aviso.telegram_api("editMessageReplyMarkup", chat_id=msg["chat"]["id"],
                       message_id=msg["message_id"], reply_markup={"inline_keyboard": []})
    if accion == "m":
        responder("Mandando…")
        _agente_enviar(post, "telegram")   # avisa el resultado por su cuenta
    else:
        if _repo.actualizar_auto_post(post["id"], desde=("pendiente", "error"),
                                      estado="descartado", decidido_por="telegram"):
            responder("Descartado.")
            _agente_avisar(post["account_id"], f"🗑 Descartado: {post['url']}")
        else:
            responder("Ya lo había tomado otro.")


# ── Hilos ───────────────────────────────────────────────────────────────────

def _agente_en_horario():
    h = _ahora_ar().hour
    return AGENTE_DESDE_H <= h < AGENTE_HASTA_H


def _agente_vigia():
    """Revisa los perfiles. Generar un post tarda ~1-2 min, así que va en su
    propio hilo y no demora los vencimientos."""
    time.sleep(20)
    while True:
        try:
            if _agente_en_horario():
                for ag in _repo.auto_agentes_activos():
                    if not _cuenta_es_facu(ag.get("account_id")):
                        continue
                    if _repo.reclamar_ciclo_agente(ag["account_id"], AGENTE_CADA_MIN):
                        _agente_revisar_cuenta(ag)
        except Exception as e:
            print(f"[agente] vuelta del vigía falló: {e!r}", flush=True)
        time.sleep(60)


def _agente_plazos():
    """Telegram (vinculación y botones), vencimientos de los OK y rescate de
    colgados. Con bot, el getUpdates espera hasta 20 s y la vuelta es casi
    continua; sin bot, una vuelta cada 30 s."""
    time.sleep(10)
    while True:
        hay_bot = False
        try:
            hay_bot = _agente_telegram()
        except Exception as e:
            print(f"[agente] Telegram falló: {e!r}", flush=True)
        try:
            for p in _repo.auto_posts_vencidos():
                _agente_vencido(p)
            n = _repo.rescatar_auto_posts_colgados(minutos=AGENTE_GEN_TIMEOUT // 60 + 10)
            if n:
                print(f"[agente] {n} post(s) colgados rescatados", flush=True)
        except Exception as e:
            print(f"[agente] vuelta de plazos falló: {e!r}", flush=True)
        time.sleep(3 if hay_bot else 30)


def _arrancar_agente():
    # `flask run --reload` (así corre en prod) importa la app DOS veces: en el
    # proceso que vigila los archivos y en el que sirve (WERKZEUG_RUN_MAIN=true).
    # Los hilos van solo en el que sirve; si no, habría dos vigías pegándole a
    # Instagram (el candado de la base evita duplicar órdenes, no requests).
    import sys as _sys
    vigila_archivos = "--reload" in _sys.argv and os.environ.get("WERKZEUG_RUN_MAIN") != "true"
    if vigila_archivos or _repo is None:
        return
    if not AGENTE_AUTO:
        print("[agente] apagado (AGENTE_AUTO != 1)", flush=True)
        return
    threading.Thread(target=_agente_vigia, daemon=True, name="agente-vigia").start()
    threading.Thread(target=_agente_plazos, daemon=True, name="agente-plazos").start()
    print(f"[agente] prendido: cada {AGENTE_CADA_MIN} min, de {AGENTE_DESDE_H} a "
          f"{AGENTE_HASTA_H} h", flush=True)


# ── Rutas ───────────────────────────────────────────────────────────────────

@app.route("/agente")
@require_login
def agente_page():
    account_id = session.get("account_id")
    if not _cuenta_es_facu(account_id):
        return redirect(url_for("index"))
    ag = _repo.get_auto_agente(account_id) or {}
    bot = _tg_bot_user() if ag.get("tg_codigo") else ""
    return render_template(
        "agente.html", username=session.get("username", ""), ag=ag,
        posts=_repo.list_auto_posts(account_id), prendido_server=AGENTE_AUTO,
        cada_min=AGENTE_CADA_MIN, desde_h=AGENTE_DESDE_H, hasta_h=AGENTE_HASTA_H,
        hay_bot=_hay_bot_telegram(),
        tg_link=f"https://t.me/{bot}?start={ag['tg_codigo']}" if bot else "",
        clientes=[c for c in _repo.list_clients(account_id) if c.get("status") == "active"],
        perfiles_seleccionados=(
            set(ag["perfiles_ig"]) if ag.get("perfiles_ig") is not None
            else {c["ig_username"] for c in _repo.list_clients(account_id)
                  if c.get("status") == "active"}
        ),
    )


@app.route("/api/agente", methods=["POST"])
@require_login
def agente_guardar():
    account_id = session.get("account_id")
    if not _cuenta_es_facu(account_id):
        return jsonify({"error": "La configuración del agente automático está reservada a Facu."}), 403
    d = request.get_json(silent=True) or {}
    campos = {k: d.get(k) for k in ("espera_min", "si_no_contesta") if d.get(k) is not None}
    if "perfiles_ig" in d:
        if not isinstance(d["perfiles_ig"], list):
            return jsonify({"error": "La selección de perfiles no es válida."}), 400
        activos = {c["ig_username"] for c in _repo.list_clients(account_id)
                   if c.get("status") == "active"}
        seleccionados = {str(x).strip().lstrip("@").lower()
                         for x in d["perfiles_ig"] if str(x).strip()}
        ajenos_o_pausados = seleccionados - activos
        if ajenos_o_pausados:
            return jsonify({"error": "Hay perfiles que no pertenecen a esta cuenta "
                                      "o están pausados. Recargá la página."}), 400
        campos["perfiles_ig"] = sorted(seleccionados)
    if "tope_diario_usd" in d:
        campos["tope_diario_usd"] = d.get("tope_diario_usd")
    if d.get("activo") is True:
        seleccion = campos.get("perfiles_ig")
        if seleccion is None:
            actual = _repo.get_auto_agente(account_id) or {}
            seleccion = actual.get("perfiles_ig")
        if seleccion is None:
            seleccion = [c["ig_username"] for c in _repo.list_clients(account_id)
                         if c.get("status") == "active"]
        if not seleccion:
            return jsonify({"error": "Elegí al menos una cuenta de Instagram para automatizar."}), 400
        password = _credencial_de_sesion(account_id)
        if not password:
            return _respuesta_relogin("Para prender el agente volvé a iniciar sesión: "
                                      "necesita tu contraseña de Growi.")
        campos.update(activo=True, password=password)
    elif d.get("activo") is False:
        campos["activo"] = False
    if d.get("vincular_telegram"):
        campos["tg_codigo"] = secrets.token_hex(8)
    if d.get("desvincular_telegram"):
        campos.update(tg_chat_id=None, tg_codigo=None)
    try:
        ag = _repo.guardar_auto_agente(account_id, **campos)
    except (ValueError, TypeError) as e:
        return jsonify({"error": f"Dato inválido: {e}"}), 400
    bot = _tg_bot_user() if ag.get("tg_codigo") else ""
    return jsonify({"ok": True, "agente": ag,
                    "tg_link": f"https://t.me/{bot}?start={ag['tg_codigo']}" if bot else ""})


def _post_por_token(token):
    if _repo is None or not token or len(token) > 64:
        return None
    return _repo.get_auto_post(token=token)


@app.route("/agente/p/<token>")
def agente_post_page(token):
    """La página del link de Telegram. Pública a propósito (se abre desde el
    celu sin estar logueado): el token es el permiso, y solo sirve para mandar
    o descartar ESTE post."""
    post = _post_por_token(token)
    if post is None:
        return "Link inválido o vencido.", 404
    return render_template("agente_post.html", post=post, token=token)


@app.route("/agente/p/<token>/mandar", methods=["POST"])
def agente_post_mandar(token):
    post = _post_por_token(token)
    if post is None:
        return jsonify({"error": "Link inválido."}), 404
    if post["estado"] not in ("pendiente", "error") or not post.get("ordenes"):
        return jsonify({"error": f"Este post ya está {post['estado']}."}), 409
    r = _agente_enviar(post, "vendedor")
    if r is None:
        return jsonify({"error": "Ya se estaba mandando."}), 409
    return jsonify(r)


@app.route("/agente/p/<token>/descartar", methods=["POST"])
def agente_post_descartar(token):
    post = _post_por_token(token)
    if post is None:
        return jsonify({"error": "Link inválido."}), 404
    if not _repo.actualizar_auto_post(post["id"], desde=("pendiente", "error"),
                                      estado="descartado", decidido_por="vendedor"):
        return jsonify({"error": f"Este post ya está {post['estado']}."}), 409
    return jsonify({"estado": "descartado"})


_arrancar_agente()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8502, debug=False)
