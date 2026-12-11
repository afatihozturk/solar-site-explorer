// Production card (kWh/kWp, two mounts).
import { MESSAGES, readJson } from "../api.js";
import { els, state } from "../dom.js";
import { directionLabel, monthDate, monthLong, MONTHS_SHORT, oneDecimal, percentOne, upToTwoDecimals, wholeNumber } from "../format.js";

export const PV_COLORS = { fixed: "#E3A233", fixedBorder: "#9A6510", parallel: "#2F6B5A" };

export function hidePv() {
  state.pvToken += 1;
  els.pvCard.hidden = true;
}

export function setPvStatus(text, isError = false) {
  els.pvCard.hidden = false;
  els.pvBody.hidden = true;
  els.pvStatus.textContent = text;
  els.pvStatus.classList.toggle("error", isError);
}

export async function loadPv(lat, lon) {
  const token = ++state.pvToken;
  const current = () =>
    token === state.pvToken && state.confirmed && state.confirmed.lat === lat && state.confirmed.lon === lon;
  setPvStatus("Üretim hesaplanıyor… Ufuk ve güneş verisi hazır olunca gelir.");
  let response;
  try {
    response = await fetch(`/api/pv?lat=${encodeURIComponent(lat)}&lon=${encodeURIComponent(lon)}`);
  } catch (error) {
    if (current()) setPvStatus(MESSAGES.server, true);
    return;
  }
  const body = await readJson(response);
  if (!current()) return;
  if (!response.ok) {
    setPvStatus(body.message || MESSAGES.pv, true);
    return;
  }
  renderPv(body, lat, lon);
}

export function mountLabel(name, m) {
  if (name === "fixed_south") return `Güneye bakan sabit sehpa, ${wholeNumber.format(m.tilt_deg)}°`;
  if (m.flat) return "Araziye paralel (düz arazi: yatay)";
  return `Araziye paralel, ${oneDecimal.format(m.tilt_deg)}° ${directionLabel(m.azimuth_deg)}`;
}

export function lossText(m) {
  return `Ufuk kaybı ${percentOne.format(m.horizon_loss_pct / 100)} (ufuksuz ${wholeNumber.format(m.annual_kwh_per_kwp_no_horizon)})`;
}

export function renderPv(data, lat, lon) {
  const fixed = data.mounts.fixed_south;
  const parallel = data.mounts.terrain_parallel;
  els.pvFixedLabel.textContent = mountLabel("fixed_south", fixed);
  els.pvParallelLabel.textContent = mountLabel("terrain_parallel", parallel);
  els.pvFixed.textContent = `${wholeNumber.format(fixed.annual_kwh_per_kwp)} kWh/kWp`;
  els.pvParallel.textContent = `${wholeNumber.format(parallel.annual_kwh_per_kwp)} kWh/kWp`;
  els.pvFixedLoss.textContent = lossText(fixed);
  els.pvParallelLoss.textContent = lossText(parallel);
  // Where the horizon loss is marked, the figure with the sky view factor follows as a second value;
  // the main figure never includes it (Decision 30).
  for (const [m, el] of [[fixed, els.pvFixedSvf], [parallel, els.pvParallelSvf]]) {
    const show = Boolean(m.svf && m.svf.show_in_card);
    el.hidden = !show;
    el.textContent = show
      ? `Yaygın ışınım kaybı dahil edilirse: ${wholeNumber.format(m.svf.annual_kwh_per_kwp)} kWh/kWp (−${percentOne.format(m.svf.extra_loss_pct / 100)})`
      : "";
  }

  const warnings = data.warnings || [];
  els.pvWarnings.replaceChildren(...warnings.map((text) => {
    const item = document.createElement("li");
    item.textContent = text;
    return item;
  }));
  els.pvWarnings.hidden = warnings.length === 0;

  const first = monthLong.format(monthDate(data.period.start.slice(0, 7)));
  const last = monthLong.format(monthDate(data.period.end.slice(0, 7)));
  const q = data.data_quality;
  const share = q.ghi_share_pct_by_basis;
  els.pvQuality.textContent =
    `Dönem: ${first} ile ${last} arası. Işınımın ${percentOne.format(share.satellite / 100)} kadarı uydu (MSG) ölçümü, ` +
    `${percentOne.format(share.erbs / 100)} kadarı alacakaranlıkta Erbs modeliyle ayrıştırıldı, ${percentOne.format(share.era5 / 100)} kadarı ERA5; ` +
    `hesaba giren gündüz saatleri ${percentOne.format(q.used_daylight_pct / 100)}.`;

  const m = data.model;
  els.pvModel.textContent =
    `Model: ${m.library}; güneş konumu saatin ortasında; ${m.transposition}; sıcaklık ${m.temperature_model} (ERA5 sıcaklık ve rüzgâr); ` +
    `DC modeli ${m.dc_model_label}` +
    (m.dc_model === "pvwatts" ? ` (sıcaklık katsayısı %${upToTwoDecimals.format(m.gamma_pdc_per_c * 100)}/°C)` : "") +
    `; sistem kayıpları ${percentOne.format(m.losses_total_pct / 100)}; ` +
    `inverter verimi ${percentOne.format(m.inverter_eff_nominal)}, DC/AC ${upToTwoDecimals.format(m.dc_ac_ratio)}; yer yansıtması ${upToTwoDecimals.format(m.albedo)}. ` +
    "Ufuk doğrudan ışınımı keser. Yaygın ışınım kaybı (gökyüzü görüş faktörü) doğrulanmamış bir yaklaşım olduğu için ana değerlere dahil değildir; ufuk kaybı %2'yi aşan sahalarda ikinci değer olarak gösterilir.";

  const base = `/api/pv.csv?lat=${encodeURIComponent(lat)}&lon=${encodeURIComponent(lon)}`;
  els.pvCsvLink.href = base;
  els.pvCsvExcelLink.href = `${base}&format=excel`;
  els.pvCsvError.hidden = true;

  renderPvTable(fixed.monthly, parallel.monthly);
  renderPvChart(fixed.monthly, parallel.monthly);
  els.pvStatus.textContent = "";
  els.pvBody.hidden = false;
  els.pvCard.hidden = false;
}

export function renderPvTable(fixed, parallel) {
  els.pvTableBody.replaceChildren(...fixed.map((m, i) => {
    const row = document.createElement("tr");
    const name = document.createElement("th");
    name.scope = "row";
    name.textContent = monthLong.format(monthDate(m.month));
    const cell = (value) => {
      const td = document.createElement("td");
      td.className = "num";
      td.textContent = value === null ? "eksik" : `${oneDecimal.format(value)} kWh/kWp`;
      return td;
    };
    const a = cell(m.kwh_per_kwp);
    const b = cell(parallel[i].kwh_per_kwp);
    row.append(name, a, b);
    return row;
  }));
}

export function renderPvChart(fixed, parallel) {
  const Chart = window.Chart;
  if (!Chart) {
    els.pvChartWrap.hidden = true;
    els.pvTable.classList.remove("visually-hidden");
    els.pvTable.classList.add("solar-table");
    return;
  }
  // A month without data gets no bar and the word "eksik" under its name; it is never drawn as 0.
  const labels = fixed.map((m) => {
    const short = MONTHS_SHORT[Number(m.month.slice(5, 7)) - 1];
    return m.kwh_per_kwp === null ? [short, "eksik"] : short;
  });
  const muted = "#5E6B75";
  const font = { family: "Barlow", size: 11 };
  if (state.pvChart) state.pvChart.destroy();
  state.pvChart = new Chart(els.pvChart, {
    type: "bar",
    data: {
      labels,
      datasets: [
        { label: "Sabit sehpa", data: fixed.map((m) => m.kwh_per_kwp), backgroundColor: PV_COLORS.fixed, borderColor: PV_COLORS.fixedBorder, borderWidth: 1, borderRadius: 2, maxBarThickness: 10 },
        { label: "Araziye paralel", data: parallel.map((m) => m.kwh_per_kwp), backgroundColor: PV_COLORS.parallel, borderRadius: 2, maxBarThickness: 10 },
      ],
    },
    options: {
      animation: false,
      responsive: true,
      maintainAspectRatio: false,
      locale: "tr-TR",
      plugins: {
        legend: { position: "bottom", labels: { color: muted, font, boxWidth: 12, boxHeight: 8 } },
        tooltip: {
          callbacks: {
            title: (items) => monthLong.format(monthDate(fixed[items[0].dataIndex].month)),
            label: (item) => (item.raw === null ? `${item.dataset.label}: eksik` : `${item.dataset.label}: ${oneDecimal.format(item.raw)} kWh/kWp`),
          },
        },
      },
      scales: {
        x: { grid: { display: false }, ticks: { color: muted, autoSkip: false, maxRotation: 0, font } },
        y: {
          beginAtZero: true,
          title: { display: true, text: "kWh/kWp", color: muted, font },
          ticks: { color: muted, maxTicksLimit: 5, font },
          grid: { color: "#E3E8E5" },
          border: { display: false },
        },
      },
    },
  });
}

export async function downloadPvCsv(event) {
  event.preventDefault();
  const link = event.currentTarget;
  els.pvCsvError.hidden = true;
  let response;
  try {
    response = await fetch(link.href);
  } catch {
    els.pvCsvError.textContent = MESSAGES.server;
    els.pvCsvError.hidden = false;
    return;
  }
  if (!response.ok) {
    const body = await readJson(response);
    els.pvCsvError.textContent = body.message || MESSAGES.pv;
    els.pvCsvError.hidden = false;
    return;
  }
  const blob = await response.blob();
  const match = /filename="([^"]+)"/.exec(response.headers.get("Content-Disposition") || "");
  const url = URL.createObjectURL(blob);
  const temporary = document.createElement("a");
  temporary.href = url;
  temporary.download = match ? match[1] : "gridlens_uretim.csv";
  document.body.append(temporary);
  temporary.click();
  temporary.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
