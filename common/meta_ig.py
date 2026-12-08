"""
Últimos posts de un perfil por la API OFICIAL de Meta (Business Discovery).

Es lo que usa el agente automático para enterarse de que un cliente publicó.
No usa cookies ni las cuentas del scraper: le pregunta a Meta con un token de
una cuenta de Instagram Business propia, así que no hay cuenta que Instagram
pueda frenar por mirar perfiles cada 15 minutos.

La contra: solo ve cuentas Business o Creator. Una cuenta personal da error
"no_business" y ese cliente queda afuera del agente (se avisa en /agente).

Configuración (servicio chatbot-ai):
  META_IG_TOKEN     token con instagram_basic + pages_read_engagement (mejor de
                    un usuario del sistema del Business Manager: no vence)
  META_IG_USER_ID   id de la cuenta de Instagram Business dueña del token
                    (lo da scripts/meta_ig_probar.py)
  META_GRAPH_VERSION  opcional, por defecto v26.0

Límite: 200 pedidos por hora por usuario de la app. Con el agente cada 15 min
alcanza para ~45 clientes.
"""
import os
import re
from datetime import datetime

import requests

VERSION = os.environ.get("META_GRAPH_VERSION", "v26.0").strip()
GRAPH = f"https://graph.facebook.com/{VERSION}"

_CAMPOS = "media.limit(12){permalink,timestamp,media_type,media_product_type}"


class MetaError(RuntimeError):
    """motivo: "no_business" | "rate_limit" | "token" | "config" | "otro"."""

    def __init__(self, motivo, mensaje):
        super().__init__(mensaje)
        self.motivo = motivo


def _token():
    return os.environ.get("META_IG_TOKEN", "").strip()


def _ig_user_id():
    return os.environ.get("META_IG_USER_ID", "").strip()


def configurado() -> bool:
    return bool(_token() and _ig_user_id())


def _error(data, username):
    e = (data or {}).get("error") or {}
    code, sub = e.get("code"), e.get("error_subcode")
    msg = e.get("error_user_msg") or e.get("message") or "error desconocido"
    if code in (4, 17, 32, 613) or code == 80002:
        return MetaError("rate_limit", "Meta frenó por cantidad de pedidos (rate limit)")
    if code == 190:
        return MetaError("token", "el token de Meta venció o fue revocado: hay que "
                                  "generar uno nuevo (META_IG_TOKEN)")
    if code == 110 or sub == 2207013 or "invalid user" in msg.lower():
        return MetaError("no_business", f"@{username} no es cuenta Business/Creator "
                                        "(o no existe): el agente no la puede ver")
    return MetaError("otro", f"Meta respondió: {msg}")


def _shortcode(permalink: str) -> str:
    # Los videos largos (LONGFORM_VIDEO) vienen como /video/<código>/.
    m = re.search(r"instagram\.com/(?:[^/]+/)?(?:p|reel|reels|tv|video)/([^/?#]+)", permalink or "")
    return m.group(1) if m else ""


def _epoch(ts: str):
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except (TypeError, ValueError):
        return None


def ultimos_posts(username: str, http=requests) -> list:
    """[{shortcode, url, taken_at (epoch), es_video}] o MetaError."""
    username = (username or "").strip().lstrip("@").lower()
    if not configurado():
        raise MetaError("config", "falta configurar META_IG_TOKEN y META_IG_USER_ID")
    try:
        r = http.get(f"{GRAPH}/{_ig_user_id()}",
                     params={"fields": f"business_discovery.username({username}){{{_CAMPOS}}}",
                             "access_token": _token()},
                     timeout=20)
    except requests.RequestException as e:
        raise MetaError("otro", f"no se pudo conectar con Meta: {e.__class__.__name__}")
    try:
        data = r.json()
    except ValueError:
        raise MetaError("otro", f"Meta respondió algo que no es JSON (HTTP {r.status_code})")
    if r.status_code != 200 or "error" in data:
        raise _error(data, username)

    media = (((data.get("business_discovery") or {}).get("media") or {}).get("data")) or []
    posts = []
    for m in media:
        code = _shortcode(m.get("permalink"))
        if not code:
            continue
        es_video = m.get("media_product_type") == "REELS" or m.get("media_type") == "VIDEO"
        posts.append({
            "shortcode": code,
            "url": f"https://www.instagram.com/{'reel' if es_video else 'p'}/{code}/",
            "taken_at": _epoch(m.get("timestamp")),
            "es_video": es_video,
        })
    return posts


def cuentas_del_token(token: str, http=requests) -> list:
    """Las cuentas de Instagram Business a las que llega un token, para sacar
    META_IG_USER_ID: [{ig_user_id, username, pagina}]."""
    r = http.get(f"{GRAPH}/me/accounts",
                 params={"fields": "name,instagram_business_account{id,username}",
                         "access_token": token}, timeout=20)
    data = r.json()
    if "error" in data:
        raise _error(data, "")
    salida = []
    for p in data.get("data") or []:
        ig = p.get("instagram_business_account") or {}
        if ig.get("id"):
            salida.append({"ig_user_id": ig["id"], "username": ig.get("username"),
                           "pagina": p.get("name")})
    return salida
