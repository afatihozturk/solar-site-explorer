"""Horizon benchmark for V2-1: the measurements behind the chosen parameters.

    python scripts/benchmark_horizon.py all --out data/benchmark/horizon.json   # about 10-20 minutes
    python scripts/benchmark_horizon.py coast --out data/benchmark/coast.json   # coastal band
    python scripts/benchmark_horizon.py report data/benchmark/horizon.json data/benchmark/coast.json

Every cold measurement runs in its own process with an empty cache folder, because GDAL keeps
downloaded blocks in memory within a process. Results go to the JSON files (data/ is not committed);
docs/V2_HORIZON_BENCHMARK.md is written from the report. Needs the network (Copernicus on AWS, PVGIS).
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

POINTS = {
    "erciyes_kuzey": (38.56, 35.447, "Erciyes kuzey yamacı (v1 test noktası)"),
    "erciyes_guney": (38.50, 35.447, "Erciyes güney yamacı (v1 test noktası)"),
    "rize_vadi": (40.7790, 40.5590, "Rize, İkizdere vadisi"),
    "harran": (36.95, 38.95, "Harran Ovası (v1 test noktası)"),
    "dogubayazit": (39.547, 44.084, "Doğubayazıt (GLO-30 karosu yok, Ağrı Dağı ve İran sınırı)"),
    "rize_kiyi": (41.02, 40.52, "Rize merkez, kıyı (ek nokta, deniz pikselleri)"),
}

CONFIGS = {
    "glo30_20": {"radius_m": 20_000.0, "near_radius_m": 20_000.0, "label": "Yalnız GLO-30, 20 km"},
    "hybrid3_20": {"radius_m": 20_000.0, "near_radius_m": 3_000.0, "label": "Karma: GLO-30 3 km, GLO-90 20 km"},
    "hybrid5_20": {"radius_m": 20_000.0, "near_radius_m": 5_000.0, "label": "Karma: GLO-30 5 km, GLO-90 20 km"},
    "glo90_20": {"radius_m": 20_000.0, "near_radius_m": 0.0, "label": "Yalnız GLO-90, 20 km"},
    "hybrid5_40": {"radius_m": 40_000.0, "near_radius_m": 5_000.0, "label": "Karma: GLO-30 5 km, GLO-90 40 km"},
}
REFERENCE = "glo30_20"
CELL_LAYOUTS = {"small": {"glo30": 0.05, "glo90": 0.1}, "tile": {"glo30": 0.25, "glo90": 1.0}}
NEARBY_KM = (3.0, 15.0)  # second point this far east of the first: how much of the cache it reuses
PERIOD_TODAY = date(2026, 11, 11)  # sun statistics over 1 Nov 2025 .. 31 Oct 2026


def _setup(cache_dir: Path, cells: dict | None = None):
    from backend import cache, config

    config.CACHE_DIR = cache_dir
    cache.configure(root=cache_dir)
    if cells:
        config.HORIZON_CELL_DEG = dict(cells)


def _params(config_name: str, **overrides):
    from backend import horizon

    base = horizon.Params.default()
    spec = {k: v for k, v in CONFIGS[config_name].items() if k != "label"}
    return dataclasses.replace(base, **spec, **overrides)


def _dir_size(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def single(point: str, config_name: str, layout: str, cache_dir: Path, nearby: bool) -> dict:
    """One cold measurement in this (fresh) process."""
    _setup(cache_dir, CELL_LAYOUTS[layout])
    from backend import horizon, solar

    lat, lon, _ = POINTS[point]
    params = _params(config_name)
    t0 = time.perf_counter()
    cold = horizon.compute(lat, lon, params)
    cold_s = time.perf_counter() - t0
    t0 = time.perf_counter()
    warm = horizon.compute(lat, lon, params)
    warm_s = time.perf_counter() - t0
    assert np.array_equal(cold.profile.elevation_deg, warm.profile.elevation_deg)
    period = solar.last_full_months(PERIOD_TODAY)
    observer = cold.ground_elevation_m + params.observer_height_m
    t0 = time.perf_counter()
    blocking = horizon.daylight_blocking(cold.profile, lat, lon, observer, period, 10)
    sun_s = time.perf_counter() - t0
    out = {
        "point": point,
        "config": config_name,
        "layout": layout,
        "cold_s": round(cold_s, 3),
        "dem_cached_s": round(warm_s, 3),
        "sun_stats_s": round(sun_s, 3),
        "timings": cold.timings,
        "pixels": cold.pixels,
        "ground_m": round(cold.ground_elevation_m, 2),
        "observer_source": cold.observer_source,
        "profile": [round(float(v), 3) for v in cold.profile.elevation_deg],
        "lower_bound_bins": int(cold.lower_bound.sum()),
        "blocked_pct": blocking["blocked_pct"],
        "cache_bytes": _dir_size(cache_dir),
    }
    if nearby:
        out["nearby"] = []
        for km in NEARBY_KM:
            dlon = km / (111.32 * np.cos(np.radians(lat)))
            t0 = time.perf_counter()
            horizon.compute(lat, lon + dlon, params)
            out["nearby"].append({"km_east": km, "s": round(time.perf_counter() - t0, 3), "cache_bytes": _dir_size(cache_dir)})
    return out


def in_process(point: str, config_name: str, cache_dir: Path, **overrides) -> tuple:
    """A warm-cache variant (exclusion, angular method) inside this process."""
    _setup(cache_dir)
    from backend import horizon

    lat, lon, _ = POINTS[point]
    params = _params(config_name, **overrides)
    t0 = time.perf_counter()
    result = horizon.compute(lat, lon, params)
    return result, time.perf_counter() - t0


def _run_child(point, config_name, layout, nearby) -> dict:
    cache_dir = Path(tempfile.mkdtemp(prefix="gl_hbench_"))
    try:
        cmd = [sys.executable, __file__, "single", "--point", point, "--config", config_name, "--layout", layout, "--cache", str(cache_dir)]
        if nearby:
            cmd.append("--nearby")
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=600, cwd=ROOT)
        if done.returncode != 0:
            return {"point": point, "config": config_name, "layout": layout, "error": done.stderr[-2000:]}
        return json.loads(done.stdout.strip().splitlines()[-1])
    finally:
        shutil.rmtree(cache_dir, ignore_errors=True)


def _diff(a, b) -> dict:
    a, b = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    d = a - b
    i = int(np.argmax(np.abs(d)))
    return {"max_abs": round(float(np.abs(d).max()), 2), "mean_abs": round(float(np.abs(d).mean()), 3), "worst_az": i, "p95_abs": round(float(np.percentile(np.abs(d), 95)), 2)}


def machine() -> dict:
    def sysctl(name):
        try:
            return subprocess.run(["sysctl", "-n", name], capture_output=True, text=True).stdout.strip()
        except OSError:
            return None

    import numpy
    import pandas
    import pvlib
    import rasterio
    import shapely

    return {
        "when_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "platform": platform.platform(),
        "machine": sysctl("hw.model"),
        "cpu": sysctl("machdep.cpu.brand_string"),
        "memory_gb": round(int(sysctl("hw.memsize") or 0) / 2**30, 1),
        "python": platform.python_version(),
        "numpy": numpy.__version__,
        "pandas": pandas.__version__,
        "rasterio": rasterio.__version__,
        "gdal": rasterio.__gdal_version__,
        "shapely": shapely.__version__,
        "pvlib": pvlib.__version__,
    }


def run_all(out: Path, reps: int) -> None:
    from backend import horizon, pvgis

    results = {"machine": machine(), "points": POINTS, "configs": CONFIGS, "cold": [], "layouts": [], "variants": {}, "pvgis": {}}
    for point in POINTS:
        for config_name in CONFIGS:
            for rep in range(reps):
                r = _run_child(point, config_name, "small", nearby=False)
                r["rep"] = rep
                results["cold"].append(r)
                print(f"{point:14s} {config_name:11s} rep{rep} cold {r.get('cold_s')} s  cached {r.get('dem_cached_s')} s", flush=True)
        for layout in CELL_LAYOUTS:
            r = _run_child(point, "hybrid5_20", layout, nearby=True)
            results["layouts"].append(r)
            print(f"{point:14s} layout {layout:5s} cold {r.get('cold_s')} s nearby {[n['s'] for n in r.get('nearby', [])]}", flush=True)

    # Warm-cache variants and PVGIS, in this process with one shared cache folder.
    cache_dir = Path(tempfile.mkdtemp(prefix="gl_hbench_warm_"))
    try:
        for point, (lat, lon, _) in POINTS.items():
            v = {}
            for excl in (0.0, 100.0, 200.0):
                result, _ = in_process(point, "hybrid5_20", cache_dir, exclusion_m=excl)
                v[f"excl_{int(excl)}"] = [round(float(x), 3) for x in result.profile.elevation_deg]
            for method in ("extent", "center"):
                in_process(point, "hybrid5_20", cache_dir, angular=method)  # warm
                result, seconds = in_process(point, "hybrid5_20", cache_dir, angular=method)
                v[f"angular_{method}"] = [round(float(x), 3) for x in result.profile.elevation_deg]
                v[f"angular_{method}_s"] = round(seconds, 3)
                v[f"angular_{method}_profile_s"] = result.timings["profile_s"]
            results["variants"][point] = v
            pv = pvgis.horizon_profile(round(lat, 4), round(lon, 4))
            results["pvgis"][point] = pv
            print(f"{point:14s} variants done, PVGIS {'ok' if pv.get('available') else pv.get('message')}", flush=True)
    finally:
        shutil.rmtree(cache_dir, ignore_errors=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Yazıldı: {out}")


# Coastal band -----------------------------------------------------------------------------------

COAST_SITES = {
    "rize": (41.03, 40.52),
    "kizilirmak_deltasi": (41.70, 35.95),
    "kadikoy": (40.99, 29.03),
    "tekirdag": (40.97, 27.52),
    "izmir_korfezi": (38.43, 27.10),
    "goksu_deltasi": (36.32, 34.03),
    "antalya": (36.88, 30.70),
    "fethiye": (36.62, 29.10),
    "mersin": (36.78, 34.62),
    "eregli": (41.28, 31.42),
    "canakkale": (40.15, 26.40),
    "seyhan_deltasi": (36.57, 35.38),
}
COAST_WINDOW_DEG = 0.1
OPEN_SEA_SEED_M = 1_000.0  # zero pixels at least this far off the NE coast seed "sea" components


def coast(out: Path) -> None:
    """How far Natural Earth's coast sits from GLO-30's coast, at sites around Turkey.

    GLO-30 sea pixels are exactly 0 m; but 0 m pixels are not always sea (deltas, low plains, lagoons).
    So GLO-30 "sea" is a 0 m pixel connected (8-neighbour) to 0 m pixels that Natural Earth puts well
    offshore; inland 0 m pixels are counted separately. Two mismatches are measured:
    A: GLO-30 land (not 0 m) that Natural Earth calls sea - distance offshore of the NE coast. This
       is the error that matters: such a pixel would be filled with 0 m if it had no DEM.
    B: GLO-30 sea that Natural Earth calls land - distance inland.
    """
    from scipy import ndimage

    import shapely
    from backend import boundaries, horizon, terrain

    land = boundaries.land_polygon()
    tiles = horizon.horizon_tiles()["glo30"]
    res = 1 / 3600
    results = {"sites": {}, "method": coast.__doc__}
    all_a, all_b = [], []
    for name, (lat0, lon0) in COAST_SITES.items():
        k_w, k_e = round((lon0 - COAST_WINDOW_DEG / 2) / res), round((lon0 + COAST_WINDOW_DEG / 2) / res)
        m_s, m_n = round((lat0 - COAST_WINDOW_DEG / 2) / res), round((lat0 + COAST_WINDOW_DEG / 2) / res)
        z = terrain.read_region("glo30", (k_w - 0.5) * res, (m_s - 0.5) * res, (k_e + 0.5) * res, (m_n + 0.5) * res, tiles)
        lat = (m_n - np.arange(z.shape[0])) * res
        lon = (k_w + np.arange(z.shape[1])) * res
        la, lo = np.meshgrid(lat, lon, indexing="ij")
        codes = horizon.classify_land(lat0, lon0, la.ravel(), lo.ravel(), 0.0, land).reshape(z.shape)
        kx, ky = 111_320.0 * np.cos(np.radians(lat0)), 111_320.0
        local = shapely.transform(
            shapely.intersection(land, shapely.box(lon.min() - 0.05, lat.min() - 0.05, lon.max() + 0.05, lat.max() + 0.05)),
            lambda xy: np.column_stack(((xy[:, 0] - lon0) * kx, (xy[:, 1] - lat0) * ky)),
        )
        coastline = local.boundary
        x, y = (lo - lon0) * kx, (la - lat0) * ky
        zero = z == 0.0
        labels, _ = ndimage.label(zero, structure=np.ones((3, 3)))
        ne_sea = codes == horizon.SEA_CODE
        far_off = np.zeros(z.shape, dtype=bool)
        cand = zero & ne_sea
        if cand.any():
            dist = shapely.distance(coastline, shapely.points(x[cand], y[cand]))
            far_off[cand] = dist >= OPEN_SEA_SEED_M
        seed_labels = np.unique(labels[far_off])
        seed_labels = seed_labels[seed_labels > 0]
        glo_sea = np.isin(labels, seed_labels)
        inland_zero = zero & ~glo_sea
        glo_land = np.isfinite(z) & ~zero
        a = glo_land & ne_sea
        b = glo_sea & (codes == horizon.LAND_CODE)
        da = shapely.distance(coastline, shapely.points(x[a], y[a])) if a.any() else np.array([])
        db = shapely.distance(coastline, shapely.points(x[b], y[b])) if b.any() else np.array([])
        all_a.extend(da.tolist())
        all_b.extend(db.tolist())

        def stats(values):
            if len(values) == 0:
                return {"n": 0}
            v = np.asarray(values)
            return {"n": int(len(v)), "p50_m": round(float(np.percentile(v, 50))), "p95_m": round(float(np.percentile(v, 95))), "p99_m": round(float(np.percentile(v, 99))), "max_m": round(float(v.max()))}

        results["sites"][name] = {
            "centre": [lat0, lon0],
            "pixels": int(z.size),
            "glo30_sea": int(glo_sea.sum()),
            "inland_zero_m": int(inland_zero.sum()),
            "A_land_called_sea": stats(da),
            "B_sea_called_land": stats(db),
        }
        print(f"{name:20s} A {results['sites'][name]['A_land_called_sea']}  B {results['sites'][name]['B_sea_called_land']}  inland 0 m {int(inland_zero.sum())}", flush=True)

    def overall(values):
        v = np.asarray(values)
        return {"n": int(len(v)), "p50_m": round(float(np.percentile(v, 50))), "p95_m": round(float(np.percentile(v, 95))), "p99_m": round(float(np.percentile(v, 99))), "max_m": round(float(v.max()))} if len(v) else {"n": 0}

    results["A_all"] = overall(all_a)
    results["B_all"] = overall(all_b)
    results["machine"] = machine()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    print("A (kara, NE deniz diyor):", results["A_all"])
    print("B (deniz, NE kara diyor):", results["B_all"])
    print(f"Yazıldı: {out}")


# Report -----------------------------------------------------------------------------------------


def report(horizon_json: Path, coast_json: Path | None) -> None:
    """Print the tables for docs/V2_HORIZON_BENCHMARK.md."""
    from backend import horizon

    data = json.loads(horizon_json.read_text(encoding="utf-8"))
    cold = [r for r in data["cold"] if "error" not in r]
    errors = [r for r in data["cold"] + data["layouts"] if "error" in r]
    print("## Makine\n")
    for k, v in data["machine"].items():
        print(f"- {k}: {v}")
    print("\n## Süre (s): ilk sorgu (boş önbellek, ayrı süreç) / DEM önbellekte yeniden hesap\n")
    print("| Nokta | " + " | ".join(CONFIGS[c]["label"] for c in CONFIGS) + " |")
    print("|---|" + "---|" * len(CONFIGS))
    for p in data["points"]:
        cells = []
        for c in CONFIGS:
            rs = [r for r in cold if r["point"] == p and r["config"] == c]
            cells.append(" / ".join(f"{r['cold_s']:.1f}" for r in rs) + f" · {min(r['dem_cached_s'] for r in rs):.2f}" if rs else "hata")
        print(f"| {p} | " + " | ".join(cells) + " |")
    print("\n## Okunan piksel (yakın + uzak, kullanılan)\n")
    for p in data["points"]:
        row = []
        for c in CONFIGS:
            r = next((r for r in cold if r["point"] == p and r["config"] == c), None)
            if r:
                n = sum(z.get(k, 0) for z in r["pixels"].values() for k in ("primary", "fallback", "sea", "missing_land", "missing_coast"))
                row.append(f"{c}: {n:,}")
        print(f"- {p}: " + ", ".join(row))
    print(f"\n## Yön başına fark, referans {CONFIGS[REFERENCE]['label']} (derece: en büyük / ortalama / p95)\n")
    for p in data["points"]:
        ref = next((r for r in cold if r["point"] == p and r["config"] == REFERENCE), None)
        if not ref:
            continue
        row = []
        for c in CONFIGS:
            if c == REFERENCE or c.endswith("_40"):
                continue
            r = next((r for r in cold if r["point"] == p and r["config"] == c), None)
            if r:
                d = _diff(r["profile"], ref["profile"])
                row.append(f"{c}: {d['max_abs']} / {d['mean_abs']} / {d['p95_abs']} (az {d['worst_az']})")
        r20 = next((r for r in cold if r["point"] == p and r["config"] == "hybrid5_20"), None)
        r40 = next((r for r in cold if r["point"] == p and r["config"] == "hybrid5_40"), None)
        if r20 and r40:
            d = _diff(r40["profile"], r20["profile"])
            row.append(f"40 km - 20 km: {d['max_abs']} / {d['mean_abs']} (az {d['worst_az']})")
        print(f"- {p}: " + "; ".join(row))
    print("\n## Güneşin ufuk arkasında kaldığı gündüz süresi (%)\n")
    for p in data["points"]:
        row = []
        for c in CONFIGS:
            r = next((r for r in cold if r["point"] == p and r["config"] == c), None)
            if r:
                row.append(f"{c}: {r['blocked_pct']}")
        print(f"- {p}: " + ", ".join(row))
    print("\n## PVGIS ile fark (GridLens eksi PVGIS, karma 5/20)\n")
    for p in data["points"]:
        pv = data["pvgis"].get(p, {})
        r = next((r for r in cold if r["point"] == p and r["config"] == "hybrid5_20"), None)
        if not r or not pv.get("available"):
            print(f"- {p}: PVGIS yok ({pv.get('message')})")
            continue
        for c in ("hybrid5_20", "glo90_20", "glo30_20"):
            rc = next((x for x in cold if x["point"] == p and x["config"] == c), None)
            if rc:
                cmp = horizon.compare_with_pvgis(horizon.Profile(np.asarray(rc["profile"]), 1.0), pv)
                print(f"- {p} {c}: ortalama {cmp['mean_abs_diff_deg']}, en büyük {cmp['max_abs_diff_deg']} (az {cmp['max_diff_azimuth_deg']}), sapma {cmp['bias_deg']}; zemin GridLens {r['ground_m']} m, PVGIS {pv.get('ground_elevation_m')} m")
    print("\n## Dışlama mesafesi (karma 5/20; fark referansı 100 m)\n")
    for p, v in data["variants"].items():
        d0 = _diff(v["excl_0"], v["excl_100"])
        d2 = _diff(v["excl_200"], v["excl_100"])
        print(f"- {p}: 0 m - 100 m: {d0['max_abs']} / {d0['mean_abs']} (az {d0['worst_az']}); 200 m - 100 m: {d2['max_abs']} / {d2['mean_abs']} (az {d2['worst_az']})")
    print("\n## Açısal kapsama: piksel merkezi ile açısal genişlik (karma 5/20)\n")
    for p, v in data["variants"].items():
        d = _diff(v["angular_center"], v["angular_extent"])
        gaps = int(np.sum(np.asarray(v["angular_center"]) < np.asarray(v["angular_extent"]) - 0.5))
        print(f"- {p}: fark {d['max_abs']} / {d['mean_abs']}; merkez yönteminin 0,5°'den fazla düşük kaldığı yön sayısı {gaps}; süre merkez {v['angular_center_s']} s (profil {v['angular_center_profile_s']}), genişlik {v['angular_extent_s']} s (profil {v['angular_extent_profile_s']})")
    print("\n## Önbellek düzeni (karma 5/20): ilk / 3 km doğu / 15 km doğu (s), disk\n")
    for r in data["layouts"]:
        if "error" in r:
            continue
        near = ", ".join(f"{n['km_east']:g} km {n['s']:.2f} s" for n in r["nearby"])
        print(f"- {r['point']} {r['layout']}: ilk {r['cold_s']:.2f} s; {near}; disk {r['nearby'][-1]['cache_bytes'] / 2**20:.1f} MB")
    if errors:
        print("\n## Hatalar\n")
        for r in errors:
            print(f"- {r['point']} {r['config']} {r['layout']}: {r['error'][-300:]}")
    if coast_json and coast_json.exists():
        c = json.loads(coast_json.read_text(encoding="utf-8"))
        print("\n## Kıyı bandı\n")
        for name, s in c["sites"].items():
            print(f"- {name}: A {s['A_land_called_sea']}; B {s['B_sea_called_land']}; GLO-30 deniz {s['glo30_sea']}, iç kesimde 0 m {s['inland_zero_m']}")
        print(f"- Tümü A: {c['A_all']}")
        print(f"- Tümü B: {c['B_all']}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("single")
    s.add_argument("--point", required=True)
    s.add_argument("--config", required=True)
    s.add_argument("--layout", default="small")
    s.add_argument("--cache", required=True, type=Path)
    s.add_argument("--nearby", action="store_true")
    a = sub.add_parser("all")
    a.add_argument("--out", type=Path, default=ROOT / "data" / "benchmark" / "horizon.json")
    a.add_argument("--reps", type=int, default=2)
    c = sub.add_parser("coast")
    c.add_argument("--out", type=Path, default=ROOT / "data" / "benchmark" / "coast.json")
    r = sub.add_parser("report")
    r.add_argument("horizon_json", type=Path)
    r.add_argument("coast_json", type=Path, nargs="?")
    args = parser.parse_args()

    import logging

    logging.basicConfig(level=logging.WARNING)
    if args.cmd == "single":
        print(json.dumps(single(args.point, args.config, args.layout, args.cache, args.nearby)))
    elif args.cmd == "all":
        run_all(args.out, args.reps)
    elif args.cmd == "coast":
        coast(args.out)
    else:
        report(args.horizon_json, args.coast_json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
