"""Inyecta una regresión a propósito y corre la prueba masiva.
Si la prueba sigue en verde, la prueba no sirve.

    python3 scripts/tests/mutante.py {precio|facu|genero|campos}
"""
import os
import runpy
import sys

sys.path.insert(0, '/app')
import app
MUT = sys.argv[1]
if MUT == "precio":
    # vuelve a creerle al front el costo para el corte por saldo
    app._costo_de = lambda api_ordenes, idventa, aid, declarado: declarado
elif MUT == "facu":
    _orig = app.resolver_venta
    def caido(account_id, ig, idventa_elegida=None, refrescar=False):
        r = _orig(account_id, ig, idventa_elegida, refrescar)
        return {**r, "idvendedor": "634", "idventa": "32600"}   # el bug original
    app.resolver_venta = caido
elif MUT == "genero":
    _a = app._ordenes.a_formato_api
    def sin_genero(*a, **kw):
        return [{k: v for k, v in o.items() if k != "cuentas_genero"} for o in _a(*a, **kw)]
    app._ordenes.a_formato_api = sin_genero                 # se pierde quién comenta
elif MUT == "campos":
    _a = app._ordenes.a_formato_api
    app._ordenes.a_formato_api = lambda o, *a, **kw: [
        {**x, "costo": o.get("costo")} for x in _a(o, *a, **kw)]   # viaja el costo del front
print(f"--- MUTACIÓN INYECTADA: {MUT} ---")
_masivo = '/tmp/test_masivo.py'
if not os.path.exists(_masivo):
    _masivo = os.path.join(os.path.dirname(__file__), "test_masivo.py")
runpy.run_path(_masivo, run_name='__main__')
