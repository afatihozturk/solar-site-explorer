// Drawing and editing the site polygon with Terra Draw (V2-4b). One polygon at a time: the site on the map.
import { TerraDraw, TerraDrawPolygonMode, TerraDrawSelectMode } from "terra-draw";
import { TerraDrawMapLibreGLAdapter } from "terra-draw-maplibre-gl-adapter";
import { state } from "./dom.js";

const SITE_COLOR = "#E3A233";
const SITE_OUTLINE = "#9A6510";

let featureId = null;
let callbacks = { onDrawn: () => {}, onEdited: () => {} };

function modes() {
  return [
    new TerraDrawPolygonMode({
      styles: {
        fillColor: SITE_COLOR,
        fillOpacity: 0.25,
        outlineColor: SITE_COLOR,
        outlineWidth: 2,
        closingPointColor: "#FFFFFF",
        closingPointOutlineColor: SITE_OUTLINE,
        closingPointWidth: 5,
        closingPointOutlineWidth: 2,
      },
    }),
    new TerraDrawSelectMode({
      // Keys must not delete the site behind the user's back: deleting goes through "Sil" and a question.
      keyEvents: { deselect: "Escape", delete: null, rotate: null, scale: null },
      flags: {
        polygon: {
          feature: {
            draggable: true,
            coordinates: { midpoints: true, draggable: true, deletable: true },
          },
        },
      },
      styles: {
        selectedPolygonColor: SITE_COLOR,
        selectedPolygonFillOpacity: 0.25,
        selectedPolygonOutlineColor: SITE_OUTLINE,
        selectedPolygonOutlineWidth: 2,
        selectionPointColor: "#FFFFFF",
        selectionPointOutlineColor: SITE_OUTLINE,
        selectionPointWidth: 5,
        selectionPointOutlineWidth: 2,
        midPointColor: SITE_COLOR,
        midPointOutlineColor: "#FFFFFF",
        midPointWidth: 3,
        midPointOutlineWidth: 1,
      },
    }),
  ];
}

// Called once the map's style has loaded. Without Terra Draw (CDN down) the point flow still works.
export function initDraw(map, handlers) {
  callbacks = { ...callbacks, ...handlers };
  try {
    const draw = new TerraDraw({ adapter: new TerraDrawMapLibreGLAdapter({ map }), modes: modes() });
    draw.start();
    draw.setMode("static");
    draw.on("finish", (id, context) => {
      const action = context && context.action;
      if (action === "draw") {
        // A new polygon replaces the previous one; only one site is on the map.
        for (const f of draw.getSnapshot()) if (f.id !== id && f.geometry.type === "Polygon") draw.removeFeatures([f.id]);
        featureId = id;
        callbacks.onDrawn(geometry());
      } else if (id === featureId) {
        callbacks.onEdited(geometry());
      }
    });
    state.draw = draw;
    return true;
  } catch (error) {
    console.error("Çizim aracı açılamadı:", error);
    state.drawFailed = true;
    return false;
  }
}

export function geometry() {
  if (!state.draw || featureId === null) return null;
  const feature = state.draw.getSnapshotFeature(featureId);
  return feature ? feature.geometry : null;
}

export function hasFeature() {
  return geometry() !== null;
}

// mode: "static" (shown only), "polygon" (drawing a new one) or "select" (editing the current one).
export function setDrawMode(mode) {
  const draw = state.draw;
  if (!draw) return;
  draw.setMode(mode);
  if (mode === "select" && featureId !== null && draw.getSnapshotFeature(featureId)) draw.selectFeature(featureId);
}

export function clearDrawing() {
  featureId = null;
  if (state.draw) state.draw.clear();
}

// Puts a polygon (GeoJSON [lon, lat]) on the map as the current site. Returns false when Terra Draw does
// not accept it (then the site is still valid on the server; it just cannot be edited on the map).
export function showGeometry(polygon) {
  const draw = state.draw;
  if (!draw) return false;
  const mode = draw.getMode();
  clearDrawing();
  draw.setMode("static");
  const [result] = draw.addFeatures([{ type: "Feature", geometry: polygon, properties: { mode: "polygon" } }]);
  if (!result || !result.valid) {
    console.warn("Saha haritada düzenlenemiyor:", result && result.reason);
    return false;
  }
  featureId = result.id;
  if (mode !== "static") setDrawMode(mode === "polygon" ? "static" : mode);
  return true;
}
