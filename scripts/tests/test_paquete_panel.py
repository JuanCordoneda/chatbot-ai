"""
Comentarios de panel en el paquete por post (pedido de Facu, dic-26): backend.

  - la ficha guarda `comentarios.panel` con su rango y su producto, con tope;
  - el objetivo de panel se sortea por post junto con verificados y comunes;
  - se le pide a la IA esa cantidad DE MÁS, para que sobren textos para el panel;
  - un cliente que solo manda panel (verificados y comunes en 0-0) igual genera;
  - el agente arma la orden solo con sobrantes y, si faltan, va con los que hay.
El front (la misma regla en app.js) está en test_paquete_panel.js; el ciclo
completo del agente con el panel, en test_agente_auto.py.

    PYTHONPATH=.:webService:openAIService python3 scripts/tests/test_paquete_panel.py
"""
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "openAIService"))
sys.path.insert(0, os.path.dirname(__file__))

from common import auto_ordenes as A, ordenes as ordmod, repository as repo  # noqa: E402
import crm_v2                                                                  # noqa: E402

FALLOS = []


def check(nombre, cond, detalle=""):
    print(("  OK   " if cond else "  FALLA") + f" {nombre}" +
          (f"\n         → {detalle}" if detalle and not cond else ""))
    if not cond:
        FALLOS.append(nombre)


print("\n== 1. La ficha ==")
r = repo._norm_ranges({"comentarios": {"verificados": {"min": 3, "max": 5},
                                       "panel": {"min": 10, "max": 20, "prod_id": "162",
                                                 "prod_nombre": "Comments 1759 JAP"}}})
check("guarda el panel con rango y producto",
      r["comentarios"]["panel"] == {"min": 10, "max": 20, "prod_id": "162",
                                    "prod_nombre": "Comments 1759 JAP"}, r)
r = repo._norm_ranges({"comentarios": {"panel": {"min": 50, "max": 500}}})
check("tope de 60 por post", r["comentarios"]["panel"] == {"min": 50, "max": 60}, r)
r = repo._norm_ranges({"comentarios": {"panel": {"min": 5, "max": 8, "prod_id": "x; drop"}}})
check("un prod_id que no es número no se guarda", "prod_id" not in r["comentarios"]["panel"], r)
r = repo._norm_ranges({"comentarios": {"panel": {"min": 9, "max": 4}}})
check("rango invertido se da vuelta", r["comentarios"]["panel"] == {"min": 4, "max": 9}, r)

print("\n== 2. Sorteo y pedido a la IA ==")
import langchainService as ls                                       # noqa: E402
cfg = {"comentarios": {"verificados": {"min": 5, "max": 5}, "comunes": {"min": 20, "max": 20},
                       "panel": {"min": 10, "max": 15}}}
tiros = [ls._objetivos_comentarios(cfg)["panel"] for _ in range(500)]
check("el objetivo de panel sale dentro del rango", min(tiros) >= 10 and max(tiros) <= 15
      and len(set(tiros)) > 1, (min(tiros), max(tiros)))
sin = ls._cantidad_a_pedir({"verificados": 5, "comunes": 20})
con = ls._cantidad_a_pedir({"verificados": 5, "comunes": 20, "panel": 12})
check("con panel se piden más comentarios (12 × reserva)", con - sin >= 12, (sin, con))
check("el tope de la tanda se corre con el panel",
      ls._cantidad_a_pedir({"verificados": 40, "comunes": 80, "panel": 40}) > ls._MAX_PEDIDO,
      ls._cantidad_a_pedir({"verificados": 40, "comunes": 80, "panel": 40}))
solo_panel = {"comentarios": {"verificados": {"min": 0, "max": 0}, "comunes": {"min": 0, "max": 0},
                              "panel": {"min": 10, "max": 10}}}
check("solo panel: igual genera comentarios", ls._sin_comentarios(solo_panel) is False)
check("y se pide lo del panel", ls._cantidad_a_pedir(ls._objetivos_comentarios(solo_panel)) >= 10)
nada = {"comentarios": {"verificados": {"min": 0, "max": 0}, "comunes": {"min": 0, "max": 0}}}
check("sin nada (0-0 y sin panel): no genera, como antes", ls._sin_comentarios(nada) is True)

print("\n== 3. El agente arma la orden con sobrantes ==")
lineas = ["mujeres:", "a", "b", "c", "d", "e", "f", "g", "h", "i"]
coms = A.ordenes_de_comentarios(lineas, {"verificados": 2, "comunes": 3}, None,
                                "https://www.instagram.com/p/X/", A.datetime(2026, 12, 4, 12),
                                rng=random.Random(1))
usados = {c for o in coms for c in o["comentarios"]}
libres = A.sobrantes(lineas, coms)
check("sobrantes: sin encabezados, sin repetidos, sin los usados",
      len(libres) == 4 and not (set(libres) & usados) and "mujeres:" not in libres, libres)
check("un sobrante repetido (con otros espacios/mayúsculas) cuenta una vez",
      A.sobrantes(["x", " X ", "hombres:", "y"], []) == ["x", "y"], A.sobrantes(["x", " X ", "hombres:", "y"], []))
o = A.orden_de_panel(libres, {"panel": 3}, {}, crm_v2.CATALOGO, "u", rng=random.Random(2))
check("3 por el 1759", o and o["producto_id"] == 162 and o["cantidad"] == "3"
      and len(o["comentarios"]) == 3 and not o["_faltan"], o)
o = A.orden_de_panel(libres, {"panel": 10}, {}, crm_v2.CATALOGO, "u")
check("faltan: va con los 4 que hay y lo dice", o and o["cantidad"] == "4" and o["_faltan"] == 6, o)
check("sin objetivo no arma", A.orden_de_panel(libres, {}, {}, crm_v2.CATALOGO, "u") is None)
check("sin producto de panel no arma",
      A.orden_de_panel(libres, {"panel": 3}, {}, [p for p in crm_v2.CATALOGO if p["id"] != 162], "u") is None)
api = ordmod.a_formato_api(A.orden_de_panel(libres, {"panel": 3}, {}, crm_v2.CATALOGO, "u"),
                           crm_v2.CATALOGO)
check("al CRM va como lista de 3", len(api) == 1 and api[0]["cantidad"] == 3
      and len(api[0]["comentarios"]) == 3, api)

print("\n" + ("TODO OK" if not FALLOS else f"FALLARON {len(FALLOS)}:\n  - " + "\n  - ".join(FALLOS)))
sys.exit(1 if FALLOS else 0)
