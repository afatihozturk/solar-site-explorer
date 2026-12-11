"""How far is the ERA5 grid point Open-Meteo picks from the requested point, across Turkey?

    python scripts/measure_era5_grid.py --out data/benchmark/era5_grid.json     # about 3 minutes

The measurement behind config.ERA5_TEMP_WIND_MAX_OFFSET_DEG. For random points in Turkey (fixed seed;
a regular grid would sit on ERA5's own 0.25 deg nodes and always find offset 0) and named valley points one one-day ERA5 request is sent exactly as v1 sends it
(models=era5, default cell selection), and the returned grid point and elevation are recorded. A second
one-day request at the grid point itself with elevation=nan and cell_selection=nearest returns that
cell's model elevation, so the elevation difference can be reported too. Requests are light (one day,
one variable) and spaced out for Open-Meteo's fair-use limits.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from backend import boundaries, config, http_client  # noqa: E402

DAY = "2026-06-01"
SAMPLES = 400
SEED = 2026
PAUSE_S = 0.15
NAMED = {
    "ikizdere": (40.779, 40.559),
    "kemaliye": (39.2617, 38.4967),
    "yusufeli": (40.8197, 41.5447),
    "erciyes_kuzey": (38.56, 35.447),
    "rize_kiyi": (41.02, 40.52),
    "harran": (36.95, 38.95),
    "dogubayazit": (39.547, 44.084),
}


def era5(lat: float, lon: float, extra: dict | None = None) -> dict:
    params = {
        "latitude": lat,
        "longitude": lon,
        "start_date": DAY,
        "end_date": DAY,
        "hourly": "temperature_2m",
        "models": config.ERA5_MODEL,
        "timezone": config.SOLAR_TIMEZONE,
        **(extra or {}),
    }
    r = http_client.get(config.OPEN_METEO_ARCHIVE_URL, source="open-meteo-era5", params=params)
    r.raise_for_status()
    body = r.json()
    return {"lat": float(body["latitude"]), "lon": float(body["longitude"]), "elevation": body.get("elevation")}


def km(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(a))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=ROOT / "data" / "benchmark" / "era5_grid.json")
    args = parser.parse_args()
    points = dict(NAMED)
    rng = np.random.default_rng(SEED)
    while len(points) < SAMPLES + len(NAMED):
        lat, lon = round(float(rng.uniform(35.8, 42.2)), 3), round(float(rng.uniform(25.6, 44.9)), 3)
        if boundaries.classify(lat, lon) == boundaries.STATUS_OK:
            points[f"r_{lat:.3f}_{lon:.3f}"] = (lat, lon)
    rows = []
    for name, (lat, lon) in points.items():
        try:
            picked = era5(lat, lon)
            time.sleep(PAUSE_S)
            cell = era5(picked["lat"], picked["lon"], {"elevation": "nan", "cell_selection": "nearest"})
            time.sleep(PAUSE_S)
        except Exception as exc:  # noqa: BLE001  record and go on
            rows.append({"name": name, "lat": lat, "lon": lon, "error": str(exc)[:200]})
            continue
        offset = max(abs(picked["lat"] - lat), abs(picked["lon"] - lon))
        rows.append(
            {
                "name": name,
                "lat": lat,
                "lon": lon,
                "grid_lat": picked["lat"],
                "grid_lon": picked["lon"],
                "max_offset_deg": round(offset, 4),
                "distance_km": round(km(lat, lon, picked["lat"], picked["lon"]), 1),
                "point_elevation_m": picked["elevation"],
                "cell_elevation_m": cell["elevation"],
                "elevation_diff_m": None if cell["elevation"] is None or picked["elevation"] is None else round(cell["elevation"] - picked["elevation"], 0),
            }
        )
    ok = [r for r in rows if "error" not in r]
    offsets = np.array([r["max_offset_deg"] for r in ok])
    dists = np.array([r["distance_km"] for r in ok])
    summary = {
        "points": len(rows),
        "errors": len(rows) - len(ok),
        "offset_over_0_2": int((offsets > 0.2 + 1e-9).sum()),
        "offset_percentiles_deg": {p: round(float(np.percentile(offsets, p)), 3) for p in (50, 90, 95, 99, 100)},
        "distance_percentiles_km": {p: round(float(np.percentile(dists, p)), 1) for p in (50, 90, 95, 99, 100)},
        "far": [r for r in ok if r["max_offset_deg"] > 0.2 + 1e-9],
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps({"day": DAY, "summary": summary, "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "far"}, ensure_ascii=False))
    for r in summary["far"]:
        print(f"  {r['name']:16s} {r['lat']:.3f},{r['lon']:.3f} -> {r['grid_lat']},{r['grid_lon']}  {r['max_offset_deg']}° {r['distance_km']} km  nokta {r['point_elevation_m']} m, hücre {r['cell_elevation_m']} m")
    print(f"Yazıldı: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
