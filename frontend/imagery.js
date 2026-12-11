// Imagery date of the selected point.
import { MESSAGES, readJson } from "./api.js";
import { els, state } from "./dom.js";
import { dayLong, upToTwoDecimals } from "./format.js";

export function hideImagery() {
  state.imageryToken += 1;
  els.imageryDate.hidden = true;
  els.imageryDate.textContent = "";
  els.imageryDate.removeAttribute("title");
}

export async function loadImagery(lat, lon) {
  const token = ++state.imageryToken;
  const current = () =>
    token === state.imageryToken && state.confirmed && state.confirmed.lat === lat && state.confirmed.lon === lon;
  let response;
  try {
    response = await fetch(`/api/imagery?lat=${encodeURIComponent(lat)}&lon=${encodeURIComponent(lon)}`);
  } catch {
    if (current()) showImagery(MESSAGES.imagery);
    return;
  }
  const body = await readJson(response);
  if (!current()) return;
  if (!response.ok) {
    showImagery(body.message || MESSAGES.imagery);
    return;
  }
  showImagery(imageryText(body), imageryTitle(body));
}

export function imageryText(info) {
  if (info.provider === "eox") {
    return `Uydu görüntüsü: ${info.year} yılı bulutsuz Sentinel-2 birleşimi · ${upToTwoDecimals.format(info.resolution_m)} m`;
  }
  if (!info.date) return "Uydu görüntüsü: bu nokta için tarih bilgisi yok";
  const parts = [dayLong.format(new Date(`${info.date}T00:00:00Z`))];
  if (info.source) parts.push(info.source);
  if (info.resolution_m) parts.push(`${upToTwoDecimals.format(info.resolution_m)} m`);
  return `Uydu görüntüsü (bu nokta): ${parts.join(" · ")}`;
}

export function imageryTitle(info) {
  if (info.provider !== "esri") return "";
  const release = info.release ? dayLong.format(new Date(`${info.release}T00:00:00Z`)) : "";
  return `Esri World Imagery kayıtlarına göre (Wayback ${release}). Haritanın başka yerlerinde tarih farklı olabilir.`;
}

export function showImagery(text, title = "") {
  els.imageryDate.textContent = text;
  els.imageryDate.hidden = false;
  if (title) els.imageryDate.title = title;
  else els.imageryDate.removeAttribute("title");
}
