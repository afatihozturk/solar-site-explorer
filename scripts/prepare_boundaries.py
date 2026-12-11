"""Build the small offline boundary files in data/boundaries/ (run once; the outputs are committed).

    python scripts/prepare_boundaries.py

Outputs:
- turkey.geojson      Natural Earth 1:10m admin-0 polygon of Turkey (ADM0_A3 == "TUR")
- land_clip.geojson   Natural Earth 1:10m land, clipped to lat 30..48, lon 18..52
- dem_tiles_tr.json   Copernicus GLO-30 tiles that intersect Turkey: available ones and the
                      ones missing from GLO-30 (served from GLO-90 instead). v2 adds
                      horizon_tiles: every GLO-30 and GLO-90 tile within HORIZON_TILE_MARGIN_KM
                      of Turkey, neighbouring countries included, for the horizon search. The v1
                      fields keep their content.

Natural Earth is public domain and is downloaded from one pinned commit.
"""

from __future__ import annotations

import json
import math
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import shapely  # noqa: E402
from shapely.geometry import box, mapping, shape  # noqa: E402

from backend import config, http_client  # noqa: E402

SOURCES = {
    "countries": ("ne_10m_admin_0_countries.geojson", 13_287_234),
    "land": ("ne_10m_land.geojson", 10_157_965),
}
CLIP_BOX = box(18.0, 30.0, 52.0, 48.0)  # lon/lat order: minx, miny, maxx, maxy
PRECISION = 1e-5  # about 1 m; keeps the files small and the polygons valid
DOWNLOAD_TIMEOUT_SECONDS = 120.0


def download(name: str, expected_size: int) -> dict:
    url = config.NATURAL_EARTH_RAW_URL.format(name=name)
    print(f"İndiriliyor: {name} ...", flush=True)
    response = http_client.get(url, source="natural-earth", timeout=DOWNLOAD_TIMEOUT_SECONDS)
    if response.status_code != 200:
        raise SystemExit(f"{name}: HTTP {response.status_code}")
    if len(response.content) != expected_size:
        raise SystemExit(f"{name}: beklenen boyut {expected_size:,} B, gelen {len(response.content):,} B")
    return response.json()


def write_geojson(path: Path, geometry, properties: dict) -> None:
    geometry = shapely.set_precision(geometry, PRECISION)
    if not geometry.is_valid:
        raise SystemExit(f"{path.name}: geometri geçersiz")
    feature = {"type": "Feature", "properties": properties, "geometry": mapping(geometry)}
    collection = {"type": "FeatureCollection", "features": [feature]}
    path.write_text(json.dumps(collection, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"Yazıldı: {path.relative_to(config.ROOT_DIR)} ({path.stat().st_size:,} B, {shapely.get_num_coordinates(geometry):,} nokta)")


def tile_name(lat: int, lon: int) -> str:
    return f"N{lat:02d}_00_E{lon:03d}_00"


def build_dem_tile_list(turkey) -> dict:
    response = http_client.get(f"{config.DEM_GLO30_BASE_URL}/tileList.txt", source="copernicus-dem", timeout=60.0)
    if response.status_code != 200:
        raise SystemExit(f"tileList.txt: HTTP {response.status_code}")
    published = set(response.text.split())
    minx, miny, maxx, maxy = turkey.bounds
    available, missing = [], []
    for lat in range(math.floor(miny), math.floor(maxy) + 1):
        for lon in range(math.floor(minx), math.floor(maxx) + 1):
            if not turkey.intersects(box(lon, lat, lon + 1, lat + 1)):
                continue
            name = tile_name(lat, lon)
            (available if f"Copernicus_DSM_COG_10_{name}_DEM" in published else missing).append(name)
    print(f"GLO-30 karoları: {len(available)} mevcut, {len(missing)} eksik ({', '.join(missing)})")
    return {
        "source": f"{config.DEM_GLO30_BASE_URL}/tileList.txt",
        "generated": date.today().isoformat(),
        "glo30_available": available,
        "glo30_missing_use_glo90": missing,
        "horizon_tiles": build_horizon_tile_list(turkey, published),
    }


def _published_tiles(code: str, entries) -> set[str]:
    """Tile names (N39_00_E044_00) from tileList.txt entries (Copernicus_DSM_COG_10_N39_00_E044_00_DEM)."""
    prefix, suffix = f"Copernicus_DSM_COG_{code}_", "_DEM"
    return {e[len(prefix) : -len(suffix)] for e in entries if e.startswith(prefix) and e.endswith(suffix)}


def build_horizon_tile_list(turkey, glo30_lines: set[str]) -> dict:
    """Tiles the horizon search may touch: Turkey buffered by the margin, in both resolutions.

    A tile in neither list is open sea for Copernicus (it publishes every tile with land); the
    horizon code still checks such pixels against the Natural Earth land polygon.
    """
    response = http_client.get(f"{config.DEM_GLO90_BASE_URL}/tileList.txt", source="copernicus-dem", timeout=60.0)
    if response.status_code != 200:
        raise SystemExit(f"GLO-90 tileList.txt: HTTP {response.status_code}")
    glo30 = _published_tiles("10", glo30_lines)
    glo90 = _published_tiles("30", response.text.split())
    # Degrees of longitude are the short ones: buffer by the margin measured at the northernmost latitude.
    north = turkey.bounds[3]
    margin_deg = config.HORIZON_TILE_MARGIN_KM / (111.32 * math.cos(math.radians(north + 1.0)))
    region = turkey.buffer(margin_deg)
    minx, miny, maxx, maxy = region.bounds
    names = []
    for lat in range(math.floor(miny), math.floor(maxy) + 1):
        for lon in range(math.floor(minx), math.floor(maxx) + 1):
            if region.intersects(box(lon, lat, lon + 1, lat + 1)):
                names.append(tile_name(lat, lon))
    in30 = [n for n in names if n in glo30]
    in90 = [n for n in names if n in glo90]
    print(f"Ufuk karoları ({config.HORIZON_TILE_MARGIN_KM:g} km pay): {len(names)} karo, GLO-30 {len(in30)}, GLO-90 {len(in90)}")
    return {
        "margin_km": config.HORIZON_TILE_MARGIN_KM,
        "sources": [f"{config.DEM_GLO30_BASE_URL}/tileList.txt", f"{config.DEM_GLO90_BASE_URL}/tileList.txt"],
        "region_bounds": [round(v, 4) for v in region.bounds],
        "glo30": in30,
        "glo90": in90,
    }


def main() -> int:
    config.BOUNDARIES_DIR.mkdir(parents=True, exist_ok=True)

    countries = download(*SOURCES["countries"])
    matches = [f for f in countries["features"] if f["properties"].get("ADM0_A3") == "TUR"]
    if len(matches) != 1:
        raise SystemExit(f"ADM0_A3 == 'TUR' için {len(matches)} kayıt bulundu, 1 bekleniyordu")
    turkey = shape(matches[0]["geometry"])

    land = download(*SOURCES["land"])
    land_clip = shapely.union_all([shape(f["geometry"]).intersection(CLIP_BOX) for f in land["features"]])

    source_note = f"Natural Earth 1:10m (public domain), nvkelso/natural-earth-vector@{config.NATURAL_EARTH_COMMIT[:12]}"
    write_geojson(config.BOUNDARIES_DIR / "turkey.geojson", turkey, {"name": "Türkiye", "ADM0_A3": "TUR", "source": source_note})
    write_geojson(
        config.BOUNDARIES_DIR / "land_clip.geojson",
        land_clip,
        {"name": "land, clipped to lat 30..48, lon 18..52", "source": source_note},
    )

    tiles = build_dem_tile_list(turkey)
    path = config.BOUNDARIES_DIR / "dem_tiles_tr.json"
    path.write_text(json.dumps(tiles, indent=1) + "\n", encoding="utf-8")
    print(f"Yazıldı: {path.relative_to(config.ROOT_DIR)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
