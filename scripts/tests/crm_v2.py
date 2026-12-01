"""CRM falso con la forma de la API nueva de Growi (/api/v1, desde el 01/12/26).

Los tests reemplazan `web._growi_request` por un falso que contesta según la
ruta. Este módulo contesta las CONSULTAS de apoyo que el envío hace antes de
mandar (catálogo, reloj, cotización, campañas, usuario), para que cada test
solo tenga que ocuparse de lo que le importa: qué pasa con POST /trafico/enviar.

    r = crm_v2.consulta(path, kw)
    if r is not None:
        return r
"""
import json
from urllib.parse import parse_qs, urlparse

# Los productos que usan los tests, con los ids reales del CRM.
CATALOGO = [
    {"id": 1, "nombre": "Followers", "categoria": "Followers",
     "escomentario": False, "comentarios_en_observacion": False, "cant_min": 10, "cant_max": 3500},
    {"id": 2, "nombre": "Likes", "categoria": "Likes",
     "escomentario": False, "comentarios_en_observacion": False, "cant_min": 10, "cant_max": 50000},
    {"id": 94, "nombre": "Comentarios Reales Verificados", "categoria": "Comments",
     "escomentario": True, "comentarios_en_observacion": False, "cant_min": None, "cant_max": None},
    {"id": 95, "nombre": "Comentarios Reales", "categoria": "Comments",
     "escomentario": True, "comentarios_en_observacion": False, "cant_min": None, "cant_max": None},
    {"id": 162, "nombre": "Comments 1759 JAP", "categoria": "Comments",
     "escomentario": False, "comentarios_en_observacion": True, "cant_min": 1, "cant_max": 50000},
]


class Resp:
    def __init__(self, payload=None, status=200, url="https://crm.fake/api/v1/x"):
        self._payload, self.status_code = payload, status
        self.text = json.dumps(payload if payload is not None else {})
        self.url = url
        self.headers = {"Content-Type": "application/json"}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.exceptions.HTTPError(f"HTTP {self.status_code}", response=self)


def campana(idventa, nombre="cliente", disponible=100.0, idvendedor=1219,
            fecha="2026-11-01T15:00:00.000000Z"):
    """Una fila de GET /trafico/campanas."""
    return {"venta_id": int(idventa), "fecha": fecha, "nombre": nombre,
            "estado_venta": "Confirmado",
            "vendedor": {"id": int(idvendedor), "nombre": "V", "apellido": "D"},
            "disponible": disponible, "contratado": disponible, "monto": disponible * 10}


def costo_fijo(precio):
    """Cotización que cobra `precio` por orden, salvo los comentarios del equipo
    (94/95), que no cuestan: es lo que hace el CRM real."""
    return lambda producto_id, cantidad: 0 if producto_id in (94, 95) else precio


def _params(path, kw):
    q = {k: v[0] for k, v in parse_qs(urlparse(path).query).items()}
    q.update({k: str(v) for k, v in (kw.get("params") or {}).items()})
    return q


def consulta(path, kw=None, *, costo=None, campanas=None, ventas=None, me_id=1219,
             antiguas=None):
    """Respuesta para las consultas de apoyo, o None si `path` no es una.

    `campanas`: filas de /trafico/campanas (activas); `antiguas`: las que se
    suman con antiguas=1 (por defecto, ninguna más). `ventas`: {idventa:
    cliente_url} para /ventas. `costo(producto_id, cantidad)` → costo de la
    orden (por defecto 0)."""
    kw = kw or {}
    ruta = urlparse(path).path
    if ruta.endswith("/trafico/reloj"):
        return Resp({"data": {"ahora": "2026-08-10T11:00:00-03:00",
                              "min_programada": "2026-08-10T11:45:00-03:00"}})
    if ruta.endswith("/trafico/lookups/rrss"):
        return Resp({"data": [{"id": 1, "nombre": "Instagram", "abr": "IG"}]})
    if ruta.endswith("/trafico/lookups/productos"):
        return Resp({"data": CATALOGO})
    if ruta.endswith("/trafico/cotizar"):
        p = _params(path, kw)
        pid, cant = int(p.get("producto_id") or 0), int(p.get("cantidad") or 0)
        valor = costo(pid, cant) if costo else 0
        return Resp({"data": {"costo": valor, "partes": 1, "sin_precio": False,
                              "demora": 60, "cant_min": 10, "cant_max": 3500}})
    if ruta.endswith("/trafico/campanas"):
        filas = list(campanas or [])
        if _params(path, kw).get("antiguas"):
            filas += list(antiguas or [])
        return Resp({"data": filas, "meta": {"current_page": 1, "last_page": 1,
                                             "total": len(filas)}})
    if ruta.endswith("/auth/me"):
        return Resp({"data": {"id": me_id, "perfil": "Vendedor"}})
    if ruta.endswith("/ventas"):
        filas = [{"id": int(i), "cliente_url": u} for i, u in (ventas or {}).items()]
        return Resp({"data": filas, "current_page": 1, "last_page": 1})
    if "/ventas/" in ruta:
        vid = ruta.rsplit("/", 1)[-1]
        u = (ventas or {}).get(vid) or (ventas or {}).get(int(vid) if vid.isdigit() else vid)
        if u is None:
            return Resp({"message": f"No query results for model [App\\Models\\Venta] {vid}"}, 404)
        return Resp({"data": {"id": int(vid), "cliente_url": u}})
    return None


def es_envio(path):
    return urlparse(path).path.endswith("/trafico/enviar")


def envio_ok(insertadas=1):
    """Lo que contesta POST /trafico/enviar cuando todo sale."""
    return Resp({"insertadas": insertadas, "inmediatas": insertadas,
                 "resumen": {"aprobadas": insertadas, "en_espera": 0, "sin_asignar": 0,
                             "programadas": 0, "duplicadas_omitidas": 0},
                 "avisos": []})
