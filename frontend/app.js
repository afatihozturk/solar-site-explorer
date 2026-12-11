// GridLens front end (ES modules, no build step): start-up and event wiring.
import { els, state } from "./dom.js";
import { initMap, loadSatelliteInfo, reducedMotion, set3d, stopOrbit, toggleBasemap, toggleOrbit, toggleView, updateOrbitButton } from "./map.js";
import { applySwap } from "./location.js";
import { onCandidateKey, onSearchInput, onSearchKey, submitQuery } from "./search.js";
import { downloadCsv } from "./cards/solar.js";
import { downloadPvCsv } from "./cards/pv.js";
import { whenStyleReady } from "./map.js";
import { initDraw } from "./draw.js";
import { initSites, onDrawn, onEdited, updateTools } from "./sites.js";
import { initTabs } from "./tabs.js";
import { initSuitability } from "./cards/suitability.js";

// The satellite source's attribution also goes into the panel's sources list (it always stays visible there).
function showSatelliteAttribution(satellite) {
  const item = document.getElementById("attr-satellite");
  const name = satellite.provider === "esri" ? "Esri World Imagery" : "EOxCloudless (Sentinel-2)";
  const extra = satellite.provider === "esri" ? " Görüntü tarihi: Esri World Imagery Metadata." : " Lisans: CC BY-NC-SA 4.0, ticari olmayan kullanım.";
  item.innerHTML = `Uydu görüntüsü (${name}): ${satellite.attribution}.${extra}`; // attribution HTML comes from our own server config
}

// C3S asks for the year of the data: the year of the last full month, as the solar period ends there.
function showC3sYear() {
  const today = new Date();
  const year = today.getMonth() === 0 ? today.getFullYear() - 1 : today.getFullYear();
  document.getElementById("attr-c3s").textContent =
    `Contains modified Copernicus Climate Change Service information ${year} (ERA5).`;
}

showC3sYear();
state.satellite = await loadSatelliteInfo();
showSatelliteAttribution(state.satellite);
state.map = initMap();
els.form.addEventListener("submit", submitQuery);
els.input.addEventListener("input", onSearchInput);
els.input.addEventListener("keydown", onSearchKey);
els.viewToggle.addEventListener("click", toggleView);
els.basemapToggle.addEventListener("click", toggleBasemap);
els.swapButton.addEventListener("click", applySwap);
els.candidates.addEventListener("keydown", onCandidateKey);
els.orbitToggle.addEventListener("click", toggleOrbit);
els.csvLink.addEventListener("click", downloadCsv);
els.csvExcelLink.addEventListener("click", downloadCsv);
els.pvCsvLink.addEventListener("click", downloadPvCsv);
els.pvCsvExcelLink.addEventListener("click", downloadPvCsv);
reducedMotion.addEventListener("change", () => {
  if (reducedMotion.matches) stopOrbit();
  updateOrbitButton();
});
updateOrbitButton();
// The page opens flat (2D) on the whole of Turkey; the oblique 3D view comes with the first flight.
set3d(false);
// V2-4b: tabs, projects and sites; Terra Draw starts once the map's style has loaded.
initTabs();
initSuitability();
initSites();
if (state.map) {
  whenStyleReady(() => {
    initDraw(state.map, { onDrawn, onEdited });
    updateTools();
  });
}
