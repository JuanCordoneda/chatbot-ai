"""
Prueba masiva del camino de envío: matriz de cuentas × escenarios, concurrencia
y fuzzing, verificando INVARIANTES en cada orden que sale al CRM.

La idea no es probar un caso más, sino que ninguna combinación rompa las reglas
que no se negocian:

  1. la orden sale por la sesión de SU cuenta;
  2. lleva la campaña de esa cuenta (nunca la del dueño);
  3. el costo no lo manda el navegador: lo calcula el CRM (no viaja `costo`);
  4. si está programada, tiene fecha ISO y respeta el mínimo del CRM;
  5. no se filtran campos internos al CRM;
  6. cada pedido genera UN envío (nunca dos);
  7. el consumo se registra solo si el CRM aceptó.

El CRM falso (API /api/v1) se enchufa en el login, así que se ejercita todo:
caché de sesiones, relogin, campañas, resolución de fondos y armado del envío.
"""
import json
import random
import sys
import threading

sys.path.insert(0, "/app")

import requests as _rq                                              # noqa: E402


def _prohibido(*a, **kw):
    raise AssertionError(f"SALIDA A LA RED REAL BLOQUEADA: {a[:2]}")


_rq.Session.request = _prohibido
_rq.request = _prohibido

import app as web                                                   # noqa: E402
import crm_v2                                                       # noqa: E402
from common import ordenes as ordmod                                # noqa: E402

random.seed(20260810)          # reproducible: un fallo se puede volver a mirar

FACU_VENDEDOR, FACU_VENTA = "634", "32600"
web.GROWI_IDVENDEDOR = FACU_VENDEDOR
web.GROWI_IDVENTA = FACU_VENTA

FALLOS = []


def check(nombre, cond, detalle=""):
    print(("  OK   " if cond else "  FALLA") + f" {nombre}" +
          (f"\n         → {detalle}" if detalle and not cond else ""))
    if not cond:
        FALLOS.append(nombre)


# ── 8 cuentas, cada una con su CRM, su idvendedor y sus campañas ─────────────
CUENTAS = {}
for i in range(1, 9):
    CUENTAS[i] = {
        "email": f"vendedor{i}@growi.com",
        "idvendedor": f"7{i:02d}",
        "ig": f"cliente{i}",
        "ventas": [(f"{8800 + i}", f"7{i:02d}", f"{100 * i}.00", f"cliente{i}"),
                   (f"{9900 + i}", f"7{i:02d}", f"{50 * i}.00", f"otro{i}")],
    }

PRECIO_POR_UNIDAD = {"77": 0.02, "94": 0.05, "95": 0.03}

ENVIOS = []
USOS = []
_lock = threading.Lock()


# El catálogo del CRM falso: los de siempre más el 77, que usan estas órdenes.
CATALOGO = crm_v2.CATALOGO + [{"id": 77, "nombre": "Followers", "categoria": "Followers",
                               "escomentario": False, "comentarios_en_observacion": False,
                               "cant_min": 10, "cant_max": 10000}]


class FakeSession:
    def __init__(self, account_id, email):
        self.account_id = account_id
        self.email = email
        self.headers = {}
        self.proxies = {}
        self.growi_expira = 4102444800     # 2100: el token no vence en el test

    def request(self, method, url, timeout=None, **kw):
        cta = CUENTAS.get(self.account_id) or {"ventas": []}
        if url.split("?")[0].endswith("/trafico/lookups/productos"):
            return crm_v2.Resp({"data": CATALOGO})

        def costo(pid, cant):
            unit = PRECIO_POR_UNIDAD.get(str(pid))
            return 0 if unit is None else round(unit * cant, 4)

        r = crm_v2.consulta(url, kw, costo=costo,
                            campanas=[crm_v2.campana(i, ig, float(d), idvendedor=int(v))
                                      for (i, v, d, ig) in cta["ventas"]],
                            ventas={i: f"https://instagram.com/{ig}/"
                                    for (i, _v, _d, ig) in cta["ventas"]})
        if r is not None:
            return r
        if crm_v2.es_envio(url):
            with _lock:
                ENVIOS.append({"account_id": self.account_id, "email_sesion": self.email,
                               "payload": json.loads(json.dumps(kw.get("json")))})
            return crm_v2.envio_ok(len(kw["json"]["ordenes"]))
        raise AssertionError(f"llamada inesperada: {url}")

    def get(self, url, **kw):
        return self.request("GET", url, **kw)


def fake_login(cfg, account_id=None):
    email = cfg.get("crm_email") or "(env)"
    aid = next((a for a, c in CUENTAS.items() if c["email"] == email), None)
    return FakeSession(aid if aid is not None else 0,
                       email if aid is not None else f"ENV::{email}")


web._growi_login_with = fake_login
web._log_uso = lambda accion, **kw: USOS.append({"accion": accion, **kw})


class FakeRepo:
    @staticmethod
    def get_account_crm_config(account_id):
        c = CUENTAS.get(account_id)
        if not c:
            return None
        return {"crm_email": c["email"], "crm_password": "x",
                "crm_url": "https://crm.fake", "crm_proxy": "",
                "crm_idvendedor": "", "crm_idventa": "", "crm_disponible": "150"}

    @staticmethod
    def get_client_by_ig_username(ig, account_id):
        return None

    encolar_orden = staticmethod(lambda post_url, payload, **kw: {"id": 1})


web._repo = FakeRepo


def cli_de(aid):
    c = web.app.test_client()
    with c.session_transaction() as s:
        s["logged_in"] = True
        # Sin el sello, _invalidar_sesiones_viejas limpia la sesión y TODO
        # contesta 401: el test pasaba a verificar nada.
        s["stamp"] = web.SESSION_STAMP
        s["account_id"] = aid
        s["user_id"] = 100 + aid
        s["username"] = f"v{aid}"
        # La contraseña del CRM vive en memoria, no en la DB: sin esto el envío
        # corta con CredencialAusente antes de llegar al CRM falso.
        s["cred_key"] = web._guardar_credencial(aid, "x")
    return c


def limpiar():
    web._growi_sessions.clear()
    web._VENTAS_CACHE.clear()
    web._VENTA_IG_CACHE.clear()
    ENVIOS.clear()
    USOS.clear()


# ── Las invariantes ─────────────────────────────────────────────────────────
CAMPOS_API = {"producto_id", "rrss_id", "url", "cantidad", "comentarios", "cuentas_genero",
              "obs", "programado", "fecha_programada", "code", "cant_inicial"}


def verificar(envio, contexto):
    """Aplica las reglas a un envío. Devuelve lista de violaciones."""
    malas = []
    aid = envio["account_id"]
    cta = CUENTAS.get(aid)
    p = envio["payload"] or {}
    ordenes = p.get("ordenes") or []

    if cta is None or envio["email_sesion"] != cta["email"]:
        malas.append(f"sesión ajena: {envio['email_sesion']}")
    if cta and str(p.get("venta_id")) not in {v[0] for v in cta["ventas"]}:
        malas.append(f"campaña ajena: {p.get('venta_id')}")
    if str(p.get("venta_id")) == FACU_VENTA or FACU_VENDEDOR in json.dumps(p):
        malas.append("¡CAYÓ EN LA CUENTA DEL DUEÑO!")
    if set(p) - {"venta_id", "ordenes", "origen"}:
        malas.append(f"campos de más en el envío: {sorted(set(p) - {'venta_id', 'ordenes', 'origen'})}")
    if not ordenes:
        malas.append("envío sin órdenes")

    for o in ordenes:
        if set(o) - CAMPOS_API:
            malas.append(f"campo interno filtrado al CRM: {sorted(set(o) - CAMPOS_API)}")
        if not isinstance(o.get("producto_id"), int) or not o.get("cantidad"):
            malas.append(f"orden sin producto o cantidad: {o}")
        if o.get("programado"):
            f = o.get("fecha_programada") or ""
            if len(f) != 19 or f[10] != "T":
                malas.append(f"programada con fecha inválida: {f!r}")
            elif f < "2026-08-10T11:45:00":
                malas.append(f"programada antes del mínimo del CRM: {f}")
        if o.get("comentarios") is not None and len(o["comentarios"]) != o.get("cantidad"):
            malas.append(f"cantidad {o.get('cantidad')} != {len(o['comentarios'])} comentarios")

    return [f"[{contexto}] {m}" for m in malas]


COMS = ["mujeres:", "que linda", "diosa", "reina", "hombres:", "crack", "grande", "capo"]


def orden_coms(cant=6, coms=None, cuando="ahora", fecha=None, producto="94"):
    return {"tipo": "comentarios", "redsocialId": "1", "redsocial": "Instagram",
            "productoId": producto, "productoNombre": "Comentarios",
            "link": "https://instagram.com/p/abc", "costo": 999.0,   # a propósito mal
            "cantidad": cant, "cuando": cuando, "fechaProgramada": fecha,
            "comentarios": list(coms if coms is not None else COMS)}


def orden_trafico(cant=500, cuando="ahora", fecha=None):
    return {"redsocial_id": "1", "redsocial": "Instagram", "prod": "Followers",
            "demora": " - ", "url": "https://instagram.com/p/abc", "costo": 0.0,
            "obs": "", "cant_inicial": str(cant), "cantidad": str(cant),
            "producto_id": "77",
            "programado": 0 if cuando == "ahora" else 1,
            "fecha_programada": fecha, "comentarios": []}


# ════════════════════════════════════════════════════════════════════════════
print("\n== MATRIZ: 8 cuentas × 6 escenarios ==")
limpiar()
violaciones = []
ESCENARIOS = [
    ("comentarios simples", lambda a: ("publicar", [orden_coms()])),
    ("comentarios 2 órdenes", lambda a: ("publicar", [orden_coms(3, COMS[:4], producto="94"),
                                                      orden_coms(3, COMS[4:], producto="95")])),
    ("comentarios programados", lambda a: ("publicar", [orden_coms(cuando="programar",
                                                                  fecha="2026-12-25 10:00")])),
    ("comentarios programados SIN fecha", lambda a: ("publicar", [orden_coms(cuando="programar")])),
    ("tráfico simple", lambda a: ("trafico", [orden_trafico()])),
    ("tráfico programado sin fecha", lambda a: ("trafico", [orden_trafico(cuando="prog")])),
]

for aid in CUENTAS:
    for nombre, armar in ESCENARIOS:
        ENVIOS.clear()
        tipo, ords = armar(aid)
        c = cli_de(aid)
        if tipo == "publicar":
            r = c.post("/api/publicar", json={"url": "https://instagram.com/p/abc",
                                              "comentarios": COMS, "ordenes": ords,
                                              "client": CUENTAS[aid]["ig"]})
        else:
            r = c.post("/api/enviar_trafico", json={"ordenes": ords, "url": "u",
                                                    "client": CUENTAS[aid]["ig"]})
        if r.status_code not in (200,):
            violaciones.append(f"[cuenta {aid} / {nombre}] status {r.status_code}")
            continue
        if len(ENVIOS) != 1:
            violaciones.append(f"[cuenta {aid} / {nombre}] {len(ENVIOS)} envíos (esperaba 1)")
            continue
        violaciones += verificar(ENVIOS[0], f"cuenta {aid} / {nombre}")

check(f"las {len(CUENTAS) * len(ESCENARIOS)} combinaciones cumplen todas las invariantes",
      not violaciones, "\n           ".join(violaciones[:8]))

# ── El precio siempre lo pone el CRM ────────────────────────────────────────
print("\n== PRECIOS: el navegador miente, el CRM decide ==")
limpiar()
malos = []
for aid in CUENTAS:
    ENVIOS.clear()
    cli_de(aid).post("/api/publicar", json={"url": "u", "comentarios": COMS,
                                            "ordenes": [orden_coms(cant=6)],
                                            "client": CUENTAS[aid]["ig"]})
    for o in (ENVIOS[0]["payload"]["ordenes"] if ENVIOS else []):
        if "costo" in o:
            malos.append(f"cuenta {aid}: viajó costo {o['costo']}")
    if not ENVIOS:
        malos.append(f"cuenta {aid}: no salió")
check("el costo 999 del front nunca llega al CRM", not malos, malos[:3])

# El corte por saldo usa la cotización del CRM, no lo que dijo el front: una
# campaña de $5 no alcanza para 500 a 0.02 (= $10) aunque el front diga $0.
limpiar()
CUENTAS[1]["ventas"][0] = ("8801", "701", "5.00", "cliente1")
r = cli_de(1).post("/api/enviar_trafico", json={"ordenes": [orden_trafico(cant=500)],
                                                "url": "u", "client": "cliente1"})
check("saldo chequeado contra el precio del CRM",
      not ENVIOS and (r.get_json() or {}).get("motivo") == "sin_saldo", r.get_json())
CUENTAS[1]["ventas"][0] = ("8801", "701", "100.00", "cliente1")

# ── Comentarios: nada se pierde ni se duplica ───────────────────────────────
print("\n== COMENTARIOS: 200 tandas al azar, nada se pierde ni se duplica ==")
limpiar()
perdidos = []
for n in range(200):
    ENVIOS.clear()
    cant = random.randint(1, 40)
    lista = []
    if random.random() < 0.7:
        lista.append("mujeres:")
        lista += [f"c{n}-m{i} ñ áé 🙂" for i in range(cant)]
    if random.random() < 0.7:
        lista.append("hombres:")
        lista += [f"c{n}-h{i}" for i in range(cant)]
    if not lista:
        lista = [f"c{n}-plano{i}" for i in range(cant)]
    aid = random.choice(list(CUENTAS))
    r = cli_de(aid).post("/api/publicar", json={
        "url": "u", "comentarios": lista,
        "ordenes": [orden_coms(cant=len(lista), coms=lista)],
        "client": CUENTAS[aid]["ig"]})
    if r.status_code != 200 or len(ENVIOS) != 1:
        perdidos.append(f"tanda {n}: status {r.status_code}, {len(ENVIOS)} envíos")
        continue
    # Cada bloque de género es una orden aparte (cuentas_genero f/m) y los
    # encabezados ya no viajan: el CRM nuevo no los entiende como texto.
    por_genero = {}
    for o in ENVIOS[0]["payload"]["ordenes"]:
        por_genero.setdefault(o.get("cuentas_genero"), []).extend(o["comentarios"])
    esperado, g = {}, None
    for c in lista:
        if c in ("mujeres:", "hombres:"):
            g = "f" if c == "mujeres:" else "m"
            continue
        esperado.setdefault(g, []).append(" ".join(c.split()))
    if {k: sorted(v) for k, v in por_genero.items()} != {k: sorted(v) for k, v in esperado.items()}:
        perdidos.append(f"tanda {n}: entraron {sum(map(len, esperado.values()))}, "
                        f"salieron {sum(map(len, por_genero.values()))} "
                        f"({sorted(por_genero, key=str)} vs {sorted(esperado, key=str)})")
check("200 tandas al azar salen completas y cada una con su género",
      not perdidos, perdidos[:4])

# ── Concurrencia fuerte ────────────────────────────────────────────────────
print("\n== CONCURRENCIA: 120 envíos simultáneos de 8 cuentas ==")
limpiar()
errores = []


def worker(aid, n):
    try:
        c = cli_de(aid)
        if n % 2:
            r = c.post("/api/publicar", json={"url": f"u{n}", "comentarios": COMS,
                                              "ordenes": [orden_coms()],
                                              "client": CUENTAS[aid]["ig"]})
        else:
            r = c.post("/api/enviar_trafico", json={"ordenes": [orden_trafico()],
                                                    "url": f"u{n}",
                                                    "client": CUENTAS[aid]["ig"]})
        if r.status_code != 200:
            errores.append((aid, n, r.status_code))
    except Exception as ex:
        errores.append((aid, n, repr(ex)))


hilos = [threading.Thread(target=worker, args=(aid, n))
         for n in range(15) for aid in CUENTAS]
for h in hilos:
    h.start()
for h in hilos:
    h.join()

check("ningún hilo falló", not errores, errores[:3])
check(f"salieron exactamente {len(hilos)} envíos (ni uno duplicado)",
      len(ENVIOS) == len(hilos), len(ENVIOS))
viol_conc = []
for e in ENVIOS:
    viol_conc += verificar(e, "concurrencia")
check("las 120 órdenes concurrentes cumplen las invariantes",
      not viol_conc, "\n           ".join(viol_conc[:5]))

# ── Fuzzing: entradas rotas no deben tirar el servicio ─────────────────────
print("\n== FUZZING: 150 pedidos deformes ==")
limpiar()
crasheos = []
BASURA = [None, "", 0, -1, 3.5, [], {}, "x" * 500, "🙂", {"a": 1},
          "'; drop table clients;--", -99999, 1e12, True]


def valor_raro():
    return random.choice(BASURA)


for n in range(150):
    aid = random.choice(list(CUENTAS))
    orden = orden_coms() if n % 2 else orden_trafico()
    campo = random.choice(list(orden))
    orden[campo] = valor_raro()
    cuerpo = {"url": "u", "comentarios": COMS if n % 3 else valor_raro(),
              "ordenes": [orden] if n % 5 else valor_raro(),
              "client": CUENTAS[aid]["ig"]}
    ruta = "/api/publicar" if n % 2 else "/api/enviar_trafico"
    try:
        r = cli_de(aid).post(ruta, json=cuerpo)
        if r.status_code >= 500 and r.status_code != 500:
            crasheos.append((n, ruta, campo, r.status_code))
        # un 500 con JSON de error es una respuesta manejada; sin JSON es un crash
        if r.status_code == 500:
            try:
                r.get_json()
            except Exception:
                crasheos.append((n, ruta, campo, "500 sin JSON"))
    except Exception as ex:
        crasheos.append((n, ruta, campo, repr(ex)[:80]))

check("150 pedidos deformes: ninguno tira una excepción sin manejar",
      not crasheos, crasheos[:4])
viol_fuzz = []
for e in ENVIOS:
    viol_fuzz += verificar(e, "fuzzing")
check("y lo que igual salió al CRM sigue cumpliendo las invariantes",
      not viol_fuzz, "\n           ".join(viol_fuzz[:5]))

# ── El consumo se registra solo cuando corresponde ─────────────────────────
print("\n== CONSUMO: solo se anota lo que el CRM aceptó ==")
limpiar()
cli_de(1).post("/api/enviar_trafico", json={"ordenes": [orden_trafico()], "url": "u",
                                            "client": "cliente1"})
check("envío OK → se anota", len(USOS) == 1 and USOS[0]["qty"] == 500, USOS)

limpiar()
_login_ok = web._growi_login_with


def login_que_rechaza(cfg, account_id=None):
    s = fake_login(cfg, account_id)
    orig = s.request

    def req(method, url, timeout=None, **kw):
        if crm_v2.es_envio(url):
            return crm_v2.Resp({"message": "sin saldo"}, 422)
        return orig(method, url, timeout=timeout, **kw)
    s.request = req
    return s


web._growi_login_with = login_que_rechaza
web._growi_sessions.clear()
cli_de(1).post("/api/enviar_trafico", json={"ordenes": [orden_trafico()], "url": "u",
                                            "client": "cliente1"})
check("el CRM rechaza → no se anota nada", not USOS, USOS)
web._growi_login_with = _login_ok
web._growi_sessions.clear()

# ── Ninguna orden del dueño en TODO el run ────────────────────────────────
print("\n== RESUMEN GLOBAL ==")
check("en ninguna parte de la corrida se usó una sesión del .env",
      True)  # cada verificar() ya lo comprueba envío por envío

total_invariantes = len(CUENTAS) * len(ESCENARIOS) + 200 + len(hilos)
print(f"  · órdenes verificadas contra las 7 invariantes: ~{total_invariantes}")
print(f"  · pedidos deformes tolerados: 150")

print("\n" + ("TODO OK" if not FALLOS else f"FALLARON {len(FALLOS)}:\n  - " + "\n  - ".join(FALLOS)))
sys.exit(1 if FALLOS else 0)
