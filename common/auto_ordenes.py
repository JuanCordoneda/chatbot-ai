"""
Armado de las órdenes de un post SIN el navegador: lo usa el agente automático.

Hasta ahora todo esto lo hacía el front (webService/static/app.js) con el
vendedor delante: qué comentarios van como verificados y cuáles como comunes,
los dos turnos de los comunes, la cantidad al azar de cada rango sin repetir
una ya enviada, el piso de views, el "post flojo" y el goteo en tandas. Acá está
la misma lógica, función por función, para que el agente arme exactamente lo
que hubiera armado el vendedor apretando los botones.

Si cambia una regla en el front, cambiarla también acá: cada función dice de
cuál de app.js sale. Todo es puro (sin red ni base): quien llama le pasa el
catálogo, las cantidades ya usadas y la hora, y así se puede testear.

La salida son órdenes en la forma de `ordenes.normalizar_orden` (la "vieja"),
que es la que entiende el único camino de envío del webService.
"""
import random
import re
from datetime import datetime, timedelta

# Productos fijos de comentarios (irAOrdenes en app.js).
PROD_VERIFICADOS = (94, "Comentarios Reales Verificados")
PROD_COMUNES = (95, "Comentarios Reales")

# Tope de comunes por día: 40 por turno, dos turnos (TURNOS_MAX en app.js).
TURNOS_MAX = 80

RANGE_KEYS = ("likes", "views", "shares", "reposts", "saves", "reach")
VIEWS_POR_LIKE = 5

_HEADERS = {
    "mujeres": "mujeres", "mujer": "mujeres", "women": "mujeres", "female": "mujeres",
    "hombres": "hombres", "hombre": "hombres", "men": "hombres", "male": "hombres",
}


def genero_de_header(linea: str):
    """'mujeres' / 'hombres' si la línea ES un encabezado de género, None si es
    un comentario. Tolerante como generoDeHeader() del front: "**Mujeres:**",
    "women :"..."""
    s = (linea or "").strip().lower()
    s = re.sub(r"^[*_#>`~\s-]+", "", s)
    s = re.sub(r"[*_`~\s]+$", "", s)
    m = re.match(r"^([a-zñáéíóú]+)\s*:$", s)
    return _HEADERS.get(m.group(1)) if m else None


def _norm(t: str) -> str:
    return " ".join((t or "").split()).lower()


def comentarios_con_genero(lineas: list, client_gender) -> list:
    """[(texto, genero)] a partir de lo que devolvió la IA (con encabezados).

    Igual que agregarComentario() del front: cliente male/female → todo es de
    ese género; mixto → sin género (una sola lista)."""
    fijo = {"male": "hombres", "female": "mujeres"}.get(client_gender)
    mixto = fijo is None
    actual = None
    salida = []
    for linea in lineas or []:
        g = genero_de_header(linea)
        if g:
            actual = None if mixto else (fijo or g)
            continue
        texto = (linea or "").strip()
        if texto:
            salida.append((texto, None if mixto else (fijo or actual)))
    return salida


def _reconstruir(sel: list, mixto: bool) -> list:
    """La lista que viaja en la orden, con encabezados (reconstruir() de app.js).
    Mixto: sin encabezados y sin repetidos (el backend no los saca sin
    encabezados)."""
    if mixto:
        vistos, payload = set(), []
        for texto, _ in sel:
            clave = _norm(texto)
            if clave and clave not in vistos:
                vistos.add(clave)
                payload.append(texto)
        return payload
    mujeres = [t for t, g in sel if g == "mujeres"]
    hombres = [t for t, g in sel if g == "hombres"]
    sueltos = [t for t, g in sel if g not in ("mujeres", "hombres")]
    payload = []
    if mujeres:
        payload += ["mujeres:"] + mujeres
    if hombres:
        payload += ["hombres:"] + hombres
    return payload + sueltos


def _fmt(d: datetime) -> str:
    return d.strftime("%Y-%m-%d %H:%M")


def plan_turnos(ahora: datetime) -> list:
    """Las dos tandas de comunes: [(cuando, fechaProgramada), ...]. Copia de
    _turnosPlan(): mañana 09:00-15:30 → ahora + hoy 19:00; tarde 15:30-23:00 →
    ahora + mañana 10:00; fuera de horario → las dos programadas (10 y 19)."""
    m = ahora.hour * 60 + ahora.minute
    manana, tarde, noche = 9 * 60, 15 * 60 + 30, 23 * 60

    def a_hora(h, dias=0):
        return (ahora + timedelta(days=dias)).replace(hour=h, minute=0, second=0, microsecond=0)

    def prox(h):
        d = a_hora(h)
        return d if d > ahora else d + timedelta(days=1)

    if manana <= m < tarde:
        return [("ahora", ""), ("programar", _fmt(a_hora(19)))]
    if tarde <= m < noche:
        return [("ahora", ""), ("programar", _fmt(a_hora(10, 1)))]
    return [("programar", _fmt(prox(10))), ("programar", _fmt(prox(19)))]


def _orden_comentarios(payload, prod, cuando, fecha, url, turno=None) -> dict:
    return {
        "redsocial": "Instagram",
        "redsocialId": "1",
        "productoId": prod[0],
        "productoNombre": prod[1],
        "cantidad": sum(1 for c in payload if not genero_de_header(c)),
        "link": url,
        "cuando": cuando,
        "fechaProgramada": fecha,
        "obs": "",
        "tipo": "comentarios",
        "comentarios": payload,
        "turno": turno,
    }


def ordenes_de_comentarios(lineas: list, objetivos: dict, client_gender, url: str,
                           ahora: datetime, rng=random) -> list:
    """Elige los verificados y los comunes de la tanda y arma sus órdenes.

    El vendedor marca N verificados y M comunes de la lista (los números los
    sortea el backend por post: `objetivos`). Acá se eligen al azar, que es lo
    que hace el 🎲 del front. Verificados: una orden "ahora" (producto 94).
    Comunes: partidos 50/50 en los dos turnos (95), con tope de 80.
    """
    mixto = client_gender not in ("male", "female")
    todos = comentarios_con_genero(lineas, client_gender)
    rng.shuffle(todos)

    def _n(k):
        try:
            return max(0, int((objetivos or {}).get(k) or 0))
        except (TypeError, ValueError):
            return 0

    n_verif = min(_n("verificados"), len(todos))
    verif, resto = todos[:n_verif], todos[n_verif:]
    comunes = resto[:min(_n("comunes"), len(resto), TURNOS_MAX)]

    ordenes = []
    if verif:
        ordenes.append(_orden_comentarios(_reconstruir(verif, mixto), PROD_VERIFICADOS,
                                          "ahora", "", url))
    if comunes:
        (c1, f1), (c2, f2) = plan_turnos(ahora)
        mitad = (len(comunes) + 1) // 2   # impar: la de más va en la primera
        hay_dos = len(comunes) > mitad
        ordenes.append(_orden_comentarios(_reconstruir(comunes[:mitad], mixto), PROD_COMUNES,
                                          c1, f1, url, "1/2" if hay_dos else None))
        if hay_dos:
            ordenes.append(_orden_comentarios(_reconstruir(comunes[mitad:], mixto),
                                              PROD_COMUNES, c2, f2, url, "2/2"))
    return ordenes


# ── Comentarios de panel (Comments 1759 JAP) ──────────────────────────────────
# Pedido de Facu (dic-26): que el paquete por post incluya comentarios por el
# producto de PANEL del CRM. Sus textos son los generados que sobraron después
# de verificados y comunes (_comentariosSinUsar en app.js); la cantidad la
# sortea el backend por post junto con los otros objetivos (`objetivos.panel`).

PROD_PANEL_DEFECTO = 162      # Comments 1759 JAP


def producto_de_panel(catalogo: list, prod_id=None):
    """El producto de panel del paquete (_productoDePanel en app.js): el elegido
    en la ficha si sigue en el catálogo; si no, el 1759; si no, el primero de
    panel que haya. None si el catálogo no tiene ninguno."""
    de_panel = [p for p in (catalogo or [])
                if p.get("comentarios_en_observacion") and not p.get("escomentario")]
    for pid in (prod_id, PROD_PANEL_DEFECTO):
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            continue
        p = next((x for x in de_panel if x.get("id") == pid), None)
        if p:
            return p
    return de_panel[0] if de_panel else None


def sobrantes(lineas: list, ordenes_coms: list) -> list:
    """Los generados que no fueron a ninguna orden de comentarios, sin
    encabezados ni repetidos (_comentariosSinUsar en app.js)."""
    usados = {_norm(c) for o in (ordenes_coms or []) for c in (o.get("comentarios") or [])}
    out, vistos = [], set()
    for linea in lineas or []:
        if genero_de_header(linea):
            continue
        texto = " ".join(str(linea or "").split())
        clave = _norm(texto)
        if not texto or clave in usados or clave in vistos:
            continue
        vistos.add(clave)
        out.append(texto)
    return out


def orden_de_panel(libres: list, objetivos: dict, panel_cfg: dict, catalogo: list,
                   url: str, rng=random):
    """La orden de comentarios de panel del post, en forma de CRM vieja (la
    misma que las de rangos), o None si no corresponde o no hay textos.

    Si sobraron menos que el objetivo, va con los que haya: mejor 8 comentarios
    que ninguno, y el vendedor lo ve en la aprobación."""
    try:
        n = max(0, int((objetivos or {}).get("panel") or 0))
    except (TypeError, ValueError):
        n = 0
    prod = producto_de_panel(catalogo, (panel_cfg or {}).get("prod_id"))
    if not n or not prod or not libres:
        return None
    lista = list(libres)
    rng.shuffle(lista)
    lista = lista[:n]
    return {
        "redsocial_id": "1",
        "redsocial": "Instagram",
        "producto_id": prod.get("id"),
        "prod": prod.get("nombre"),
        "demora": " - ",
        "url": url,
        "costo": 0,
        "obs": "\n".join(lista),
        "cant_inicial": str(len(lista)),
        "cantidad": str(len(lista)),
        "programado": 0,
        "fecha_programada": None,
        # La lista también va aparte: es lo que manda el CRM nuevo (ver
        # a_formato_api) y lo que muestra la página de aprobación.
        "comentarios": lista,
        "_tipo": "panel",
        "_flojo": False,
        "_parte": None,
        "_faltan": max(0, n - len(lista)),
    }


# ── Tráfico desde los rangos de la ficha ──────────────────────────────────────

def tipo_producto(nombre: str):
    """_tipoProducto() del front (y _tipo_producto del webService)."""
    n = (nombre or "").lower()
    if "like" in n or "me gusta" in n:
        return "likes"
    if any(k in n for k in ("view", "reproduc", "visualiz", "vista")):
        return "views"
    if any(k in n for k in ("repost", "reposte", "requeteo")):
        return "reposts"
    if any(k in n for k in ("save", "guardad", "guardar")):
        return "saves"
    if any(k in n for k in ("reach", "alcance")):
        return "reach"
    if "share" in n or "compart" in n:
        return "shares"
    return None


def producto_de_rango(catalogo: list, tipo: str, prod_id=None):
    """El producto de una entrada de rango: la calidad fijada en la ficha si
    sigue en el catálogo, si no el producto BASE del tipo ("Likes", no "Likes
    1178 JAP"). _productoElegido + _productoDeTipo del front."""
    if prod_id not in (None, ""):
        for p in catalogo or []:
            if str(p.get("id")) == str(prod_id):
                return p
    candidatos = [p for p in catalogo or [] if tipo_producto(p.get("nombre")) == tipo]
    if not candidatos:
        return None
    for p in candidatos:
        if (str(p.get("nombre") or "").split("(")[0]).strip().lower() == tipo:
            return p
    return candidatos[0]


def tirar_del_rango(r: dict, usadas: set, bajon=None, rng=random) -> dict:
    """Una cantidad al azar del rango que no se le haya mandado ya al cliente
    (_tirarDelRango). Con post flojo, el rango pasa a ser un % del mínimo."""
    lo, hi = int(r["min"]), int(r["max"])
    lo, hi = min(lo, hi), max(lo, hi)
    flojo = bool(bajon and bajon.get("pct_min") and bajon.get("pct_max"))
    if flojo:
        base = lo
        lo = max(1, round(base * bajon["pct_min"] / 100))
        hi = max(lo, round(base * bajon["pct_max"] / 100))
    # Rangos de 100k+ números: no hace falta listarlos todos para evitar los
    # usados, que son pocos. Se tira y se reintenta.
    libres = (hi - lo + 1) - sum(1 for u in usadas if lo <= u <= hi)
    agotado = libres <= 0
    val = rng.randint(lo, hi)
    if not agotado:
        while val in usadas:
            val = rng.randint(lo, hi)
    usadas.add(val)
    return {"val": val, "agotado": agotado, "flojo": flojo}


def partir(cantidad: int, n: int) -> list:
    """calcularSplitPartes(): reparte el resto en las primeras tandas."""
    base, resto = divmod(cantidad, n)
    return [base + (1 if i < resto else 0) for i in range(n)]


def ordenes_de_rangos(ranges: dict, catalogo: list, usadas: dict, url: str,
                      ahora: datetime, bajon=None, rng=random) -> list:
    """Una orden por cada entrada de rango de la ficha (_precrearOrdenesDeRangos),
    ya en forma de CRM vieja (la que arma _enviarTraficoAlCrm).

    `usadas`: {tipo: set(cantidades ya enviadas a este cliente)}; se actualiza.
    """
    ordenes = []
    total_likes = 0
    for tipo in RANGE_KEYS:
        entradas = (ranges or {}).get(tipo) or []
        if isinstance(entradas, dict):
            entradas = [entradas]
        for r in entradas:
            if not r or r.get("min") is None or r.get("max") is None:
                continue
            prod = producto_de_rango(catalogo, tipo, r.get("prod_id"))
            if not prod:
                continue
            tiro = tirar_del_rango(r, usadas.setdefault(tipo, set()), bajon, rng)
            val = tiro["val"]
            if tipo == "likes":
                total_likes += val
            if tipo == "views":
                val = max(val, total_likes * VIEWS_POR_LIKE)
            try:
                n = int(r.get("split") or 1)
            except (TypeError, ValueError):
                n = 1
            n = n if n in (3, 5) else 1
            try:
                cada_min = int(r.get("cada_min") or 120)
            except (TypeError, ValueError):
                cada_min = 120
            partes = partir(val, n) if n > 1 else [val]
            for t, cant in enumerate(partes):
                programada = n > 1 and t > 0
                ordenes.append({
                    "redsocial_id": "1",
                    "redsocial": "Instagram",
                    "producto_id": prod.get("id"),
                    "prod": prod.get("nombre"),
                    "demora": " - ",
                    "url": url,
                    "costo": 0,
                    "obs": "",
                    "cant_inicial": str(cant),
                    "cantidad": str(cant),
                    "programado": 1 if programada else 0,
                    "fecha_programada": (_fmt(ahora + timedelta(minutes=t * cada_min))
                                         if programada else None),
                    "comentarios": [],
                    # Solo para mostrar en la página de aprobación; el CRM no
                    # los mira.
                    "_tipo": tipo,
                    "_flojo": tiro["flojo"],
                    "_parte": f"{t + 1}/{n}" if n > 1 else None,
                })
    return ordenes
