"""V2-5 measurements (Parça 5): how many representative points the energy component needs, and how long a
suitability query takes with empty and with filled caches.

    python scripts/measure_suitability_points.py points            # 1 vs 5 points on the rugged test sites
    python scripts/measure_suitability_points.py first --rounds 3  # POST /api/suitability, Harran point and polygon
    python scripts/measure_suitability_points.py report data/benchmark/suitability_points_2026-11-13.json

Every measurement runs in its own Python process with a new, empty cache folder (file cache, DEM windows,
horizon DEM cells), as scripts/measure_first_query.py does: GDAL and the HTTP client keep blocks and
connections within a process. Runs go one after another. Needs the network. Raw results go to
data/benchmark/ (not committed); the numbers and the decision are in docs/V2_PROGRESS.md (Parça 5/10).

Test sites (GeoJSON rectangles from tests/polygons.rect, centre and size given here):
  erciyes_south   38.4750 N 35.4500 E, 3,000 m x 2,000 m (6 km²), south flank of Erciyes, about 1,900-2,600 m
  kemaliye_canyon 39.2600 N 38.4800 E, 2,500 m x 2,000 m (5 km²), across the Euphrates canyon at Kemaliye
"""

from __future__ import annotations

import argparse
import json
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SITES = {
    "erciyes_south": (38.475, 35.45, 3000.0, 2000.0),
    "kemaliye_canyon": (39.26, 38.48, 2500.0, 2000.0),
}
HARRAN = (36.95, 38.95)
HARRAN_POLYGON = (36.95, 38.95, 600.0, 400.0)
POINT_COUNTS = (1, 5)


def _fresh(cache_dir: Path) -> None:
    from backend import cache, config

    config.CACHE_DIR = cache_dir
    cache.configure(root=cache_dir)


def _brief(result: dict) -> dict:
    t = result["terrain"]
    return {
        "score": result["score"],
        "components": {k: v["score"] for k, v in result["components"].items()},
        "energy": {k: result["energy"].get(k) for k in ("kwh_per_kwp", "spread_kwh_per_kwp", "points", "representative_points", "horizon_loss_pct", "error_code")},
        "confidence": result["confidence"]["level"],
        "reasons": [r["code"] for r in result["confidence"]["reasons"]],
        "terrain": {"pixels": t["samples"]["pixel_count"], "missing": t["samples"]["missing_pixels"], "source": t["dem"]["source_id"],
                    "slope": t["slope_deg"], "elevation": t["elevation_m"], "aspect": t["aspect"]},
        "timings": result["timings"],
    }


def single_points(site: str, n: int, cache_dir: Path) -> dict:
    _fresh(cache_dir)
    from backend import suitability
    from tests.polygons import rect

    geometry = rect(*SITES[site])
    out = {"site": site, "points": n}
    for phase in ("cold", "warm"):
        started = time.perf_counter()
        result = suitability.evaluate(geometry=geometry, energy_points=n)
        out[phase] = {"wall_s": round(time.perf_counter() - started, 3), **_brief(result)}
    return out


def single_first(kind: str, cache_dir: Path) -> dict:
    """POST /api/suitability through the app (HTTP layer included), cold then cached."""
    _fresh(cache_dir)
    from fastapi.testclient import TestClient

    from backend.main import app
    from tests.polygons import rect

    client = TestClient(app)
    body = {"lat": HARRAN[0], "lon": HARRAN[1]} if kind == "point" else {"geometry": rect(*HARRAN_POLYGON)}
    out = {"kind": kind}
    for phase in ("cold", "cached"):
        started = time.perf_counter()
        response = client.post("/api/suitability", json=body)
        wall = round(time.perf_counter() - started, 3)
        data = response.json()
        out[phase] = {"status": response.status_code, "wall_s": wall, **(_brief(data) if response.status_code == 200 else {"error": data})}
    return out


def _child(args: list[str]) -> dict:
    cache_dir = Path(tempfile.mkdtemp(prefix="gl_suit_"))
    try:
        done = subprocess.run([sys.executable, __file__, *args, "--cache", str(cache_dir)], capture_output=True, text=True, timeout=1200, cwd=ROOT)
        if done.returncode != 0:
            return {"args": args, "error": done.stderr[-2000:]}
        return json.loads(done.stdout.strip().splitlines()[-1])
    finally:
        shutil.rmtree(cache_dir, ignore_errors=True)


def run_points() -> list[dict]:
    runs = []
    for site in SITES:
        for n in POINT_COUNTS:
            r = _child(["single-points", "--site", site, "--n", str(n)])
            print(f"{site} n={n}: cold {r.get('cold', {}).get('wall_s')} s, warm {r.get('warm', {}).get('wall_s')} s", file=sys.stderr, flush=True)
            runs.append(r)
    return runs


def run_first(rounds: int) -> list[dict]:
    out = []
    for i in range(1, rounds + 1):
        for kind in ("point", "polygon"):
            r = _child(["single-first", "--kind", kind])
            r["round"] = i
            print(f"round {i} {kind}: cold {r.get('cold', {}).get('wall_s')} s, cached {r.get('cached', {}).get('wall_s')} s", file=sys.stderr, flush=True)
            out.append(r)
    return out


def report(data: dict) -> None:
    for r in data.get("points", []):
        if "error" in r:
            print(f"{r.get('args')}: error {r['error'][-300:]}")
            continue
        c, w = r["cold"], r["warm"]
        e = c["energy"]
        pts = ", ".join(f"{p['kwh_per_kwp']:.1f}" for p in e["points"] or [])
        print(f"{r['site']:16} n={r['points']}  cold {c['wall_s']:6.2f} s  warm {w['wall_s']:6.3f} s  energy {e['kwh_per_kwp']} "
              f"(spread {e['spread_kwh_per_kwp']}; points {pts})  energy score {c['components']['energy']}  score {c['score']}  "
              f"conf {c['confidence']} {c['reasons']}  slope mean/median/p90 {c['terrain']['slope']['mean']}/{c['terrain']['slope']['median']}/{c['terrain']['slope']['p90']}  "
              f"pixels {c['terrain']['pixels']}")
    first = data.get("first", [])
    for kind in ("point", "polygon"):
        runs = [r for r in first if r.get("kind") == kind and "cold" in r]
        if not runs:
            continue
        cold = [r["cold"]["wall_s"] for r in runs]
        cached = [r["cached"]["wall_s"] for r in runs]
        print(f"first query {kind}: cold {[round(x, 2) for x in cold]} median {statistics.median(cold):.2f}; cached {cached} median {statistics.median(cached):.3f}")
        for r in runs:
            print(f"   round {r['round']}: score {r['cold'].get('score')} timings {r['cold'].get('timings')}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("single-points")
    p.add_argument("--site", choices=SITES, required=True)
    p.add_argument("--n", type=int, required=True)
    p.add_argument("--cache", type=Path, required=True)
    f = sub.add_parser("single-first")
    f.add_argument("--kind", choices=("point", "polygon"), required=True)
    f.add_argument("--cache", type=Path, required=True)
    sub.add_parser("points")
    fr = sub.add_parser("first")
    fr.add_argument("--rounds", type=int, default=3)
    rep = sub.add_parser("report")
    rep.add_argument("file", type=Path)
    for s in (sub.choices["points"], fr):
        s.add_argument("--out", type=Path, default=ROOT / "data" / "benchmark" / f"suitability_points_{date.today().isoformat()}.json")
    args = parser.parse_args()

    if args.cmd == "single-points":
        print(json.dumps(single_points(args.site, args.n, args.cache), ensure_ascii=False))
        return
    if args.cmd == "single-first":
        print(json.dumps(single_first(args.kind, args.cache), ensure_ascii=False))
        return
    if args.cmd == "report":
        report(json.loads(args.file.read_text()))
        return

    args.out.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(args.out.read_text()) if args.out.exists() else {}
    data.setdefault("meta", {})[args.cmd] = {"started": datetime.now(timezone.utc).isoformat(timespec="seconds"), "python": sys.version.split()[0]}
    data[args.cmd] = run_points() if args.cmd == "points" else run_first(args.rounds)
    args.out.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    report(data)
    print(f"written {args.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
