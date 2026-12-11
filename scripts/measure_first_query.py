"""First query time for Harran with empty caches (Parça 5, ön iş 1): the V1 path and the V2 UI path.

    python scripts/measure_first_query.py                     # 5 rounds, about 2-5 minutes
    python scripts/measure_first_query.py --rounds 3 --out data/benchmark/first_query.json
    python scripts/measure_first_query.py report data/benchmark/first_query_2026-11-13.json

Every measurement runs in its own Python process with a new, empty cache folder (file cache, DEM
windows under dem/, horizon DEM cells under dem_horizon/), because GDAL and the HTTP client keep
blocks and connections within a process. Rounds run one after another, never in parallel.

  v1: what tests/test_acceptance.py::_point does: geocode.location, then terrain, solar and imagery
      in a 3-thread pool. First query, then the same again from the cache.
  v2: what the UI does (frontend/location.js loadCards): /api/location, then terrain, horizon,
      solar, pv and imagery fired together (5 threads; the browser allows 6 per host).

The logs of the backend (HTTP calls per source, DEM reads) are collected to show what dominated.
Results go to a JSON file (data/benchmark/ is not committed). Needs the network.
"""

from __future__ import annotations

import argparse
import json
import logging
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

HARRAN = (36.95, 38.95)
PATHS = ("v1", "v2")
V1_PARTS = ("terrain", "solar", "imagery")
V2_PARTS = ("terrain", "horizon", "solar", "pv", "imagery")  # the order of loadCards


class _Collector(logging.Handler):
    """Keeps the HTTP calls and DEM reads the backend logs (keys are never in them: http_client redacts)."""

    def __init__(self, t0: float):
        super().__init__(logging.INFO)
        self.t0 = t0
        self.http: list[dict] = []
        self.dem: list[dict] = []
        self.warnings: list[str] = []
        self.phase = "first"

    def emit(self, record: logging.LogRecord) -> None:
        at = round(time.perf_counter() - self.t0, 3)
        args = record.args if isinstance(record.args, tuple) else ()
        if record.name == "gridlens.http" and record.levelno == logging.INFO and len(args) >= 6:
            self.http.append({"phase": self.phase, "source": args[0], "status": args[3], "s": round(float(args[4]), 3), "attempt": args[5], "end_at": at})
        elif record.name == "gridlens.terrain" and record.msg.startswith("dem ") and len(args) >= 4:
            self.dem.append({"phase": self.phase, "source": args[0], "kind": "window" if " read " in record.msg else "region", "tiles": args[1], "s": round(float(args[2]), 3), "end_at": at})
        if record.levelno >= logging.WARNING:
            self.warnings.append(f"{self.phase} {record.name}: {record.getMessage()[:300]}")


def _timed(fn, *args) -> tuple[float, str | None]:
    started = time.perf_counter()
    try:
        fn(*args)
        return time.perf_counter() - started, None
    except Exception as exc:  # noqa: BLE001  a failed card is reported, not hidden
        return time.perf_counter() - started, f"{type(exc).__name__}: {exc}"[:300]


def _query(path: str, lat: float, lon: float) -> dict:
    from backend import geocode, horizon, imagery, pv, solar, terrain

    funcs = {"terrain": terrain.terrain, "solar": solar.solar, "imagery": imagery.imagery, "horizon": horizon.horizon, "pv": pv.pv}
    parts = V1_PARTS if path == "v1" else V2_PARTS
    started = time.perf_counter()
    location_s, location_err = _timed(geocode.location, lat, lon)
    with ThreadPoolExecutor(max_workers=len(parts)) as pool:
        jobs = {name: pool.submit(_timed, funcs[name], lat, lon) for name in parts}
        done = {name: job.result() for name, job in jobs.items()}
    total = time.perf_counter() - started
    out = {"total_s": round(total, 3), "location_s": round(location_s, 3)}
    errors = {"location": location_err} if location_err else {}
    for name, (seconds, err) in done.items():
        out[f"{name}_s"] = round(seconds, 3)
        if err:
            errors[name] = err
    if errors:
        out["errors"] = errors
    return out


def single(path: str, cache_dir: Path) -> dict:
    """One cold and one cached query in this (fresh) process."""
    from backend import cache, config

    config.CACHE_DIR = cache_dir  # DEM windows (dem/) and horizon cells (dem_horizon/) live under it
    cache.configure(root=cache_dir)
    collector = _Collector(time.perf_counter())
    logging.getLogger().addHandler(collector)
    logging.getLogger().setLevel(logging.INFO)
    lat, lon = HARRAN
    first = _query(path, lat, lon)
    collector.phase = "cached"
    cached = _query(path, lat, lon)
    return {"path": path, "first": first, "cached": cached, "http": collector.http, "dem": collector.dem, "warnings": collector.warnings}


def _run_child(path: str) -> dict:
    cache_dir = Path(tempfile.mkdtemp(prefix="gl_firstq_"))
    try:
        cmd = [sys.executable, __file__, "single", "--path", path, "--cache", str(cache_dir)]
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=900, cwd=ROOT)
        if done.returncode != 0:
            return {"path": path, "error": done.stderr[-2000:]}
        return json.loads(done.stdout.strip().splitlines()[-1])
    finally:
        shutil.rmtree(cache_dir, ignore_errors=True)


def _sources(run: dict) -> dict:
    """Per source in the first query: calls, sum and max of the call times, extra attempts."""
    out: dict[str, dict] = {}
    for call in run.get("http", []):
        if call["phase"] != "first":
            continue
        s = out.setdefault(call["source"], {"calls": 0, "sum_s": 0.0, "max_s": 0.0, "retries": 0})
        s["calls"] += 1
        s["sum_s"] = round(s["sum_s"] + call["s"], 3)
        s["max_s"] = max(s["max_s"], call["s"])
        s["retries"] += call["attempt"] > 1
    for read in run.get("dem", []):
        if read["phase"] != "first":
            continue
        name = f"dem-{read['kind']}"
        s = out.setdefault(name, {"calls": 0, "sum_s": 0.0, "max_s": 0.0, "retries": 0})
        s["calls"] += 1
        s["sum_s"] = round(s["sum_s"] + read["s"], 3)
        s["max_s"] = max(s["max_s"], read["s"])
    return out


def _stats(values: list[float]) -> dict:
    return {"median": round(statistics.median(values), 2), "min": round(min(values), 2), "max": round(max(values), 2)} if values else {}


def summarise(rounds: list[dict]) -> dict:
    summary = {}
    for path in PATHS:
        runs = [r[path] for r in rounds if "first" in r.get(path, {})]
        parts = ("total", "location", *(V1_PARTS if path == "v1" else V2_PARTS))
        summary[path] = {
            "rounds_ok": len(runs),
            "first": {p: _stats([r["first"][f"{p}_s"] for r in runs]) for p in parts},
            "cached_total": _stats([r["cached"]["total_s"] for r in runs]),
        }
    return summary


def report(data: dict) -> None:
    for path in PATHS:
        parts = ("total", "location", *(V1_PARTS if path == "v1" else V2_PARTS))
        print(f"\n{path.upper()} path, Harran {HARRAN}, seconds")
        print("round  " + "  ".join(f"{p:>8}" for p in parts) + "    cached")
        for i, r in enumerate(data["rounds"], 1):
            run = r.get(path, {})
            if "first" not in run:
                print(f"{i:>5}  error: {run.get('error', '')[-200:]}")
                continue
            row = "  ".join(f"{run['first'][f'{p}_s']:8.2f}" for p in parts)
            print(f"{i:>5}  {row}  {run['cached']['total_s']:8.3f}" + ("  errors: " + json.dumps(run["first"]["errors"], ensure_ascii=False) if run["first"].get("errors") else ""))
        s = data["summary"][path]
        for k in ("median", "min", "max"):
            print(f"{k:>6} " + "  ".join(f"{s['first'][p].get(k, float('nan')):8.2f}" for p in parts) + f"  {s['cached_total'].get(k, float('nan')):8.3f}")
        print("  first query by source (calls, sum s, max s, retries):")
        for i, r in enumerate(data["rounds"], 1):
            run = r.get(path, {})
            if "first" in run:
                text = "; ".join(f"{k} {v['calls']}x {v['sum_s']:.2f}/{v['max_s']:.2f}" + (f" r{v['retries']}" if v["retries"] else "") for k, v in sorted(_sources(run).items()))
                print(f"    {i}: {text}")
                for w in run.get("warnings", []):
                    print(f"       warning: {w}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd")
    one = sub.add_parser("single", help="one cold measurement in this process (used by the rounds)")
    one.add_argument("--path", choices=PATHS, required=True)
    one.add_argument("--cache", type=Path, required=True)
    rep = sub.add_parser("report", help="print the table of a saved JSON file")
    rep.add_argument("file", type=Path)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--out", type=Path, default=ROOT / "data" / "benchmark" / f"first_query_{date.today().isoformat()}.json")
    args = parser.parse_args()

    if args.cmd == "single":
        print(json.dumps(single(args.path, args.cache)))
        return
    if args.cmd == "report":
        report(json.loads(args.file.read_text()))
        return

    rounds = []
    for i in range(1, args.rounds + 1):
        r = {"started": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        for path in PATHS:  # sequential: one process at a time
            r[path] = _run_child(path)
            first = r[path].get("first", {}).get("total_s")
            print(f"round {i} {path}: first {first} s", file=sys.stderr, flush=True)
        for path in PATHS:
            r[path]["sources_first"] = _sources(r[path])
        rounds.append(r)
    data = {
        "point": HARRAN,
        "machine": f"{platform.system()} {platform.machine()}, Python {platform.python_version()}",
        "date": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "rounds": rounds,
        "summary": summarise(rounds),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    report(data)
    print(f"\nwritten {args.out.relative_to(ROOT) if args.out.is_relative_to(ROOT) else args.out}")


if __name__ == "__main__":
    main()
