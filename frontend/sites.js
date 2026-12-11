// Projects and sites (V2-4b): the project bar, the site on the map, validation, saving and deleting.
// The server is the authority on geometry: area, perimeter, location point and warnings all come from
// POST /api/geometry/validate (while drawing) and the site endpoints (when saving).
import { MESSAGES, readJson } from "./api.js";
import { els, state } from "./dom.js";
import { metres, numberFormat, upToTwoDecimals } from "./format.js";
import { clearDrawing, hasFeature, setDrawMode, showGeometry } from "./draw.js";
import { clearLocation, hideSwap, selectLocation } from "./location.js";
import { stopOrbit, whenStyleReady } from "./map.js";
import { refreshSuitability } from "./cards/suitability.js";

export const VALIDATE_DELAY_MS = 300; // after an edit ends, wait this long before asking the server
const OTHER_SITES = "project-sites";
const STATIC_SITE = "site-static"; // the current site when Terra Draw does not take it (e.g. with a hole)
const NEW_PROJECT = "new"; // the project selector's "+ Yeni proje" option (the open unsaved project is "")

const TEXT = {
  newProject: "Yeni proje",
  newProjectOption: "+ Yeni proje",
  discard: "Kaydedilmemiş değişiklikler var. Devam ederseniz kaybolacak. Devam edilsin mi?",
  drawHint: "Köşelere tıklayın. Bitirmek için ilk köşeye tıklayın ya da Enter'a basın; vazgeçmek için Esc.",
  editHint: "Köşeleri sürükleyin. Kenarın ortasındaki noktayı sürükleyerek köşe ekleyin; bir köşeyi silmek için sağ tıklayın.",
  validating: "Saha doğrulanıyor…",
  notEditable: "Bu saha haritada düzenlenemiyor; değiştirmek için koordinatlarını yapıştırın.",
  storeDown: "Proje kaydı şu an kullanılamıyor. Saha çizip doğrulayabilirsiniz ama kaydedemezsiniz.",
  saved: "Kaydedildi.",
  saving: "Kaydediliyor…",
  deleted: "Saha silindi.",
  projectDeleted: "Proje silindi.",
  locationKind: { centroid: "sahanın ağırlık merkezi", point_on_surface: "poligonun içindeki bir nokta" },
};

// Turkish text for a warning whose message is missing (the server always sends one; codes are never shown).
const WARNING_TEXT = {
  near_boundary: "Sahanın bir kısmı haritadaki Türkiye sınırının dışında; sınırı yerinde doğrulayın.",
  vertices_merged: "Üst üste gelen köşeler birleştirildi.",
  extra_dimensions_dropped: "Koordinatlardaki yükseklik değerleri kullanılmadı.",
};

function blankProject() {
  return { id: null, name: TEXT.newProject, savedName: null, sites: [] };
}

function newSite({ geometry = null, source, name }) {
  return {
    id: null, // null until saved
    name,
    savedName: null,
    geometry, // GeoJSON Polygon, [lon, lat]
    savedGeometry: null, // JSON text of the geometry last saved
    source, // "drawn", "pasted", "swapped" (the user accepted a swap or edited on the map) or "saved"
    metrics: null, // the server's answer for this geometry
    error: null,
    errorCode: null,
    validating: false,
    editable: true, // false when Terra Draw does not accept the polygon
  };
}

function defaultSiteName() {
  const taken = new Set(state.project.sites.map((s) => s.name));
  let n = state.project.sites.length + 1;
  while (taken.has(`Saha ${n}`)) n += 1;
  return `Saha ${n}`;
}

// Dirty state ----------------------------------------------------------------------------

function siteDirty() {
  const site = state.site;
  if (!site || !site.geometry) return false;
  if (site.id === null) return true;
  return site.name.trim() !== site.savedName || JSON.stringify(site.geometry) !== site.savedGeometry;
}

function projectDirty() {
  const p = state.project;
  return p.id !== null && p.name.trim() !== p.savedName;
}

export function isDirty() {
  return siteDirty() || projectDirty();
}

function confirmDiscard() {
  return !isDirty() || window.confirm(TEXT.discard);
}

// Requests -----------------------------------------------------------------------------------

async function request(method, url, body) {
  let response;
  try {
    response = await fetch(url, {
      method,
      headers: body === undefined ? {} : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    return { ok: false, status: 0, body: { message: MESSAGES.server } };
  }
  const data = response.status === 204 ? {} : await readJson(response);
  return { ok: response.ok, status: response.status, body: data };
}

// "Kaydediliyor…" and "Kaydedildi." are on the Kaydet button itself; the status line still announces them to
// screen readers but does not repeat them on screen. Errors and other messages stay visible.
function showSaveStatus(text, isError = false) {
  els.saveStatus.textContent = text;
  els.saveStatus.classList.toggle("error", isError);
  els.saveStatus.classList.toggle("quiet", !isError && (text === TEXT.saved || text === TEXT.saving));
}

// Rendering --------------------------------------------------------------------------------

function busy() {
  return state.saving || state.loadingProject || state.deletingProject;
}

function renderProjectBar() {
  const p = state.project;
  const options = [];
  if (p.id === null) options.push(new Option(`${TEXT.newProject} (kaydedilmedi)`, ""));
  for (const item of state.projects) {
    options.push(new Option(`${item.name} (${item.site_count} saha)`, String(item.id)));
  }
  options.push(new Option(TEXT.newProjectOption, NEW_PROJECT));
  els.projectSelect.replaceChildren(...options);
  els.projectSelect.value = p.id === null ? "" : String(p.id);
  els.projectSelect.disabled = !state.storeAvailable || state.saving || state.deletingProject;
  if (document.activeElement !== els.projectName) els.projectName.value = p.name;
  els.projectName.disabled = !state.storeAvailable || busy();
  els.deleteProject.disabled = !state.storeAvailable || busy() || p.id === null;
  els.siteName.disabled = busy();
  els.pasteButton.disabled = busy();

  const site = state.site;
  const siteOptions = [];
  if (site && site.id === null) siteOptions.push(new Option(`${site.name || "Yeni saha"} (kaydedilmedi)`, ""));
  else if (!site) siteOptions.push(new Option(p.sites.length ? "Saha seçin" : "Saha yok", ""));
  for (const s of p.sites) siteOptions.push(new Option(s.name, String(s.id)));
  els.siteSelect.replaceChildren(...siteOptions);
  els.siteSelect.value = site && site.id !== null ? String(site.id) : "";
  els.siteSelect.disabled = !state.storeAvailable || busy() || p.sites.length === 0;
  updateSaveButton();
}

function canSave() {
  if (!state.storeAvailable || state.saving || !isDirty()) return false;
  if (!state.project.name.trim()) return false;
  if (siteDirty()) {
    const site = state.site;
    if (!site.metrics || site.validating || site.error || !site.name.trim()) return false;
  }
  return true;
}

// The button says what state the work is in: "Kaydet" (something to save), "Kaydediliyor…", "Kaydedildi".
function updateSaveButton() {
  const dirty = isDirty();
  const saved = !dirty && !state.saving && state.project.id !== null;
  els.saveButton.disabled = !canSave();
  els.saveButton.textContent = state.saving ? TEXT.saving : saved ? "Kaydedildi" : "Kaydet";
  els.saveButton.classList.toggle("saved", saved);
  els.siteUnsaved.hidden = !siteDirty();
  els.siteSaved.hidden = !(state.site && state.site.id !== null && !siteDirty());
}

function warningText(w) {
  if (typeof w === "string") return w;
  return w.message || WARNING_TEXT[w.code] || "Saha için bir uyarı var.";
}

function renderSite() {
  const site = state.site;
  els.siteSection.hidden = !site;
  els.siteSwap.hidden = true;
  if (!site) {
    els.siteStatus.textContent = "";
    els.siteFigures.hidden = true;
    els.siteWarnings.hidden = true;
    els.siteNote.hidden = true;
    renderProjectBar();
    updateTools();
    updateCardsNote();
    return;
  }
  if (document.activeElement !== els.siteName) els.siteName.value = site.name;
  els.siteStatus.classList.toggle("error", Boolean(site.error) && !site.validating);
  if (site.validating) els.siteStatus.textContent = TEXT.validating;
  else if (site.error) els.siteStatus.textContent = site.error;
  else if (!site.editable) els.siteStatus.textContent = TEXT.notEditable;
  else els.siteStatus.textContent = "";
  // The swap offer only for coordinates someone typed or pasted; a drawn site cannot be in the wrong order.
  els.siteSwap.hidden = !(site.errorCode === "coordinates_swapped" && site.source === "pasted" && !site.validating);

  const m = site.validating ? null : site.metrics;
  els.siteFigures.hidden = !m;
  els.siteWarnings.hidden = true;
  els.siteNote.hidden = !m;
  if (m) {
    els.siteArea.textContent = `${upToTwoDecimals.format(m.area_donum)} dönüm · ${metres.format(m.area_m2)} m²`;
    els.sitePerimeter.textContent = `${metres.format(m.perimeter_m)} m`;
    els.siteVertices.textContent = m.hole_count
      ? `${metres.format(m.vertex_count)} (${metres.format(m.hole_count)} delik)`
      : metres.format(m.vertex_count);
    els.siteLocation.textContent =
      `${numberFormat.format(m.location.lat)}; ${numberFormat.format(m.location.lon)} · ${TEXT.locationKind[m.location.kind] || "sahanın içinde"}`;
    const warnings = m.warnings || [];
    els.siteWarnings.replaceChildren(...warnings.map((w) => {
      const item = document.createElement("li");
      item.textContent = warningText(w);
      return item;
    }));
    els.siteWarnings.hidden = warnings.length === 0;
    const tol = m.boundary && m.boundary.tolerance_m;
    els.siteNote.textContent =
      "Alan ve çevre sunucuda, sahanın merkezine göre eşit uzaklıklı (AEQD) projeksiyonda hesaplandı (1 dönüm = 1.000 m²)." +
      (tol ? ` Türkiye sınırı verisi kaba (1:10m) olduğundan sınırın en fazla ${metres.format(tol)} m ötesine taşan saha uyarıyla kabul edilir.` : "");
  }
  renderProjectBar();
  updateTools();
  updateCardsNote();
}

// The cards always show the confirmed point; say so when that point is the site's location point.
// The coordinate is shown once: while "Seçilen nokta" is the site's location point, only the site summary has it.
export function updateCardsNote() {
  const m = state.site && !state.site.validating ? state.site.metrics : null;
  const c = state.confirmed;
  const onSite = Boolean(m && c && c.lat === m.location.lat && c.lon === m.location.lon);
  els.cardsNote.hidden = !onSite;
  els.cardsNote.textContent = onSite
    ? `Arazi, ufuk, güneş ve üretim kartları sahanın konum noktası için (${TEXT.locationKind[m.location.kind] || "sahanın içinde"}). Uygunluk puanı ve istatistikleri sahanın tamamı için.`
    : "";
  const shown = state.shownPoint;
  const siteMetrics = state.site ? state.site.metrics : null;
  els.location.classList.toggle("on-site", Boolean(siteMetrics && shown
    && shown.lat === siteMetrics.location.lat && shown.lon === siteMetrics.location.lon));
}

export function updateTools() {
  const drawable = Boolean(state.draw) && !state.drawFailed;
  const site = state.site;
  els.toolDraw.disabled = !drawable || busy();
  els.toolEdit.disabled = !drawable || busy() || !site || !site.editable || !hasFeature();
  els.toolDelete.disabled = !site || busy();
  els.toolFit.disabled = !site || !(site.metrics || site.geometry);
  if (state.tool === "edit" && els.toolEdit.disabled) {
    state.tool = "point";
    setDrawMode("static");
  }
  for (const [button, tool] of [[els.toolPoint, "point"], [els.toolDraw, "draw"], [els.toolEdit, "edit"]]) {
    button.setAttribute("aria-pressed", String(state.tool === tool));
  }
  const hint = state.tool === "draw" ? TEXT.drawHint : state.tool === "edit" ? TEXT.editHint : "";
  els.drawHint.textContent = hint;
  els.drawHint.hidden = !hint;
}

// Map layers besides Terra Draw: the project's other sites (faint, dashed) and the current site when Terra
// Draw does not accept it (shown in the site colour, not editable) ---------------------------------------

function setLayerData(map, id, data, layers) {
  const source = map.getSource(id);
  if (source) {
    source.setData(data);
    return;
  }
  map.addSource(id, { type: "geojson", data });
  for (const layer of layers) map.addLayer({ ...layer, source: id });
}

function renderOtherSites() {
  const map = state.map;
  if (!map) return;
  whenStyleReady(() => {
    const site = state.site;
    const current = site && site.id;
    setLayerData(map, OTHER_SITES, {
      type: "FeatureCollection",
      features: state.project.sites
        .filter((s) => s.id !== current)
        .map((s) => ({ type: "Feature", geometry: s.geometry, properties: { name: s.name } })),
    }, [
      { id: `${OTHER_SITES}-fill`, type: "fill", paint: { "fill-color": "#FFFFFF", "fill-opacity": 0.12 } },
      { id: `${OTHER_SITES}-line`, type: "line", paint: { "line-color": "#FFFFFF", "line-width": 1.5, "line-dasharray": [2, 2] } },
    ]);
    const fixed = site && !site.editable && site.geometry ? [{ type: "Feature", geometry: site.geometry, properties: {} }] : [];
    setLayerData(map, STATIC_SITE, { type: "FeatureCollection", features: fixed }, [
      { id: `${STATIC_SITE}-fill`, type: "fill", paint: { "fill-color": "#E3A233", "fill-opacity": 0.25 } },
      { id: `${STATIC_SITE}-line`, type: "line", paint: { "line-color": "#9A6510", "line-width": 2 } },
    ]);
  });
}

// Tools ------------------------------------------------------------------------------------------

export function setTool(tool) {
  if (tool === state.tool && tool !== "draw") return;
  stopOrbit();
  if (tool === "draw") {
    if (!state.draw) return;
    if (!confirmDiscard()) return;
    clearSite();
    state.tool = "draw";
    setDrawMode("polygon");
  } else if (tool === "edit") {
    if (!state.site || !state.site.editable || !hasFeature()) return;
    state.tool = "edit";
    setDrawMode("select");
  } else {
    state.tool = "point";
    setDrawMode("static");
  }
  updateTools();
}

export function fitSite() {
  const map = state.map;
  const site = state.site;
  if (!map || !site) return;
  const bbox = site.metrics ? site.metrics.bbox : bboxOf(site.geometry);
  if (!bbox) return;
  const narrow = map.getContainer().clientWidth < 500;
  const side = narrow ? 30 : 80;
  // Keep the site clear of the tool bars at the top of the map.
  const bars = document.querySelector(".map-bars");
  const top = Math.max(side, bars ? bars.getBoundingClientRect().bottom - map.getContainer().getBoundingClientRect().top + 12 : side);
  map.fitBounds([[bbox[0], bbox[1]], [bbox[2], bbox[3]]], { padding: { top, bottom: side, left: side, right: side }, maxZoom: 17 });
}

function bboxOf(polygon) {
  if (!polygon || !Array.isArray(polygon.coordinates) || !Array.isArray(polygon.coordinates[0])) return null;
  const pts = polygon.coordinates[0].filter((p) => Array.isArray(p) && p.length >= 2 && Number.isFinite(p[0]) && Number.isFinite(p[1]));
  if (!pts.length) return null;
  const xs = pts.map((p) => p[0]), ys = pts.map((p) => p[1]);
  return [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)];
}

// Validation ---------------------------------------------------------------------------------

function scheduleValidate(delay) {
  clearTimeout(state.validateTimer);
  state.validateToken += 1; // an answer still on its way belongs to an older shape
  if (state.site) {
    state.site.validating = true;
    renderSite();
    refreshSuitability(); // the score waits for the new shape
  }
  state.validateTimer = setTimeout(validateNow, delay);
}

async function validateNow({ display = false } = {}) {
  const site = state.site;
  if (!site || !site.geometry) return;
  clearTimeout(state.validateTimer);
  const token = ++state.validateToken;
  site.validating = true;
  renderSite();
  refreshSuitability();
  const { ok, body } = await request("POST", "/api/geometry/validate", { geometry: site.geometry });
  if (token !== state.validateToken || state.site !== site) return; // the shape changed meanwhile
  site.validating = false;
  if (!ok) {
    site.metrics = null;
    site.error = body.message || MESSAGES.generic;
    site.errorCode = body.error_code || null;
    renderSite();
    refreshSuitability(); // no valid shape: the score falls back to the point's 100 m surroundings
    return;
  }
  site.metrics = body;
  site.error = null;
  site.errorCode = null;
  if (display) {
    els.paste.open = false; // the pasted site is on the map; the box would push the summary and cards down
    // A pasted site is shown in the server's normalised form (closed, oriented, rounded).
    site.geometry = body.geometry;
    site.editable = showGeometry(body.geometry);
    renderOtherSites();
    fitSite();
  }
  renderSite();
  showSiteCards();
}

// The cards follow the site's location point; a new point is checked like any other (V1 rules).
function showSiteCards() {
  const m = state.site && state.site.metrics;
  if (!m) return;
  const c = state.confirmed;
  if (c && c.lat === m.location.lat && c.lon === m.location.lon) {
    updateCardsNote();
    refreshSuitability(); // same location point, maybe a new shape: the score follows the shape
    return;
  }
  selectLocation(m.location.lat, m.location.lon, { source: "site", selection: ++state.selection });
}

// Terra Draw callbacks --------------------------------------------------------------------------

export function onDrawn(geometry) {
  state.site = newSite({ geometry, source: "drawn", name: defaultSiteName() });
  state.tool = "edit";
  setDrawMode("select");
  showSaveStatus("");
  validateNow();
}

export function onEdited(geometry) {
  const site = state.site;
  if (!site || !geometry) return;
  site.geometry = geometry;
  if (site.source === "pasted") site.source = "swapped"; // edited on the map: no swap offer any more
  showSaveStatus("");
  scheduleValidate(VALIDATE_DELAY_MS);
}

// Pasting coordinates --------------------------------------------------------------------------

// The coordinate box's rules (V1, backend/geocode.parse_coordinates), one to one: "39.92, 32.85",
// "39.92 32.85", "39,92 32,85", "39,92; 32,85"; "39,92" alone is not a pair (it may be one number with a
// decimal comma), so two whole numbers need a space after the comma; the Unicode minus is accepted.
const NUM = "[+-]?\\d+(?:[.,]\\d+)?";
const DOT_NUM = "[+-]?\\d+(?:\\.\\d+)?";
const COMMA_SEPARATED = new RegExp(`^(${DOT_NUM})\\s*,\\s*(${DOT_NUM})$`);
const SEMICOLON_SEPARATED = new RegExp(`^(${NUM})\\s*;\\s*(${NUM})$`);
const SPACE_SEPARATED = new RegExp(`^(${NUM})\\s+(${NUM})$`);
const toNumber = (token) => Number(token.replace(",", "."));

export function parseLine(line) {
  const s = line.trim().replaceAll("\u2212", "-");
  let m = s.match(COMMA_SEPARATED);
  if (m) {
    if (m[1].includes(".") || m[2].includes(".") || /,\s/.test(s)) return [toNumber(m[1]), toNumber(m[2])];
    return null;
  }
  for (const pattern of [SEMICOLON_SEPARATED, SPACE_SEPARATED]) {
    m = s.match(pattern);
    if (m) return [toNumber(m[1]), toNumber(m[2])];
  }
  return null;
}

// Returns { geometry } (a GeoJSON object for the server) or { error } (Turkish text).
export function parsePasted(text) {
  const t = text.trim();
  if (!t) return { error: "Yapıştırılacak koordinat yok." };
  if (t.startsWith("{")) {
    try {
      return { geometry: JSON.parse(t) }; // Polygon or Feature; the server checks the rest
    } catch {
      return { error: "GeoJSON okunamadı: JSON biçimi bozuk." };
    }
  }
  const ring = [];
  const lines = t.split(/\r?\n/);
  for (let i = 0; i < lines.length; i += 1) {
    if (!lines[i].trim()) continue;
    const latLon = parseLine(lines[i]);
    if (!latLon) {
      return { error: `${i + 1}. satır okunamadı: "${lines[i].trim()}". Her satıra önce enlemi, sonra boylamı yazın; ör. 39.92, 32.85.` };
    }
    ring.push([latLon[1], latLon[0]]); // GeoJSON order: [lon, lat]
  }
  if (ring.length < 3) return { error: "Saha için en az 3 köşe gerekli." };
  const [first, last] = [ring[0], ring[ring.length - 1]];
  if (first[0] !== last[0] || first[1] !== last[1]) ring.push([...first]);
  return { geometry: { type: "Polygon", coordinates: [ring] } };
}

function swapGeometry(g) {
  const swapRing = (r) => r.map((p) => [p[1], p[0], ...p.slice(2)]);
  if (g && g.type === "Feature") return { ...g, geometry: swapGeometry(g.geometry) };
  return { ...g, coordinates: g.coordinates.map(swapRing) };
}

function startPastedSite(geometry, source) {
  stopOrbit();
  clearDrawing();
  state.tool = "point";
  setDrawMode("static");
  state.site = newSite({ geometry, source, name: defaultSiteName() });
  showSaveStatus("");
  validateNow({ display: true });
}

function onPaste() {
  if (busy()) return;
  const parsed = parsePasted(els.pasteInput.value);
  if (parsed.error) {
    showSaveStatus(parsed.error, true);
    els.pasteInput.focus();
    return;
  }
  if (!confirmDiscard()) return;
  startPastedSite(parsed.geometry, "pasted");
}

function onSiteSwap() {
  const site = state.site;
  if (!site || site.errorCode !== "coordinates_swapped") return;
  // The swapped values are the user's correction, so no second swap is offered (as in V1).
  startPastedSite(swapGeometry(site.geometry), "swapped");
  els.siteName.focus();
}

// Projects and sites ---------------------------------------------------------------------------

function clearSite() {
  clearTimeout(state.validateTimer);
  state.validateToken += 1;
  state.site = null;
  clearDrawing();
  if (state.tool === "edit") {
    state.tool = "point";
    setDrawMode("static");
  }
  renderSite();
  renderOtherSites();
  refreshSuitability(); // no site any more: the score is for the point's 100 m surroundings
}

function openSite(record) {
  clearTimeout(state.validateTimer); // an edit of the previous site must not validate this one
  state.validateToken += 1;
  const site = newSite({ geometry: record.geometry, source: "saved", name: record.name });
  site.id = record.id;
  site.savedName = record.name;
  site.savedGeometry = JSON.stringify(record.geometry);
  site.metrics = record;
  state.site = site;
  site.editable = showGeometry(record.geometry);
  if (state.tool === "edit" && site.editable) setDrawMode("select");
  else if (state.tool !== "point") {
    state.tool = "point";
    setDrawMode("static");
  }
  showSaveStatus("");
  renderSite();
  renderOtherSites();
  fitSite();
  showSiteCards();
}

export async function loadProjectList() {
  const { ok, status, body } = await request("GET", "/api/projects");
  if (!ok) {
    if (status === 503) state.storeAvailable = false;
    showSaveStatus(status === 503 ? TEXT.storeDown : body.message || MESSAGES.generic, true);
    renderProjectBar();
    return false;
  }
  state.storeAvailable = true;
  state.projects = body.projects || [];
  renderProjectBar();
  return true;
}

async function openProject(id) {
  const token = ++state.projectToken; // a later choice wins over a slow answer to an earlier one
  const siteBefore = state.site;
  state.loadingProject = true;
  renderSite();
  let answer;
  try {
    answer = await request("GET", `/api/projects/${encodeURIComponent(id)}`);
  } finally {
    if (token === state.projectToken) state.loadingProject = false;
  }
  if (token !== state.projectToken) return;
  const { ok, body } = answer;
  // The tools are off while the project loads; should a site still have appeared or changed meanwhile, ask.
  if (state.site !== siteBefore && isDirty() && !window.confirm(TEXT.discard)) {
    renderSite();
    return;
  }
  if (!ok) {
    showSaveStatus(body.message || MESSAGES.generic, true);
    renderSite(); // the tools come back
    return;
  }
  state.project = { id: body.id, name: body.name, savedName: body.name, sites: body.sites || [] };
  els.projectName.value = body.name;
  clearSite();
  showSaveStatus("");
  if (state.project.sites.length) openSite(state.project.sites[0]);
  else renderProjectBar();
}

function onProjectSelect() {
  const value = els.projectSelect.value;
  const current = state.project.id === null ? "" : String(state.project.id);
  if (value === current) return;
  if (!confirmDiscard()) {
    els.projectSelect.value = current;
    return;
  }
  if (value === "" || value === NEW_PROJECT) {
    state.projectToken += 1; // drop an answer still on its way
    state.loadingProject = false;
    newProject({ ask: false });
  } else openProject(value);
}

function onSiteSelect() {
  const value = els.siteSelect.value;
  const current = state.site && state.site.id !== null ? String(state.site.id) : "";
  if (value === current) return;
  if (!confirmDiscard()) {
    els.siteSelect.value = current;
    return;
  }
  const record = state.project.sites.find((s) => String(s.id) === value);
  if (record) openSite(record);
  else clearSite();
}

function newProject({ ask = true } = {}) {
  if (ask && !confirmDiscard()) return;
  state.project = blankProject();
  els.projectName.value = state.project.name;
  clearSite();
  showSaveStatus("");
  els.projectName.focus();
  els.projectName.select();
}

// The page as freshly opened: a blank project, no site, no point and no cards (the camera stays where it is).
function resetToBlank() {
  state.projectToken += 1; // drop a project answer still on its way
  state.loadingProject = false;
  state.project = blankProject();
  els.projectName.value = state.project.name;
  clearSite();
  state.selection += 1; // a location check still on its way belongs to the deleted project
  hideSwap();
  clearLocation("");
  els.coords.hidden = true;
  els.hint.hidden = false;
}

async function deleteProject() {
  const p = state.project;
  if (p.id === null || busy() || !state.storeAvailable) return;
  const unsaved = isDirty() ? " Kaydedilmemiş değişiklikler de kaybolacak." : "";
  const question = `“${p.savedName}” projesi ve bütün sahaları silinsin mi? Bu işlem geri alınamaz.${unsaved}`;
  if (!window.confirm(question)) return;
  state.deletingProject = true;
  renderSite();
  showSaveStatus("Siliniyor…");
  let r;
  try {
    r = await request("DELETE", `/api/projects/${encodeURIComponent(p.id)}`);
  } finally {
    state.deletingProject = false;
  }
  if (!r.ok && r.status !== 404) { // 404: already gone, so the result is the same
    showSaveStatus(r.body.message || MESSAGES.generic, true);
    renderSite();
    return;
  }
  if (state.project === p) resetToBlank();
  else renderSite();
  if (await loadProjectList()) showSaveStatus(TEXT.projectDeleted); // else the list's own error stays
}

async function save() {
  if (!canSave()) return;
  state.saving = true;
  renderProjectBar();
  showSaveStatus(TEXT.saving);
  const p = state.project;
  let created = false; // the project was created by this save (rolled back if the site is refused)
  try {
    const name = p.name.trim();
    // What the user types while the request is on its way stays; only the saved name is updated.
    const adopt = (saved) => {
      p.savedName = saved;
      if (p.name.trim() === name) p.name = saved;
    };
    if (p.id === null) {
      const r = await request("POST", "/api/projects", { name });
      if (!r.ok) return showSaveStatus(r.body.message || MESSAGES.generic, true);
      p.id = r.body.id;
      created = true;
      adopt(r.body.name);
    } else if (name !== p.savedName) {
      const r = await request("PATCH", `/api/projects/${p.id}`, { name });
      if (!r.ok) return showSaveStatus(r.body.message || MESSAGES.generic, true);
      adopt(r.body.name);
    }
    const site = state.site;
    if (site && siteDirty()) {
      const geometry = site.geometry;
      const text = JSON.stringify(geometry);
      const siteName = site.name.trim();
      let body = { name: siteName, geometry };
      if (site.id !== null) {
        body = {};
        if (siteName !== site.savedName) body.name = siteName;
        if (text !== site.savedGeometry) body.geometry = geometry;
      }
      const r = site.id === null
        ? await request("POST", `/api/projects/${p.id}/sites`, body)
        : await request("PATCH", `/api/sites/${site.id}`, body);
      if (!r.ok) {
        if (created) {
          // Nothing half-saved: the empty project made a moment ago goes again, the work stays on screen.
          const undo = await request("DELETE", `/api/projects/${p.id}`);
          if (undo.ok || undo.status === 404) {
            p.id = null;
            p.savedName = null;
          }
        }
        return showSaveStatus(r.body.message || MESSAGES.generic, true);
      }
      if (state.site === site) {
        site.id = r.body.id;
        site.savedName = r.body.name;
        if (site.name.trim() === siteName) site.name = r.body.name;
        site.savedGeometry = text;
        site.source = "saved";
        if (JSON.stringify(site.geometry) === text) site.metrics = r.body;
      }
    }
    const fresh = await request("GET", `/api/projects/${p.id}`);
    if (fresh.ok && state.project === p) p.sites = fresh.body.sites || [];
    showSaveStatus(TEXT.saved);
  } finally {
    // Always refresh the list, also after a failure, so the project selector matches the server.
    const status = [els.saveStatus.textContent, els.saveStatus.classList.contains("error")];
    await loadProjectList();
    showSaveStatus(...status);
    state.saving = false;
    renderSite();
    renderOtherSites();
    refreshSuitability(); // a site saved just now: its score goes to /api/sites/{id}/suitability and is recorded
  }
}

async function deleteSite() {
  const site = state.site;
  if (!site) return;
  if (site.id === null) {
    if (window.confirm("Kaydedilmemiş saha silinsin mi?")) clearSite();
    return;
  }
  if (!window.confirm(`“${site.savedName}” sahası silinsin mi? Bu işlem geri alınamaz.`)) return;
  const r = await request("DELETE", `/api/sites/${site.id}`);
  if (!r.ok && r.status !== 404) {
    showSaveStatus(r.body.message || MESSAGES.generic, true);
    return;
  }
  state.project.sites = state.project.sites.filter((s) => s.id !== site.id);
  if (state.site === site) clearSite();
  await loadProjectList();
  showSaveStatus(TEXT.deleted);
}

// Start-up ------------------------------------------------------------------------------------------

export function initSites() {
  state.project = blankProject();
  els.projectSelect.addEventListener("change", onProjectSelect);
  els.siteSelect.addEventListener("change", onSiteSelect);
  els.deleteProject.addEventListener("click", deleteProject);
  els.saveButton.addEventListener("click", save);
  els.projectName.addEventListener("input", () => {
    state.project.name = els.projectName.value;
    showSaveStatus("");
    updateSaveButton();
  });
  els.siteName.addEventListener("input", () => {
    if (!state.site) return;
    state.site.name = els.siteName.value;
    showSaveStatus("");
    renderProjectBar();
  });
  els.pasteButton.addEventListener("click", onPaste);
  els.siteSwapButton.addEventListener("click", onSiteSwap);
  els.toolPoint.addEventListener("click", () => setTool("point"));
  els.toolDraw.addEventListener("click", () => setTool("draw"));
  els.toolEdit.addEventListener("click", () => setTool("edit"));
  els.toolDelete.addEventListener("click", deleteSite);
  els.toolFit.addEventListener("click", fitSite);
  // Closing the tab or reloading with unsaved changes: the browser asks (in its own words).
  window.addEventListener("beforeunload", (event) => {
    if (!isDirty()) return;
    event.preventDefault();
    event.returnValue = "";
  });
  renderSite();
  loadProjectList();
}
