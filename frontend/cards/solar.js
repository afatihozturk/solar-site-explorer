// Solar card: annual and monthly irradiation, CSV download.
import { MESSAGES, readJson } from "../api.js";
import { els, state } from "../dom.js";
import { monthDate, monthLong, MONTHS_SHORT, oneDecimal, twoDecimals } from "../format.js";

export const SUN_COLOR = "#E3A233";

export function hideSolar() {
  state.solarToken += 1;
  els.solarCard.hidden = true;
}

export function setSolarStatus(text, isError = false) {
  els.solarCard.hidden = false;
  els.solarBody.hidden = true;
  els.solarStatus.textContent = text;
  els.solarStatus.classList.toggle("error", isError);
}

export async function loadSolar(lat, lon) {
  const token = ++state.solarToken;
  const current = () =>
    token === state.solarToken && state.confirmed && state.confirmed.lat === lat && state.confirmed.lon === lon;
  setSolarStatus("Güneş verisi yükleniyor…");
  let response;
  try {
    response = await fetch(`/api/solar?lat=${encodeURIComponent(lat)}&lon=${encodeURIComponent(lon)}`);
  } catch (error) {
    if (current()) setSolarStatus(MESSAGES.server, true);
    return;
  }
  const body = await readJson(response);
  if (!current()) return;
  if (!response.ok) {
    setSolarStatus(body.message || MESSAGES.solar, true);
    return;
  }
  renderSolar(body, lat, lon);
}

export function renderSolar(data, lat, lon) {
  els.solarAnnual.textContent = data.annual.ghi === null ? "veri yok" : `${oneDecimal.format(data.annual.ghi)} kWh/m²`;
  els.solarDaily.textContent =
    data.daily_mean_ghi === null ? "veri yok" : `${twoDecimals.format(data.daily_mean_ghi)} kWh/m²/gün`;
  const first = monthLong.format(monthDate(data.period.start.slice(0, 7)));
  const last = monthLong.format(monthDate(data.period.end.slice(0, 7)));
  els.solarPeriod.textContent = `Dönem: ${first} ile ${last} arası (son 12 tam ay).`;
  els.solarSource.textContent = data.source.description;
  // Rounded down, so 94,97 never reads as 95,0 next to the "below 95 %" warning.
  els.solarCompleteness.textContent = `%${oneDecimal.format(Math.floor(data.completeness_pct * 10 + 1e-9) / 10)}`;
  els.solarC3s.textContent =
    `Contains modified Copernicus Climate Change Service information ${data.period.end.slice(0, 4)} (ERA5).`;

  const warnings = data.warnings || [];
  els.solarWarnings.replaceChildren(...warnings.map((warning) => {
    const item = document.createElement("li");
    item.textContent = warning.message;
    return item;
  }));
  els.solarWarnings.hidden = warnings.length === 0;

  const base = `/api/solar.csv?lat=${encodeURIComponent(lat)}&lon=${encodeURIComponent(lon)}`;
  els.csvLink.href = base;
  els.csvExcelLink.href = `${base}&format=excel`;
  els.csvError.hidden = true;

  renderSolarTable(data.monthly);
  els.solarStatus.textContent = "";
  els.solarBody.hidden = false;
  els.solarCard.hidden = false;
  renderSolarChart(data.monthly); // after the body is visible, so the chart can measure its box
}

// Download through fetch, so a failed export shows a Turkish message instead of saving an error page.
export async function downloadCsv(event) {
  event.preventDefault();
  const link = event.currentTarget;
  els.csvError.hidden = true;
  let response;
  try {
    response = await fetch(link.href);
  } catch {
    showCsvError(MESSAGES.server);
    return;
  }
  if (!response.ok) {
    const body = await readJson(response);
    showCsvError(body.message || MESSAGES.solar);
    return;
  }
  const blob = await response.blob();
  const match = /filename="([^"]+)"/.exec(response.headers.get("Content-Disposition") || "");
  const url = URL.createObjectURL(blob);
  const temporary = document.createElement("a");
  temporary.href = url;
  temporary.download = match ? match[1] : "gridlens_gunes.csv";
  document.body.append(temporary);
  temporary.click();
  temporary.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function showCsvError(text) {
  els.csvError.textContent = text;
  els.csvError.hidden = false;
}

export function renderSolarTable(monthly) {
  els.solarTableBody.replaceChildren(...monthly.map((m) => {
    const row = document.createElement("tr");
    const name = document.createElement("th");
    name.scope = "row";
    name.textContent = monthLong.format(monthDate(m.month));
    const value = document.createElement("td");
    value.className = "num";
    value.textContent = m.missing ? "eksik" : `${oneDecimal.format(m.ghi)} kWh/m²`;
    row.append(name, value);
    return row;
  }));
}

export function renderSolarChart(monthly) {
  const Chart = window.Chart;
  if (!Chart) {
    // The chart library did not load: show the monthly table instead of an empty box.
    els.solarChartWrap.hidden = true;
    els.solarTable.classList.remove("visually-hidden");
    els.solarTable.classList.add("solar-table");
    return;
  }
  // A month without data gets no bar and the word "eksik" under its name; it is never drawn as 0.
  const labels = monthly.map((m) => {
    const short = MONTHS_SHORT[Number(m.month.slice(5, 7)) - 1];
    return m.missing ? [short, "eksik"] : short;
  });
  const values = monthly.map((m) => (m.missing ? null : m.ghi));
  if (state.chart) {
    state.chart.data.labels = labels;
    state.chart.data.datasets[0].data = values;
    state.chart.$monthly = monthly;
    state.chart.update("none");
    return;
  }
  const muted = "#5E6B75";
  state.chart = new Chart(els.solarChart, {
    type: "bar",
    // The darker outline keeps the light bars at 3:1 contrast against the panel (WCAG 1.4.11).
    data: { labels, datasets: [{ data: values, backgroundColor: SUN_COLOR, borderColor: "#9A6510", borderWidth: 1, borderRadius: 2, maxBarThickness: 18 }] },
    options: {
      animation: false, // the only motion in the app is the flight to a point
      responsive: true,
      maintainAspectRatio: false,
      locale: "tr-TR",
      plugins: {
        legend: { display: false },
        tooltip: {
          callbacks: {
            title: (items) => monthLong.format(monthDate(state.chart.$monthly[items[0].dataIndex].month)),
            label: (item) => `${oneDecimal.format(item.raw)} kWh/m²`,
          },
        },
      },
      scales: {
        x: {
          grid: { display: false },
          ticks: { color: muted, autoSkip: false, maxRotation: 0, font: { family: "Barlow", size: 11 } },
        },
        y: {
          beginAtZero: true,
          title: { display: true, text: "kWh/m²", color: muted, font: { family: "Barlow", size: 11 } },
          ticks: { color: muted, maxTicksLimit: 5, font: { family: "Barlow", size: 11 } },
          grid: { color: "#E3E8E5" },
          border: { display: false },
        },
      },
    },
  });
  state.chart.$monthly = monthly;
}
