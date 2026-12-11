// Horizon card: profile, solstice sun paths, PVGIS comparison.
import { MESSAGES, readJson } from "../api.js";
import { els, state } from "../dom.js";
import { degrees, dayMonth, directionLabel, metres, monthDate, monthLong, oneDecimal, percentOne, upToTwoDecimals, wholeNumber } from "../format.js";

export const DIRECTION_SHORT = ["K", "KD", "D", "GD", "G", "GB", "B", "KB", "K"];
export const HORIZON_COLORS = { terrain: "#2F6B5A", fill: "rgba(47, 107, 90, 0.22)", summer: "#E3A233", winter: "#9A6510", pvgis: "#5E6B75", missing: "#B23A48" };

export function hideHorizon() {
  state.horizonToken += 1;
  els.horizonCard.hidden = true;
}

export function setHorizonStatus(text, isError = false) {
  els.horizonCard.hidden = false;
  els.horizonBody.hidden = true;
  els.horizonStatus.textContent = text;
  els.horizonStatus.classList.toggle("error", isError);
}

export async function loadHorizon(lat, lon) {
  const token = ++state.horizonToken;
  const current = () =>
    token === state.horizonToken && state.confirmed && state.confirmed.lat === lat && state.confirmed.lon === lon;
  setHorizonStatus("Ufuk hesaplanıyor… İlk sorgu birkaç saniye sürebilir.");
  let response;
  try {
    response = await fetch(`/api/horizon?lat=${encodeURIComponent(lat)}&lon=${encodeURIComponent(lon)}`);
  } catch (error) {
    if (current()) setHorizonStatus(MESSAGES.server, true);
    return;
  }
  const body = await readJson(response);
  if (!current()) return;
  if (!response.ok) {
    setHorizonStatus(body.message || MESSAGES.horizon, true);
    return;
  }
  renderHorizon(body);
}

export function dayText(day) {
  const date = dayMonth.format(new Date(`${day.date}T00:00:00Z`));
  if (!day.sunrise) return `${date}: güneş doğmuyor.`;
  if (!day.first_visible) return `${date}: güneş gün boyu arazinin arkasında kalıyor (gündüz ${day.sunrise}-${day.sunset}).`;
  if (day.first_visible === day.sunrise && day.last_visible === day.sunset && day.visible_min === day.daylight_min) {
    return `${date}: arazi güneşi kesmiyor (${day.sunrise}-${day.sunset}).`;
  }
  const lost = day.daylight_min - day.visible_min;
  return (
    `${date} · gün doğumu ${day.sunrise} · güneşin araziyi aşması ${day.first_visible} · ` +
    `arazinin arkasına inmesi ${day.last_visible} · gün batımı ${day.sunset} · arazi arkasında ${wholeNumber.format(lost)} dk.`
  );
}

export function renderHorizon(data) {
  const sun = data.sun;
  els.horizonMax.textContent = `${degrees(data.max.elevation_deg)}, ${data.max.label}`;
  els.horizonBlocked.textContent = sun.blocked_pct === null ? "veri yok" : `${percentOne.format(sun.blocked_pct / 100)} gündüz`;
  const lines = [`Güney yönünde (135°-225°) ortalama ufuk ${degrees(data.south_mean_deg)}.`];
  const first = monthLong.format(monthDate(sun.period.start.slice(0, 7)));
  const last = monthLong.format(monthDate(sun.period.end.slice(0, 7)));
  lines.push(`Güneşin arazi arkasında kaldığı süre ${first} ile ${last} arasındaki gündüz saatlerine göre.`);
  for (const key of ["winter", "summer"]) if (sun.paths[key]) lines.push(dayText(sun.paths[key]));
  els.horizonSummary.replaceChildren(...lines.map((text) => {
    const line = document.createElement("p");
    line.className = "note";
    line.textContent = text;
    return line;
  }));

  const warnings = data.warnings || [];
  els.horizonWarnings.replaceChildren(...warnings.map((text) => {
    const item = document.createElement("li");
    item.textContent = text;
    return item;
  }));
  els.horizonWarnings.hidden = warnings.length === 0;

  const pv = data.pvgis || {};
  if (pv.available && pv.comparison) {
    const c = pv.comparison;
    els.horizonPvgis.textContent =
      `PVGIS 5.3 ile karşılaştırma (${c.directions} yön): ortalama fark ${degrees(c.mean_abs_diff_deg)}, ` +
      `en büyük ${degrees(c.max_abs_diff_deg)} (${directionLabel(c.max_diff_azimuth_deg)}). ` +
      "PVGIS ~90 m arazi verisi ve kendi örneklemesini kullanır; fark tek başına hata değildir. " +
      "PVGIS © European Communities, 2001-2026.";
  } else {
    els.horizonPvgis.textContent = pv.message || "PVGIS karşılaştırması şu an yok.";
  }

  const p = data.params;
  const zones = data.sources
    .map((s) => `${upToTwoDecimals.format(s.from_km)}-${upToTwoDecimals.format(s.to_km)} km ${s.order[0]} (yoksa ${s.order[1].replace("Copernicus ", "")})`)
    .join("; ");
  els.horizonSource.textContent =
    `Kaynak: ${zones}. Gözlemci zeminden ${oneDecimal.format(p.observer_height_m)} m yukarıda (zemin ${metres.format(data.observer.ground_elevation_m)} m). ` +
    `Dünya eğriliği ve kırılma (k = ${upToTwoDecimals.format(p.refraction_k)}) hesaba katıldı; yön adımı ${wholeNumber.format(p.azimuth_step_deg)}°. ` +
    `Yüzey modeli olduğu için bina ve ağaçlar da dahildir; ${wholeNumber.format(p.near_exclusion_m)} m'den yakın olanlar sayılmadı. ` +
    "Yakındaki bina ve ağaçların gölgesi bu hesabın kapsamında değil. Güneş konumu: pvlib.";

  renderHorizonTable(data);
  renderHorizonChart(data);
  els.horizonStatus.textContent = "";
  els.horizonBody.hidden = false;
  els.horizonCard.hidden = false;
}

export function pvgisAt(pv, azimuth) {
  if (!pv || !pv.available) return null;
  const i = pv.azimuth_deg.findIndex((a) => Math.abs(a - azimuth) < 1e-6);
  return i < 0 ? null : Math.max(0, pv.elevation_deg[i]);
}

export function renderHorizonTable(data) {
  const profile = data.profile;
  const rows = [];
  for (let az = 0; az < 360; az += 15) {
    const i = Math.round(az / profile.step_deg);
    const row = document.createElement("tr");
    const name = document.createElement("th");
    name.scope = "row";
    name.textContent = `${directionLabel(az)}, ${az}°`;
    const ours = document.createElement("td");
    ours.className = "num";
    ours.textContent = degrees(profile.elevation_deg[i]) + (profile.lower_bound[i] ? " (alt sınır)" : "");
    const theirs = document.createElement("td");
    theirs.className = "num";
    const pv = pvgisAt(data.pvgis, az);
    theirs.textContent = pv === null ? "yok" : degrees(pv);
    row.append(name, ours, theirs);
    rows.push(row);
  }
  els.horizonTableBody.replaceChildren(...rows);
}

export function renderHorizonChart(data) {
  const Chart = window.Chart;
  if (!Chart) {
    els.horizonChartWrap.hidden = true;
    els.horizonTable.classList.remove("visually-hidden");
    els.horizonTable.classList.add("solar-table");
    return;
  }
  const profile = data.profile;
  const step = profile.step_deg;
  const terrain = profile.elevation_deg.map((y, i) => ({ x: i * step, y }));
  terrain.push({ x: 360, y: profile.elevation_deg[0] });
  const missing = profile.elevation_deg.map((y, i) => ({ x: i * step, y: profile.lower_bound[i] ? y : null }));
  const path = (key) => (data.sun.paths[key] ? data.sun.paths[key].path.map((pt) => ({ x: pt.azimuth_deg, y: pt.elevation_deg })) : []);
  const pv = data.pvgis && data.pvgis.available
    ? data.pvgis.azimuth_deg.map((x, i) => ({ x, y: Math.max(0, data.pvgis.elevation_deg[i]) })).concat([{ x: 360, y: Math.max(0, data.pvgis.elevation_deg[0]) }])
    : [];
  const winterTop = Math.max(0, ...path("winter").map((pt) => pt.y));
  const yMax = Math.min(90, Math.ceil(Math.max(30, data.max.elevation_deg + 5, winterTop + 5) / 10) * 10);
  const line = (label, points, color, extra = {}) => ({ label, data: points, borderColor: color, backgroundColor: color, borderWidth: 2, pointRadius: 0, parsing: false, ...extra });
  const datasets = [
    line("Arazi ufku", terrain, HORIZON_COLORS.terrain, { fill: "origin", backgroundColor: HORIZON_COLORS.fill, borderWidth: 1.5 }),
    line("21 Haziran güneş yolu", path("summer"), HORIZON_COLORS.summer),
    line("21 Aralık güneş yolu", path("winter"), HORIZON_COLORS.winter),
  ];
  if (pv.length) datasets.push(line("PVGIS ufku", pv, HORIZON_COLORS.pvgis, { borderDash: [5, 4], borderWidth: 1.5 }));
  if (profile.lower_bound.some(Boolean)) datasets.push(line("Veri eksik (alt sınır)", missing, HORIZON_COLORS.missing, { borderDash: [2, 3], spanGaps: false }));
  const muted = "#5E6B75";
  const font = { family: "Barlow", size: 11 };
  if (state.horizonChart) state.horizonChart.destroy();
  state.horizonChart = new Chart(els.horizonChart, {
    type: "line",
    data: { datasets },
    options: {
      animation: false,
      responsive: true,
      maintainAspectRatio: false,
      locale: "tr-TR",
      interaction: { mode: "nearest", intersect: false },
      plugins: {
        legend: { position: "bottom", labels: { color: muted, font, boxWidth: 14, boxHeight: 2 } },
        tooltip: {
          callbacks: {
            title: (items) => `${directionLabel(items[0].parsed.x)}, ${wholeNumber.format(items[0].parsed.x)}°`,
            label: (item) => `${item.dataset.label}: ${degrees(item.parsed.y)}`,
          },
        },
      },
      scales: {
        x: {
          type: "linear",
          min: 0,
          max: 360,
          grid: { color: "#E3E8E5" },
          ticks: { stepSize: 45, color: muted, font, callback: (value) => DIRECTION_SHORT[Math.round(value / 45)] ?? "" },
        },
        y: {
          min: 0,
          max: yMax,
          title: { display: true, text: "Yükseklik açısı (°)", color: muted, font },
          ticks: { color: muted, maxTicksLimit: 6, font },
          grid: { color: "#E3E8E5" },
          border: { display: false },
        },
      },
    },
  });
}
