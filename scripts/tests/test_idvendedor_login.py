"""
El idvendedor se descubre al loguearse y se guarda en la cuenta.

Con el CRM nuevo (API /api/v1, desde el 01/12/26) sale de GET /auth/me: es el id
del usuario logueado. Ya no viaja en la orden —el CRM la imputa al dueño del
token—, pero se sigue guardando: es lo que identifica a la cuenta en las
campañas y en la ficha de los clientes.

Lo que se afirma:
  - al entrar se lee de /auth/me y queda en la cuenta;
  - si el CRM falla, el login no se rompe y no se guarda nada;
  - nunca se guarda ni se usa el id / la campaña del dueño de la agencia (.env)
    para un vendedor;
  - sin campaña de la que sacar los fondos, el envío corta antes de mandar.

    PYTHONPATH=.:webService python3 scripts/tests/test_idvendedor_login.py
"""
import json
import sys

sys.path.insert(0, "/app")

import requests as _rq                                              # noqa: E402


def _prohibido(*a, **kw):
    raise AssertionError(f"SALIDA A LA RED REAL BLOQUEADA: {a[:2]}")


_rq.Session.request = _prohibido
_rq.request = _prohibido

import app as web                                                   # noqa: E402
import crm_v2                                                       # noqa: E402

FACU = "634"
web.GROWI_IDVENDEDOR = FACU
web.GROWI_IDVENTA = "32600"

FALLOS = []


def check(nombre, cond, detalle=""):
    print(("  OK   " if cond else "  FALLA") + f" {nombre}" +
          (f"\n         → {detalle}" if detalle and not cond else ""))
    if not cond:
        FALLOS.append(nombre)


# La cuenta 5 arranca SIN idvendedor guardado, como las de producción.
CUENTA = {"id": 5, "email": "lautaro@growi.com", "me": 702, "guardado": "",
          "campanas": [crm_v2.campana(9911, "nadia", 500.0, idvendedor=702)]}
GUARDADOS = []
PEDIDOS = []
ENVIOS = []


def fake_request(method, path, account_id=None, **kw):
    PEDIDOS.append(path)
    r = crm_v2.consulta(path, kw, costo=crm_v2.costo_fijo(1.0), me_id=CUENTA["me"],
                        campanas=CUENTA["campanas"],
                        ventas={"9911": "https://instagram.com/nadia/"})
    if r is not None:
        return r
    if crm_v2.es_envio(path):
        ENVIOS.append({"payload": kw.get("json")})
        return crm_v2.envio_ok()
    raise AssertionError(f"inesperado: {path}")


web._growi_request = fake_request
web._log_uso = lambda *a, **kw: None


class FakeRepo:
    @staticmethod
    def get_account_crm_config(account_id):
        if account_id != CUENTA["id"]:
            return None
        return {"crm_email": CUENTA["email"], "crm_password": "x",
                "crm_url": "https://crm.fake", "crm_proxy": "",
                "crm_idvendedor": CUENTA["guardado"], "crm_idventa": "",
                "crm_disponible": "150"}

    @staticmethod
    def guardar_idvendedor(account_id, idv):
        GUARDADOS.append((account_id, idv))
        CUENTA["guardado"] = idv
        return True

    @staticmethod
    def get_client_by_ig_username(ig, account_id):
        return None


web._repo = FakeRepo

print("\n== 1. Al loguearse se descubre y se guarda ==")
check("la cuenta arranca sin idvendedor", CUENTA["guardado"] == "")
web._refrescar_idvendedor(CUENTA["id"])
check("se guardó el idvendedor que dice el CRM", GUARDADOS == [(5, "702")], GUARDADOS)
check("y quedó en la config de la cuenta", CUENTA["guardado"] == "702", CUENTA["guardado"])
check("salió de /auth/me, un solo pedido", PEDIDOS == ["/api/v1/auth/me"], PEDIDOS)

print("\n== 2. El envío sale con la campaña del vendedor, no la del dueño ==")
ENVIOS.clear()
c = web.app.test_client()
with c.session_transaction() as s:
    s["logged_in"] = True
    s["stamp"] = web.SESSION_STAMP     # si no, la sesión se invalida y da 401
    s["account_id"] = CUENTA["id"]
    s["user_id"] = 1
    s["cred_key"] = web._guardar_credencial(CUENTA["id"], "x")
ORDEN = {"redsocial_id": "1", "prod": "Followers", "url": "u", "costo": 1.0,
         "cant_inicial": "10", "cantidad": "10", "programado": 0,
         "fecha_programada": None, "comentarios": [], "producto_id": "1"}
r = c.post("/api/enviar_trafico", json={"ordenes": [dict(ORDEN)], "url": "u",
                                        "client": "nadia"})
check("salió", r.status_code == 200 and bool(ENVIOS), (r.status_code, r.get_json()))
check("con la campaña de nadia", ENVIOS and ENVIOS[-1]["payload"]["venta_id"] == 9911,
      ENVIOS[-1]["payload"] if ENVIOS else None)
check("y sin ningún dato del dueño",
      ENVIOS and FACU not in json.dumps(ENVIOS[-1]["payload"])
      and "32600" not in json.dumps(ENVIOS[-1]["payload"]),
      ENVIOS[-1]["payload"] if ENVIOS else None)

print("\n== 3. El login no se rompe si el CRM falla ==")
GUARDADOS.clear()


def cae(method, path, account_id=None, **kw):
    raise _rq.exceptions.ConnectTimeout("CRM caído")


web._growi_request = cae
web._refrescar_idvendedor(CUENTA["id"])       # no debe lanzar
check("no lanza y no guarda nada", not GUARDADOS, GUARDADOS)
web._growi_request = fake_request

print("\n== 4. Si el CRM no dice el id, no inventa ni usa el del .env ==")
GUARDADOS.clear()
CUENTA["me"] = 0
web._refrescar_idvendedor(CUENTA["id"])
check("no guarda nada", not GUARDADOS, GUARDADOS)
CUENTA["me"] = 702

print("\n== 5. Se actualiza si el CRM cambia el id ==")
GUARDADOS.clear()
CUENTA["me"] = 999
web._refrescar_idvendedor(CUENTA["id"])
check("guarda el nuevo valor", GUARDADOS == [(5, "999")], GUARDADOS)
CUENTA["me"] = 702

print("\n== 6. El login lo dispara para cualquier cuenta ==")
import inspect                                                       # noqa: E402
src = inspect.getsource(web.login)
check("la ruta /login llama a _refrescar_idvendedor", "_refrescar_idvendedor" in src)
check("solo cuando hay cuenta (el admin no tiene)", 'user["account_id"]' in src)

print("\n== 7. Sin campañas, corta (no usa la campaña del dueño) ==")
ENVIOS.clear()
CUENTA["campanas"] = []
web._VENTAS_CACHE.clear()
r = c.post("/api/enviar_trafico", json={"ordenes": [dict(ORDEN)], "url": "u",
                                        "client": "nadia", "idventa": ""})
cuerpo = r.get_json() or {}
check("no manda nada", not ENVIOS, ENVIOS)
check("motivo sin_campania, para que elija una", cuerpo.get("motivo") == "sin_campania", cuerpo)
check("y el mensaje no menciona los ids del dueño",
      FACU not in json.dumps(cuerpo) and "32600" not in json.dumps(cuerpo), cuerpo)

print("\n" + ("TODO OK" if not FALLOS else f"FALLARON {len(FALLOS)}:\n  - " + "\n  - ".join(FALLOS)))
sys.exit(1 if FALLOS else 0)
