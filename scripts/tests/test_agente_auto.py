"""
El agente automático, de punta a punta, contra una base SQLite y un CRM falso.

Lo que se afirma acá:
  - el armado sin navegador hace lo mismo que el front: turnos de comunes,
    verificados "ahora", piso de views, goteo, cantidades sin repetir;
  - la contraseña guardada del agente SOLO se usa adentro de _como_agente: el
    panel sigue pidiendo login aunque la cuenta tenga el agente prendido;
  - prenderlo no dispara nada para lo que ya estaba publicado;
  - un post nuevo queda pendiente, con link, y le llega el aviso al vendedor;
  - el OK manda una sola vez (el segundo OK y el vencimiento no duplican);
  - al vencer hace lo que dice la config (mandar o descartar), y pasado el tope
    diario no manda solo;
  - si una parte ya entró, el reintento manda solo la que faltaba.

    PYTHONPATH=.:webService:scripts/tests python3 scripts/tests/test_agente_auto.py
"""
import os
import random
import sys
import tempfile
from datetime import datetime, timedelta, timezone

_db = os.path.join(tempfile.mkdtemp(), "agente.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_db}"
os.environ.pop("AGENTE_AUTO", None)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "webService"))
sys.path.insert(0, os.path.dirname(__file__))

import requests as _rq                                              # noqa: E402


def _prohibido(*a, **kw):
    raise AssertionError(f"SALIDA A LA RED REAL BLOQUEADA: {a[:2]}")


_rq.Session.request = _prohibido
_rq.request = _prohibido
_rq.get = _prohibido
_rq.post = _prohibido

from common import auto_ordenes as A, aviso, db, models, repository as repo  # noqa: E402
import app as web                                                   # noqa: E402
import crm_v2                                                       # noqa: E402

FALLOS = []


def check(nombre, cond, detalle=""):
    print(("  OK   " if cond else "  FALLA") + f" {nombre}" +
          (f"\n         → {detalle}" if detalle and not cond else ""))
    if not cond:
        FALLOS.append(nombre)


# ── 1. Armado puro ───────────────────────────────────────────────────────────
print("armado sin navegador")
rng = random.Random(7)
lineas = ["mujeres:"] + [f"m{i}" for i in range(30)] + ["hombres:"] + [f"h{i}" for i in range(30)]
o = A.ordenes_de_comentarios(lineas, {"verificados": 6, "comunes": 21}, None,
                             "https://x/p/A/", datetime(2026, 12, 1, 11, 0), rng)
check("verificados: una orden ahora con 6", o[0]["productoId"] == 94 and o[0]["cantidad"] == 6
      and o[0]["cuando"] == "ahora")
check("comunes: 11 ahora + 10 a las 19", [(x["cantidad"], x["cuando"], x["fechaProgramada"])
      for x in o[1:]] == [(11, "ahora", ""), (10, "programar", "2026-12-01 19:00")], o[1:])
textos = [c for x in o for c in x["comentarios"]]
check("mixto va sin encabezados", not any(A.genero_de_header(c) for c in textos))
check("ningún comentario repetido entre órdenes", len(textos) == len(set(textos)))
o = A.ordenes_de_comentarios(lineas, {"verificados": 2, "comunes": 4}, "female",
                             "u", datetime(2026, 12, 1, 23, 30), rng)
check("cliente mujer: encabezado mujeres:", all(x["comentarios"][0] == "mujeres:" for x in o))
check("de noche las dos tandas programadas 10 y 19 del día siguiente",
      [x["fechaProgramada"] for x in o[1:]] == ["2026-12-02 10:00", "2026-12-02 19:00"])
o = A.ordenes_de_comentarios(lineas, {"verificados": 0, "comunes": 200}, None, "u",
                             datetime(2026, 12, 1, 11, 0), rng)
check("comunes con tope de 80", sum(x["cantidad"] for x in o) == 60 or
      sum(x["cantidad"] for x in o) <= A.TURNOS_MAX)

cat = [{"id": 2, "nombre": "Likes"}, {"id": 7, "nombre": "Likes 1178 JAP"},
       {"id": 3, "nombre": "Views"}, {"id": 4, "nombre": "Story Views"}]
ranges = {"likes": [{"min": 100, "max": 101}],
          "views": [{"min": 10, "max": 20, "split": 3, "cada_min": 60}],
          "comentarios": {"verificados": {"min": 1, "max": 1}}}
tr = A.ordenes_de_rangos(ranges, cat, {"likes": {100}}, "u", datetime(2026, 12, 1, 12, 0), rng=rng)
check("likes: producto base y la cantidad que no se usó", tr[0]["producto_id"] == 2
      and tr[0]["cantidad"] == "101", tr[0])
check("views: piso 5x likes partido en 3", [x["cantidad"] for x in tr[1:]] == ["169", "168", "168"],
      [x["cantidad"] for x in tr[1:]])
check("goteo: la 1ra ahora, las otras cada 60 min",
      [(x["programado"], x["fecha_programada"]) for x in tr[1:]] ==
      [(0, None), (1, "2026-12-01 13:00"), (1, "2026-12-01 14:00")])
check("calidad fijada en la ficha gana", A.producto_de_rango(cat, "likes", 7)["id"] == 7)
flojo = A.ordenes_de_rangos({"likes": [{"min": 1000, "max": 2000}]}, cat, {}, "u",
                            datetime(2026, 12, 1), bajon={"pct_min": 50, "pct_max": 60}, rng=rng)
check("post flojo: % del mínimo", 500 <= int(flojo[0]["cantidad"]) <= 600)

# ── 1b. Meta (Business Discovery) ───────────────────────────────────────────
print("API de Meta")
from common import meta_ig                                          # noqa: E402


class _MetaResp:
    def __init__(self, data, status=200):
        self._d, self.status_code = data, status

    def json(self):
        return self._d


class _MetaHttp:
    def __init__(self, data, status=200):
        self.data, self.status, self.pedidos = data, status, []

    def get(self, url, params=None, timeout=None):
        self.pedidos.append((url, params))
        return _MetaResp(self.data, self.status)


os.environ.update(META_IG_TOKEN="tok", META_IG_USER_ID="178")
http = _MetaHttp({"business_discovery": {"media": {"data": [
    {"permalink": "https://www.instagram.com/reel/DAbc_1/", "timestamp": "2026-12-01T18:00:00+0000",
     "media_type": "VIDEO", "media_product_type": "REELS"},
    {"permalink": "https://www.instagram.com/p/XyZ-2/", "timestamp": "2026-11-30T10:00:00+0000",
     "media_type": "CAROUSEL_ALBUM", "media_product_type": "FEED"},
    {"permalink": "https://www.instagram.com/video/DgqtaUMn_KK/", "timestamp": "2026-12-08T13:01:38+0000",
     "media_type": "VIDEO", "media_product_type": "LONGFORM_VIDEO"},
    {"permalink": None}]}, "id": "178"}})
ps = meta_ig.ultimos_posts("@Cliente1", http=http)
check("pide business_discovery del usuario en minúscula",
      "business_discovery.username(cliente1)" in http.pedidos[0][1]["fields"]
      and http.pedidos[0][0].endswith("/178"), http.pedidos)
check("reel con su shortcode y fecha", ps[0] == {
    "shortcode": "DAbc_1", "url": "https://www.instagram.com/reel/DAbc_1/",
    "taken_at": datetime(2026, 12, 1, 18, tzinfo=timezone.utc).timestamp(), "es_video": True}, ps[0])
check("carrusel como post, y sin permalink se saltea",
      len(ps) == 3 and ps[1]["url"] == "https://www.instagram.com/p/XyZ-2/" and not ps[1]["es_video"])
check("video largo (/video/) también entra, como video",
      ps[2]["shortcode"] == "DgqtaUMn_KK" and ps[2]["es_video"], ps[2:])
for data, motivo in (
        ({"error": {"code": 110, "error_subcode": 2207013, "message": "Cannot be found"}}, "no_business"),
        ({"error": {"code": 190, "message": "Session has expired"}}, "token"),
        ({"error": {"code": 4, "message": "Application request limit reached"}}, "rate_limit")):
    try:
        meta_ig.ultimos_posts("x", http=_MetaHttp(data, 400))
        check(f"error {motivo}", False, "no levantó")
    except meta_ig.MetaError as e:
        check(f"error {motivo}", e.motivo == motivo, (e.motivo, str(e)))
os.environ.pop("META_IG_TOKEN")
try:
    meta_ig.ultimos_posts("x", http=http)
    check("sin token no pide nada", False)
except meta_ig.MetaError as e:
    check("sin token no pide nada", e.motivo == "config" and len(http.pedidos) == 1)

# ── 2. Base ─────────────────────────────────────────────────────────────────
models.Base.metadata.create_all(db.engine)
with db.session_scope() as s:
    acc = models.Account(name="Growi (Facu)", slug="facu", crm_email="FRigonatto",
                         crm_url="https://crm.fake", crm_idventa="555", crm_idvendedor="1219",
                         active=True, status="approved")
    s.add(acc)
    s.flush()
    ACC = acc.id
    s.add(models.Client(account_id=ACC, ig_username="cliente1", display_name="C1", prompt="x",
                        status="active", ranges={
                            "likes": [{"min": 300, "max": 400}],
                            "comentarios": {"verificados": {"min": 3, "max": 3},
                                            "comunes": {"min": 6, "max": 6},
                                            "panel": {"min": 2, "max": 2}}}))
    s.add(models.Client(account_id=ACC, ig_username="pausado", display_name="P", prompt="x",
                        status="paused"))

# ── 3. Credencial ───────────────────────────────────────────────────────────
print("contraseña guardada")
repo.guardar_auto_agente(ACC, activo=True, password="secreto")
check("se guarda cifrada", "secreto" not in str(
    db.SessionLocal().get(models.AutoAgente, ACC).crm_password_enc))
check("el panel NO la usa", web._account_crm_cfg(ACC)["crm_password"] == "")
with web._como_agente(ACC):
    check("el agente sí", web._account_crm_cfg(ACC)["crm_password"] == "secreto")
    check("y solo para SU cuenta", web._account_crm_cfg(ACC + 1)["crm_password"] == "")
repo.guardar_auto_agente(ACC, activo=False)
check("apagar la borra", repo.password_del_agente(ACC) == "" and
      db.SessionLocal().get(models.AutoAgente, ACC).crm_password_enc is None)

# ── 4. Ciclo ────────────────────────────────────────────────────────────────
print("ciclo del agente")
ENVIADO, AVISOS, PERFILES = [], [], []
COSTO = 0.5


def crm_falso(method, path, account_id=None, **kw):
    r = crm_v2.consulta(path, kw, costo=crm_v2.costo_fijo(COSTO),
                        campanas=[crm_v2.campana(555, "cliente1", disponible=100)])
    if r is not None:
        return r
    if crm_v2.es_envio(path):
        if FALLA_ENVIO and any(o.get("producto_id") == 2 for o in kw["json"]["ordenes"]):
            return crm_v2.Resp({"message": "La campaña está cerrada"}, 422)
        ENVIADO.append(kw["json"])
        return crm_v2.envio_ok(len(kw["json"]["ordenes"]))
    raise AssertionError(path)


FALLA_ENVIO = False
web._growi_request = crm_falso
web._cuenta_tiene_crm_propio = lambda aid: True
web.time.sleep = lambda s: None
aviso.a_chat = lambda chat, texto, etiqueta="": AVISOS.append((chat, texto))
ahora = datetime.now(timezone.utc)
POSTS = {"cliente1": [
    {"shortcode": "VIEJO", "url": "https://www.instagram.com/p/VIEJO/",
     "taken_at": (ahora - timedelta(days=3)).timestamp(), "es_video": False},
]}


def ultimos(ig):
    PERFILES.append(ig)
    return POSTS.get(ig, [])


GENERADOS = []


def generar(url, account_id):
    GENERADOS.append(url)
    return {"done": True, "comentarios": ["mujeres:"] + [f"c{i}" for i in range(12)],
            "meta": {"owner_username": "cliente1", "gender": None, "sin_comentarios": False,
                     "objetivos": {"verificados": 3, "comunes": 6, "panel": 2}, "bajon": None,
                     "ranges": repo.get_client_by_ig_username("cliente1", ACC)["ranges"]}}


web._agente_ultimos_posts = ultimos
web._agente_generar = generar

repo.guardar_auto_agente(ACC, activo=True, password="secreto", espera_min=20,
                         si_no_contesta="mandar", tg_chat_id="999")
ag = repo.get_auto_agente(ACC)
web._agente_revisar_cuenta(ag)
check("solo mira los clientes activos", PERFILES == ["cliente1"], PERFILES)
check("lo publicado antes de prenderlo no dispara nada", GENERADOS == [] and not AVISOS)

POSTS["cliente1"].append({"shortcode": "NUEVO", "url": "https://www.instagram.com/reel/NUEVO/",
                          "taken_at": (ahora + timedelta(seconds=5)).timestamp(), "es_video": True})
web._agente_revisar_cuenta(ag)
web._agente_revisar_cuenta(ag)
check("el post nuevo se genera una sola vez", GENERADOS == ["https://www.instagram.com/reel/NUEVO/"],
      GENERADOS)
post = repo.get_auto_post(token=repo.list_auto_posts(ACC)[0]["token"])
check("queda pendiente con vencimiento", post["estado"] == "pendiente" and post["vence_at"])
o = post["ordenes"]
check("arma 94 + dos tandas de 95 + likes + panel", [x["productoId"] for x in o["comentarios"]] == [94, 95, 95]
      and [x["prod"] for x in o["trafico"]] == ["Likes", "Comments 1759 JAP"], o)
_pan = o["trafico"][-1] if o["trafico"] else {}
_elegidos = {c for x in o["comentarios"] for c in x["comentarios"]}
check("el panel lleva 2 de los 3 que sobraron (12 − 3 − 6)",
      _pan.get("cantidad") == "2" and len(_pan.get("comentarios") or []) == 2
      and not (set(_pan.get("comentarios") or []) & _elegidos), _pan)
check("cotiza el tráfico (likes + panel)", abs(post["costo"] - 2 * COSTO) < 1e-9, post["costo"])
check("avisa al chat del vendedor con el link",
      AVISOS and AVISOS[-1][0] == "999" and "@cliente1" in AVISOS[-1][1],
      AVISOS[-1:] if AVISOS else "sin aviso")
check("nada salió al CRM todavía", ENVIADO == [])

cli = web.app.test_client()
r = cli.get(f"/agente/p/{post['token']}")
check("la página del link abre sin login", r.status_code == 200 and b"Mandar" in r.data, r.status_code)
check("un token inventado no", cli.get("/agente/p/nada").status_code == 404)

r = cli.post(f"/agente/p/{post['token']}/mandar")
check("el OK manda", r.status_code == 200 and r.get_json()["estado"] == "enviado", r.get_json())
check("comentarios y tráfico, cada uno su envío, con la campaña",
      len(ENVIADO) == 2 and all(e["venta_id"] == 555 for e in ENVIADO), ENVIADO)
generos = {o.get("cuentas_genero") for o in ENVIADO[0]["ordenes"]}
check("comentarios mixtos van sin género", generos == {None}, generos)
r = cli.post(f"/agente/p/{post['token']}/mandar")
_panel_env = [x for x in ENVIADO[1]["ordenes"] if x["producto_id"] == 162] if len(ENVIADO) > 1 else []
check("el panel llega a Growi como lista, con su cantidad",
      len(_panel_env) == 1 and _panel_env[0]["cantidad"] == 2
      and len(_panel_env[0]["comentarios"]) == 2 and "obs" not in _panel_env[0], _panel_env)
check("un segundo OK no duplica", r.status_code == 409 and len(ENVIADO) == 2)
usadas = repo.used_quantities(ACC, "cliente1", "likes")
check("la cantidad de likes queda registrada para no repetirla",
      usadas == [int(o["trafico"][0]["cantidad"])], usadas)

# ── 5. Vencimientos ─────────────────────────────────────────────────────────
print("vencimientos")


def nuevo_post(codigo):
    POSTS["cliente1"].append({"shortcode": codigo, "url": f"https://www.instagram.com/p/{codigo}/",
                              "taken_at": datetime.now(timezone.utc).timestamp(), "es_video": False})
    web._agente_revisar_cuenta(repo.get_auto_agente(ACC))
    p = next(x for x in repo.list_auto_posts(ACC) if x["shortcode"] == codigo)
    repo.actualizar_auto_post(p["id"], vence_at=datetime.now(timezone.utc) - timedelta(minutes=1))
    return p


antes = len(ENVIADO)
p = nuevo_post("VENCE1")
for x in repo.auto_posts_vencidos():
    web._agente_vencido(x)
check("vencido con 'mandar': sale solo", repo.get_auto_post(p["id"])["estado"] == "enviado"
      and repo.get_auto_post(p["id"])["decidido_por"] == "vencido" and len(ENVIADO) == antes + 2)

repo.guardar_auto_agente(ACC, si_no_contesta="descartar")
antes = len(ENVIADO)
p = nuevo_post("VENCE2")
for x in repo.auto_posts_vencidos():
    web._agente_vencido(x)
check("vencido con 'descartar': no sale", repo.get_auto_post(p["id"])["estado"] == "descartado"
      and len(ENVIADO) == antes)

repo.guardar_auto_agente(ACC, si_no_contesta="mandar", tope_diario_usd=0.6)
antes = len(ENVIADO)
p = nuevo_post("TOPE")
check("pasa el tope diario: se avisa", repo.get_auto_post(p["id"])["meta"]["supera_tope"])
for x in repo.auto_posts_vencidos():
    web._agente_vencido(x)
q = repo.get_auto_post(p["id"])
check("y al vencer no sale solo, queda esperando el OK", q["estado"] == "pendiente"
      and q["vence_at"] is None and len(ENVIADO) == antes, q["estado"])
repo.guardar_auto_agente(ACC, tope_diario_usd="")

# ── 6. Parcial y reintento ──────────────────────────────────────────────────
print("parcial")
FALLA_ENVIO = True
antes = len(ENVIADO)
p = nuevo_post("PARCIAL")
r = cli.post(f"/agente/p/{p['token']}/mandar").get_json()
check("si el tráfico rebota, queda en error con el motivo", r["estado"] == "error"
      and "cerrada" in r["error"], r)
check("los comentarios sí entraron", len(ENVIADO) == antes + 1)
FALLA_ENVIO = False
r = cli.post(f"/agente/p/{p['token']}/mandar").get_json()
check("el reintento manda solo el tráfico", r["estado"] == "enviado" and len(ENVIADO) == antes + 2
      and ENVIADO[-1]["ordenes"][0]["producto_id"] == 2, r)

# ── 6b. Botones de Telegram ─────────────────────────────────────────────────
print("botones de Telegram")
TG = []


def tg_api(metodo, _timeout=20, **p):
    TG.append((metodo, p))
    return {"ok": True}


aviso.telegram_api = tg_api
aviso.TELEGRAM_TOKEN = "x"
aviso.TELEGRAM_CHAT = "777"          # el chat del admin
repo.guardar_auto_agente(ACC, tg_chat_id=None)

p = nuevo_post("BOTON1")
repo.actualizar_auto_post(p["id"], vence_at=datetime.now(timezone.utc) + timedelta(minutes=20))
envio = next((x for x in TG if x[0] == "sendMessage" and "BOTON1" in x[1]["text"]), None)
check("sin Telegram propio, el aviso va al chat del admin", envio and envio[1]["chat_id"] == "777",
      envio)
teclado = (envio or [None, {}])[1].get("reply_markup", {}).get("inline_keyboard", [])
check("con botones Mandar / Descartar y el link de la página",
      [b["callback_data"] for b in teclado[0]] == [f"m:{p['id']}", f"d:{p['id']}"]
      and f"/agente/p/{repo.get_auto_post(p['id'])['token']}" in teclado[1][0]["url"], teclado)


def tocar(accion, post_id, chat):
    web._agente_boton({"id": "cb", "data": f"{accion}:{post_id}",
                       "message": {"chat": {"id": int(chat)}, "message_id": 5}})


antes = len(ENVIADO)
tocar("m", p["id"], "666")
check("un chat que no es ni el vendedor ni el admin no puede mandar",
      repo.get_auto_post(p["id"])["estado"] == "pendiente" and len(ENVIADO) == antes)
tocar("m", p["id"], "777")
check("✅ Mandar desde el chat del admin manda", repo.get_auto_post(p["id"])["estado"] == "enviado"
      and len(ENVIADO) == antes + 2 and repo.get_auto_post(p["id"])["decidido_por"] == "telegram")
check("y le saca los botones al mensaje", any(m == "editMessageReplyMarkup" for m, _ in TG))
tocar("m", p["id"], "777")
check("un segundo toque no duplica", len(ENVIADO) == antes + 2)

repo.guardar_auto_agente(ACC, tg_chat_id="999")
p = nuevo_post("BOTON2")
repo.actualizar_auto_post(p["id"], vence_at=datetime.now(timezone.utc) + timedelta(minutes=20))
envio = [x for x in TG if x[0] == "sendMessage" and "BOTON2" in x[1]["text"]][-1]
check("con Telegram propio, el aviso va al del vendedor", envio[1]["chat_id"] == "999")
tocar("d", p["id"], "999")
check("❌ Descartar descarta sin mandar", repo.get_auto_post(p["id"])["estado"] == "descartado"
      and len(ENVIADO) == antes + 2)

# ── 7. Rescate ──────────────────────────────────────────────────────────────
fila = repo.crear_auto_post(ACC, "cliente1", "COLGADO", "u", estado="enviando")
with db.session_scope() as s:
    s.get(models.AutoPost, fila["id"]).updated_at = datetime.now(timezone.utc) - timedelta(hours=2)
repo.rescatar_auto_posts_colgados(30)
check("un envío colgado va a revisar, no se reintenta",
      repo.get_auto_post(fila["id"])["estado"] == "revisar")

print()
print("FALLAS:" if FALLOS else "todo OK", *FALLOS, sep="\n  ")
sys.exit(1 if FALLOS else 0)
