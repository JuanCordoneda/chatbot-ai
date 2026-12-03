"""
Que se cuente todo bien: cantidades, costos y lo que entró.

  - los comentarios de panel se cuentan IGUAL en el front (lo que ve y paga el
    vendedor) y en el backend (lo que va al CRM): mismo JS de app.js contra
    common/ordenes.py, con las listas pegadas más raras;
  - el costo de una orden se calcula con la tarifa de Growi y es lineal, así
    que las partes de un split suman exactamente el total;
  - una tanda que el CRM descartó entera por duplicada no es un fallo;
  - el consumo solo se anota si entró TODO lo enviado (un comentario con dos
    géneros son dos órdenes en Growi);
  - el envío informa cuántas órdenes le llegaron al CRM.

    PYTHONPATH=.:webService python3 scripts/tests/test_cuentas.py
"""
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, "/app")

import requests as _rq                                              # noqa: E402


def _prohibido(*a, **kw):
    raise AssertionError(f"SALIDA A LA RED REAL BLOQUEADA: {a[:2]}")


_rq.Session.request = _prohibido
_rq.request = _prohibido

import app as web                                                   # noqa: E402
import crm_v2                                                       # noqa: E402
from common import ordenes as ordmod                                # noqa: E402

FALLOS = []


def check(nombre, cond, detalle=""):
    print(("  OK   " if cond else "  FALLA") + f" {nombre}" +
          (f"\n         → {detalle}" if detalle and not cond else ""))
    if not cond:
        FALLOS.append(nombre)


_js_path = "/app/static/app.js"
if not os.path.exists(_js_path):
    _js_path = os.path.join(os.path.dirname(__file__), "..", "..",
                            "webService", "static", "app.js")
JS = open(_js_path).read()


def funcion_js(nombre):
    """El código de una función top-level de app.js, tal cual está."""
    m = re.search(rf"^function {nombre}\(.*?^}}", JS, re.S | re.M)
    assert m, nombre
    return m.group(0)


def correr_js(codigo):
    out = subprocess.run(["node", "-e", codigo], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


print("\n== 1. Comentarios de panel: front y backend cuentan igual ==")
LISTAS = [
    "uno\ndos\ntres",
    "uno\r\ndos\r\n\r\ntres\r\n",
    "  uno  \n\n   \ndos\t\n",
    "uno\n \ndos",                      # no-break space de un copy-paste
    "uno sigue en la misma línea\ndos",  # separador de línea unicode
    "mujeres:\nlinda\nHOMBRES:\ncapo",        # encabezados de género pegados
    "emoji 🙂\n ñandú \n\n",
    "\n\n\n",
    "x" * 300 + "\n" + "y",
]
cuentas_js = correr_js(funcion_js("_lineasComentariosObs") +
                       f"\nconsole.log(JSON.stringify({json.dumps(LISTAS)}.map(t => _lineasComentariosObs(t).length)))")
PANEL = next(p for p in crm_v2.CATALOGO if p["id"] == 162)
for texto, n_js in zip(LISTAS, cuentas_js):
    orden = {"redsocial_id": "1", "producto_id": 162, "url": "u", "obs": texto,
             "cantidad": str(n_js), "comentarios": []}
    salida = ordmod.a_formato_api(orden, crm_v2.CATALOGO)
    n_back = salida[0]["cantidad"] if salida else 0
    check(f"{texto[:24]!r}: front {n_js} = backend {n_back}", n_js == n_back)
    if salida:
        check("   y la cantidad es el largo de la lista que viaja",
              salida[0]["cantidad"] == len(salida[0]["comentarios"]))

print("\n== 2. El costo es la tarifa de Growi, lineal ==")
costo_js = correr_js(funcion_js("_costoConTarifa") + """
const it = {precio: {costo: 3.55, cantidad: 1000}};
const total = _costoConTarifa(it, 1000);
const partes = [334, 333, 333].map(p => total * (p / 1000));
console.log(JSON.stringify({
  mil: total, cien: _costoConTarifa(it, 100), raro: _costoConTarifa(it, 137),
  suma_partes: partes.reduce((a, b) => a + b, 0),
  comentario: _costoConTarifa({comentario: true}, 50),
  sin_precio: _costoConTarifa({}, 50),
  sin_producto: _costoConTarifa(null, 50),
}));""")
check("1000 followers a $3,55 c/1000 = $3,55", abs(costo_js["mil"] - 3.55) < 1e-9, costo_js)
check("100 = $0,355 (lo que cotiza Growi)", abs(costo_js["cien"] - 0.355) < 1e-9, costo_js)
check("137 = $0,48635", abs(costo_js["raro"] - 0.48635) < 1e-9, costo_js)
check("las partes de un split suman el total", abs(costo_js["suma_partes"] - 3.55) < 1e-9, costo_js)
check("comentarios del equipo: $0", costo_js["comentario"] == 0, costo_js)
check("sin precio cargado: $0 (no suma, como en Growi)", costo_js["sin_precio"] == 0, costo_js)
check("sin producto: no inventa (null)", costo_js["sin_producto"] is None, costo_js)
check("el costo de la orden sale de la tarifa al agregarla",
      "_costoConTarifa(_productoActual(), cantidad) ?? _lastCosto" in JS)

print("\n== 3. Duplicadas: el CRM descartó todo a propósito ==")
r = ordmod.interpretar_envio(200, {"insertadas": 0, "resumen": {"duplicadas_omitidas": 2},
                                   "avisos": []})
check("no es un fallo", r["success"] and not r["errors"], r)
check("y dice cuántas", r["duplicadas"] == 2, r)
r = ordmod.interpretar_envio(200, {"insertadas": 0, "resumen": {}, "avisos": []})
check("cero insertadas sin duplicadas SÍ es un fallo", not r["success"] and r["errors"], r)
check("el front cuenta las duplicadas del CRM nuevo",
      "r.duplicadas != null" in JS and "dupDe(rc) + dupDe(rt)" in JS)

print("\n== 4. Consumo: solo si entró todo lo que se mandó ==")
USOS = []
web._log_uso = lambda accion, **kw: USOS.append(kw)
UNA = [{"prod": "Comentarios Reales", "cantidad": "3"}]
web._registrar_uso_de_ordenes("publicar", UNA, {"success": True, "insertadas": 1,
                                                "enviadas": 2, "duplicadas": 0})
check("comentario partido en 2 géneros y entró 1: no se anota", not USOS, USOS)
USOS.clear()
web._registrar_uso_de_ordenes("publicar", UNA, {"success": True, "insertadas": 2,
                                                "enviadas": 2, "duplicadas": 0})
check("entraron las 2: se anota", len(USOS) == 1, USOS)
USOS.clear()
web._registrar_uso_de_ordenes("publicar", UNA, {"success": True, "insertadas": 1,
                                                "enviadas": 2, "duplicadas": 1})
check("1 entró y 1 ya estaba (duplicada): se anota", len(USOS) == 1, USOS)

print("\n== 5. El envío informa cuántas órdenes le llegaron al CRM ==")
ENVIADO = []


def crm(method, path, account_id=None, **kw):
    r = crm_v2.consulta(path, kw)
    if r is not None:
        return r
    if crm_v2.es_envio(path):
        ENVIADO.append(kw.get("json"))
        return crm_v2.envio_ok(len(kw["json"]["ordenes"]))
    raise AssertionError(path)


web._growi_request = crm
web._cuenta_tiene_crm_propio = lambda aid: True
web._account_crm_cfg = lambda aid: {"crm_url": "https://crm.fake", "crm_email": "v@d",
                                    "crm_password": "x"}
web.resolver_venta = lambda a, i, idventa_elegida=None, refrescar=False: {
    "idventa": "8811", "idvendedor": "1219", "origen": "auto", "detalle": "", "saldo": 50.0}
cli = web.app.test_client()
with cli.session_transaction() as s:
    s["logged_in"] = True
    s["stamp"] = web.SESSION_STAMP
    s["account_id"] = 7
    s["cred_key"] = web._guardar_credencial(7, "x")
COMS = ["mujeres:", "linda", "reina", "hombres:", "capo"]
r = cli.post("/api/publicar", json={"url": "u", "comentarios": COMS, "client": "x", "ordenes": [
    {"tipo": "comentarios", "redsocialId": "1", "productoId": 95, "productoNombre": "Comentarios Reales",
     "link": "u", "cantidad": 3, "cuando": "ahora", "comentarios": COMS}]})
res = (r.get_json() or {}).get("resultado") or {}
check("una tarjeta → 2 órdenes en Growi (f y m)",
      ENVIADO and sorted(o.get("cuentas_genero") for o in ENVIADO[-1]["ordenes"]) == ["f", "m"],
      ENVIADO[-1] if ENVIADO else None)
check("y el resultado dice enviadas=2", res.get("enviadas") == 2, res)
check("con 3 comentarios entre las dos", sum(o["cantidad"] for o in ENVIADO[-1]["ordenes"]) == 3,
      ENVIADO[-1] if ENVIADO else None)

print("\n" + ("TODO OK" if not FALLOS else f"FALLARON {len(FALLOS)}:\n  - " + "\n  - ".join(FALLOS)))
sys.exit(1 if FALLOS else 0)
