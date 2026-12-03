"""
Armado de las órdenes que van al CRM (POST /api/v1/trafico/enviar).

Vive en `common/` porque lo necesitan los DOS servicios: el webService, que es
quien manda las órdenes del panel (comentarios y tráfico), y el openAIService,
que sigue teniendo el flujo del bot de WhatsApp. Antes esto estaba solo en
openAIService/modules/growi_client.py, y esa duplicación fue justamente el bug:
los comentarios se mandaban con las credenciales globales del .env y terminaban
imputados a otro vendedor.

Acá va únicamente lo que no toca la red: mezclar comentarios y pasar una orden
del formato del frontend al que espera el CRM.
"""
import random

# Encabezados que el CRM usa para saber el género de cada bloque de comentarios.
# La IA los emite como líneas sueltas dentro de la lista (ej: "mujeres:").
_HEADERS_GENERO = {"mujeres:", "hombres:"}


def es_header_genero(linea: str) -> bool:
    return (linea or "").strip().lower() in _HEADERS_GENERO


def mezclar_comentarios(comentarios: list) -> list:
    """
    Mezcla los comentarios seleccionados antes de enviarlos para que no se
    publiquen siempre en el orden en que la IA los generó.

    Si vienen segmentados por género (líneas "mujeres:" / "hombres:"), la salida
    queda SIEMPRE con un solo bloque por género y en este orden: "mujeres:" y
    sus comentarios, después "hombres:" y los suyos. Se baraja solo dentro de
    cada bloque, así el CRM sigue sabiendo de qué género es cada comentario.
    Antes los encabezados se dejaban fijos donde venían, y una lista con
    "mujeres: / hombres: / mujeres:" llegaba así al CRM (orden 3020069).
    De paso se tiran los comentarios repetidos (mismo texto, sin distinguir
    mayúsculas ni espacios): es el último filtro antes de publicar.

    Si no hay encabezados, baraja toda la lista sin sacar repetidos: es el caso
    del modo palabra clave, donde repetir la misma palabra ES el pedido.
    """
    comentarios = list(comentarios or [])
    if not any(es_header_genero(c) for c in comentarios):
        random.shuffle(comentarios)
        return comentarios

    sueltos: list = []   # antes del primer encabezado: sin género
    secciones = {"mujeres:": [], "hombres:": []}
    vistos: set = set()
    actual = sueltos
    for c in comentarios:
        if es_header_genero(c):
            actual = secciones[c.strip().lower()]
            continue
        clave = " ".join((c or "").split()).casefold()
        if not clave or clave in vistos:
            continue
        vistos.add(clave)
        actual.append(c)

    resultado: list = []
    random.shuffle(sueltos)
    resultado.extend(sueltos)
    for header, grupo in secciones.items():
        if grupo:
            random.shuffle(grupo)
            resultado.append(header)
            resultado.extend(grupo)
    return resultado


def normalizar_orden(o: dict, disponible: float, comentarios: list) -> dict:
    """
    El frontend manda las órdenes con su forma "cruda" (redsocialId, productoNombre,
    link, cuando, fechaProgramada, etc.). El CRM espera otra forma de campos
    (redsocial_id, prod, url, cant_inicial, programado, fecha_programada, ...).
    Si la orden ya viene en forma de CRM (tiene "url"), se respeta tal cual salvo
    que le falten los textos de los comentarios generados por IA.

    Cada orden de comentarios usa SU propia lista si la trae (caso verificados +
    no verificados, que son dos órdenes con distintos textos); si no la trae, cae
    a la lista global `comentarios`. En ambos casos se mezcla respetando los
    encabezados de género.
    """
    def _coms_de(orden):
        return mezclar_comentarios(orden.get("comentarios") or comentarios)

    def _tope(cant, coms):
        """Si mezclar_comentarios tiró repetidos, la orden no puede seguir
        pidiendo (y cobrando) la cantidad original."""
        reales = sum(1 for c in coms if not es_header_genero(c))
        try:
            return str(min(int(cant), reales)) if reales else str(cant)
        except (TypeError, ValueError):
            return cant

    if "url" in o:
        if o.get("tipo") == "comentarios":
            coms = _coms_de(o)
            o = {**o, "comentarios": coms}
            for campo in ("cantidad", "cant_inicial"):
                if campo in o:
                    o[campo] = _tope(o[campo], coms)
        return o

    cantidad = o.get("cantidad", 0)
    coms = _coms_de(o) if o.get("tipo") == "comentarios" else []
    if coms:
        cantidad = _tope(cantidad, coms)
    cuando = o.get("cuando", "ahora")
    programado = 1 if cuando not in ("ahora", None) else 0

    return {
        "redsocial_id": o.get("redsocialId") or o.get("redsocial_id"),
        "redsocial":    o.get("redsocial"),
        # Campo NUESTRO, no del CRM: lo usa el backend para preguntarle el precio
        # real a obtenercostotrafico.php y no confiar en el que mandó el
        # navegador. Se saca del payload justo antes de enviarlo.
        "producto_id":  o.get("productoId") or o.get("producto_id"),
        "prod":         o.get("productoNombre") or o.get("prod"),
        "demora":       " - ",
        "url":          o.get("link") or o.get("url") or "",
        "costo":        o.get("costo") or 0,
        "obs":          o.get("obs", ""),
        "cant_inicial": str(cantidad),
        "cantidad":     str(cantidad),
        "programado":   programado,
        "fecha_programada": o.get("fechaProgramada") or None,
        "comentarios":  coms,
        "disponible":   disponible,
    }


# ── Formato de la API nueva (crm v2, desde el 01/12/26) ────────────────────────
#
# Growi reescribió el CRM: enviar_trafico.php ya no existe y las órdenes van a
# POST /api/v1/trafico/enviar con {venta_id, ordenes: [...]}. Cada orden se
# identifica por producto_id (no por nombre), el costo lo calcula el CRM, y los
# comentarios ya no llevan encabezados "mujeres:"/"hombres:" adentro de la
# lista: cada género es una orden aparte con `cuentas_genero` "f" o "m" (sin el
# campo = cualquiera). Todo esto está sacado de lo que manda el panel de Growi.
#
# El resto del sistema (front, cola, trazas) sigue hablando en la forma vieja
# de normalizar_orden; la traducción se hace en un solo lugar, acá, justo antes
# de mandar.

_GENERO_DE_HEADER = {"mujeres:": "f", "hombres:": "m"}

# Una orden programada para "ya" no es una programación: el CRM exige un margen
# (min_programada de /trafico/reloj, hoy +45 min) y la rebotaría. Pasa con la
# primera parte de un split, que el front fecha en el momento del click.
_MARGEN_AHORA_MIN = 5


def _limpiar_comentario(c) -> str:
    return " ".join(str(c or "").split())


def _parse_fecha(texto):
    """'YYYY-MM-DD HH:MM' (o con T, o con segundos) → datetime naive en hora AR.
    None si no se puede leer."""
    from datetime import datetime
    t = str(texto or "").strip().replace("T", " ")[:19]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(t, fmt)
        except ValueError:
            continue
    return None


def buscar_producto(o: dict, catalogo: list):
    """El producto del catálogo del CRM al que apunta la orden.

    Primero por id; si la orden no lo trae (órdenes guardadas en la cola antes
    del cambio, o un front viejo cacheado), por nombre exacto."""
    pid = o.get("producto_id") or o.get("productoId")
    if pid not in (None, ""):
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            pid = None
        p = next((x for x in catalogo if x.get("id") == pid), None)
        if p:
            return p
    nombre = " ".join(str(o.get("prod") or o.get("productoNombre") or "").split()).casefold()
    if not nombre:
        return None
    return next((x for x in catalogo
                 if " ".join(str(x.get("nombre") or "").split()).casefold() == nombre), None)


def a_formato_api(o: dict, catalogo: list, *, ahora=None, min_programada=None) -> list:
    """Pasa UNA orden en forma vieja (la de normalizar_orden) a las órdenes del
    CRM nuevo. Devuelve una lista porque una orden de comentarios con bloques de
    género se parte en una por género.

    `catalogo` es /trafico/lookups/productos de la red de la orden. `ahora` y
    `min_programada` (datetimes naive en hora AR, de /trafico/reloj) sirven para
    que una programada para ya salga como inmediata y una que quedó apenas
    antes del mínimo se corra al mínimo en vez de rebotar.

    Lanza ValueError si el producto no está en el catálogo: mandarla igual
    sería cargarle al cliente otro producto.
    """
    from datetime import timedelta

    p = buscar_producto(o, catalogo)
    if p is None:
        raise ValueError(
            f"El producto \"{o.get('prod') or o.get('productoNombre') or '?'}\" ya no "
            "está en el catálogo de Growi. Volvé a elegirlo en la lista y reenviá.")

    base = {"producto_id": int(p["id"]),
            "rrss_id": int(o.get("redsocial_id") or o.get("redsocialId") or 0),
            "url": str(o.get("url") or o.get("link") or "").strip()}

    if o.get("programado") not in (None, 0, "0", False, "") and o.get("fecha_programada"):
        fecha = _parse_fecha(o["fecha_programada"])
        if fecha is not None:
            if ahora is not None and fecha <= ahora + timedelta(minutes=_MARGEN_AHORA_MIN):
                fecha = None          # es "ya": sale inmediata
            elif min_programada is not None and fecha < min_programada:
                fecha = min_programada
        if fecha is not None:
            base["programado"] = True
            base["fecha_programada"] = fecha.strftime("%Y-%m-%dT%H:%M:%S")

    obs = str(o.get("obs") or "").strip()

    if p.get("escomentario"):
        # Comentarios del equipo: un bloque por género, cada uno su orden.
        bloques, genero = {}, None
        for c in o.get("comentarios") or []:
            h = (c or "").strip().lower()
            if h in _GENERO_DE_HEADER:
                genero = _GENERO_DE_HEADER[h]
                continue
            texto = _limpiar_comentario(c)
            if texto:
                bloques.setdefault(genero, []).append(texto)
        salida = []
        for g, lista in bloques.items():
            orden = {**base, "cantidad": len(lista), "comentarios": lista}
            if g:
                orden["cuentas_genero"] = g
            if obs:
                orden["obs"] = obs
            salida.append(orden)
        return salida

    if p.get("comentarios_en_observacion"):
        # Comentarios de panel (1759 JAP, custom): antes viajaban en la obs, uno
        # por renglón; ahora el CRM los quiere como lista, igual que los otros.
        # Mismo conteo que el front (_lineasComentariosObs en app.js): se parte
        # SOLO por saltos de línea. splitlines() también corta en \u2028, \x0c
        # y otros, y una lista pegada con esos caracteres daba otra cantidad
        # (y otro costo) que la que el vendedor vio en pantalla.
        crudos = (o.get("comentarios")
                  or obs.replace("\r\n", "\n").replace("\r", "\n").split("\n"))
        lista = [t for t in (_limpiar_comentario(c) for c in crudos
                             if not es_header_genero(c)) if t]
        return [{**base, "cantidad": len(lista), "comentarios": lista}] if lista else []

    try:
        cantidad = int(float(o.get("cantidad") or o.get("cant_inicial") or 0))
    except (TypeError, ValueError):
        cantidad = 0
    if cantidad <= 0:
        raise ValueError(f"La orden de \"{p.get('nombre')}\" no tiene cantidad. "
                         "Cargala de nuevo con cuántas unidades querés.")
    orden = {**base, "cantidad": cantidad}
    if obs:
        orden["obs"] = obs
    if p.get("pide_code") and o.get("code"):
        orden["code"] = str(o["code"]).strip()
    return [orden]


def mensaje_error_api(data, status=None) -> str:
    """El motivo que da la API en un error: `message` y, si hay, el primer error
    de validación de cada campo (son en castellano y para el usuario)."""
    if not isinstance(data, dict):
        return f"HTTP {status}"
    msg = str(data.get("message") or f"HTTP {status}")
    errores = data.get("errors")
    if isinstance(errores, dict):
        detalles = []
        for campo, lista in errores.items():
            primero = (lista or [""])[0] if isinstance(lista, list) else lista
            if primero and str(primero) not in msg:
                detalles.append(f"{campo}: {primero}")
        if detalles:
            msg += " (" + "; ".join(detalles[:5]) + ")"
    return msg


def resumen_envio(data: dict) -> str:
    """Una línea con qué pasó con la tanda, en los términos del CRM (enviadas,
    programadas, en espera…). Espeja el resumen que muestra el panel de Growi."""
    insertadas = int(data.get("insertadas") or 0)
    r = data.get("resumen") or {}

    def n(k):
        try:
            return int(r.get(k) or 0)
        except (TypeError, ValueError):
            return 0

    def plural(c, uno, varios):
        return f"{c} {uno if c == 1 else varios}"

    if not r:
        return plural(insertadas, "orden cargada", "órdenes cargadas")
    partes = []
    if n("aprobadas"):
        partes.append(plural(n("aprobadas"), "enviada", "enviadas"))
    if n("cargas_directas"):
        partes.append(plural(n("cargas_directas"), "registrada como carga directa",
                             "registradas como carga directa"))
    if n("programadas"):
        partes.append(plural(n("programadas"), "programada", "programadas"))
    if n("en_espera"):
        partes.append(f"{n('en_espera')} En Espera")
    if n("sin_asignar"):
        partes.append(f"{n('sin_asignar')} sin trafficker de turno")
    if n("duplicadas_omitidas"):
        partes.append(plural(n("duplicadas_omitidas"), "duplicada omitida",
                             "duplicadas omitidas"))
    return " · ".join(partes) or plural(insertadas, "orden cargada", "órdenes cargadas")


def interpretar_envio(status: int, data) -> dict:
    """La respuesta de POST /trafico/enviar en la forma que usa el resto del
    sistema: {success, insertadas, messages, warnings, errors, raw}.

    Un 4xx del CRM (validación, conflicto) vuelve como success False con el
    motivo del CRM: contestó, no insertó nada, y el vendedor tiene que leer por
    qué. Si el CRM pide confirmación porque el saldo no alcanza, va además
    `en_espera` = {faltante, ordenes}, para que quien llama lo trate como falta
    de saldo. Lanza ValueError ante un 5xx o una respuesta que no es un objeto.
    """
    if not isinstance(data, dict):
        raise ValueError(f"El CRM respondió algo inesperado (HTTP {status}): {str(data)[:200]}")
    if status >= 400:
        if status >= 500:
            raise ValueError(f"El CRM falló al procesar el envío (HTTP {status}): "
                             f"{mensaje_error_api(data, status)}")
        out = {"success": False, "insertadas": 0, "messages": [], "warnings": [],
               "errors": [mensaje_error_api(data, status)], "raw": data}
        if data.get("code") == "requiere_confirmacion_en_espera":
            det = data.get("detalle") or {}
            try:
                out["en_espera"] = {"faltante": float(det.get("faltante") or 0),
                                    "ordenes": int(det.get("ordenes_en_espera") or 0)}
            except (TypeError, ValueError):
                out["en_espera"] = {"faltante": 0.0, "ordenes": 0}
        return out

    insertadas = int(data.get("insertadas") or 0)
    resumen = data.get("resumen") or {}
    try:
        duplicadas = int(resumen.get("duplicadas_omitidas") or 0)
    except (TypeError, ValueError):
        duplicadas = 0
    avisos = [a.get("texto") if isinstance(a, dict) else str(a)
              for a in (data.get("avisos") or [])]
    avisos = [a for a in avisos if a]
    if insertadas <= 0 and duplicadas > 0:
        # Todo lo que se mandó ya estaba cargado (doble clic, reenvío): el CRM
        # lo descartó a propósito. No es un fallo, y tampoco hay nada que cobrar
        # ni que reintentar.
        return {"success": True, "insertadas": 0, "duplicadas": duplicadas,
                "messages": [resumen_envio(data)], "warnings": avisos, "errors": [],
                "resumen": resumen, "raw": data}
    if insertadas <= 0:
        return {"success": False, "insertadas": 0, "duplicadas": 0, "messages": [],
                "warnings": [], "errors": avisos or ["El CRM no creó ninguna orden."],
                "raw": data}
    return {"success": True, "insertadas": insertadas, "duplicadas": duplicadas,
            "messages": [resumen_envio(data)], "warnings": avisos, "errors": [],
            "resumen": resumen, "raw": data}


def log_comentarios_debug(nombre: str, coms: list) -> None:
    """Log de debug: muestra cómo quedó la lista de una orden de comentarios."""
    headers = [c for c in coms if es_header_genero(c)]
    if not headers:
        caso = "sin genero (lista plana)"
    elif len(headers) == 1:
        caso = f"solo {headers[0].strip().lower().rstrip(':')}"
    else:
        caso = "mixto (" + " + ".join(h.strip().lower().rstrip(':') for h in headers) + ")"
    print(f"[growi][debug] orden '{nombre}': caso {caso} | {len(coms)} lineas", flush=True)
    for i, c in enumerate(coms):
        marca = "  >>" if es_header_genero(c) else f"  {i:>3}"
        print(f"[growi][debug]{marca} {c}", flush=True)


def generar_informe(post_url: str, comentarios: list, *, insertadas: int = 0,
                    messages: list = None, errors: list = None,
                    error: str = None, ok: bool = False) -> str:
    """Informe de texto plano del envío. Mismo formato que el de siempre
    (openAIService/modules/reporter.py), pero sin depender de GrowiResult para
    que lo pueda usar también el webService.

    La fecha se toma en hora de Argentina: es un texto que lee el vendedor, y en
    UTC le mostraba una hora que no era la suya.
    """
    now = _ahora_ar().strftime("%d/%m/%Y %H:%M")

    if error:
        return (
            f"Informe de campaña — {now}\n"
            f"Post: {post_url}\n"
            f"Estado: ERROR\n"
            f"Detalle: {error}"
        )

    comentarios = list(comentarios or [])
    lineas_comentarios = "\n".join(f"  {i+1}. {c}" for i, c in enumerate(comentarios))

    msgs_str = ""
    if messages:
        msgs_str = "\nMensajes del CRM:\n" + "\n".join(f"  {m}" for m in messages)

    errores_str = ""
    if errors:
        errores_str = "\nErrores:\n" + "\n".join(f"  - {e}" for e in errors)

    return (
        f"Informe de campaña — {now}\n"
        f"Post: {post_url}\n"
        f"Estado: {'OK' if ok else 'PARCIAL'}\n"
        f"Órdenes insertadas: {insertadas}\n"
        f"{msgs_str}"
        f"{errores_str}\n\n"
        f"Comentarios generados ({len(comentarios)}):\n{lineas_comentarios}"
    )


def _ahora_ar():
    """Hora local de Argentina (UTC-3). Los contenedores corren en UTC, así que
    `datetime.now()` pelado daba la hora equivocada — y con `date.today()` era
    peor: después de las 21:00 AR ya devolvía la fecha del día siguiente, que es
    exactamente por lo que las órdenes de la noche no aparecían en el gestor."""
    from datetime import datetime, timezone, timedelta
    return datetime.now(tz=timezone(timedelta(hours=-3)))


def ahora_ar_texto() -> str:
    """Fecha y hora de Argentina, "YYYY-MM-DD HH:MM", que es el formato que el
    CRM espera en `fecha_programada`."""
    return _ahora_ar().strftime("%Y-%m-%d %H:%M")


def fecha_ar_hoy() -> str:
    """La fecha de HOY en Argentina, formato YYYY-MM-DD, para el campo `fecha`
    de la orden. Es el fallback de cuando no se puede consultar la hora al CRM."""
    return _ahora_ar().date().isoformat()
