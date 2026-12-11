"""V2-4a measurements: area accuracy against known shapes and the time of validation and storage.

    python scripts/benchmark_geometry.py

Area: latitude-longitude cells (exact closed-form area on the WGS84 ellipsoid) and irregular polygons
(pyproj.Geod on finely densified edges), the longest strip the extent limit allows, the error against the
densifying step and random small sites. Time: geometry.analyse for a few typical sites and the largest
allowed vertex count, then create/read/update/delete through the store in a temporary database.
Results are printed; docs/V2_GEOMETRY.md holds the table of the run it reports.
"""

from __future__ import annotations

import math
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import config, geometry, projects, store  # noqa: E402
from backend.errors import ApiError  # noqa: E402
from tests.polygons import (  # noqa: E402
    AKCAKALE_BORDER, HARRAN, MERSIN_COAST, NUSAYBIN_BORDER, cell, cell_area_m2, geodesic_area_m2, rect, ring,
)

# The longest site the extent limit allows in practice: about 96 km², its far ends 20 km from the centre.
STRIP = rect(37.9, 32.6, 39_900, 2_400)


def timed(fn, repeat: int = 20) -> tuple[float, float]:
    """(median, max) in milliseconds."""
    times = []
    for _ in range(repeat):
        start = time.perf_counter()
        fn()
        times.append((time.perf_counter() - start) * 1000)
    return statistics.median(times), max(times)


def area_table() -> None:
    print("Known shapes: area error")
    print(f"{'shape':38} {'area m2':>16} {'reference m2':>16} {'rel. error':>11}")
    for south, west, size in [(39.0, 35.0, 0.001), (39.0, 35.0, 0.01), (36.9, 38.9, 0.05), (39.0, 33.0, 0.09),
                              (41.0, 27.5, 0.02), (36.0, 36.0, 0.03)]:
        site = geometry.analyse(cell(south, west, size))
        exact = cell_area_m2(south, south + size, size)
        print(f"cell {size} deg at {south} N {west} E{'':12} {site.area_m2:16.3f} {exact:16.3f} {(site.area_m2 - exact) / exact:+11.2e}")
    lat, lon = HARRAN
    shapes = {
        "pentagon, Harran (concave)": [(-400, -300), (500, -350), (650, 200), (100, 50), (-200, 450)],
        "long triangle, Harran (6 km)": [(-3000, 0), (3000, -500), (2500, 800)],
    }
    for name, corners in shapes.items():
        site = geometry.analyse({"type": "Polygon", "coordinates": [ring(lat, lon, corners)]})
        reference, _ = geodesic_area_m2(site.geojson)
        print(f"{name:38} {site.area_m2:16.3f} {reference:16.3f} {(site.area_m2 - reference) / reference:+11.2e}")
    site = geometry.analyse(STRIP)
    reference, _ = geodesic_area_m2(site.geojson)
    print(f"{'strip 39.9 x 2.4 km, 37.9 N 32.6 E':38} {site.area_m2:16.3f} {reference:16.3f} "
          f"{(site.area_m2 - reference) / reference:+11.2e}   (farthest vertex {site.max_extent_m:,.0f} m)")
    print()

    # Where the error comes from: finer densifying shrinks what the 0.001 deg pieces leave; the AEQD scale
    # error, (rho/R)^2 / 6 averaged over the site, stays.
    print("Relative error against the densifying step (GEOMETRY_DENSIFY_DEG)")
    pentagon = {"type": "Polygon", "coordinates": [ring(lat, lon, shapes["pentagon, Harran (concave)"])]}
    default = config.GEOMETRY_DENSIFY_DEG
    for name, obj in {"pentagon, Harran (concave)": pentagon, "strip 39.9 x 2.4 km": STRIP}.items():
        reference, _ = geodesic_area_m2(geometry.analyse(obj).geojson)
        row = []
        for step in (default, 0.0001, 0.00002):
            config.GEOMETRY_DENSIFY_DEG = step
            row.append(f"{step:g} deg {(geometry.analyse(obj).area_m2 - reference) / reference:+.2e}")
        config.GEOMETRY_DENSIFY_DEG = default
        print(f"  {name:36} " + "   ".join(row))
    print()

    # Small hand-drawn sites: edges shorter than one densifying piece are not split, so their [lon, lat]
    # line and the AEQD line differ by a fraction of a millimetre; relative to a 1,000 m² site that is visible.
    rng = random.Random(1)
    worst = (0.0, 0.0, 0.0)
    count = 0
    for _ in range(3000):
        lat0, lon0 = rng.uniform(36.5, 41.5), rng.uniform(27.0, 44.0)
        size = rng.uniform(20.0, 120.0)
        corners = [(rng.uniform(-size, size), rng.uniform(-size, size)) for _ in range(rng.randint(3, 7))]
        try:
            site = geometry.analyse({"type": "Polygon", "coordinates": [ring(lat0, lon0, corners)]})
        except ApiError:
            continue
        count += 1
        reference, _ = geodesic_area_m2(site.geojson)
        rel = abs(site.area_m2 - reference) / reference
        if rel > worst[0]:
            worst = (rel, site.area_m2, site.area_m2 - reference)
    print(f"Random small sites (seed 1): {count} valid, worst relative error {worst[0]:.2e} "
          f"({worst[2]:+.4f} m2 on {worst[1]:,.1f} m2)")
    print()


def circle(lat: float, lon: float, radius_m: float, n: int) -> dict:
    corners = [(radius_m * math.cos(2 * math.pi * k / n), radius_m * math.sin(2 * math.pi * k / n)) for k in range(n)]
    return {"type": "Polygon", "coordinates": [ring(lat, lon, corners)]}


def time_table() -> None:
    print("geometry.analyse (ms, median and max of 20; boundaries already loaded)")
    geometry.analyse(rect(*HARRAN, 400, 300))  # load the boundary files once
    cases = {
        "rectangle 400 x 300 m, Harran": rect(*HARRAN, 400, 300),
        "100 vertices, r = 1 km": circle(*HARRAN, 1000, 100),
        f"{config.SITE_MAX_VERTICES} vertices, r = 3 km": circle(*HARRAN, 3000, config.SITE_MAX_VERTICES),
        "cell 0.09 deg (78 km2)": cell(39.0, 33.0, 0.09),
        "crossing the Syrian border by 100 m": rect(*AKCAKALE_BORDER, 1000, 800, south_offset_m=-100),
        "crossing the coast by 100 m, Mersin": rect(*MERSIN_COAST, 600, 800, south_offset_m=-100),
        "6 km along a 38 km border edge, Nusaybin": rect(*NUSAYBIN_BORDER, 6000, 700, south_offset_m=-100),
    }
    for name, obj in cases.items():
        median, worst = timed(lambda obj=obj: geometry.analyse(obj))
        print(f"  {name:40} {median:8.2f} {worst:8.2f}")
    print()

    print("store through projects (ms, median and max of 20), temporary database")
    with tempfile.TemporaryDirectory() as tmp:
        store.configure(path=Path(tmp) / "bench.sqlite3")
        project = store.create_project("Ölçüm", "")
        columns = projects.site_columns(geometry.analyse(rect(*HARRAN, 400, 300)))
        ids = []
        median, worst = timed(lambda: ids.append(store.create_site(project["id"], "Saha", columns)["id"]))
        print(f"  {'create site':40} {median:8.2f} {worst:8.2f}")
        median, worst = timed(lambda: store.get_site(ids[0]))
        print(f"  {'read site':40} {median:8.2f} {worst:8.2f}")
        median, worst = timed(lambda: store.list_sites(project["id"]))
        print(f"  {'list 20 sites':40} {median:8.2f} {worst:8.2f}")
        median, worst = timed(lambda: store.update_site(ids[0], name="Saha 2"))
        print(f"  {'rename site':40} {median:8.2f} {worst:8.2f}")
        median, worst = timed(lambda: store.delete_site(ids.pop()))
        print(f"  {'delete site':40} {median:8.2f} {worst:8.2f}")
        store.configure()


if __name__ == "__main__":
    area_table()
    time_table()
