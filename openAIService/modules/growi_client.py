"""
Growi CRM client — envía las órdenes ya armadas por el frontend al CRM
(POST /api/v1/trafico/enviar, API nueva desde el 01/12/26).
"""
import os
import json
import threading
import time
import requests
from dataclasses import dataclass, field

CRM_URL    = os.environ.get("GROWI_CRM_URL", "https://crm.growiagency.com")
EMAIL      = os.environ.get("GROWI_CRM_EMAIL", "")
PASSWORD   = os.environ.get("GROWI_CRM_PASSWORD", "")
IDVENDEDOR = os.environ.get("GROWI_IDVENDEDOR", "")
IDVENTA    = os.environ.get("GROWI_IDVENTA", "32600")  # id del cliente en el CRM

# El CRM ata la sesión a la IP que se loguea. Railway no da IP de salida fija,
# por eso todo el tráfico hacia el CRM se rutea por un proxy de IP fija.
# GROWI_HTTP_PROXY acepta VARIOS separados por coma y se prueban en orden; con
# uno solo se comporta igual que antes. Ver common/proxy_pool.py.
from common.proxy_pool import ProxyPool, proxies_de, _ofuscar
# Auditoría: el ENVÍO de órdenes queda en la tabla growi_calls con su respuesta.
# Solo el envío: es lo único que mueve plata y lo único que hay que poder
# reconstruir cuando un vendedor dice que su orden no entró.
from common.growi_trace import trazar, rechazo_local
# El armado de las órdenes (mezclar comentarios y pasar del formato del frontend
# al del CRM) vive en common/ porque lo usan los DOS servicios. Tener acá una
# copia propia fue el bug de los comentarios imputados al vendedor equivocado:
# las dos versiones se separaron sin que nadie lo notara. Ver common/ordenes.py.
from common.ordenes import (
    es_header_genero as _es_header_genero,
    mezclar_comentarios as _mezclar_comentarios,
    normalizar_orden as _normalizar_orden,
    log_comentarios_debug as _log_comentarios_debug,
    a_formato_api as _a_formato_api,
    interpretar_envio as _interpretar_envio,
    mensaje_error_api as _mensaje_error_api,
)

# CRM v2: API REST con login por JSON y token Bearer (vence a la hora). Ver el
# bloque "CRM v2" de webService/app.py, que es el mismo cambio del lado web.
_API = f"{CRM_URL}/api/v1"
_HUELLA = "MacIntel|Chrome 149|es-AR"
_MARGEN_TOKEN = 60

_POOL = ProxyPool(os.environ.get("GROWI_HTTP_PROXY", ""))

_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"
)

# La sesión va atada al proxy por el que se logueó: las cookies del CRM valen
# solo para esa IP, así que cambiar de proxy obliga a relogearse.
_session: requests.Session | None = None
_session_proxy: str | None = None
_session_lock = threading.Lock()

# Timeouts (conectar, leer). El de conexión es corto a propósito: si el proxy de
# IP fija está caído, el connect se cuelga hasta agotarlo y ahí recién falla.
# Con 30s y 4 reintentos eso eran 2 minutos de espera para un error inevitable.
_TIMEOUT = (5, 30)


class GrowiUnavailable(RuntimeError):
    """No pudimos *llegar* al CRM (proxy caído, red, DNS). Es distinto de que el
    CRM nos rechace: acá no hay nada que reintentar en el momento ni credencial
    que revisar, y sobre todo NO tiene sentido generar comentarios que después
    no vamos a poder mandar.

    `reintentable` dice si el envío se puede encolar sin riesgo. False significa
    que el POST pudo haber llegado al CRM: reintentarlo duplicaría la orden y le
    cobraría dos veces al cliente, así que esa va a revisión manual.
    """

    def __init__(self, mensaje: str, reintentable: bool = True):
        super().__init__(mensaje)
        self.reintentable = reintentable


def _es_error_de_red(e: Exception) -> bool:
    """True si la excepción es 'no llegamos al server' y no 'el server dijo que
    no'. ProxyError y ConnectTimeout son subclases de ConnectionError, así que
    con el padre alcanza; Timeout cubre el read timeout."""
    return isinstance(e, (requests.exceptions.ConnectionError,
                          requests.exceptions.Timeout))


def _falló_al_conectar(e: Exception) -> bool:
    """True solo si la request NUNCA salió: no se pudo abrir el socket.

    La distinción es plata real. enviar_trafico.php NO es idempotente: si el
    POST llegó al CRM y lo que falló fue esperar la respuesta (ReadTimeout), la
    orden puede haberse cargado igual, y reintentar se la cobra dos veces al
    cliente. Solo reintentamos cuando sabemos que no salió nada.
    """
    if isinstance(e, requests.exceptions.ConnectTimeout):
        return True
    if isinstance(e, requests.exceptions.ProxyError):
        return True   # no se pudo ni establecer el túnel con el proxy
    if isinstance(e, requests.exceptions.ReadTimeout):
        return False  # el server recibió; no sabemos qué hizo
    # ConnectionError "pelado" (DNS, connection refused) tampoco llegó a mandar
    # el body. ReadTimeout ya quedó descartado arriba.
    return isinstance(e, requests.exceptions.ConnectionError)


def _sin_ruta(e: Exception | None = None) -> GrowiUnavailable:
    """Mensaje de red uniforme, sin volcarle al vendedor el traceback con IPs y
    puertos internos (que es lo que se veía en el informe: 'ProxyError ...
    13.37.44.57:8888'). Se lanza recién cuando se agotaron TODOS los proxies."""
    if e is not None:
        print(f"[growi] sin ruta hacia el CRM (último error: {e!r})", flush=True)
    print(f"[growi] estado del pool: {_POOL.estado()}", flush=True)
    return GrowiUnavailable(
        "No se puede conectar con el CRM de Growi en este momento. "
        "Es un problema de conexión, no de tus datos: probá de nuevo en unos minutos."
    )


def _login_por(proxy: str | None) -> requests.Session:
    """
    Inicia sesión contra el CRM saliendo por `proxy` (POST /auth/login) y deja
    el Bearer puesto en la sesión, con su vencimiento en `growi_expira`.

    Deja subir el error de red tal cual: quien llama decide si prueba el
    siguiente proxy o se rinde.
    """
    session = requests.Session()
    session.headers.update({"user-agent": _USER_AGENT, "accept": "application/json",
                            "x-growi-huella": _HUELLA})
    session.proxies.update(proxies_de(proxy))

    r = session.post(f"{_API}/auth/login",
                     json={"usuario": EMAIL, "password": PASSWORD},
                     timeout=_TIMEOUT)
    try:
        datos = r.json() if r.status_code == 200 else {}
    except ValueError:
        datos = {}
    token = datos.get("token") if isinstance(datos, dict) else None
    if not token:
        # Credenciales mal (o el CRM nos limita): NO es culpa del proxy. Se
        # propaga para que el failover no vaya a probar los otros con el mismo
        # usuario y password, marcándolos muertos de paso.
        try:
            motivo = _mensaje_error_api(r.json(), r.status_code)
        except ValueError:
            motivo = f"HTTP {r.status_code}"
        raise NotImplementedError(
            f"Login a Growi falló ({motivo}). Revisar GROWI_CRM_EMAIL / GROWI_CRM_PASSWORD."
        )
    session.headers["authorization"] = f"Bearer {token}"
    try:
        session.growi_expira = time.time() + float(datos.get("expira_en") or 3600)
    except (TypeError, ValueError):
        session.growi_expira = time.time() + 3600
    return session


def _login_con_failover() -> tuple[requests.Session, str | None]:
    """Se loguea por el primer proxy que responda. Devuelve (sesión, proxy).

    Éste es el corazón del failover: si el proxy principal está caído, en vez de
    quedar sin servicio hasta que alguien redeploye, pasamos al siguiente de la
    lista y lo dejamos marcado para no volver a pagarle el timeout.
    """
    ultimo_error = None
    for proxy in _POOL.candidatos():
        try:
            session = _login_por(proxy)
        except Exception as e:
            if not _es_error_de_red(e):
                raise           # credenciales, TLS, etc: cambiar de proxy no ayuda
            ultimo_error = e
            _POOL.marcar_muerto(proxy)
            print(f"[growi] proxy caído, pruebo el siguiente: "
                  f"{_ofuscar(proxy) if proxy else 'directo'} ({e.__class__.__name__})",
                  flush=True)
            continue
        _POOL.marcar_vivo(proxy)
        if proxy:
            print(f"[growi] sesión abierta via {_ofuscar(proxy)}", flush=True)
        return session, proxy

    raise _sin_ruta(ultimo_error)


def _get_session() -> requests.Session:
    global _session, _session_proxy
    with _session_lock:
        if _session is not None and getattr(_session, "growi_expira", 0) - time.time() < _MARGEN_TOKEN:
            _session = None       # token por vencer: login fresco antes de usarlo
        if _session is None:
            if not EMAIL or not PASSWORD:
                raise NotImplementedError(
                    "Growi no configurado. Agregar GROWI_CRM_EMAIL y GROWI_CRM_PASSWORD al .env"
                )
            _session, _session_proxy = _login_con_failover()
        return _session


def _descartar_sesion(por_proxy_caido: bool = False) -> None:
    """Tira la sesión cacheada. Con por_proxy_caido marcamos además el proxy para
    que el próximo login arranque directamente por otro."""
    global _session, _session_proxy
    with _session_lock:
        if por_proxy_caido:
            _POOL.marcar_muerto(_session_proxy)
        _session, _session_proxy = None, None


# Preflight: resultado cacheado para no pagar un round-trip al CRM en cada
# generación. El OK vale un rato largo (si anda, va a seguir andando); la falla
# vence rápido para que apenas vuelva el proxy se pueda trabajar de nuevo.
_PREFLIGHT_OK_TTL = 120.0
_PREFLIGHT_FAIL_TTL = 15.0
_preflight_cache: tuple[float, Exception | None] | None = None


def _preflight_reset() -> None:
    """Invalida el cache del preflight. Lo usa el monitor: si midiera sobre el
    cache estaría reportando el resultado de un request viejo de un vendedor en
    vez del estado actual."""
    global _preflight_cache
    _preflight_cache = None


def verificar_disponible() -> None:
    """Chequea que haya ruta hasta el CRM ANTES de generar comentarios.

    Sin esto el orden era: scrapear el post, gastar los tokens de la IA, mostrarle
    los 89 comentarios al vendedor y recién al publicar descubrir que el proxy
    estaba muerto — trabajo y plata tirados. Cuesta ~1s y no valida credenciales
    a propósito: solo responde "¿existe camino hasta el CRM?".

    Lanza GrowiUnavailable si no hay ruta. No lanza nada si Growi no está
    configurado: eso es una condición distinta, y la maneja quien publica.
    """
    global _preflight_cache

    if not EMAIL or not PASSWORD or not IDVENTA:
        return  # sin configurar: no hay nada que chequear todavía

    ahora = time.monotonic()
    if _preflight_cache is not None:
        visto, fallo = _preflight_cache
        ttl = _PREFLIGHT_FAIL_TTL if fallo else _PREFLIGHT_OK_TTL
        if ahora - visto < ttl:
            if fallo:
                raise fallo
            return

    # Recorre el pool igual que el login: alcanza con que UNO responda. De paso
    # actualiza las marcas de vivo/muerto, así el envío posterior ya arranca por
    # el proxy correcto en vez de volver a descubrir cuál está caído.
    ultimo_error = None
    for proxy in _POOL.candidatos():
        try:
            requests.get(f"{CRM_URL}/login", proxies=proxies_de(proxy),
                         headers={"user-agent": _USER_AGENT},
                         allow_redirects=False, timeout=_TIMEOUT)
        except Exception as e:
            if _es_error_de_red(e):
                ultimo_error = e
                _POOL.marcar_muerto(proxy)
                continue
            # Cualquier otra cosa (un 500 del CRM, TLS raro) no es "no hay ruta":
            # dejamos seguir y que falle donde corresponde, con su propio mensaje.
            print(f"[growi] preflight no concluyente: {e!r}", flush=True)
            return
        _POOL.marcar_vivo(proxy)
        _preflight_cache = (ahora, None)
        return

    fallo = _sin_ruta(ultimo_error)
    _preflight_cache = (ahora, fallo)
    raise fallo


@dataclass
class GrowiResult:
    success: bool
    insertadas: int
    messages: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    raw: dict = field(default_factory=dict)


def ejecutar_campana(post_url: str, comentarios: list[str],
                     ordenes: list[dict], disponible: float) -> GrowiResult:
    """Igual que `_ejecutar_campana`, pero dejando fila de auditoría también
    cuando la orden se rebota antes de salir (sin idvendedor, proxies agotados).
    Ver `rechazo_local`."""
    with rechazo_local("enviar_trafico",
                       f"{_API}/trafico/enviar",
                       post_url=post_url, idvendedor=IDVENDEDOR, idventa=IDVENTA):
        return _ejecutar_campana(post_url, comentarios, ordenes, disponible)


def _get_json(session: requests.Session, ruta: str, **kw):
    r = session.get(f"{_API}{ruta}", timeout=_TIMEOUT, **kw)
    r.raise_for_status()
    return (r.json() or {}).get("data")


def _reloj(session: requests.Session):
    """(ahora, min_programada) del CRM en hora AR naive, o (None, None)."""
    from datetime import datetime, timezone, timedelta

    def _dt(t):
        try:
            d = datetime.fromisoformat(str(t).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        return d.astimezone(timezone(timedelta(hours=-3))).replace(tzinfo=None) if d.tzinfo else d

    try:
        d = _get_json(session, "/trafico/reloj") or {}
        return _dt(d.get("ahora")), _dt(d.get("min_programada"))
    except Exception as e:
        print(f"[growi] no pude leer el reloj del CRM: {e!r}", flush=True)
        return None, None


def _ejecutar_campana(post_url: str, comentarios: list[str],
                      ordenes: list[dict], disponible: float) -> GrowiResult:
    """
    Envía las órdenes al CRM. post_url y comentarios se usan solo para el
    informe; las órdenes se normalizan (forma vieja, common/ordenes.py) y se
    traducen a la forma de la API nueva con el catálogo del CRM.
    """
    if not IDVENTA:
        raise NotImplementedError(
            "Growi no configurado. Agregar GROWI_IDVENTA al .env"
        )

    session = _get_session()

    # Cada orden de comentarios se mezcla por dentro (respetando headers de
    # género) dentro de _normalizar_orden, usando su propia lista o la global.
    ordenes = [_normalizar_orden(o, disponible, comentarios) for o in ordenes]

    # --- DEBUG: cómo quedó la lista de cada orden de comentarios ---
    for o in ordenes:
        if o.get("comentarios"):
            _log_comentarios_debug(o.get("prod") or o.get("productoNombre") or "comentarios", o["comentarios"])
    # --- fin DEBUG ---

    ahora, minimo = _reloj(session)
    catalogos, api_ordenes = {}, []
    for o in ordenes:
        try:
            rrss = int(o.get("redsocial_id") or o.get("redsocialId") or 1)
        except (TypeError, ValueError):
            rrss = 1
        if rrss not in catalogos:
            catalogos[rrss] = _get_json(session, "/trafico/lookups/productos",
                                        params={"rrss_id": rrss}) or []
        api_ordenes.extend(_a_formato_api(o, catalogos[rrss], ahora=ahora,
                                          min_programada=minimo))
    if not api_ordenes:
        raise ValueError("No quedó ninguna orden para mandar: las listas de comentarios vinieron vacías.")

    costo_total = sum(float(o.get("costo", 0) or 0) for o in ordenes)
    payload = {"venta_id": int(IDVENTA), "ordenes": api_ordenes, "origen": "panel"}
    print(f"[growi] enviando {len(api_ordenes)} ordenes: {json.dumps(payload, ensure_ascii=False)}", flush=True)

    # Un 401 lo corta el middleware de auth ANTES de procesar nada, así que
    # reintentarlo con login fresco es seguro. Lo que NO se reintenta es un
    # corte esperando la respuesta (ver _falló_al_conectar).
    max_intentos = int(os.environ.get("GROWI_MAX_REINTENTOS_401", "3"))
    url_envio = f"{_API}/trafico/enviar"
    # Una sola fila de auditoría por envío, con los reintentos contados adentro.
    with trazar("enviar_trafico", "POST", url_envio,
                payload=payload, post_url=post_url, idventa=IDVENTA,
                idvendedor=IDVENDEDOR, costo=round(costo_total, 6)) as tr:
        tr.headers({"content-type": "application/json"})
        for intento in range(1, max_intentos + 1):
            try:
                resp = session.post(url_envio, json=payload, timeout=_TIMEOUT)
            except Exception as e:
                if not _es_error_de_red(e):
                    raise
                if not _falló_al_conectar(e):
                    # El POST salió y se cortó esperando la respuesta: la orden pudo
                    # haber entrado. Reintentar acá duplica la carga, así que
                    # cortamos y que un humano revise el CRM antes de reenviar.
                    print(f"[growi] timeout de lectura en el envío: la orden PUEDE "
                          f"haber entrado, no reintento ({e!r})", flush=True)
                    raise GrowiUnavailable(
                        "Se cortó la conexión esperando la respuesta del CRM. "
                        "Revisá en Growi si la orden entró antes de volver a mandarla.",
                        reintentable=False,
                    ) from e
                # El proxy se murió con la campaña ya en curso: lo marcamos y
                # reintentamos por otro.
                print(f"[growi] se cayó el proxy durante el envío, reintento por otro "
                      f"({e.__class__.__name__})", flush=True)
                _descartar_sesion(por_proxy_caido=True)
                if intento == max_intentos:
                    raise _sin_ruta(e) from e
                session = _get_session()
                continue
            if resp.status_code != 401:
                break
            print(f"[growi] 401 en intento {intento}/{max_intentos}, reintentando con login fresco", flush=True)
            # 401 = el token no vale, pero el proxy anda: NO lo marcamos muerto.
            _descartar_sesion()
            if intento < max_intentos:
                session = _get_session()
        tr.intento(intento)
        tr.via(_session_proxy)
        tr.respuesta(resp)
        try:
            data = _interpretar_envio(resp.status_code, resp.json())
        except ValueError as e:
            raise RuntimeError(str(e) if resp.headers.get("content-type", "").startswith(
                "application/json") else f"El CRM respondió algo que no es JSON (HTTP {resp.status_code})")

        print(f"[growi] respuesta CRM: {resp.text[:2000]}", flush=True)

    return GrowiResult(
        success=data.get("success", False),
        insertadas=data.get("insertadas", 0),
        messages=data.get("messages", []),
        warnings=data.get("warnings", []),
        errors=data.get("errors", []),
        raw=data.get("raw") or {},
    )
