// Suitability card (V2-5, "Arazi" tab): total score, confidence (a separate field), components, weights,
// terrain statistics and the method. Formulas and thresholds come from the server: docs/V2_SUITABILITY.md.
//
// What the card is about: the whole site when the confirmed point is the open site's location point (an
// unsaved or edited shape goes to POST /api/suitability with its geometry, a saved and unchanged one to
// POST /api/sites/{id}/suitability, which records the result), otherwise V1's 100 m surroundings of the point.
// The energy component is pv.load at the same location point as the "Üretim" card, so the server computes it
// once for both (cache and per-key lock).
import { MESSAGES, readJson } from "../api.js";
import { els, state } from "../dom.js";
import { metres, monthDate, monthLong, oneDecimal, percentOne, upToTwoDecimals, wholeNumber } from "../format.js";

export const WEIGHT_KEYS = ["slope", "aspect", "energy"];
export const WEIGHT_SUM_TOLERANCE = 1e-6; // backend/config.py SUITABILITY_WEIGHT_SUM_TOLERANCE
const NAMES = { slope: "Eğim", aspect: "Bakı", energy: "Enerji" };
const sumFormat = new Intl.NumberFormat("tr-TR", { maximumFractionDigits: 10 });
// Two decimals at least, more when the user typed more (0,3333333 stays 0,3333333): the table shows the weight
// that was used, and the input gets it back unrounded, so a resubmit keeps its sum.
const weightFormat = new Intl.NumberFormat("tr-TR", { minimumFractionDigits: 2, maximumFractionDigits: 10 });
// A plain decimal number, with a decimal point or comma (the inputs are text, so a comma works in any browser locale).
const NUMBER_RE = /^\+?(\d+\.?\d*|\.\d+)(e[-+]?\d+)?$/i;

function inputValue(w) {
  const text = String(w); // exact: the weight the server used, never rounded
  if (/e/i.test(text)) return text;
  const decimals = text.includes(".") ? text.split(".")[1].length : 0;
  return decimals >= 2 ? text : w.toFixed(2); // 0.5 -> "0.50": toFixed is exact for one decimal or fewer
}

function parseWeight(raw) {
  const text = raw.trim().replaceAll(",", ".");
  return NUMBER_RE.test(text) ? Number(text) : NaN;
}

let lastDefaults = null; // weights_default of the last answer (the config's defaults)
const timeFormat = new Intl.DateTimeFormat("tr-TR", { day: "numeric", month: "long", year: "numeric", hour: "2-digit", minute: "2-digit" });

const TEXT = {
  loading: "Uygunluk puanı hesaplanıyor… Üretim verisi hazır olunca gelir.",
  pending: "Saha doğrulanıyor; puan ardından hesaplanır.",
  recomputing: "Puan yeni ağırlıklarla hesaplanıyor…",
  recomputed: "Puan yeni ağırlıklarla hesaplandı.",
  recomputedDefault: "Puan varsayılan ağırlıklarla hesaplandı.",
  failed: "Uygunluk puanı şu an hesaplanamıyor. Birkaç dakika sonra tekrar deneyin.",
  invalidWeight: "Her ağırlık 0 ile 1 arasında bir sayı olmalı (ör. 0,35). Puan yeniden hesaplanmadı.",
  sum: (total) => `Ağırlıkların toplamı 1 olmalı; şu anki toplam ${total}. Değerleri düzeltin; puan yeniden hesaplanmadı.`,
  pointScope: "Nokta modu: poligon olmadığı için istatistikler noktanın çevresindeki yaklaşık 100 m yarıçaplı alandan hesaplandı (Arazi kartının “100 m çevre” sütunuyla aynı pikseller).",
  invalidSite: " Saha doğrulanamadığı için puan seçilen noktaya göre.",
};

// --- What the card is about -------------------------------------------------------------------

export function subjectFor(lat, lon) {
  const site = state.site;
  if (site && site.geometry && site.validating) return { kind: "pending", key: "pending", lat, lon };
  const m = site && !site.error ? site.metrics : null;
  if (m && m.location && m.location.lat === lat && m.location.lon === lon) {
    const savedShape = site.id !== null && JSON.stringify(site.geometry) === site.savedGeometry;
    if (savedShape) {
      return { kind: "site", key: `site:${site.id}:${site.savedGeometry}`, url: `/api/sites/${site.id}/suitability`, body: {}, lat, lon };
    }
    return { kind: "polygon", key: `poly:${JSON.stringify(site.geometry)}`, url: "/api/suitability", body: { geometry: site.geometry }, lat, lon };
  }
  return { kind: "point", key: `pt:${lat},${lon}`, url: "/api/suitability", body: { lat, lon }, lat, lon };
}

function current(token, subject) {
  const c = state.confirmed;
  return token === state.suitabilityToken && c && c.lat === subject.lat && c.lon === subject.lon;
}

// --- States -------------------------------------------------------------------------------------

export function hideSuitability() {
  state.suitabilityToken += 1; // any answer still on its way belongs to a point we left
  state.suitabilityKey = null;
  state.suitabilitySubject = null;
  els.suit.card.hidden = true;
}

function setStatus(text, isError = false) {
  const s = els.suit;
  s.card.hidden = false;
  s.body.hidden = true;
  s.status.textContent = text;
  s.status.classList.toggle("error", isError);
}

function showWeightError(text) {
  els.suit.error.textContent = text;
  els.suit.error.hidden = !text;
}

// --- Requests -----------------------------------------------------------------------------------

export function loadSuitability(lat, lon) {
  const subject = subjectFor(lat, lon);
  const token = ++state.suitabilityToken;
  state.suitabilityKey = subject.key;
  state.suitabilitySubject = subject;
  showWeightError(""); // an error about an earlier weight request does not belong to this selection
  els.suit.weightStatus.textContent = "";
  if (subject.kind === "pending") {
    setStatus(TEXT.pending);
    return;
  }
  setStatus(TEXT.loading);
  send(subject, token, false, state.suitabilityWeights);
}

// Called by sites.js when the open site changes without a new point selection (an edit starts, validation
// fails, the same location point after an edit, the site is closed): load again if the subject changed.
export function refreshSuitability() {
  const c = state.confirmed;
  if (!c || els.suit.card.hidden) return; // no point yet, or a new selection is on its way (it loads the card)
  const subject = subjectFor(c.lat, c.lon);
  if (subject.key !== state.suitabilityKey || subject.kind === "pending") loadSuitability(c.lat, c.lon);
}

// weights: what this request sends (null: the config defaults). A weight request's weights become the applied
// ones only when the server accepts them; a refused set is never kept for the next selection.
async function send(subject, token, reweigh, weights) {
  const body = { ...subject.body };
  if (weights) body.weights = weights;
  let response;
  try {
    response = await fetch(subject.url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  } catch {
    if (!current(token, subject)) return;
    if (reweigh) failReweigh(MESSAGES.server);
    else setStatus(MESSAGES.server, true);
    return;
  }
  const data = await readJson(response);
  if (!current(token, subject)) return; // a newer selection or weight request has taken over
  if (!response.ok) {
    if (reweigh) failReweigh(data.message || TEXT.failed);
    else setStatus(data.message || TEXT.failed, true);
    return;
  }
  if (reweigh) state.suitabilityWeights = weights;
  renderSuitability(data, subject);
  if (reweigh) els.suit.weightStatus.textContent = weights ? TEXT.recomputed : TEXT.recomputedDefault;
}

function failReweigh(message) {
  els.suit.weightStatus.textContent = "";
  showWeightError(message);
}

// --- Weights --------------------------------------------------------------------------------------

export function readWeights() {
  const out = {};
  let bad = false;
  for (const key of WEIGHT_KEYS) {
    const input = els.suit.inputs[key];
    const value = parseWeight(input.value);
    const ok = Number.isFinite(value) && value >= 0 && value <= 1;
    input.setAttribute("aria-invalid", String(!ok));
    if (!ok) bad = true;
    out[key] = value;
  }
  return bad ? null : out;
}

function updateSum() {
  const values = WEIGHT_KEYS.map((k) => parseWeight(els.suit.inputs[k].value));
  const valid = values.every((v) => Number.isFinite(v));
  const total = values.reduce((a, b) => a + b, 0);
  const ok = valid && Math.abs(total - 1) <= WEIGHT_SUM_TOLERANCE;
  els.suit.sum.textContent = valid ? `Toplam ${sumFormat.format(total)}${ok ? "" : " (1 olmalı)"}` : "Toplam hesaplanamadı (boş ya da sayı olmayan değer var)";
  els.suit.sum.classList.toggle("invalid", !ok);
}

function onWeightsSubmit(event) {
  event.preventDefault();
  els.suit.weightStatus.textContent = "";
  const weights = readWeights();
  if (!weights) {
    showWeightError(TEXT.invalidWeight);
    return;
  }
  const total = WEIGHT_KEYS.reduce((a, k) => a + weights[k], 0);
  if (Math.abs(total - 1) > WEIGHT_SUM_TOLERANCE) {
    showWeightError(TEXT.sum(sumFormat.format(total))); // never sent: the server would refuse it, and it is never renormalised
    return;
  }
  showWeightError("");
  // The defaults typed by hand are the defaults: no custom weights, no "Varsayılan ağırlıklar" button.
  const isDefault = lastDefaults && WEIGHT_KEYS.every((k) => weights[k] === lastDefaults[k]);
  reweigh(isDefault ? null : weights);
}

function onWeightsReset() {
  showWeightError("");
  reweigh(null);
}

function reweigh(weights) {
  const subject = state.suitabilitySubject;
  if (!subject || subject.kind === "pending") return;
  const token = ++state.suitabilityToken;
  els.suit.weightStatus.textContent = TEXT.recomputing;
  send(subject, token, true, weights);
}

export function initSuitability() {
  els.suit.form.addEventListener("submit", onWeightsSubmit);
  els.suit.reset.addEventListener("click", onWeightsReset);
  for (const key of WEIGHT_KEYS) els.suit.inputs[key].addEventListener("input", updateSum);
}

// --- Rendering -------------------------------------------------------------------------------------

function deg(value) {
  return value === null || value === undefined ? "yok" : `${oneDecimal.format(value)}°`;
}

function aspectText(label, angle) {
  if (!label) return "yok";
  return label === "Düz" || angle === null || angle === undefined ? label : `${label}, ${wholeNumber.format(angle)}°`;
}

function rawText(key, c, data) {
  const raw = c.raw || {};
  if (key === "slope") return raw.mean_deg === null || raw.mean_deg === undefined ? "yok" : `ortalama ${deg(raw.mean_deg)}`;
  if (key === "aspect") return aspectText(raw.label, raw.mean_deg);
  if (raw.kwh_per_kwp === null || raw.kwh_per_kwp === undefined) return data.energy && data.energy.available === false ? "alınamadı" : "yok";
  return `${wholeNumber.format(raw.kwh_per_kwp)} kWh/kWp`;
}

function cell(tag, text, className) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}

function row(dt, dd) {
  const wrap = document.createElement("div");
  wrap.append(cell("dt", dt), cell("dd", dd, "num"));
  return wrap;
}

function periodText(period) {
  if (!period) return "";
  const first = monthLong.format(monthDate(period.start.slice(0, 7)));
  const last = monthLong.format(monthDate(period.end.slice(0, 7)));
  return `${first} ile ${last} arası`;
}

export function renderSuitability(data, subject) {
  const s = els.suit;
  const t = data.terrain || {};
  const samples = t.samples || {};

  // Scope: the whole site, or V1's 100 m surroundings of the point.
  if (data.mode === "point") {
    s.scope.textContent = TEXT.pointScope + (state.site && state.site.error ? TEXT.invalidSite : "");
  } else {
    const area = data.site ? ` (${upToTwoDecimals.format(data.site.area_donum)} dönüm)` : "";
    s.scope.textContent = `Sahanın tamamı${area}: istatistikler poligonun içindeki ${metres.format(samples.pixel_count || 0)} DEM pikselinden.`;
  }
  s.card.dataset.mode = data.mode;

  // Total score: a number with its text; no score when a component is missing.
  const has = data.score !== null && data.score !== undefined;
  s.score.replaceChildren();
  if (has) {
    const shown = document.createElement("span");
    shown.setAttribute("aria-hidden", "true");
    shown.append(oneDecimal.format(data.score), cell("small", " / 100"));
    s.score.append(shown, cell("span", `100 üzerinden ${oneDecimal.format(data.score)}`, "visually-hidden"));
  } else {
    s.score.append(cell("span", "Puan yok", "suit-none"));
  }
  s.score.classList.toggle("missing", !has);
  s.barFill.style.width = has ? `${Math.max(0, Math.min(100, data.score))}%` : "0";
  s.barFill.parentElement.hidden = !has;
  s.missing.hidden = has;
  s.missing.textContent = has ? "" : data.score_missing_reason || "Toplam puan hesaplanamadı.";

  // Confidence: a separate field with its own reasons.
  const conf = data.confidence || { level: "", level_code: "", reasons: [] };
  s.level.textContent = conf.level ? conf.level.charAt(0).toLocaleUpperCase("tr-TR") + conf.level.slice(1) : "";
  s.level.dataset.level = conf.level_code || "";
  const reasons = conf.reasons || [];
  s.reasons.replaceChildren(...(reasons.length
    ? reasons.map((r) => cell("li", r.message, `reason-${r.level === "düşük" ? "low" : "medium"}`))
    : [cell("li", "Güveni düşüren bir etken bulunmadı.", "reason-none")]));

  // Components: raw value, component score, weight and contribution.
  s.components.replaceChildren(...WEIGHT_KEYS.map((key) => {
    const c = data.components[key];
    const tr = document.createElement("tr");
    const name = cell("th", NAMES[key]);
    name.scope = "row";
    tr.append(
      name,
      cell("td", rawText(key, c, data), "num"),
      cell("td", c.score === null ? "yok" : oneDecimal.format(c.score), "num num-col"),
      cell("td", weightFormat.format(c.weight), "num num-col"),
      cell("td", c.weighted === null ? "yok" : oneDecimal.format(c.weighted), "num num-col"),
    );
    return tr;
  }));

  // Weights: the values used for this answer; the defaults are named.
  for (const key of WEIGHT_KEYS) {
    s.inputs[key].value = inputValue(data.weights[key]);
    s.inputs[key].setAttribute("aria-invalid", "false");
  }
  updateSum();
  const d = data.weights_default;
  lastDefaults = d;
  s.help.textContent =
    `Varsayılan: eğim ${weightFormat.format(d.slope)}, bakı ${weightFormat.format(d.aspect)}, enerji ${weightFormat.format(d.energy)} ` +
    "(GridLens varsayımı, standart değil). Toplam 1 olmalı; ağırlıklar sessizce düzeltilmez.";
  s.reset.hidden = data.weights_source !== "request";
  showWeightError("");

  // Terrain statistics.
  const sl = t.slope_deg || {};
  const el = t.elevation_m || {};
  const asp = t.aspect || {};
  const dem = t.dem || {};
  const elev = (v) => (v === null || v === undefined ? "yok" : `${metres.format(v)} m`);
  const stats = [
    row("Eğim", sl.mean === null || sl.mean === undefined ? "yok" : `ortalama ${deg(sl.mean)} · medyan ${deg(sl.median)} · p90 ${deg(sl.p90)}`),
    row("Rakım", el.mean === null || el.mean === undefined ? "yok" : `en düşük ${elev(el.min)} · en yüksek ${elev(el.max)} · ortalama ${elev(el.mean)}`),
    row("Baktığı yön (vektörel ortalama)", aspectText(asp.label, asp.mean_deg) +
      (asp.flat_share_pct === null || asp.flat_share_pct === undefined ? "" : ` · düz piksel payı ${percentOne.format(asp.flat_share_pct / 100)}`)),
    row("Örnek sayısı", `${metres.format(samples.pixel_count || 0)} piksel` + (samples.fallback_pixel ? " (konum noktasının pikseli)" : "")),
    row("Eksik piksel", `${metres.format(samples.missing_pixels || 0)} (${percentOne.format((samples.missing_pct || 0) / 100)})`),
    row("DEM kaynağı", `${dem.source || "bilinmiyor"}${dem.surface_model ? ", yüzey modeli (bina ve ağaçlar dahil)" : ""}`),
  ];
  stats[stats.length - 1].querySelector("dd").classList.remove("num");
  s.stats.replaceChildren(...stats);

  renderMethod(data);

  // A saved site's result is recorded on the site.
  const record = data.result_record;
  s.record.hidden = !record;
  s.record.textContent = record
    ? `Bu sonuç sahanın kaydına eklendi (${timeFormat.format(new Date(record.created_at))}).`
    : "";

  s.status.textContent = "";
  s.status.classList.remove("error");
  s.weightStatus.textContent = "";
  s.body.hidden = false;
  s.card.hidden = false;
  state.suitabilityKey = subject.key;
}

function renderMethod(data) {
  const th = data.thresholds || {};
  const crit = (data.confidence && data.confidence.criteria) || {};
  const en = data.energy || {};
  const parts = [];
  const para = (label, text) => {
    const p = document.createElement("p");
    p.className = "note";
    if (label) p.append(cell("strong", `${label}: `));
    p.append(text);
    parts.push(p);
  };
  para("Toplam", "puan = Σ ağırlık × bileşen puanı; her bileşen 0-100, ağırlıkların toplamı 1, sonuç 0-100. Bir bileşen eksikse toplam puan verilmez, ağırlıklar yeniden dağıtılmaz.");
  for (const key of WEIGHT_KEYS) {
    const c = data.components[key];
    para(NAMES[key], `${c.normalisation}${th[key] && th[key].source ? ` ${th[key].source}` : ""}`);
  }
  if (en.available) {
    const where = data.mode === "point" ? "noktanın kendisinde" : "sahanın konum noktasında";
    para("Enerji değeri",
      `${where}, güneye bakan ${wholeNumber.format(en.mount.tilt_deg)}° sabit sehpa için ufuk dahil yıllık üretim (Üretim kartıyla aynı hesap); ` +
      `dönem ${periodText(en.period)}; temsilî nokta sayısı ${wholeNumber.format(en.representative_points)}.`);
  }
  para("Güven",
    `en düşük düzeyi veren kural geçerlidir. ${wholeNumber.format(crit.pixels_low)} pikselin altı düşük, ${wholeNumber.format(crit.pixels_medium)} pikselin altı orta; ` +
    `GLO-90 kullanılırsa düşük; eksik DEM payı %${oneDecimal.format(crit.missing_dem_low_pct)} üstünde düşük, altında orta; ` +
    `hesaba giren gündüz saati %${oneDecimal.format(crit.weather_coverage_low_pct)} altında düşük; ERA5 payı %${oneDecimal.format(crit.era5_share_medium_pct)} üstünde orta; ` +
    `p90 ile medyan eğim farkı ${oneDecimal.format(crit.heterogeneity_medium_deg)}° üstünde orta. Enerji eksikse düşük.`);
  para("", `Eşiklerin ve ağırlıkların hiçbiri endüstri standardı değildir; adlandırılmış GridLens varsayımlarıdır. Yöntem sürümü ${data.method_version}.`);
  els.suit.method.replaceChildren(...parts);
}
