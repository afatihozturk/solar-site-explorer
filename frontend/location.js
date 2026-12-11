// Selecting a point: the Turkey check, place name, swap offer and the point's cards.
import { MESSAGES, readJson } from "./api.js";
import { els, state } from "./dom.js";
import { numberFormat } from "./format.js";
import { flyTo, placeMarker, removeMarker, stopOrbit, updateOrbitButton } from "./map.js";
import { hideImagery, loadImagery } from "./imagery.js";
import { hideTerrain, loadTerrain } from "./cards/terrain.js";
import { hideHorizon, loadHorizon } from "./cards/horizon.js";
import { hideSolar, loadSolar } from "./cards/solar.js";
import { hidePv, loadPv } from "./cards/pv.js";
import { hideSuitability, loadSuitability } from "./cards/suitability.js";
import { updateCardsNote } from "./sites.js";

export function showMessage(text) {
  els.message.textContent = text;
  els.message.hidden = !text;
}

export function hideSwap() {
  els.swap.hidden = true;
  state.swapTarget = null;
}

export function showSwap(lat, lon) {
  // Offer the swapped point; never swap on our own.
  state.swapTarget = { lat: lon, lon: lat };
  els.swap.hidden = false;
}

// All cards of a point, together. The tabs show only while a point has passed the check.
export function hideCards() {
  // Keep the tabs while one of them has the keyboard focus, so the focus is not lost.
  if (!els.tabs.contains(document.activeElement)) els.tabs.hidden = true;
  els.cardsNote.hidden = true; // shown again once the new point is confirmed (sites.updateCardsNote)
  hideTerrain(); // any answer still on its way belongs to a point we left
  hideSuitability();
  hideHorizon();
  hideSolar();
  hidePv();
  hideImagery();
}

export function loadCards(lat, lon) {
  els.tabs.hidden = false;
  loadTerrain(lat, lon);
  loadSuitability(lat, lon); // V2-5: the whole site when (lat, lon) is its location point
  loadHorizon(lat, lon);
  loadSolar(lat, lon);
  loadPv(lat, lon);
  loadImagery(lat, lon);
}

// source: "coordinate" (typed), "address" (search candidate), "swap" (user accepted a swap), "click" or
// "site" (a site's location point, V2-4b).
// Only typed coordinates can have latitude and longitude in the wrong order, so only they get a swap offer.
export function setChecking(value) {
  state.checking = value;
  updateOrbitButton();
}

export async function selectLocation(lat, lon, { source, selection }) {
  stopOrbit();
  hideCards();
  setChecking(true);
  showMessage("");
  hideSwap();
  els.hint.hidden = true;
  els.coords.hidden = false;
  showCoords(lat, lon);
  els.placeName.textContent = "Konum kontrol ediliyor…";
  els.placeName.classList.add("pending");

  let response;
  try {
    response = await fetch(`/api/location?lat=${encodeURIComponent(lat)}&lon=${encodeURIComponent(lon)}`);
  } catch (error) {
    if (selection !== state.selection) return;
    console.error(error);
    clearLocation(MESSAGES.server);
    return;
  }
  const body = await readJson(response);
  if (selection !== state.selection) return; // a newer click or search has taken over
  stopOrbit(); // in case a tour around the previous point was started meanwhile
  setChecking(false);
  if (!response.ok) {
    clearLocation(body.message || MESSAGES.generic);
    return;
  }
  els.placeName.classList.remove("pending");
  if (body.status !== "ok") {
    els.placeName.textContent = "";
    removeMarker();
    state.confirmed = null;
    updateOrbitButton();
    if (body.status === "sea" && source === "address") {
      // An address that the 1:10m coastline puts at sea: show the place, but no marker.
      showMessage(MESSAGES.coast);
      flyTo(lat, lon);
      return;
    }
    // Rejected point: no flight, no marker, a clear message and (if it helps) a swap offer.
    showMessage(MESSAGES[body.status] || MESSAGES.generic);
    if (body.swap_suggested && source === "coordinate") showSwap(lat, lon);
    return;
  }

  els.placeName.textContent = body.display_name || "Konum adı alınamadı";
  state.confirmed = { lat, lon, name: els.placeName.textContent };
  updateOrbitButton();
  loadCards(lat, lon); // the cards load in parallel and do not wait for each other
  if (!state.map) return;
  placeMarker(lat, lon);
  updateCardsNote();
  // A site's location point: the map is already fitted to the site (sites.fitSite), so no flight.
  if (source !== "click" && source !== "site") flyTo(lat, lon);
}

export function showCoords(lat, lon) {
  els.coordsValue.textContent = `${numberFormat.format(lat)}; ${numberFormat.format(lon)}`;
  state.shownPoint = { lat, lon };
  updateCardsNote(); // hides "Seçilen nokta" while it is the open site's location point
}

// A check that was overtaken by a new search must not leave "Konum kontrol ediliyor…" behind.
export function restoreConfirmedLocation() {
  if (!els.placeName.classList.contains("pending")) return;
  els.placeName.classList.remove("pending");
  const confirmed = state.confirmed;
  setChecking(false);
  els.placeName.textContent = confirmed ? confirmed.name : "";
  els.coords.hidden = !confirmed;
  els.hint.hidden = Boolean(confirmed);
  if (confirmed) {
    showCoords(confirmed.lat, confirmed.lon);
    loadCards(confirmed.lat, confirmed.lon); // cached on the server, so quick
  }
}

export function clearLocation(message) {
  hideCards();
  state.confirmed = null;
  setChecking(false);
  els.placeName.textContent = "";
  els.placeName.classList.remove("pending");
  removeMarker();
  updateCardsNote();
  showMessage(message);
}

export function applySwap() {
  if (!state.swapTarget) return;
  const { lat, lon } = state.swapTarget;
  els.input.value = `${lat}, ${lon}`;
  els.input.focus(); // the swap button disappears; keep keyboard focus somewhere useful
  // The swapped values are the user's correction, so no second swap is offered.
  selectLocation(lat, lon, { source: "swap", selection: ++state.selection });
}
