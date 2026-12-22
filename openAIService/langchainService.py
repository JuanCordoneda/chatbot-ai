from flask import Flask, request, jsonify, Response, stream_with_context
import os
import json
import time
import uuid
import threading
import random
from openai import OpenAI
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from google.oauth2 import service_account
from googleapiclient.discovery import build
import sys
sys.path.insert(0, os.path.dirname(__file__))
from modules.engagement_flow import es_link_instagram, extraer_link, procesar_post

app = Flask(__name__)


def _openai_client():
    key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("Falta OPENAI_API_KEY en el servicio openai")
    return OpenAI(api_key=key, max_retries=2)


_MODEL_WHATSAPP = os.environ.get("CROW_MODEL_WHATSAPP", "gpt-6.1-terra")

CALENDAR_ID = os.environ.get("CALENDAR_ID", "primary")
CREDENTIALS_PATH = os.path.join(os.path.dirname(__file__), "admin-key.json")
TZ = ZoneInfo("America/Argentina/Buenos_Aires")
SESSION_TTL_HOURS = 6
MAX_SESSION_MESSAGES = 20

_sessions: dict[str, dict] = {}
_sessions_lock = threading.Lock()
_calendar_service = None
_calendar_lock = threading.Lock()

def _clasificar_error_ia(err: str) -> dict:
    """Traduce el error crudo (de la API de Claude o del scrape de Instagram) a
    algo que el vendedor entienda, y dice si conviene reintentar.
    Devuelve {mensaje, motivo, reintentable}."""
    e = (err or "").lower()
    # Error de acceso al post (Instagram), NO de la IA: el mensaje del scrape ya
    # es claro ("no se pudo obtener el contenido... sesión venció / rate limit").
    if ("instagram" in e or "contenido del post" in e or "shortcode" in e
            or "post puede ser privado" in e):
        # La cookie del server murió: reintentar es garantía de volver a fallar.
        # Se lo decimos así, sin botón de "reintentar", para que el vendedor
        # avise en vez de quemar media mañana con el mismo link.
        if "sesión de instagram del server" in e:
            return {"motivo": "sesion_ig", "reintentable": False,
                    "mensaje": (err or "").strip()}
        return {"motivo": "instagram", "reintentable": True,
                "mensaje": (err or "").strip() or
                           "No se pudo leer el post de Instagram. Reintentá en un minuto."}
    # Rechazo por políticas de la IA: NO es transitorio. Reintentar el mismo post
    # da el mismo rechazo, así que se le dice al vendedor que cambie de post en
    # lugar de mandarlo a apretar el botón de nuevo.
    if "rechaz" in e or "refusal" in e:
        return {"motivo": "rechazo", "reintentable": False,
                "mensaje": "La IA rechazó generar comentarios para este post. "
                           "Probá con otro post; si pasa seguido, avisá al administrador."}
    if "overloaded" in e or "529" in e:
        return {"motivo": "saturada", "reintentable": True,
                "mensaje": "La IA está saturada en este momento. "
                           "Esperá unos segundos y reintentá."}
    # OpenAI devuelve 429 tanto para límites temporales como para falta de
    # saldo. Detectar primero cuota para no sugerir reintentos inútiles.
    if ("credit balance" in e or "billing" in e or "insufficient" in e
            or "insufficient_quota" in e or "credit_balance_exhausted" in e):
        return {"motivo": "sin_credito", "reintentable": False,
                "mensaje": "El servicio de IA se quedó sin crédito. "
                           "Avisá al administrador para recargarlo."}
    if "rate_limit" in e or "429" in e:
        return {"motivo": "rate_limit", "reintentable": True,
                "mensaje": "Demasiadas generaciones seguidas. "
                           "Esperá un momento y reintentá."}
    if "timeout" in e or "timed out" in e:
        return {"motivo": "timeout", "reintentable": True,
                "mensaje": "La IA tardó demasiado en responder. Reintentá."}
    return {"motivo": "desconocido", "reintentable": True,
            "mensaje": "No se pudieron generar los comentarios (error de la IA). "
                       "Reintentá en un momento."}


_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
# Cuánto vive un job en memoria después de creado (el front ya terminó de leerlo
# mucho antes; esto es solo para no acumular basura).
_JOB_TTL = int(os.environ.get("JOB_TTL", "1800"))    # 30 min


def _datos_cliente(ig_username: str, es_cliente: bool):
    """(ranges, gender, quality) del cliente del post. Si el post NO es de un
    cliente cargado, salen del cliente GENÉRICO global (lo configura el admin,
    es el mismo para todos los vendedores). Antes quedaban vacíos y el modal de
    órdenes no ofrecía la cantidad random.

    quality: 'pro' | 'standard' — con qué modelo se le generan los comentarios."""
    try:
        from common import repository as _repo
        row = _repo.get_client_by_ig_username(ig_username) if (ig_username and es_cliente) else None
        if row is None:
            row = _repo.get_generic_client()
        row = row or {}
        return row.get("ranges") or {}, row.get("gender"), row.get("quality")
    except Exception as e:
        print(f"[cliente] datos no disponibles ({e})", flush=True)
        return {}, None, None


# Margen sobre el objetivo del cliente: el vendedor descarta algunos y mueve
# otros de lista, así que pedir justo lo que se publica lo deja sin resto. 20% y
# un piso de 30 es lo que venía usando de hecho (el sobrante de los ~70 fijos).
_RESERVA_COMENTARIOS = 1.2
_MIN_PEDIDO = 30
_MAX_PEDIDO = 140     # tope de sanidad: nadie publica más que esto en un post


def _objetivos_comentarios(ranges: dict) -> dict:
    """Cuántos verificados y cuántos comunes se mandan en ESTE post: un valor al
    azar dentro de cada rango de la ficha.

    El sorteo se hace UNA sola vez y ACÁ, no en el navegador. Antes lo tiraba el
    front en cada evento de scrape (que llegan dos por post), así que el número
    cambiaba solo después de que la lista ya se había marcado —el "19 de 10
    elegidos"— y, sobre todo, el backend no podía saber cuántos iba a necesitar
    el vendedor: le pedía a la IA el máximo teórico de los rangos.
    """
    com = (ranges or {}).get("comentarios") or {}
    objetivos = {}
    # "panel": cuántos van por el producto de panel (1759 JAP). Salen de los
    # generados que sobran, así que también hay que contarlos al pedirle a la IA.
    for k in ("verificados", "comunes", "panel"):
        entrada = com.get(k) or {}
        try:
            mn, mx = int(entrada.get("min")), int(entrada.get("max"))
        except (TypeError, ValueError):
            continue
        if mx < mn:
            mn, mx = mx, mn
        objetivos[k] = random.randint(mn, mx)
    return objetivos


def _sortear_bajon(ranges: dict):
    """¿Este post sale flojo? Devuelve {pct_min, pct_max} si le tocó, None si no.

    Es la opción "post flojo cada tanto" de la ficha: con probabilidad 1/cada,
    todos los productos con rango de ESTE post salen entre pct_min% y pct_max%
    del mínimo de su rango. Un solo sorteo para el post entero y no uno por
    producto: un post flojo de verdad baja en likes Y en views a la vez, no
    tiene 3k likes y 90k views.

    Se sortea acá por el mismo motivo que los objetivos de comentarios: el front
    recibe la meta dos veces por post, y tirarlo allá daba un post flojo en el
    preview y uno normal en el scrape completo."""
    b = (ranges or {}).get("bajon") or {}
    try:
        cada = int(b.get("cada"))
        lo, hi = int(b.get("pct_min")), int(b.get("pct_max"))
    except (TypeError, ValueError):
        return None
    if cada <= 0 or random.random() >= 1 / cada:
        return None
    return {"pct_min": min(lo, hi), "pct_max": max(lo, hi)}


def _sin_comentarios(ranges: dict) -> bool:
    """¿La ficha dice que este cliente NO manda comentarios?

    Es 0-0 en los DOS tipos, cargado a propósito. No es lo mismo que la ficha
    vacía: ahí el vendedor elige la cantidad a mano y sí hay que generarlos. Con
    esto prendido no se le pide nada a la IA y el front va derecho a las órdenes
    de tráfico: generar 70 comentarios que nadie va a mirar es plata tirada.
    """
    com = (ranges or {}).get("comentarios") or {}
    if not all(isinstance(com.get(k), dict) for k in ("verificados", "comunes")):
        return False
    # Con comentarios de panel en el paquete SÍ hay que generar: sus textos
    # salen de la misma tanda de la IA.
    try:
        if int(((com.get("panel") or {}).get("max")) or 0) > 0:
            return False
    except (TypeError, ValueError):
        pass
    try:
        return all(int(com[k].get("max") or 0) == 0 for k in ("verificados", "comunes"))
    except (TypeError, ValueError):
        return False


def _cantidad_a_pedir(objetivos: dict) -> int:
    """Cuántos comentarios pedirle a la IA para cubrir el objetivo de este post.

    Antes se pedían ~70 SIEMPRE, sin relación con lo que el cliente publica, y
    eso desperdiciaba en las dos direcciones: al que publica 40 le sobraban 30
    (salida paga, que es el lado caro y no se cachea), y al que publica 80 le
    faltaban, así que el vendedor tenía que apretar "Cargar más" y disparar una
    generación entera de nuevo.

    Es la suma de los objetivos ya sorteados (verificados + comunes) más la
    reserva. Devuelve 0 si el cliente no tiene comentarios configurados, y ahí
    el generador cae en su default de siempre.
    """
    total = 0
    for k in ("verificados", "comunes"):
        try:
            total += int((objetivos or {}).get(k) or 0)
        except (TypeError, ValueError):
            continue
    # Los de panel (1759 JAP) salen de lo que sobra de la tanda: se suman al
    # pedido y al tope, para que el panel no se quede sin textos justo en el
    # cliente que más publica.
    try:
        panel = max(0, int((objetivos or {}).get("panel") or 0))
    except (TypeError, ValueError):
        panel = 0
    total += panel
    if total <= 0:
        return 0
    return max(_MIN_PEDIDO, min(_MAX_PEDIDO + panel, round(total * _RESERVA_COMENTARIOS)))


def _completar_tanda_keyword(comentarios: list[str], repeticiones: int) -> list[str]:
    """Lleva CADA forma de escritura de la tanda a `repeticiones` apariciones.

    En este modo la repetición NO es un defecto: todos los comentarios son la
    misma palabra y lo único que varía es cómo está escrita (TOOLKIT / Toolkit /
    toolkit...). Lo que el modelo aporta son esas formas; la cantidad la ponemos
    nosotros. Con 4 formas y repeticiones=15 la tanda son 60 comentarios.

    Las repeticiones van MEZCLADAS, no en bloques: publicadas en orden serían
    quince TOOLKIT seguidos y después quince Toolkit, que es justo lo que delata
    al bot. Lo ya emitido no se toca (el front ya lo mostró): solo se agrega."""
    formas = list(dict.fromkeys(c.strip() for c in comentarios if c.strip()))
    if not formas or repeticiones < 1:
        return comentarios
    ya = {f: 0 for f in formas}
    for c in comentarios:
        c = c.strip()
        if c in ya:
            ya[c] += 1
    extra = []
    for f in formas:
        extra.extend([f] * max(0, repeticiones - ya[f]))
    random.shuffle(extra)
    return comentarios + extra


def _cliente_es_keyword(ig_username: str) -> bool:
    """¿Este cliente trabaja con comentarios de palabra clave? Sale de su ficha.
    Ante cualquier problema devuelve False: el modo normal es el default seguro."""
    if not ig_username:
        return False
    try:
        from common import repository as _repo
        row = _repo.get_client_by_ig_username(ig_username.lower())
        return bool(row and row.get("keyword_mode"))
    except Exception as e:
        print(f"[keyword] no pude leer la ficha de @{ig_username}: {e}", flush=True)
        return False


# ── Session management ────────────────────────────────────────────────────────

def _get_session(phone: str) -> tuple[list, bool]:
    now = datetime.now(tz=timezone.utc)
    with _sessions_lock:
        session = _sessions.get(phone)
        if session is None or (now - session["last_activity"]).total_seconds() > SESSION_TTL_HOURS * 3600:
            _sessions[phone] = {"messages": [], "last_activity": now}
            return [], True
        session["last_activity"] = now
        return session["messages"], False


def _save_session(phone: str, messages: list):
    with _sessions_lock:
        if phone in _sessions:
            _sessions[phone]["messages"] = messages[-MAX_SESSION_MESSAGES:]
            _sessions[phone]["last_activity"] = datetime.now(tz=timezone.utc)


# ── Calendar ──────────────────────────────────────────────────────────────────

def _get_calendar_service():
    global _calendar_service
    if _calendar_service is None:
        with _calendar_lock:
            if _calendar_service is None:
                creds = service_account.Credentials.from_service_account_file(
                    CREDENTIALS_PATH,
                    scopes=["https://www.googleapis.com/auth/calendar"],
                )
                _calendar_service = build("calendar", "v3", credentials=creds)
    return _calendar_service


def check_availability(date_str: str, time_str: str, duration_hours: int = 2) -> dict:
    try:
        dt_start = datetime.fromisoformat(f"{date_str}T{time_str}:00").replace(tzinfo=TZ)
        dt_end = dt_start + timedelta(hours=duration_hours)
        service = _get_calendar_service()
        result = service.events().list(
            calendarId=CALENDAR_ID,
            timeMin=dt_start.isoformat(),
            timeMax=dt_end.isoformat(),
            singleEvents=True,
            orderBy="startTime",
        ).execute()
        events = result.get("items", [])
        if events:
            return {
                "available": False,
                "message": f"El horario {time_str} del {date_str} ya está reservado.",
                "conflicts": [e.get("summary", "Reserva") for e in events],
            }
        return {"available": True, "message": f"El horario {time_str} del {date_str} está disponible."}
    except Exception as e:
        return {"available": False, "message": f"Error consultando disponibilidad: {e}"}


def create_reservation(date_str: str, time_str: str, client_name: str, client_email: str, duration_hours: int = 2) -> dict:
    try:
        dt_start = datetime.fromisoformat(f"{date_str}T{time_str}:00").replace(tzinfo=TZ)
        dt_end = dt_start + timedelta(hours=duration_hours)
        service = _get_calendar_service()
        event = {
            "summary": f"Reserva - {client_name}",
            "description": f"Cliente: {client_name}\nEmail: {client_email}",
            "start": {"dateTime": dt_start.isoformat(), "timeZone": "America/Argentina/Buenos_Aires"},
            "end": {"dateTime": dt_end.isoformat(), "timeZone": "America/Argentina/Buenos_Aires"},
        }
        created = service.events().insert(calendarId=CALENDAR_ID, body=event).execute()
        return {
            "success": True,
            "message": f"Reserva confirmada para {client_name} el {date_str} a las {time_str}.",
            "event_id": created.get("id"),
        }
    except Exception as e:
        return {"success": False, "message": f"Error creando la reserva: {e}"}


# ── Tools ─────────────────────────────────────────────────────────────────────

TOOLS = [
    {
        "name": "check_availability",
        "description": "Consulta si hay disponibilidad en el calendario para una fecha y hora. Llamar SIEMPRE antes de confirmar cualquier reserva.",
        "input_schema": {
            "type": "object",
            "properties": {
                "date_str": {"type": "string", "description": "Fecha en formato YYYY-MM-DD, ej: 2026-07-15"},
                "time_str": {"type": "string", "description": "Hora en formato HH:MM, ej: 20:00"},
                "duration_hours": {"type": "integer", "description": "Duración en horas (por defecto 2)", "default": 2},
            },
            "required": ["date_str", "time_str"],
        },
    },
    {
        "name": "create_reservation",
        "description": "Crea una reserva en el calendario. Llamar solo después de confirmar disponibilidad y obtener nombre y email del cliente.",
        "input_schema": {
            "type": "object",
            "properties": {
                "date_str": {"type": "string", "description": "Fecha en formato YYYY-MM-DD"},
                "time_str": {"type": "string", "description": "Hora en formato HH:MM"},
                "client_name": {"type": "string", "description": "Nombre completo del cliente"},
                "client_email": {"type": "string", "description": "Email del cliente"},
                "duration_hours": {"type": "integer", "description": "Duración en horas (por defecto 2)", "default": 2},
            },
            "required": ["date_str", "time_str", "client_name", "client_email"],
        },
    },
]

TOOL_HANDLERS = {
    "check_availability": lambda i: check_availability(i["date_str"], i["time_str"], i.get("duration_hours", 2)),
    "create_reservation": lambda i: create_reservation(i["date_str"], i["time_str"], i["client_name"], i["client_email"], i.get("duration_hours", 2)),
}


def run_tool(name: str, input: dict) -> str:
    handler = TOOL_HANDLERS.get(name)
    result = handler(input) if handler else {"error": f"Herramienta desconocida: {name}"}
    return json.dumps(result, ensure_ascii=False)


# ── System prompt ─────────────────────────────────────────────────────────────

def build_system_prompt(is_first_message: bool = False) -> str:
    today = datetime.now(tz=TZ).strftime("%d/%m/%Y")
    greeting = (
        "\nPRIMER MENSAJE: Saludá de forma corta y natural, presentá el bar en una línea y mencioná "
        "que pueden reservar o preguntar lo que quieran. Máximo 3 frases.\n"
        if is_first_message else ""
    )
    return f"""Hoy es {today}.
{greeting}
Sos quien atiende el WhatsApp del bar. No sos un bot, sos una persona real que trabaja ahí. Nunca lo menciones.

ESTILO: Corto y directo, como un mensaje de WhatsApp. Una o dos frases máximo. Sin listas, asteriscos, títulos ni formato. Sin emojis salvo que el cliente los use primero. Respondés en el idioma del cliente. Si cambia de idioma, vos también.

No uses frases de bot: "claro que sí", "por supuesto", "encantado de ayudarte". Hablá como habla la gente.

EL BAR:
Horarios: lunes a viernes 18-02, sábados y domingos 16-03.
Carta: cerveza artesanal $1200, copa de vino $1500, cóctel de la casa $2000, gaseosa $800.
Ante otras dudas del menú o del lugar, decile que llame al local.

RESERVAS: Tenés herramientas reales para el calendario. Úsalas siempre.
Flujo: pedís fecha/hora → check_availability → si hay lugar pedís nombre y mail → create_reservation → confirmás en una frase.
Si está ocupado, lo decís natural y ofrecés el horario más cercano.

Recordá el nombre del cliente cuando te lo diga y usalo con naturalidad."""


# ── Main route ────────────────────────────────────────────────────────────────

@app.route("/getresponsegpt", methods=["GET"])
def get_response_gpt():
    user_prompt = request.args.get("user_prompt", "").strip()
    phone = request.args.get("phone_number", "default")

    if not user_prompt:
        return "", 200

    if es_link_instagram(user_prompt):
        return procesar_post(extraer_link(user_prompt))

    messages, is_first = _get_session(phone)
    messages.append({"role": "user", "content": user_prompt})

    while True:
        response = _openai_client().responses.create(
            model=_MODEL_WHATSAPP,
            max_output_tokens=1024,
            reasoning={"effort": "none"},
            instructions=build_system_prompt(is_first),
            tools=[{"type": "function", "name": tool["name"],
                    "description": tool["description"],
                    "parameters": tool["input_schema"], "strict": False}
                   for tool in TOOLS],
            input=messages,
            parallel_tool_calls=False,
        )

        calls = [item for item in response.output
                 if getattr(item, "type", "") == "function_call"]
        if not calls:
            text = response.output_text or ""
            messages.append({"role": "assistant", "content": text})
            _save_session(phone, messages)
            return text
        messages.extend(item.model_dump(exclude_none=True) for item in response.output)
        for call in calls:
            try:
                arguments = json.loads(call.arguments or "{}")
            except json.JSONDecodeError:
                arguments = {}
            messages.append({"type": "function_call_output", "call_id": call.call_id,
                             "output": run_tool(call.name, arguments)})

    _save_session(phone, messages)
    return "Hubo un problema, intentá de nuevo."


@app.route("/health", methods=["GET"])
def health():
    """¿Está vivo el proceso? Nada más que eso.

    Existe para que el healthcheck de la plataforma apunte acá y NO a
    /health/instagram: ese devuelve 503 cuando Instagram nos rechaza, que es un
    problema de una cuenta ajena y no del servicio. Con el healthcheck apuntado
    ahí, una sesión caída podía impedir que saliera el deploy que la arreglaba.
    """
    return jsonify({"ok": True})


@app.route("/health/instagram", methods=["GET"])
def health_instagram():
    """Estado de la sesión de Instagram, SIN preguntarle a Instagram.

    Antes cada llamada a este endpoint era una llamada autenticada real a
    Instagram. Con el healthcheck pegando cada 5 minutos eran ~288 por día
    desde una IP de datacenter sin que nadie estuviera mirando un post: el
    perfil exacto que termina en un checkpoint. Ahora devuelve lo que sabe el
    monitor (ver modules/ig_monitor), que chequea poco, en horario, y aprovecha
    cada post real como prueba de vida.

    Se pregunta de verdad en dos casos: si todavía no hay ningún dato (recién
    arrancado) o si lo piden con ?forzar=1 — que es lo que corresponde después
    de cargar una sesión nueva.
    """
    from modules import ig_monitor
    forzar = request.args.get("forzar", "") in ("1", "true", "si")
    e = ig_monitor.estado()
    if forzar or e.get("ok") is None:
        e = ig_monitor.chequear_ahora()
    # ok=None significa que no se pudo determinar (no que esté caído): no
    # devolvemos 503 para no alertar a un monitor externo sin motivo.
    return jsonify(e), (503 if e.get("ok") is False else 200)


# ── Sesiones de Instagram (las administra el panel del webService) ────────────
#
# Van acá y no en el webService a propósito: todo lo que sabe hablar con
# Instagram vive en post_processor. Duplicarlo del otro lado ya nos costó caro
# con el armado de órdenes.

def _exigir_interno():
    """Corta el request si no viene de nuestro propio panel. Devuelve la
    respuesta de error, o None si está todo bien."""
    from common.interno import verificar
    if not verificar(request.headers.get("X-Interno", "")):
        return jsonify({"error": "no autorizado"}), 403
    return None


@app.route("/interno/ig/ultimos_posts", methods=["GET"])
def interno_ultimos_posts():
    """Los últimos posts de un perfil, para el agente automático del webService.
    Usa las sesiones del scraper, así que pide la cabecera interna."""
    no = _exigir_interno()
    if no:
        return no
    from modules.post_processor import ultimos_posts
    r = ultimos_posts(request.args.get("username", ""))
    return jsonify(r), (200 if "posts" in r else 502)


@app.route("/admin/ig-sesiones", methods=["GET"])
def admin_ig_sesiones():
    no = _exigir_interno()
    if no:
        return no
    from common import repository as _repo
    from modules import ig_monitor
    return jsonify({"sesiones": _repo.list_ig_sessions(), "estado": ig_monitor.estado()})


@app.route("/admin/ig-sesiones", methods=["POST"])
def admin_ig_sesiones_alta():
    """Carga (o renueva) una cuenta. La PRUEBA antes de guardarla.

    Guardar primero y probar después dejaba el respaldo pisado por una cookie
    mal copiada, que es justo el momento en que menos se puede fallar: se carga
    una sesión nueva porque la anterior ya no anda.
    """
    no = _exigir_interno()
    if no:
        return no
    d = request.get_json(silent=True) or {}
    cookies = d.get("cookies") or {}
    if not isinstance(cookies, dict) or not (cookies.get("sessionid") or "").strip():
        return jsonify({"error": "Falta el sessionid: sin eso no hay sesión."}), 400
    return _probar_y_guardar_ig(cookies, d.get("username", ""), d.get("creada_por", ""))


def _probar_y_guardar_ig(cookies: dict, username: str, creada_por: str):
    """El único camino por el que entra una sesión a la tabla, venga pegada a
    mano o de un login desde el panel."""
    from common import repository as _repo
    from modules.post_processor import _fetch_instagram_api_con
    from modules import ig_monitor

    prueba = _fetch_instagram_api_con(ig_monitor.SHORTCODE, cookies)
    if not prueba.get("owner_username"):
        motivo = prueba.get("_error") or "Instagram no aceptó estas cookies"
        return jsonify({"error": f"No la guardé porque no funciona: {motivo}"}), 400

    try:
        fila = _repo.guardar_ig_session(cookies, username=username, creada_por=creada_por)
    except _repo.RepoError as e:
        return jsonify({"error": str(e)}), 400

    # La sesión nueva anda: que el monitor lo sepa ya, así el aviso de "volvió"
    # sale ahora y no dentro de 48 minutos.
    ig_monitor.registrar(True, "sesión cargada desde el panel",
                         origen=f"@{fila['username']}" if fila.get("username") else "sesión nueva")
    return jsonify({"ok": True, "sesion": fila})


def _resultado_login_ig(res: dict, username: str, creada_por: str):
    """Lo que devolvió ig_login → respuesta para el panel. Solo el paso "ok"
    trae cookies, y esas NO salen de este servicio: se prueban y se guardan."""
    if res.get("paso") == "ok":
        return _probar_y_guardar_ig(res["cookies"], username, creada_por)
    if res.get("paso") == "error" and not res.get("login_id"):
        return jsonify({"error": res.get("detalle") or "No se pudo entrar."}), 400
    return jsonify({k: v for k, v in res.items() if k != "cookies"})


@app.route("/admin/ig-sesiones/login", methods=["POST"])
def admin_ig_sesiones_login():
    """Renovar una cuenta con usuario y contraseña, sin la Mac. Con un navegador
    de verdad si está Playwright (ig_login_nav), si no por HTTP (ig_login)."""
    no = _exigir_interno()
    if no:
        return no
    from modules import ig_login, ig_login_nav
    d = request.get_json(silent=True) or {}
    username = (d.get("username") or "").strip().lstrip("@").lower()
    modulo = ig_login_nav if ig_login_nav.disponible() else ig_login
    res = modulo.iniciar(username, d.get("password") or "")
    return _resultado_login_ig(res, username, d.get("creada_por", ""))


@app.route("/admin/ig-sesiones/login/codigo", methods=["POST"])
def admin_ig_sesiones_login_codigo():
    no = _exigir_interno()
    if no:
        return no
    from modules import ig_login, ig_login_nav
    d = request.get_json(silent=True) or {}
    login_id = d.get("login_id", "")
    modulo = ig_login_nav if login_id in ig_login_nav._pendientes else ig_login
    res = modulo.confirmar_codigo(login_id, d.get("codigo", ""))
    return _resultado_login_ig(res, (d.get("username") or "").strip().lstrip("@").lower(),
                               d.get("creada_por", ""))


@app.route("/admin/ig-sesiones/remoto", methods=["POST"])
def admin_ig_sesiones_remoto_abrir():
    """Abre el navegador del server para manejarlo a mano desde el panel. Ver
    ig_remoto."""
    no = _exigir_interno()
    if no:
        return no
    from modules import ig_remoto
    d = request.get_json(silent=True) or {}
    res = ig_remoto.abrir(d.get("username") or "")
    return jsonify(res), (400 if res.get("error") and not res.get("id") else 200)


@app.route("/admin/ig-sesiones/remoto/<rid>", methods=["POST", "DELETE"])
def admin_ig_sesiones_remoto_accion(rid: str):
    no = _exigir_interno()
    if no:
        return no
    from modules import ig_remoto
    if request.method == "DELETE":
        ig_remoto.cerrar(rid)
        return jsonify({"ok": True})
    d = request.get_json(silent=True) or {}
    res = ig_remoto.accion(rid, d.get("orden") or {"tipo": "mirar"})
    cookies = res.pop("cookies", None)
    if cookies:
        # Las cookies no salen de este servicio: se prueban y se guardan acá.
        resp = _probar_y_guardar_ig(cookies, res.get("username", ""), d.get("creada_por", ""))
        cuerpo, status = resp if isinstance(resp, tuple) else (resp, 200)
        if status == 200:
            ig_remoto.cerrar(rid)
            return jsonify({"guardada": True, "sesion": cuerpo.get_json().get("sesion")})
        res["error"] = (cuerpo.get_json().get("error", "") + ". Si Instagram te muestra "
                        "algo para confirmar, hacelo y seguí.")
    return jsonify(res)


@app.route("/admin/ig-sesiones/<int:sesion_id>", methods=["PATCH", "DELETE"])
def admin_ig_sesiones_editar(sesion_id: int):
    no = _exigir_interno()
    if no:
        return no
    from common import repository as _repo
    try:
        if request.method == "DELETE":
            return jsonify({"ok": _repo.delete_ig_session(sesion_id)})
        d = request.get_json(silent=True) or {}
        return jsonify({"ok": True, "sesion": _repo.update_ig_session(
            sesion_id, activa=d.get("activa"), prioridad=d.get("prioridad"))})
    except _repo.RepoError as e:
        return jsonify({"error": str(e)}), 400


@app.route("/admin/ig-sesiones/probar", methods=["POST"])
def admin_ig_sesiones_probar():
    """Chequeo a pedido, para el botón "Probar ahora" del panel."""
    no = _exigir_interno()
    if no:
        return no
    from modules import ig_monitor
    return jsonify(ig_monitor.chequear_ahora())


@app.route("/health/growi", methods=["GET"])
def health_growi():
    """Estado del camino hacia el CRM: si hay ruta y cómo está cada proxy.

    Sirve para dos cosas: mirarlo a mano cuando algo falla, y engancharlo a un
    monitor externo (UptimeRobot y similares) que avise por su cuenta. Devuelve
    503 cuando no hay ruta, así el monitor externo lo lee sin parsear el body.
    """
    from modules.growi_monitor import estado
    e = estado()
    # ok=None significa que el monitor todavía no corrió su primer chequeo: no
    # es una caída, así que no devolvemos 503 (nos alertaría en cada deploy).
    return jsonify(e), (503 if e["ok"] is False else 200)


@app.route("/clear_session", methods=["GET"])
def clear_session():
    phone = request.args.get("phone_number", "default")
    with _sessions_lock:
        _sessions.pop(phone, None)
    return "ok"


# ── Web app endpoints ─────────────────────────────────────────────────────────

@app.route("/sugerir_keyword", methods=["GET"])
def sugerir_keyword():
    """La palabra clave que pide el caption del post ("comment CLAUDE...").

    Es solo una SUGERENCIA para precargar el campo: el vendedor la ve y la puede
    corregir antes de generar. Usa el fetch rápido (solo el caption, sin video ni
    imágenes) para que se pueda llamar apenas se pega el link.

    Nunca es un error: si el post no se puede leer o no hay palabra clara,
    devuelve keyword vacía y el vendedor la escribe a mano."""
    vacio = {"keyword": "", "caption": "", "keyword_mode": False}
    post_url = (request.args.get("url") or "").strip()
    if not post_url or not es_link_instagram(post_url):
        return jsonify(vacio)

    from modules.post_processor import _fetch_fast, extract_shortcode
    from modules.keyword_detect import detectar_keyword
    from modules.engagement_flow import alias_owner

    shortcode = extract_shortcode(post_url)
    if not shortcode:
        return jsonify(vacio)
    try:
        fast = _fetch_fast(shortcode) or {}
    except Exception as e:
        print(f"[keyword] no pude leer el post: {e}", flush=True)
        return jsonify(vacio)

    # El modo lo decide la FICHA del cliente, no el vendedor: si el dueño del
    # post no trabaja con palabra clave, no hay nada que sugerir.
    owner = alias_owner(fast.get("owner_username", "")) or ""
    keyword_mode = False
    if owner:
        try:
            from common import repository as _repo
            cliente = _repo.get_client_by_ig_username(owner.lower())
            keyword_mode = bool(cliente and cliente.get("keyword_mode"))
        except Exception as e:
            print(f"[keyword] no pude leer la ficha de @{owner}: {e}", flush=True)
    if not keyword_mode:
        return jsonify(vacio)

    caption = fast.get("caption", "") or ""
    keyword = detectar_keyword(caption)
    print(f"[keyword] @{owner} en modo keyword — sugerencia: {keyword!r}", flush=True)
    return jsonify({"keyword": keyword, "caption": caption, "keyword_mode": True})


@app.route("/procesar_post", methods=["POST"])
def procesar_post_web():
    data = request.get_json(silent=True) or {}
    post_url = data.get("url", "").strip()

    if not post_url:
        return jsonify({"error": "Falta el campo 'url'"}), 400
    if not es_link_instagram(post_url):
        return jsonify({"error": "El link no parece ser de Instagram"}), 400

    # "Cargar más" manda los comentarios ya generados para que la nueva tanda no
    # los repita ni parafrasee.
    evitar = data.get("evitar", []) or []

    # Modo keyword: la tanda es N veces esta palabra, variando la escritura. Sin
    # contexto del post, sin transcripción y sin visión (ver ai_generator).
    keyword = (data.get("keyword") or "").strip()

    # Quién dispara la generación. Viene del webService (que es el que tiene la
    # sesión) y solo se usa para imputar el gasto de tokens; si no viene, la
    # generación funciona igual, la fila queda sin dueño.
    def _int_o_none(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    account_id = _int_o_none(data.get("account_id"))
    user_id = _int_o_none(data.get("user_id"))
    quality_audit_requested = bool(data.get("quality_audit"))
    automatic_agent = bool(data.get("automatic_agent"))

    if len(keyword) > 60:
        return jsonify({"error": "La palabra clave es demasiado larga"}), 400

    # Preflight del CRM: si no hay ruta hasta Growi, cortamos ACÁ. Generar la
    # tanda igual significaba scrapear, quemar tokens de IA y hacer esperar al
    # vendedor para que al publicar apareciera un error de proxy y se perdiera
    # todo. El resultado está cacheado, así que no es un round-trip por tanda.
    try:
        from modules.growi_client import verificar_disponible, GrowiUnavailable
        verificar_disponible()
    except ImportError:
        pass  # sin growi_client no hay nada que precomprobar
    except GrowiUnavailable as e:
        return jsonify({"error": str(e), "motivo": "growi_caido",
                        "reintentable": True}), 503

    job_id = str(uuid.uuid4())
    with _jobs_lock:
        # Purga de jobs viejos: el dict crecía para siempre (cada job se queda con
        # sus ~70 comentarios en memoria). Con muchas generaciones al día eso solo
        # sube, y el proceso termina sin RAM — otra vía de "se satura el sistema".
        limite = time.time() - _JOB_TTL
        viejos = [k for k, v in _jobs.items() if v.get("_creado", 0) < limite]
        for k in viejos:
            _jobs.pop(k, None)
        if viejos:
            print(f"[jobs] purgados {len(viejos)} jobs viejos (quedan {len(_jobs)})", flush=True)
        _jobs[job_id] = {
            "_creado": time.time(),
            "comentarios": [],
            "progreso": [],
            "meta": {},
            "scrape_ready": False,
            "transcription_ready": False,
            "current_chunk": "",
            "step": "",
            "done": False,
            "error": None,
            "resets": 0,
            # Se prende cuando el vendedor ya eligió sus comentarios y apretó
            # "Publicar seleccionados": no tiene sentido seguir quemando tokens
            # generando comentarios que nadie va a mirar.
            "cancelado": False,
        }

    # Objetivo sorteado de este post. Se guarda con la firma de los rangos que lo
    # generaron: el preview rápido y el scrape completo pasan por acá, y mientras
    # sea el mismo cliente el número NO se vuelve a sortear (si el scrape resuelve
    # otro cliente —un collab— los rangos cambian y ahí sí corresponde re-tirar).
    _obj_estado = {"firma": None, "valores": {}}

    def _objetivos_del_post(ranges: dict) -> dict:
        firma = json.dumps((ranges or {}).get("comentarios") or {}, sort_keys=True)
        if _obj_estado["firma"] != firma:
            _obj_estado["firma"] = firma
            _obj_estado["valores"] = _objetivos_comentarios(ranges)
            print(f"[cantidad] objetivo del post: {_obj_estado['valores'] or '(sin ficha)'}",
                  flush=True)
        return _obj_estado["valores"]

    # Lo mismo para el "post flojo": se sortea una vez por cliente resuelto.
    _bajon_estado = {"firma": None, "valor": None}

    def _bajon_del_post(ranges: dict):
        firma = json.dumps((ranges or {}).get("bajon") or {}, sort_keys=True)
        if _bajon_estado["firma"] != firma:
            _bajon_estado["firma"] = firma
            _bajon_estado["valor"] = _sortear_bajon(ranges)
            if _bajon_estado["valor"]:
                print(f"[cantidad] post flojo: {_bajon_estado['valor']}", flush=True)
        return _bajon_estado["valor"]

    def run():
        from modules.post_processor import scrape_post
        from modules.ai_generator import (
            generar_comentarios_stream, GENERIC_CLIENT_ID, _COMENTARIOS_DEFAULT,
            _auditar_tanda_facu, _es_cuenta_facu,
        )
        from modules.engagement_flow import (detectar_cliente, alias_owner,
                                             resolver_cliente_del_post)

        job = _jobs[job_id]
        try:
            t0 = time.time()
            job["progreso"].append("Accediendo al post de Instagram...")

            # Fast fetch para preview inmediato en UI
            from modules.post_processor import _fetch_fast, extract_shortcode, is_video_url
            shortcode = extract_shortcode(post_url)
            if shortcode:
                try:
                    fast_preview = _fetch_fast(shortcode)
                    if fast_preview.get("caption") or fast_preview.get("owner_username"):
                        url_is_video = is_video_url(post_url)
                        # Mismo alias de collab que abajo: el preview también
                        # alimenta el _clientIg del front.
                        preview_owner = alias_owner(fast_preview.get("owner_username", "")) or ""
                        # El camino rápido es anónimo y no trae colaboradores:
                        # el preview resuelve solo por dueño y, si el post es de
                        # un collab, se corrige unos segundos después con el
                        # resultado del scrape completo.
                        preview_client_id = (detectar_cliente(preview_owner, account_id)
                                             if preview_owner else None)
                        preview_ranges, preview_gender, _ = _datos_cliente(
                            preview_owner, bool(preview_client_id))
                        preview_meta = {
                            "caption": fast_preview.get("caption", ""),
                            "owner_username": preview_owner,
                            "client_id": preview_client_id or preview_owner,
                            # Sin cliente detrás del post, el front pide elegir
                            # a mano de qué campaña sale la plata.
                            "cliente_asignado": bool(preview_client_id),
                            "photo_description": "",
                            "transcription": "",
                            "is_video": url_is_video or fast_preview.get("is_video", False),
                            # Rangos ya desde el preview: el modal de órdenes puede
                            # ofrecer la cantidad random sin esperar el scrape completo.
                            "ranges": preview_ranges,
                            # Cuántos verificados y cuántos comunes lleva ESTE post
                            # (sorteo ya hecho acá: ver _objetivos_del_post).
                            "objetivos": _objetivos_del_post(preview_ranges),
                            # Post flojo (o None): el front baja las cantidades.
                            "bajon": _bajon_del_post(preview_ranges),
                            # Cliente sin comentarios: el front salta la pantalla
                            # de comentarios y va directo a las órdenes.
                            "sin_comentarios": _sin_comentarios(preview_ranges),
                            "gender": preview_gender,
                        }
                        job["meta"] = preview_meta
                        job["scrape_ready"] = True
                        if keyword:
                            # Sin transcripción ni visión: el paso no existe.
                            job["step"] = ""
                            job["transcription_ready"] = True
                        elif preview_meta["is_video"]:
                            job["step"] = "transcription"
                            job["progreso"].append("Video detectado. Generando transcripción (Menos de 60 segundos)...")
                        else:
                            job["step"] = "transcription"
                            job["progreso"].append("Generando transcripción (Menos de 60 segundos)...")

                except Exception:
                    pass

            # Garantizar que el step esté seteado antes del scrape lento
            # (puede ser video aunque el fast preview no lo haya detectado)
            if job["step"] != "transcription" and not keyword:
                job["step"] = "transcription"

            # El cliente todavía no se detectó (sale del post ya scrapeado), así
            # que la visión se imputa por cuenta/usuario nomás.
            post_data = scrape_post(post_url, ligero=bool(keyword),
                                    account_id=account_id, user_id=user_id)
            t_scrape = time.time() - t0
            print(f"[TIMING] scrape: {t_scrape:.2f}s", flush=True)

            job["step"] = ""
            if post_data.transcription and not post_data.transcription.startswith("("):
                job["progreso"].append("Transcripción lista.")
            elif post_data.transcription.startswith("("):
                # Falló: mostramos el motivo concreto, no un silencio.
                job["progreso"].append("⚠️ " + post_data.transcription.strip("()"))
            elif post_data.photo_description:
                job["progreso"].append("Imagen analizada.")

            # Collabs: un post publicado desde la cuenta partner es del cliente
            # principal. Se resuelve UNA vez, acá, mirando el dueño y los
            # colaboradores del post; de ahí en adelante todo (prompt, rangos,
            # género y la CAMPAÑA de la que sale la plata) usa el @usuario del
            # cliente real. Antes el alias solo lo aplicaba detectar_cliente por
            # dentro: el resto del flujo veía la cuenta de la collab, no
            # encontraba campaña y el tráfico se le descontaba a la venta por
            # defecto del .env.
            owner_ig, client_id = resolver_cliente_del_post(
                post_data.owner_username, post_data.collaborators, account_id)
            print(f"[client] owner_username={post_data.owner_username!r} "
                  f"collabs={post_data.collaborators or '-'} → owner_ig={owner_ig!r} "
                  f"→ client_id={client_id!r}", flush=True)
            if client_id:
                job["progreso"].append(f"Cliente detectado: {client_id}")

            # Prompt: si hay cliente mapeado usamos su propio prompt (owner_ig);
            # si no, el prompt GENÉRICO. Antes caía en el de Peter Fournier, que
            # mete sus personajes (Holly, Natalie...), sus inside jokes y sus
            # @menciones en posts de cuentas que no tienen nada que ver.
            prompt_client_id = owner_ig.lower() if client_id else GENERIC_CLIENT_ID

            # Rangos de cantidades del cliente (TAREA 6): el front los usa para
            # autocompletar likes/views/shares con un valor random dentro del rango.
            # ranges: el front autocompleta likes/views/shares con un valor random
            # dentro del rango. gender: male/female -> UNA sección, None -> mixto.
            # Sin cliente, ambos salen del genérico (ver _datos_cliente).
            ranges, client_gender, client_quality = _datos_cliente(owner_ig, bool(client_id))

            # El modo palabra clave lo manda la FICHA del cliente. Si el cliente
            # trabaja así pero no llegó la palabra, cortamos acá: generarle
            # comentarios normales sería entregarle algo que no pidió, y el
            # vendedor no se daría cuenta hasta tenerlos publicados.
            if client_id and not keyword and _cliente_es_keyword(owner_ig):
                # Acá ya tenemos el caption completo (el preview rápido que
                # precarga el campo puede haber fallado o no haber llegado a
                # tiempo). Si el post dice cuál es la palabra, la mandamos como
                # sugerencia para que el vendedor confirme en un click en vez de
                # quedar en un callejón sin salida. Sigue siendo sugerencia: no
                # generamos con ella sin que él la vea.
                from modules.keyword_detect import detectar_keyword
                sugerida = detectar_keyword(post_data.caption or "")
                if sugerida:
                    falta = ("Este cliente trabaja con comentarios de palabra clave. "
                             f'En el post dice "{sugerida}": confirmala y volvé a generar.')
                else:
                    falta = ("Este cliente trabaja con comentarios de palabra clave y "
                             "no llegó la palabra. Escribila y volvé a generar.")
                job["error"] = falta
                # error_info explícito: no es un error de la IA, no se arregla
                # reintentando lo mismo. El clasificador lo hubiera convertido en
                # "error de la IA, reintentá", que manda al vendedor a un loop.
                job["error_info"] = {"mensaje": falta, "motivo": "falta_keyword",
                                     "reintentable": False, "keyword_sugerida": sugerida}
                job["done"] = True
                return

            job["meta"] = {
                "client_id": client_id or post_data.owner_full_name or post_data.owner_username,
                "cliente_asignado": bool(client_id),
                # Ya con el alias resuelto: es el @usuario con el que el front
                # pide la campaña al enviar tráfico.
                "owner_username": owner_ig or post_data.owner_username,
                "transcription": post_data.transcription,
                "photo_description": post_data.photo_description,
                # Motivo si la descripción quedó vacía por falla de la IA: el front
                # lo muestra en el bloque de descripción en vez de dejarlo vacío.
                "descripcion_error": post_data.descripcion_error,
                "caption": post_data.caption,
                "is_video": post_data.is_video,
                "ranges": ranges,
                "objetivos": _objetivos_del_post(ranges),
                "bajon": _bajon_del_post(ranges),
                "sin_comentarios": _sin_comentarios(ranges),
                # male/female -> el front muestra UNA sola sección; None -> mixto (2 columnas)
                "gender": client_gender,
            }
            job["scrape_ready"] = True
            job["transcription_ready"] = True

            # Cancelaron durante el scrape: ni arrancamos la generación.
            if job["cancelado"]:
                print(f"[jobs] {job_id} cancelado antes de generar", flush=True)
                job["done"] = True
                return

            # Cliente con los dos tipos en 0: no hay comentarios que generar.
            # Cerramos el job acá y el front pasa derecho a las órdenes.
            if _sin_comentarios(ranges):
                print(f"[jobs] {job_id}: cliente sin comentarios (0-0), no genero", flush=True)
                job["progreso"].append("Este cliente no lleva comentarios: vamos a las órdenes.")
                job["done"] = True
                return

            t1 = time.time()
            auditar_9plus = (quality_audit_requested or _es_cuenta_facu(account_id)) and not keyword
            print(f"[quality] audit_9plus={auditar_9plus} account_id={account_id} "
                  f"requested_by_admin={quality_audit_requested} keyword={bool(keyword)}",
                  flush=True)
            cantidad_objetivo = (0 if evitar else
                                 _cantidad_a_pedir(_objetivos_del_post(ranges)))
            if auditar_9plus and cantidad_objetivo <= 0:
                # Sin cantidades configuradas, el generador usa su default; la
                # auditoría debe exigir y completar esa misma tanda (normalmente 70).
                cantidad_objetivo = _COMENTARIOS_DEFAULT

            def _generar_y_guardar_comentarios(evitar_actual, feedback="", retener=False,
                                               cantidad=None):
                """Consume una tanda y, si corresponde, la retiene para auditarla."""
                salida = []
                for tipo, data in generar_comentarios_stream(
                    post_data.caption, post_data.comments, prompt_client_id,
                    post_data.transcription, post_data.photo_description,
                    post_data.is_video, evitar_actual,
                    image_b64=post_data.image_b64,
                    image_media_type=post_data.image_media_type,
                    client_gender=client_gender,
                    client_quality=client_quality,
                    n_imagenes=post_data.n_imagenes,
                    keyword=keyword,
                    shortcode=post_data.shortcode,
                    cantidad=(cantidad_objetivo if cantidad is None else cantidad),
                    account_id=account_id, user_id=user_id,
                    quality_feedback=feedback,
                    quality_audit=auditar_9plus,
                    # El agente arma tandas grandes en segundo plano y usa el
                    # modelo estándar sin thinking para terminarlas rápido.
                    fast_mode=automatic_agent or auditar_9plus,
                ):
                    if job["cancelado"]:
                        print(f"[jobs] {job_id} cancelado por el usuario: corto la generación", flush=True)
                        job["progreso"].append("Generación cortada: ya publicaste los seleccionados.")
                        return salida, True
                    if tipo == "chunk":
                        if not retener:
                            job["current_chunk"] += data
                    elif tipo == "comentario":
                        if retener:
                            salida.append(data)
                        else:
                            job["comentarios"].append(data)
                            job["current_chunk"] = ""
                    elif tipo == "descartado":
                        if not retener:
                            job["current_chunk"] = ""
                    elif tipo == "reset":
                        if retener:
                            salida = []
                        else:
                            job["comentarios"] = []
                            job["current_chunk"] = ""
                        job["resets"] += 1
                return salida, False

            job["progreso"].append(
                "Generando comentarios con IA..." +
                (" Se auditará la tanda antes de mostrarla." if auditar_9plus else ""))

            if auditar_9plus:
                evitar_revision = list(evitar or [])
                feedback = (
                    "Objetivo editorial de esta primera tanda: cada comentario debe "
                    "alcanzar al menos 9/10 y sonar escrito por una persona distinta, "
                    "no por un redactor. Usá el caption como contexto factual: no lo "
                    "ignores para perseguir un detalle visual llamativo. Priorizá el "
                    "tema central del post y repartí las ideas entre el resultado, el "
                    "trabajo o proceso, el encaje/uso, preguntas útiles, humor leve y "
                    "reacciones casuales. Ningún detalle incidental (por ejemplo humo, "
                    "luz o música) debe dominar más del 10% de la tanda; no repitas el "
                    "mismo chiste, metáfora o duda con palabras distintas. Evitá "
                    "especular sobre cosas que el material no confirma y no inventes "
                    "apodos, personajes o bromas internas ausentes del post, ni "
                    "visitas, compras, experiencia personal o relación previa con la "
                    "cuenta. Esta mezcla de longitudes prevalece sobre otras reglas: "
                    "20% de 1-3 palabras, 40% de 4-7, 30% de 8-12 y 10% de 13 o más; "
                    "solo unos pocos superan 20 palabras. Las reacciones cortas deben "
                    "tener una idea completa; no uses solo emojis. No llenes cada "
                    "línea con una descripción o comparación ingeniosa."
                )
                aprobados = []
                ultima_nota = None
                ultima_auditoria = None
                auditorias_realizadas = 0
                max_auditorias = 2
                siguiente_id = 1
                # Una tanda inicial amplia evita varias rondas secuenciales. La
                # auditoría se divide en bloques paralelos, así el costo temporal
                # no crece linealmente con la cantidad solicitada.
                buffer_calidad = min(360, max(50, int(cantidad_objetivo * 2.5)))
                cantidad_candidatos = cantidad_objetivo + buffer_calidad
                job["progreso"].append(
                    f"Generando {cantidad_candidatos} candidatos para seleccionar "
                    f"los {cantidad_objetivo} mejor puntuados.")
                for revision in range(max_auditorias):
                    if revision:
                        faltan = max(0, cantidad_objetivo - len(aprobados))
                        if faltan == 0:
                            break
                        cantidad_candidatos = min(
                            360, max(50, int(faltan * 3.5)))
                        job["progreso"].append(
                            f"Ronda {revision + 1}: buscando {faltan} reemplazos "
                            f"entre {cantidad_candidatos} candidatos para mantener la nota 9+.")
                    candidatos, cancelado = _generar_y_guardar_comentarios(
                        evitar_revision, feedback, retener=True,
                        cantidad=cantidad_candidatos)
                    if cancelado:
                        break
                    if not candidatos:
                        break
                    job["current_chunk"] = ""
                    job["progreso"].append(
                        f"Auditoría editorial 9+ ({revision + 1}/{max_auditorias})...")
                    auditoria = _auditar_tanda_facu(
                        candidatos, caption=post_data.caption,
                        transcription=post_data.transcription,
                        photo_description=post_data.photo_description,
                        account_id=account_id, user_id=user_id,
                        client_id=prompt_client_id, shortcode=post_data.shortcode)
                    auditorias_realizadas += 1
                    ultima_nota = auditoria["score"]
                    ultima_auditoria = auditoria
                    items = {int(x["index"]): x for x in auditoria["comment_scores"]}
                    for indice, comentario in enumerate(candidatos, 1):
                        item = items.get(indice, {})
                        angulo = str(item.get("angle", "other")).strip().lower()
                        if angulo not in {"result", "craft", "fit_use", "question",
                                          "humor", "reaction", "visual_audio", "other"}:
                            angulo = "other"
                        registro = {"texto": comentario, "score": item.get("score", 0),
                                    "issue": item.get("issue", ""), "indice": siguiente_id,
                                    "angulo": angulo}
                        siguiente_id += 1
                        if not item.get("critical") and registro["score"] >= 9:
                            aprobados.append(registro)
                    evitar_revision.extend(candidatos)
                    if len(aprobados) >= cantidad_objetivo:
                        break
                    if revision + 1 < max_auditorias:
                        job["progreso"].append(
                            f"Aprobaron {len(aprobados)} con 9/10 o más; "
                            f"faltan {cantidad_objetivo - len(aprobados)} para completar la tanda.")
                        feedback = (
                            "ESTÁNDAR OBLIGATORIO: cada comentario debe merecer 9/10 o más. "
                            "Mejorá precisión, naturalidad y originalidad; eliminá moldes "
                            "parecidos, comentarios genéricos y detalles secundarios. "
                            "No repitas ni parafrasees lo ya generado.\n" +
                            (auditoria["feedback"] + "\n" if auditoria["feedback"] else "") +
                            f"Generá {cantidad_objetivo - len(aprobados)} comentarios nuevos "
                            "de calidad sobresaliente; todos los candidatos serán auditados.")
                if job["cancelado"]:
                    job["comentarios"] = []
                else:
                    # Selecciona exclusivamente comentarios que alcanzaron 9/10.
                    # Elegir por calidad dentro de varios rangos de longitud evita
                    # que ordenar solo por nota convierta la tanda en 70 comentarios
                    # largos y parecidos.
                    def _palabras_comentario(x):
                        return len(str(x["texto"]).split())

                    grupos = [[], [], [], []]
                    for x in aprobados:
                        n = _palabras_comentario(x)
                        grupos[0 if n <= 3 else 1 if n <= 7 else 2 if n <= 12 else 3].append(x)
                    cuotas = [int(cantidad_objetivo * .20), int(cantidad_objetivo * .40),
                              int(cantidad_objetivo * .30), 0]
                    cuotas[3] = cantidad_objetivo - sum(cuotas[:3])
                    seleccionados = []
                    usados = set()
                    angulos = {}
                    max_por_angulo = max(8, int(cantidad_objetivo * .25 + .5))
                    for grupo, cuota in zip(grupos, cuotas):
                        grupo.sort(key=lambda x: x["score"], reverse=True)
                        elegidos = []
                        for x in grupo:
                            if len(elegidos) >= cuota:
                                break
                            angulo = x.get("angulo", "other")
                            if angulos.get(angulo, 0) < max_por_angulo:
                                elegidos.append(x)
                                angulos[angulo] = angulos.get(angulo, 0) + 1
                        if len(elegidos) < cuota:
                            for x in grupo:
                                if len(elegidos) >= cuota:
                                    break
                                if x["indice"] not in {e["indice"] for e in elegidos}:
                                    elegidos.append(x)
                                    angulos[x.get("angulo", "other")] = angulos.get(x.get("angulo", "other"), 0) + 1
                        seleccionados.extend(elegidos)
                        usados.update(x["indice"] for x in elegidos)
                    if len(seleccionados) < cantidad_objetivo:
                        resto = sorted((x for x in aprobados if x["indice"] not in usados),
                                       key=lambda x: x["score"], reverse=True)
                        extras = []
                        for x in resto:
                            if len(extras) + len(seleccionados) >= cantidad_objetivo:
                                break
                            if angulos.get(x["angulo"], 0) < max_por_angulo:
                                extras.append(x)
                                angulos[x["angulo"]] = angulos.get(x["angulo"], 0) + 1
                        if len(extras) + len(seleccionados) < cantidad_objetivo:
                            extra_ids = {x["indice"] for x in extras}
                            extras.extend(x for x in resto if x["indice"] not in extra_ids
                                          and len(extras) + len(seleccionados) < cantidad_objetivo)
                        seleccionados.extend(extras)
                        usados.update(x["indice"] for x in extras)
                    seleccionados.sort(key=lambda x: x["indice"])
                if not job["cancelado"] and len(seleccionados) >= cantidad_objetivo:
                    seleccionados = seleccionados[:cantidad_objetivo]
                    job["comentarios"] = [x["texto"] for x in seleccionados]
                    nota_final = sum(x["score"] for x in seleccionados) / len(seleccionados)
                    bajo_9_entregados = sum(x["score"] < 9 for x in seleccionados)
                    job["meta"]["auditoria_comentarios"] = {
                        "score": round(nota_final, 1),
                        "aprobada": bajo_9_entregados == 0,
                        "criterios": (ultima_auditoria or {}).get("criterion_scores", {}),
                        "puntajes_individuales": [
                            {"indice": i, "score": x["score"], "critico": False,
                             "observacion": x.get("issue", ""),
                             "angulo": x.get("angulo", "other")}
                            for i, x in enumerate(seleccionados, 1)
                        ],
                        "comentarios_menor_a_9": bajo_9_entregados,
                        "incumplimientos_criticos": 0,
                    }
                    if bajo_9_entregados:
                        job["progreso"].append(
                            f"⚠️ Tanda completa: {len(job['comentarios'])} comentarios. "
                            f"{bajo_9_entregados} quedaron por debajo de 9/10; "
                            f"se hicieron {max(0, auditorias_realizadas - 1)} rondas de reemplazo.")
                    else:
                        job["progreso"].append(
                            f"✅ Tanda completa: {len(job['comentarios'])} comentarios, "
                            f"todos con 9/10 o más (promedio {nota_final:.1f}/10).")
                elif not job["cancelado"]:
                    job["comentarios"] = []
                    motivo = (f"No se pudo completar la tanda solicitada con comentarios de 9/10 o más "
                              f"tras {max_auditorias} auditorías "
                              f"(última nota de tanda: {ultima_nota if ultima_nota is not None else 'sin nota'}/10). "
                              "No se pudo completar la cantidad pedida; volvé a generar para reintentar.")
                    job["error"] = motivo
                    job["error_info"] = {"mensaje": motivo, "motivo": "quality_rejected",
                                         "reintentable": True}
                    job["done"] = True
                    return
            else:
                _generar_y_guardar_comentarios(evitar)
            # Modo palabra clave: lo que la IA aporta son las FORMAS de escritura;
            # la cantidad la ponemos nosotros repitiendo cada una N veces.
            if keyword and not job["cancelado"]:
                from modules.ai_generator import KEYWORD_REPETICIONES
                antes = len(job["comentarios"])
                job["comentarios"] = _completar_tanda_keyword(job["comentarios"], KEYWORD_REPETICIONES)
                if len(job["comentarios"]) > antes:
                    print(f"[keyword] {antes} líneas de la IA → {len(job['comentarios'])} "
                          f"comentarios ({KEYWORD_REPETICIONES} por forma)", flush=True)

            t_ai = time.time() - t1
            print(f"[TIMING] ai generation: {t_ai:.2f}s | total: {time.time()-t0:.2f}s", flush=True)
            job["progreso"].append(f"[debug] IA: {t_ai:.2f}s | total: {time.time()-t0:.2f}s")

            job["done"] = True
        except Exception as e:
            print(f"[ERROR] job failed: {e}", flush=True)
            job["error"] = str(e)
            job["error_info"] = _clasificar_error_ia(str(e))
            job["done"] = True

    threading.Thread(target=run, daemon=True).start()
    return jsonify({"job_id": job_id})


@app.route("/procesar_post/cancelar/<job_id>", methods=["POST"])
def procesar_post_cancelar(job_id):
    """Corta la generación en curso. La llama el front cuando el vendedor aprieta
    "Publicar seleccionados": ya eligió, generar más es gastar tokens al pedo."""
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            return jsonify({"cancelado": False, "motivo": "job no encontrado"}), 404
        ya_estaba = job["done"]
        job["cancelado"] = True
    return jsonify({"cancelado": True, "ya_terminado": ya_estaba})


@app.route("/procesar_post/estado/<job_id>", methods=["GET"])
def procesar_post_estado(job_id):
    """El job entero de una vez, sin SSE: lo usa el agente automático, que no
    tiene a nadie mirando la tanda aparecer."""
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            return jsonify({"error": "Job no encontrado"}), 404
        return jsonify({
            "done": job["done"],
            "error": job["error"],
            "error_info": job.get("error_info"),
            "meta": job["meta"],
            "comentarios": list(job["comentarios"]),
        })


@app.route("/procesar_post/stream/<job_id>", methods=["GET"])
def procesar_post_stream(job_id):
    with _jobs_lock:
        if job_id not in _jobs:
            return jsonify({"error": "Job no encontrado"}), 404

    offset_c = int(request.args.get("offset", 0))
    offset_p = int(request.args.get("progreso_offset", 0))
    # Cuántos "reset" ya aplicó el cliente. Al reconectar, así NO le re-emitimos
    # resets viejos (que le borrarían los comentarios ya mostrados).
    resets_seen = int(request.args.get("resets", 0))

    def generate():
        def evento(tipo, **kwargs):
            return f"data: {json.dumps({'tipo': tipo, **kwargs}, ensure_ascii=False)}\n\n"

        job = _jobs[job_id]
        oc = offset_c
        op = offset_p
        scrape_sent = offset_c > 0
        transcription_sent = offset_c > 0
        last_chunk = ""
        last_step = ""
        seen_resets = resets_seen

        while True:
            # Cancelado: se cierra el stream sin más eventos (el front ya está
            # en la pantalla de órdenes y no quiere ver comentarios nuevos).
            if job.get("cancelado"):
                yield evento("cancelado")
                break

            while op < len(job["progreso"]):
                yield evento("progreso", mensaje=job["progreso"][op])
                op += 1

            # Si la generación se reinició (salió cortada), avisamos al front para
            # que descarte los comentarios ya mostrados y arrancamos el offset de cero.
            if job.get("resets", 0) > seen_resets:
                yield evento("reset")
                oc = 0
                last_chunk = ""
                seen_resets = job["resets"]

            if not scrape_sent and job["scrape_ready"]:
                yield evento("scrape", **job["meta"])
                scrape_sent = True

            current_step = job["step"]
            if current_step != last_step:
                yield evento("step", nombre=current_step)
                last_step = current_step

            if not transcription_sent and job.get("transcription_ready"):
                yield evento("scrape", **job["meta"])
                yield evento("transcripcion", texto=job["meta"].get("transcription", ""))
                transcription_sent = True

            while oc < len(job["comentarios"]):
                yield evento("comentario", texto=job["comentarios"][oc], index=oc)
                oc += 1
                last_chunk = ""

            # Emitir chunk en curso si cambió
            current = job["current_chunk"]
            if current and current != last_chunk:
                yield evento("chunk", texto=current)
                last_chunk = current

            if job["done"]:
                if job["error"]:
                    info = job.get("error_info") or _clasificar_error_ia(job["error"])
                    # parcial = ya scrapeamos el post (hay transcripción/descripción
                    # que mostrar). El front, en ese caso, no borra la pantalla:
                    # deja lo que salió y avisa que la IA falló, con opción a reintentar.
                    yield evento("error", mensaje=info["mensaje"],
                                 motivo=info["motivo"], reintentable=info["reintentable"],
                                 keyword_sugerida=info.get("keyword_sugerida", ""),
                                 parcial=bool(job.get("scrape_ready")))
                else:
                    yield evento("listo", **job["meta"], total=len(job["comentarios"]))
                break

            time.sleep(0.05)

    return Response(stream_with_context(generate()), mimetype="text/event-stream")


@app.route("/publicar", methods=["POST"])
def publicar_web():
    data = request.get_json(silent=True) or {}
    post_url    = data.get("url", "").strip()
    comentarios = data.get("comentarios", [])
    ordenes     = data.get("ordenes", [])
    disponible  = float(data.get("disponible", 150))

    if not post_url or not comentarios:
        return jsonify({"error": "Faltan datos (url o comentarios)"}), 400

    # Traza: todo lo que este publicar mande al CRM queda atado al post, al
    # cliente y al vendedor que lo disparó (ver common/growi_trace.py).
    try:
        from common.growi_trace import contexto as traza_contexto
        _ctx = traza_contexto(origen="openai", post_url=post_url,
                              client_ig_username=data.get("client") or None,
                              account_id=data.get("account_id"),
                              user_id=data.get("user_id"))
    except Exception:
        from contextlib import nullcontext
        _ctx = nullcontext()

    with _ctx:
        try:
            from modules.reporter import generar_informe
            resultado = None
            error = None
            encolada = None
            try:
                from modules.growi_client import ejecutar_campana, GrowiUnavailable
                resultado = ejecutar_campana(post_url, comentarios, ordenes, disponible)
                informe = generar_informe(post_url, comentarios, resultado)
            except GrowiUnavailable as e:
                # Ya viene con un mensaje para el vendedor; sin el "Error en Growi:"
                # adelante ni el volcado con la IP y el puerto del proxy.
                error = str(e)
                # No llegó a salir: en vez de perder los comentarios ya generados, la
                # orden queda en cola y un worker la reintenta sola. Solo si el envío
                # es seguro de repetir (si pudo haber entrado, se informa y listo).
                if e.reintentable:
                    encolada = _encolar_pendiente(data, post_url, comentarios,
                                                  ordenes, disponible, error)
                    if encolada:
                        error = ("No había conexión con el CRM, así que la orden quedó "
                                 "en cola y se va a enviar sola apenas vuelva. "
                                 "No hace falta que la cargues de nuevo.")
                informe = generar_informe(post_url, comentarios, None, error=error)
            except NotImplementedError as e:
                error = str(e)
                informe = generar_informe(post_url, comentarios, None, error=error)
            except Exception as e:
                error = f"Error en Growi: {e}"
                informe = generar_informe(post_url, comentarios, None, error=error)

            # `informe` es el texto plano de siempre (queda como detalle técnico);
            # `resultado` es lo mismo pero en campos, para que el front arme la
            # pantalla de resultado en vez de imprimir un bloque de texto.
            return jsonify({"informe": informe, "resultado": {
                "ok": bool(resultado and resultado.success) and not error,
                "insertadas": resultado.insertadas if resultado else 0,
                "messages": (resultado.messages if resultado else []) or [],
                "warnings": (resultado.warnings if resultado else []) or [],
                "errors": ([error] if error else []) + ((resultado.errors if resultado else []) or []),
                # El front usa esto para mostrar "en cola" en vez de un error rojo:
                # la orden no se perdió, solo todavía no salió.
                "encolada": bool(encolada),
                "encolada_id": encolada.get("id") if encolada else None,
            }})
        except Exception as e:
            return jsonify({"error": str(e)}), 500


def _encolar_pendiente(data, post_url, comentarios, ordenes, disponible, error):
    """Guarda la orden en la cola de reintentos. Devuelve None si no hay DB, y
    en ese caso el vendedor ve el error de siempre: sin persistencia no podemos
    prometerle que se va a reenviar sola."""
    try:
        from common import repository as repo
        return repo.encolar_orden(
            post_url,
            {"comentarios": comentarios, "ordenes": ordenes, "disponible": disponible},
            account_id=data.get("account_id"),
            user_id=data.get("user_id"),
            client_ig_username=data.get("client") or "",
            error=error,
        )
    except Exception as e:
        print(f"[cola] no pude encolar la orden: {e!r}", flush=True)
        return None


if __name__ == "__main__":
    # El modelo de transcripción se carga en paralelo al arranque: así el primer
    # reel del día no paga los ~13s de carga arriba de la transcripción.
    try:
        from modules.post_processor import precargar_whisper
        precargar_whisper()
    except Exception as e:
        print(f"[whisper] no se pudo precargar: {e}", flush=True)

    # Monitor del CRM: avisa por WhatsApp cuando se cae la ruta a Growi, en vez
    # de que nos enteremos por un vendedor al que le falló una campaña.
    try:
        from modules.growi_monitor import arrancar as arrancar_monitor_growi
        arrancar_monitor_growi()
    except Exception as e:
        print(f"[growi-health] no se pudo arrancar el monitor: {e}", flush=True)

    # Monitor de la sesión de Instagram: avisa por WhatsApp cuando Instagram nos
    # rechaza la cuenta, en vez de que se note días después en posts sin imagen.
    try:
        from modules.ig_monitor import arrancar as arrancar_monitor_ig
        arrancar_monitor_ig()
    except Exception as e:
        print(f"[ig-health] no se pudo arrancar el monitor: {e}", flush=True)

    # Worker de la cola: reenvía solo las órdenes que quedaron sin salir por red.
    try:
        from modules.orden_queue import arrancar as arrancar_cola
        arrancar_cola()
    except Exception as e:
        print(f"[cola] no se pudo arrancar el worker: {e}", flush=True)
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)), debug=False)
