"""PV benchmark for V2-2: tilt sweep, horizon loss, the sky view factor option, data quality shares.

    python scripts/benchmark_pv.py                       # Huld (default DC model), data/benchmark/pv_huld.json
    python scripts/benchmark_pv.py --dc-model pvwatts    # the PVWatts alternative, for the side-by-side tables

Uses the real data of the six V2-1 benchmark points through the same code as /api/pv (solar data,
terrain and horizon come from their caches when present). Results go to the JSON file and are
printed as tables for docs/V2_PV_METHOD.md.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from scripts.benchmark_horizon import POINTS, machine  # noqa: E402

TILTS = [0, 10, 15, 20, 25, 30, 35, 40, 45]
# Deep valleys for the sky view factor, in addition to the V2-1 points.
VALLEYS = {
    "kemaliye": (39.2617, 38.4967, "Kemaliye, Fırat kanyonu"),
    "yusufeli": (40.8197, 41.5447, "Yusufeli, Çoruh vadisi"),
}


def poa_svf_effect(lat: float, lon: float) -> dict:
    """The SVF option's effect on the irradiance reaching the plane (no temperature needed), so it can
    be measured where ERA5 is missing too. Annual kWh/m2 with the horizon, without and with SVF."""
    import pandas as pd

    from backend import config, horizon, pv, solar, terrain

    weather = solar.hourly_dataframe(lat, lon)
    ground = terrain.terrain(lat, lon)
    profile = horizon.profile_of(horizon.core(lat, lon))
    alt = float(ground["elevation_m"])
    df = pv.prepare_weather(weather, lat, lon, alt)
    ok = df["irradiance_ok"].to_numpy()
    vis = horizon.visible_fraction(profile, lat, lon, alt, df.index, step_minutes=config.PV_SUBSTEP_MINUTES)
    day = vis["daylight_fraction"].to_numpy()
    with np.errstate(invalid="ignore", divide="ignore"):
        ratio = pd.Series(np.where(day > 0, vis["visible_fraction"].to_numpy() / day, 0.0), index=df.index)
    out = {"horizontal_svf": round(pv.svf_ratio(profile, 0.0, 180.0), 4), "horizon_max_deg": round(float(profile.elevation_deg.max()), 1)}
    for name, m in pv.mounts(ground["area_mean"]).items():
        r_iso = pv.svf_ratio(profile, m["tilt_deg"], m["azimuth_deg"])
        open_ = pv.plane_irradiance(df, m["tilt_deg"], m["azimuth_deg"])["poa_global"].to_numpy()
        shaded = pv.plane_irradiance(df, m["tilt_deg"], m["azimuth_deg"], beam_ratio=ratio)["poa_global"].to_numpy()
        svf = pv.plane_irradiance(df, m["tilt_deg"], m["azimuth_deg"], beam_ratio=ratio, sky_ratio=r_iso)["poa_global"].to_numpy()
        a, b, c = (float(np.nansum(x[ok])) / 1000.0 for x in (open_, shaded, svf))
        out[name] = {
            "tilt_deg": round(m["tilt_deg"], 1),
            "azimuth_deg": round(m["azimuth_deg"], 0),
            "svf_ratio": round(r_iso, 4),
            "poa_no_horizon": round(a, 1),
            "poa_horizon": round(b, 1),
            "poa_horizon_svf": round(c, 1),
            "horizon_loss_pct": round(100 * (1 - b / a), 2) if a else 0.0,
            "svf_extra_loss_pct": round(100 * (1 - c / b), 2) if b else 0.0,
        }
    return out


def measure(name: str, lat: float, lon: float, dc_model: str) -> dict:
    import pandas as pd

    from backend import config, horizon, pv, solar, terrain
    from backend.errors import ApiError

    lat, lon = horizon.rounded(lat, lon)
    out = {"point": name, "lat": lat, "lon": lon}
    try:
        out["poa_svf"] = poa_svf_effect(lat, lon)
    except ApiError as exc:
        out["poa_svf"] = {"error": exc.message}
    started = time.perf_counter()
    try:
        default = pv.compute(lat, lon, dc_model=dc_model)  # the SVF figure comes with every result (Part 3)
    except ApiError as exc:
        out["error"] = {"code": exc.error_code, "message": exc.message}
        return out
    out["compute_s"] = round(time.perf_counter() - started, 2)
    out["mounts"] = {
        k: {key: v[key] for key in ("tilt_deg", "azimuth_deg", "annual_kwh_per_kwp", "annual_kwh_per_kwp_no_horizon", "horizon_loss_pct", "annual_poa_kwh_m2")}
        | {"svf_ratio": v["svf"]["isotropic_sky_ratio"], "svf_annual": v["svf"]["annual_kwh_per_kwp"], "svf_extra_loss_pct": v["svf"]["extra_loss_pct"]}
        for k, v in default["mounts"].items()
    }
    out["quality"] = default["data_quality"]
    out["warnings"] = default["warnings"]

    # Tilt sweep of the south-facing rack, with the horizon (same inputs as compute()).
    weather = solar.hourly_dataframe(lat, lon)
    ground = terrain.terrain(lat, lon)
    profile = horizon.profile_of(horizon.core(lat, lon))
    alt = float(ground["elevation_m"])
    df = pv.prepare_weather(weather, lat, lon, alt)
    vis = horizon.visible_fraction(profile, lat, lon, alt, df.index, step_minutes=config.PV_SUBSTEP_MINUTES)
    day = vis["daylight_fraction"].to_numpy()
    with np.errstate(invalid="ignore", divide="ignore"):
        ratio = pd.Series(np.where(day > 0, vis["visible_fraction"].to_numpy() / day, 0.0), index=df.index)
    sweep = {}
    for tilt in TILTS:
        ac, _, _ = pv.run_mount(df, lat, lon, alt, float(tilt), 180.0, beam_ratio=ratio, dc_model=dc_model)
        sweep[tilt] = round(float(np.nansum(ac)) / 1000.0, 1)
    out["tilt_sweep"] = sweep
    best = max(sweep, key=sweep.get)
    out["tilt_best"] = best
    out["tilt_30_vs_best_pct"] = round(100.0 * (sweep[30] / sweep[best] - 1.0), 2)
    if dc_model == "huld":
        # Sensitivity: Huld's "2025" coefficients (crystSi2025, pvlib "pvgis6") instead of the "current" set.
        saved = config.PV_HULD_K_VERSION
        try:
            config.PV_HULD_K_VERSION = "pvgis6"
            ac, _, _ = pv.run_mount(df, lat, lon, alt, config.PV_FIXED_TILT_DEG, config.PV_FIXED_AZIMUTH_DEG, beam_ratio=ratio, dc_model="huld")
        finally:
            config.PV_HULD_K_VERSION = saved
        newer = round(float(np.nansum(ac)) / 1000.0, 1)
        out["huld_2025_fixed"] = {"annual_kwh_per_kwp": newer, "diff_pct": round(100.0 * (newer / sweep[30] - 1.0), 2)}
    return out


def main() -> int:
    from backend import config, pv

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dc-model", choices=config.PV_DC_MODELS, default=config.PV_DC_MODEL)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    import logging

    logging.basicConfig(level=logging.WARNING)
    out_path = args.out or ROOT / "data" / "benchmark" / f"pv_{args.dc_model}.json"
    results = {"machine": machine(), "dc_model": pv.dc_model_info(args.dc_model), "points": []}
    for name, (lat, lon, _label) in {**POINTS, **VALLEYS}.items():
        r = measure(name, lat, lon, args.dc_model)
        results["points"].append(r)
        ps = r.get("poa_svf", {})
        if "error" not in ps:
            print(
                f"{name:14s} ışınım: ufuk en yüksek {ps['horizon_max_deg']}°, yatay SVF {ps['horizontal_svf']:.3f}; "
                + "; ".join(f"{k} {v['tilt_deg']}°/{v['azimuth_deg']:.0f}° oran {v['svf_ratio']:.3f} ufuk %{v['horizon_loss_pct']:.2f} SVF ek %{v['svf_extra_loss_pct']:.2f}" for k, v in ps.items() if isinstance(v, dict)),
                flush=True,
            )
        if "error" in r:
            print(f"{name:14s} üretim HATA {r['error']}")
            continue
        f, p = r["mounts"]["fixed_south"], r["mounts"]["terrain_parallel"]
        q = r["quality"]
        print(
            f"{name:14s} sabit {f['annual_kwh_per_kwp']:7.1f} (ufuk %{f['horizon_loss_pct']:.2f}, SVF ek %{f['svf_extra_loss_pct']:.2f}, oran {f['svf_ratio']:.3f})"
            f" | paralel {p['tilt_deg']:.1f}°/{p['azimuth_deg']:.0f}° {p['annual_kwh_per_kwp']:7.1f} (ufuk %{p['horizon_loss_pct']:.2f}, SVF ek %{p['svf_extra_loss_pct']:.2f})"
            f" | Erbs GHI %{q['ghi_share_pct_by_basis']['erbs']:.2f}, ERA5 %{q['ghi_share_pct_by_basis']['era5']:.2f}, alacakaranlık %{q['dusk_ghi_share_pct']:.3f}"
            f" | eğim taraması en iyi {r['tilt_best']}°, 30° farkı %{r['tilt_30_vs_best_pct']:.2f} {r['tilt_sweep']}"
            + (f" | Huld 2025 katsayılarıyla sabit {r['huld_2025_fixed']['annual_kwh_per_kwp']} (%{r['huld_2025_fixed']['diff_pct']:+.2f})" if "huld_2025_fixed" in r else ""),
            flush=True,
        )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Yazıldı: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
