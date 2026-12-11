// The map: style, 2D/3D, basemap, marker, flights and the "Etrafında dön" tour.
import * as maplibregl from "https://cdn.jsdelivr.net/npm/maplibre-gl@6.15.0/dist/maplibre-gl.mjs";
import { els, state } from "./dom.js";
import { showMessage, selectLocation } from "./location.js";
import { hideCandidates } from "./search.js";

export const TURKEY_BOUNDS = [[25.6, 35.8], [44.9, 42.2]];
export const FLY_ZOOM = 13;
export const FLY_PITCH = 50;
export const TERRAIN = { source: "dem-terrain", exaggeration: 1.2 };

export const TERRARIUM_TILES = ["https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"];

// Used only if /api/basemap cannot be reached; the server normally decides (Esri with a key, else EOX).
export const FALLBACK_SATELLITE = {
  provider: "eox",
  tiles: ["https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless-2025_3857/default/GoogleMapsCompatible/{z}/{y}/{x}.jpg"],
  tileSize: 256,
  maxzoom: 14,
  attribution:
    'EOxCloudless <a href="https://cloudless.eox.at" target="_blank" rel="noopener">https://cloudless.eox.at</a> by ' +
    '<a href="https://eox.at" target="_blank" rel="noopener">EOX IT Services GmbH</a> ' +
    "(Contains modified Copernicus Sentinel data 2025)",
};

export const ATTRIBUTION = {
  osm: '© <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a> katkıcıları',
  terrain:
    'Arazi karoları: <a href="https://github.com/tilezen/joerd/blob/master/docs/attribution.md" target="_blank" rel="noopener">Mapzen/Tilezen</a> ' +
    "(EU-DEM, Copernicus; SRTM ve GMTED2010, USGS; ETOPO1, NOAA)",
};

export const ORBIT_SECONDS = 36; // one slow 360 degree turn: 10 degrees per second
export const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

export function demSource() {
  return { type: "raster-dem", tiles: TERRARIUM_TILES, encoding: "terrarium", tileSize: 256, maxzoom: 15, attribution: ATTRIBUTION.terrain };
}

export async function loadSatelliteInfo() {
  try {
    const response = await fetch("/api/basemap");
    if (response.ok) return await response.json();
  } catch (error) {
    console.warn("Altlık bilgisi alınamadı, EOX kullanılıyor:", error);
  }
  return FALLBACK_SATELLITE;
}

export function buildStyle(satellite) {
  // Relative tile paths (the Esri proxy) must be absolute for the map's web worker.
  const tiles = satellite.tiles.map((url) => new URL(url, window.location.origin).href.replace(/%7B/g, "{").replace(/%7D/g, "}"));
  return {
    version: 8,
    sources: {
      satellite: {
        type: "raster",
        tiles,
        tileSize: satellite.tileSize,
        maxzoom: satellite.maxzoom,
        attribution: satellite.attribution,
      },
      osm: {
        type: "raster",
        tiles: ["https://tile.openstreetmap.org/{z}/{x}/{y}.png"],
        tileSize: 256,
        maxzoom: 19,
        attribution: ATTRIBUTION.osm,
      },
      // Two separate sources from the same tiles: one for 3D terrain, one for hillshade.
      "dem-terrain": demSource(),
      "dem-hillshade": demSource(),
    },
    layers: [
      { id: "satellite", type: "raster", source: "satellite" },
      { id: "osm", type: "raster", source: "osm", layout: { visibility: "none" } },
      // Hillshade only on the street map; satellite imagery already carries its own shading.
      {
        id: "hillshade",
        type: "hillshade",
        source: "dem-hillshade",
        layout: { visibility: "none" },
        paint: { "hillshade-exaggeration": 0.35, "hillshade-shadow-color": "#1D2B36" },
      },
    ],
  };
}

export function showMapError(text) {
  els.mapError.textContent = text;
  els.mapError.hidden = false;
  els.basemapToggle.disabled = true;
  els.viewToggle.disabled = true;
}

export function initMap() {
  let map;
  try {
    map = new maplibregl.Map({
      container: "map",
      style: buildStyle(state.satellite),
      bounds: TURKEY_BOUNDS,
      fitBoundsOptions: { padding: 24 },
      pitch: 0,
      maxPitch: 60,
      attributionControl: { compact: false },
      // Turkish labels for the map's own controls (screen readers read these).
      locale: {
        "AttributionControl.ToggleAttribution": "Atıfları göster ya da gizle",
        "Map.Title": "Harita",
        "Marker.Title": "Seçilen nokta",
        "NavigationControl.ResetBearing": "Haritayı döndürmek için sürükleyin, kuzeye çevirmek için tıklayın",
        "NavigationControl.ZoomIn": "Yakınlaştır",
        "NavigationControl.ZoomOut": "Uzaklaştır",
      },
    });
  } catch (error) {
    console.error(error);
    showMapError("Harita bu tarayıcıda açılamadı (WebGL2 gerekiyor). Koordinat girişi yine de çalışır.");
    return null;
  }
  map.addControl(new maplibregl.NavigationControl({ visualizePitch: true }), "top-right");
  map.on("error", (event) => {
    console.warn("Harita hatası:", event.error?.message || event);
    // Do not switch sources silently: tell the user and let them choose the street map.
    if (event.sourceId === "satellite" && state.satellite.provider === "esri" && !state.satelliteFailed) {
      state.satelliteFailed = true;
      showMessage("Esri uydu görüntüsü yüklenemedi. Sokak haritasına geçebilir ya da biraz sonra tekrar deneyebilirsiniz.");
    }
  });
  map.once("load", () => {
    // isStyleLoaded() also turns false while tiles load and "load" fires only once, so track readiness here.
    state.styleReady = true;
    state.pendingStyleWork.splice(0).forEach((work) => work());
  });
  // Any touch, drag, wheel or key on the map (navigation buttons included) stops the tour.
  const container = map.getContainer();
  for (const type of ["pointerdown", "wheel", "touchstart", "keydown"]) {
    container.addEventListener(type, () => stopOrbit(), { passive: true });
  }
  document.addEventListener("keydown", (event) => {
    if (state.orbit && event.target !== els.orbitToggle) stopOrbit();
  });
  map.on("click", (event) => {
    if (state.tool !== "point") return; // drawing or editing a site: the click belongs to the polygon
    const { lat, lng } = event.lngLat.wrap(); // clicks on a world copy give longitudes beyond ±180
    hideCandidates();
    selectLocation(lat, lng, { source: "click", selection: ++state.selection });
  });
  return map;
}

export function set3d(enabled) {
  const map = state.map;
  state.is3d = enabled;
  els.viewToggle.textContent = enabled ? "2D" : "3D";
  els.viewToggle.setAttribute("aria-pressed", String(enabled));
  els.viewToggle.setAttribute("aria-label", enabled ? "Düz (2D) görünüme geç" : "3D görünüme geç");
  if (!map) return;
  // setTerrain throws before the style has loaded, so wait for it when needed.
  whenStyleReady(() => map.setTerrain(state.is3d ? TERRAIN : null));
}

export function whenStyleReady(callback) {
  if (state.styleReady) callback();
  else state.pendingStyleWork.push(callback);
}

export function toggleView() {
  if (!state.map) return;
  stopOrbit();
  const enable = !state.is3d;
  set3d(enable);
  state.map.easeTo({ pitch: enable ? FLY_PITCH : 0, bearing: enable ? state.map.getBearing() : 0 });
}

export function toggleBasemap() {
  const map = state.map;
  if (!map || !state.styleReady) return;
  state.street = !state.street;
  map.setLayoutProperty("osm", "visibility", state.street ? "visible" : "none");
  map.setLayoutProperty("satellite", "visibility", state.street ? "none" : "visible");
  map.setLayoutProperty("hillshade", "visibility", state.street ? "visible" : "none");
  els.basemapToggle.textContent = state.street ? "Uydu görüntüsü" : "Sokak haritası";
  els.basemapToggle.setAttribute("aria-pressed", String(state.street));
}

export function removeMarker() {
  if (state.marker) state.marker.remove();
}

export function placeMarker(lat, lon) {
  const map = state.map;
  if (!map) return;
  if (!state.marker) {
    // Sub-pixel positions: otherwise the marker alternates between rounded ("moveend") and unrounded
    // ("move") positions while the camera turns, and jumps by half a pixel on high-density screens.
    state.marker = new maplibregl.Marker({ color: "#E3A233", subpixelPositioning: true });
  }
  state.marker.setLngLat([lon, lat]).addTo(map);
}

export function flyTo(lat, lon) {
  const map = state.map;
  if (!map) return;
  // The oblique 3D view arrives with the flight. Without essential:true MapLibre
  // jumps instead of flying when prefers-reduced-motion is on.
  if (!state.is3d) set3d(true);
  map.flyTo({ center: [lon, lat], zoom: FLY_ZOOM, pitch: FLY_PITCH });
}

// "Etrafında dön": one slow turn around the selected point --------------------------------

export function updateOrbitButton() {
  const running = Boolean(state.orbit);
  const blocked = reducedMotion.matches;
  els.orbitToggle.disabled = !state.map || !state.confirmed || state.checking || (blocked && !running);
  els.orbitToggle.textContent = running ? "Turu durdur" : "Etrafında dön";
  els.orbitToggle.setAttribute("aria-pressed", String(running));
  els.orbitToggle.title = blocked ? "Hareketi azalt ayarı açık olduğu için kapalı" : "";
}

export function stopOrbit() {
  if (!state.orbit) return;
  cancelAnimationFrame(state.orbit.frame);
  state.orbit = null;
  updateOrbitButton();
}

export function startOrbit() {
  const map = state.map, target = state.confirmed;
  if (!map || !target || reducedMotion.matches) return;
  stopOrbit();
  if (!state.is3d) set3d(true);
  const orbit = { frame: 0, started: null, bearing: map.getBearing() };
  state.orbit = orbit;
  updateOrbitButton();
  // Centre the point at the fixed oblique angle first, then turn once around it.
  map.easeTo({ center: [target.lon, target.lat], pitch: FLY_PITCH, duration: 800 });
  map.once("moveend", () => {
    if (state.orbit !== orbit) return; // stopped while centring
    // With 3D terrain every jumpTo re-reads the centre's height from whichever DEM tile is loaded at
    // that moment; tiles of other detail levels arrive while the view turns, so the scene shifted by a
    // pixel or two under the marker. The height is taken once here and held; each frame only turns.
    orbit.elevation = map.getCenterElevation();
    orbit.bearing = map.getBearing();
    const step = (now) => {
      if (state.orbit !== orbit) return;
      if (orbit.started === null) orbit.started = now;
      const progress = Math.min((now - orbit.started) / (ORBIT_SECONDS * 1000), 1);
      map.jumpTo({ bearing: orbit.bearing + 360 * progress, elevation: orbit.elevation });
      if (progress < 1) orbit.frame = requestAnimationFrame(step);
      else stopOrbit();
    };
    orbit.frame = requestAnimationFrame(step);
  });
}

export function toggleOrbit() {
  if (state.orbit) stopOrbit();
  else startOrbit();
}
