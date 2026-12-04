/**
 * Comentarios de panel en el paquete por post (pedido de Facu, dic-26).
 *
 * El paquete del cliente puede pedir N comentarios por el producto de panel
 * (Comments 1759 JAP). Al pasar al paso de órdenes, la herramienta arma sola esa
 * orden con los generados que SOBRARON. Se corre la función REAL de app.js:
 *
 *   - toma solo sobrantes: nada de lo elegido como verificado/común/Telegram/
 *     WhatsApp, ni encabezados de género, ni repetidos;
 *   - respeta el objetivo sorteado (objetivos.panel) y, si no sobran tantos, va
 *     con los que hay y lo marca (panelFaltan);
 *   - usa el producto de la ficha, o el 1759 por defecto;
 *   - volver al paso de órdenes la rearma (no la duplica), y si el vendedor la
 *     editó (quedó manual) no arma otra encima;
 *   - sin objetivo, o sin producto de panel en el catálogo, no arma nada;
 *   - el costo sale de la tarifa (12,50 c/1000).
 *
 * Correr:  node scripts/tests/test_paquete_panel.js
 */
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const fallos = [];
function chequear(caso, cond, detalle = "") {
  console.log((cond ? "  OK   " : "  FALLA") + ` ${caso}` + (cond || !detalle ? "" : ` — ${detalle}`));
  if (!cond) fallos.push(caso);
}

const nodos = {};
const nuevoNodo = () => ({
  classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
  addEventListener() {}, removeEventListener() {}, appendChild() {},
  querySelector: () => nuevoNodo(), querySelectorAll: () => [],
  closest: () => null, scrollIntoView() {}, focus() {}, setAttribute() {},
  getAttribute: () => null, remove() {}, style: {}, dataset: {}, value: "",
  textContent: "", innerHTML: "", options: [],
});
const porId = (id) => (nodos[id] = nodos[id] || nuevoNodo());
const sb = {
  document: { getElementById: porId, querySelector: () => nuevoNodo(), querySelectorAll: () => [],
              createElement: () => nuevoNodo(), addEventListener() {}, body: nuevoNodo(),
              documentElement: nuevoNodo(), cookie: "", readyState: "complete" },
  console: { ...console, warn() {} }, setTimeout, clearTimeout, setInterval, clearInterval,
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  navigator: { clipboard: { writeText: () => Promise.resolve() }, userAgent: "test" },
  location: { href: "http://test/", search: "", pathname: "/" },
  history: { replaceState() {}, pushState() {} },
  URLSearchParams, AbortController, scrollTo() {}, addEventListener() {}, removeEventListener() {},
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  requestAnimationFrame: (f) => setTimeout(f, 0), alert() {}, confirm: () => true,
  Image: function () { return nuevoNodo(); },
  fetch: () => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) }),
};
sb.window = sb;
vm.createContext(sb);
vm.runInContext(fs.readFileSync(path.join(__dirname, "..", "..", "webService", "static", "app.js"), "utf8"),
                sb, { filename: "app.js" });
const run = (code) => vm.runInContext(code, sb);

const CATALOGO = [
  { grupo: "Comments", items: [
    { id: 95, nombre: "Comentarios Reales", comentario: true, obscoment: false },
    { id: 36, nombre: "Comments custom", obscoment: true, precio: { costo: 13.66, cantidad: 1000 }, cantmin: 1, cantmax: 1000 },
    { id: 162, nombre: "Comments 1759", obscoment: true, precio: { costo: 12.5, cantidad: 1000 }, cantmin: 1, cantmax: 50000 },
  ] },
  { grupo: "Likes", items: [{ id: 2, nombre: "Likes", precio: { costo: 0.55, cantidad: 1000 } }] },
];

// 20 generados: 0-1 encabezados, 2-9 elegidos en los pasos, 10-19 sobran (uno repetido).
function preparar({ objetivo, ranges = {}, catalogo = CATALOGO, ordenes = "[]" }) {
  porId("orden-redsocial").value = "1";
  porId("orden-obs").value = "";
  sb._clientObjetivos = objetivo == null ? {} : { verificados: 4, comunes: 4, panel: objetivo };
  sb._clientRanges = ranges;
  run(`
    for (const k of Object.keys(_productosCache)) delete _productosCache[k];
    _productosCache["1"] = ${JSON.stringify(catalogo)};
    currentUrl = "https://www.instagram.com/p/XYZ/";
    comentariosGenerados = ["mujeres:", "hombres:",
      "v1", "v2", "v3", "v4", "c1", "c2", "c3", "c4",
      "s1", "s2", "s3", "s4", "s5", "s6", "s7", "s8", "s9", "S9"];
    generosGenerados = comentariosGenerados.map((t, i) => i < 2 ? "__header__" : null);
    etapaSel = {1: [2, 3, 4, 5], 2: [6, 7, 8], 3: [9], 4: []};
    ordenes = ${ordenes};
  `);
}
const panel = () => run("ordenes.filter(o => o.panelAuto)");

console.log("\n== 1. Con objetivo 5: arma la orden con 5 sobrantes ==");
preparar({ objetivo: 5 });
run("_precrearOrdenDePanel()");
let p = panel();
chequear("una orden de panel", p.length === 1, JSON.stringify(p));
const o = p[0] || {};
chequear("por el 1759 (defecto)", o.productoId === 162 && o.productoNombre === "Comments 1759");
chequear("5 comentarios, cantidad = largo de la lista", o.cantidad === 5 && o.comentariosObs.length === 5);
chequear("solo sobrantes (s1..s9)", (o.comentariosObs || []).every(t => /^s\d$/i.test(t)), JSON.stringify(o.comentariosObs));
chequear("sin repetidos", new Set((o.comentariosObs || []).map(t => t.toLowerCase())).size === o.comentariosObs.length);
chequear("la obs es la lista, uno por renglón", o.obs === (o.comentariosObs || []).join("\n"));
chequear("sale ahora, al link del post", o.cuando === "ahora" && o.link === "https://www.instagram.com/p/XYZ/");
chequear("costo con la tarifa: 5 × 12,50/1000", Math.abs(o.costo - 0.0625) < 1e-9, String(o.costo));
chequear("no marca faltantes", !o.panelFaltan);

console.log("\n== 2. Objetivo 30 y sobran 9: va con 9 y avisa ==");
preparar({ objetivo: 30 });
run("_precrearOrdenDePanel()");
p = panel();
chequear("9 comentarios (el repetido S9 no cuenta)", p[0] && p[0].cantidad === 9, JSON.stringify(p[0] && p[0].comentariosObs));
chequear("panelFaltan = 21", p[0] && p[0].panelFaltan === 21);

console.log("\n== 3. Producto elegido en la ficha ==");
preparar({ objetivo: 3, ranges: { comentarios: { panel: { min: 3, max: 3, prod_id: "36" } } } });
run("_precrearOrdenDePanel()");
chequear("usa Comments custom", panel()[0] && panel()[0].productoId === 36);
preparar({ objetivo: 3, ranges: { comentarios: { panel: { min: 3, max: 3, prod_id: "999" } } } });
run("_precrearOrdenDePanel()");
chequear("si el elegido ya no existe, cae al 1759", panel()[0] && panel()[0].productoId === 162);

console.log("\n== 4. Volver al paso de órdenes ==");
preparar({ objetivo: 4 });
run("_precrearOrdenDePanel(); _precrearOrdenDePanel();");
chequear("se rearma, no se duplica", panel().length === 1, String(panel().length));
preparar({ objetivo: 4, ordenes: `[{productoId: 162, comentariosObs: ["mio"], obs: "mio", tipo: "normal", cantidad: 1}]` });
run("_precrearOrdenDePanel()");
chequear("con una de panel cargada a mano no arma otra", panel().length === 0);
preparar({ objetivo: 4, ordenes: `[{productoId: 2, tipo: "normal", cantidad: 100}]` });
run("_precrearOrdenDePanel()");
chequear("y las demás órdenes quedan", run("ordenes.length") === 2);

console.log("\n== 5. Cuándo no arma nada ==");
preparar({ objetivo: 0 });
run("_precrearOrdenDePanel()");
chequear("objetivo 0", panel().length === 0);
preparar({ objetivo: null });
run("_precrearOrdenDePanel()");
chequear("cliente sin panel en la ficha", panel().length === 0);
preparar({ objetivo: 5, catalogo: [{ grupo: "Likes", items: [{ id: 2, nombre: "Likes" }] }] });
run("_precrearOrdenDePanel()");
chequear("red sin producto de panel (ej. TikTok)", panel().length === 0);
preparar({ objetivo: 5 });
run("etapaSel = {1: [...Array(20).keys()], 2: [], 3: [], 4: []}; _precrearOrdenDePanel()");
chequear("no sobró ningún comentario", panel().length === 0);

console.log("\n" + (fallos.length ? `FALLARON ${fallos.length}:\n  - ` + fallos.join("\n  - ") : "TODO OK"));
process.exit(fallos.length ? 1 : 0);
