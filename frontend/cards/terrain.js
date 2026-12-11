// Terrain card and the "Baktığı yön" compass.
import { MESSAGES, readJson } from "../api.js";
import { els, state } from "../dom.js";
import { metres, oneDecimal, wholeNumber } from "../format.js";

export const COMPASS_FULL_SLOPE = 30; // the aspect arrow reaches full length at 30 degrees of slope

export function hideTerrain() {
  state.terrainToken += 1; // any answer still on its way belongs to a point we left
  els.terrainCard.hidden = true;
}

export function setTerrainStatus(text, isError = false) {
  els.terrainCard.hidden = false;
  els.terrainBody.hidden = true;
  els.terrainStatus.textContent = text;
  els.terrainStatus.classList.toggle("error", isError);
}

export async function loadTerrain(lat, lon) {
  const token = ++state.terrainToken;
  // Draw only for the request that is still the latest and for the point that is still confirmed.
  const current = () =>
    token === state.terrainToken && state.confirmed && state.confirmed.lat === lat && state.confirmed.lon === lon;
  setTerrainStatus("Arazi bilgisi yükleniyor…");
  let response;
  try {
    response = await fetch(`/api/terrain?lat=${encodeURIComponent(lat)}&lon=${encodeURIComponent(lon)}`);
  } catch (error) {
    if (current()) setTerrainStatus(MESSAGES.server, true);
    return;
  }
  const body = await readJson(response);
  if (!current()) return;
  if (!response.ok) {
    setTerrainStatus(body.message || MESSAGES.generic, true);
    return;
  }
  renderTerrain(body);
}

export function aspectText(part) {
  return part.aspect_deg === null ? part.aspect_label : `${part.aspect_label}, ${wholeNumber.format(part.aspect_deg)}°`;
}

export function renderTerrain(data) {
  const area = data.area_mean;
  const cells = els.terrainCells;
  cells.elevPoint.textContent = `${metres.format(data.elevation_m)} m`;
  cells.elevArea.textContent = `${metres.format(area.elevation_m)} m`;
  cells.slopePoint.textContent = `${oneDecimal.format(data.slope_deg)}°`;
  cells.slopeArea.textContent = `${oneDecimal.format(area.slope_deg)}°`;
  cells.aspectPoint.textContent = aspectText(data);
  cells.aspectArea.textContent = aspectText(area);
  els.terrainSource.textContent =
    `Kaynak: ${data.source}. Yüzey modeli olduğu için bina ve ağaç yükseklikleri de dahildir. ` +
    "Pusula 100 m çevreyi gösterir.";
  els.compass.replaceChildren(buildCompass(area));
  els.terrainStatus.textContent = "";
  els.terrainBody.hidden = false;
  els.terrainCard.hidden = false;
}

export const SVG_NS = "http://www.w3.org/2000/svg";
export const COMPASS_LABELS = ["K", "KD", "D", "GD", "G", "GB", "B", "KB"];

export function svg(tag, attributes = {}, text) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  if (text !== undefined) node.textContent = text;
  return node;
}

// Eight-direction compass against true north. The arrow points where the ground falls (aspect),
// its length grows with slope; the southern half is tinted because the sun is to the south.
export function buildCompass(part) {
  const size = 112, c = size / 2, r = 40;
  const root = svg("svg", { viewBox: `0 0 ${size} ${size}`, role: "img" });
  const label = part.aspect_deg === null
    ? `Baktığı yön: düz, eğim ${oneDecimal.format(part.slope_deg)} derece`
    : `Baktığı yön: ${part.aspect_label}, ${wholeNumber.format(part.aspect_deg)} derece; eğim ${oneDecimal.format(part.slope_deg)} derece`;
  root.append(svg("title", {}, label));
  root.append(svg("path", { d: `M ${c + r} ${c} A ${r} ${r} 0 0 1 ${c - r} ${c} Z`, fill: "#E3A233", "fill-opacity": "0.16" }));
  root.append(svg("circle", { cx: c, cy: c, r, fill: "none", stroke: "#B9C3BE", "stroke-width": "1.5" }));
  COMPASS_LABELS.forEach((name, index) => {
    const angle = (index * 45 * Math.PI) / 180;
    const sin = Math.sin(angle), cos = Math.cos(angle);
    const major = index % 2 === 0;
    root.append(svg("line", {
      x1: c + (r - (major ? 6 : 4)) * sin, y1: c - (r - (major ? 6 : 4)) * cos,
      x2: c + r * sin, y2: c - r * cos, stroke: "#8A9690", "stroke-width": major ? "1.5" : "1",
    }));
    const lr = r + 9;
    root.append(svg("text", {
      x: c + lr * sin, y: c - lr * cos + 3.5, "text-anchor": "middle",
      "font-size": major ? "10" : "7.5", "font-weight": name === "K" ? "600" : "400", fill: "#5E6B75",
    }, name));
  });
  if (part.aspect_deg === null) {
    root.append(svg("circle", { cx: c, cy: c, r: 4, fill: "#2F6B5A" }));
    root.append(svg("text", { x: c, y: c + 17, "text-anchor": "middle", "font-size": "10", fill: "#2F6B5A" }, "Düz"));
    return root;
  }
  // Linear from the 2 degree flat threshold (shortest visible arrow) to full length at 30 degrees.
  const minLength = 9, maxLength = r - 8;
  const t = (Math.min(Math.max(part.slope_deg, 2), COMPASS_FULL_SLOPE) - 2) / (COMPASS_FULL_SLOPE - 2);
  const length = minLength + (maxLength - minLength) * t;
  const angle = (part.aspect_deg * Math.PI) / 180;
  const tipX = c + length * Math.sin(angle), tipY = c - length * Math.cos(angle);
  root.append(svg("line", { x1: c, y1: c, x2: tipX, y2: tipY, stroke: "#2F6B5A", "stroke-width": "3", "stroke-linecap": "round" }));
  const head = 7, spread = 0.5;
  const left = angle + Math.PI - spread, right = angle + Math.PI + spread;
  root.append(svg("path", {
    d: `M ${tipX} ${tipY} L ${tipX + head * Math.sin(left)} ${tipY - head * Math.cos(left)} L ${tipX + head * Math.sin(right)} ${tipY - head * Math.cos(right)} Z`,
    fill: "#2F6B5A",
  }));
  root.append(svg("circle", { cx: c, cy: c, r: 2.5, fill: "#2F6B5A" }));
  return root;
}
