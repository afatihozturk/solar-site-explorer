"""V2-3 validation against PVGIS: Test A (physical model on PVGIS's TMY) and Test B (period).

    python scripts/validate_pvgis.py                         # Huld (the default DC model), needs the network
    python scripts/validate_pvgis.py --dc-model pvwatts      # the PVWatts alternative, for the side-by-side tables
    python scripts/validate_pvgis.py --horizon-check         # TMY and long-term irradiation with and without PVGIS's horizon
    python scripts/validate_pvgis.py --residual              # after the Huld run: temperature and angular loss sensitivity

The quality gate is the same-hours comparison (user decision after Part 3); TMY against PVcalc is
information. Results go to data/benchmark/validation_<model>.json (or validation_horizon.json) and
the main figures are printed. PVGIS answers are cached (30 days) like the app's.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import config, horizon, pv, pvgis, solar, terrain, validation  # noqa: E402
from scripts.benchmark_horizon import machine  # noqa: E402

POINTS = {
    "erciyes_kuzey": (38.56, 35.447, "Erciyes kuzey yamacı"),
    "erciyes_guney": (38.50, 35.447, "Erciyes güney yamacı"),
    "rize_vadi": (40.7790, 40.5590, "Rize, İkizdere vadisi"),
    "harran": (36.95, 38.95, "Harran Ovası"),
    "dogubayazit": (39.547, 44.084, "Doğubayazıt"),
    # valleys for the sky view factor question (with Erciyes kuzey and İkizdere)
    "kemaliye": (39.2617, 38.4967, "Kemaliye, Fırat kanyonu"),
    "yusufeli": (40.8197, 41.5447, "Yusufeli, Çoruh vadisi"),
}


def huld_2025_sensitivity(lat, lon, alt, tmy_body) -> dict:
    """GridLens on the TMY (30 deg south, no horizon) with Huld's "2025" coefficients (crystSi2025,
    pvlib "pvgis6") against the configured "current" set: how pessimistic the default may be."""
    tmy_df, _, _ = pvgis.parse_tmy(tmy_body)
    df = validation.model_frame(tmy_df, lat, lon, alt)
    current = validation.run_on_tmy(df, lat, lon, alt, config.PV_FIXED_TILT_DEG, config.PV_FIXED_AZIMUTH_DEG, dc_model="huld")
    saved = config.PV_HULD_K_VERSION
    try:
        config.PV_HULD_K_VERSION = "pvgis6"
        newer = validation.run_on_tmy(df, lat, lon, alt, config.PV_FIXED_TILT_DEG, config.PV_FIXED_AZIMUTH_DEG, dc_model="huld")
    finally:
        config.PV_HULD_K_VERSION = saved
    return {
        "current_kwh_per_kwp": current["annual_kwh_per_kwp"],
        "set_2025_kwh_per_kwp": newer["annual_kwh_per_kwp"],
        "diff_pct": validation.diff_pct(newer["annual_kwh_per_kwp"], current["annual_kwh_per_kwp"]),
    }


def horizon_check(out: Path) -> int:
    results = {"machine": machine(), "points": {}}
    for name, (lat, lon, label) in POINTS.items():
        lat, lon = horizon.rounded(lat, lon)
        t0 = validation.tmy_body(lat, lon, use_horizon=False)
        t1 = validation.tmy_body(lat, lon, use_horizon=True)
        f0 = validation.pvcalc_parsed(lat, lon, 0.0, 0.0, 14.0, None)
        f1 = validation.pvcalc_parsed(lat, lon, 0.0, 0.0, 14.0, None, pvgis_horizon=True)
        if t0 is None or f0 is None:
            print(f"{name}: PVGIS TMY ya da PVcalc yok")
            continue
        c = validation.tmy_horizon_check(t0, t1, f0, f1)
        c["label"] = label
        results["points"][name] = c
        print(
            f"{name:14s} TMY GHI ufuksuz {c['tmy_ghi_kwh_m2']['h0']} ufuklu {c['tmy_ghi_kwh_m2']['h1']} (ufuk %{c['horizon_effect_pct']['tmy']}, {c.get('hours_changed')} saat) | "
            f"uzun dönem ufuksuz {c['long_term_ghi_kwh_m2']['h0']} ufuklu {c['long_term_ghi_kwh_m2']['h1']} (ufuk %{c['horizon_effect_pct']['long_term']}) | "
            f"TMY − uzun dönem ufuksuz %{c['tmy_vs_long_term_pct']['h0']:+.2f} ufuklu %{c['tmy_vs_long_term_pct']['h1']} | girdiler {c['tmy_inputs']}",
            flush=True,
        )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Yazıldı: {out}")
    return 0


def residual(out: Path) -> int:
    """Sensitivity of the same-hours conversion difference (Huld) to the parts that still differ from
    PVGIS: the module temperature (Faiman with PVGIS's free-standing c-Si U0 = 26.9, U1 = 6.2 instead of
    SAPM) and the angular loss (Martin and Ruiz, a_r = 0.16, on the beam; then also on the diffuse light
    with pvlib's martin_ruiz_diffuse sky factor, which GridLens leaves out). "all_2025" runs that aligned
    chain with Huld's "2025" coefficients (pvlib "pvgis6"): which set fits PVGIS's crystSi better (the
    PVGIS pages do not say; review finding). Analysis only: every override is undone after its run. Uses
    the losses of data/benchmark/validation_huld.json, so PVGIS answers come from the cache."""
    from pvlib import iam, temperature

    val = json.loads((ROOT / "data" / "benchmark" / "validation_huld.json").read_text(encoding="utf-8"))
    sky = float(iam.martin_ruiz_diffuse(config.PV_FIXED_TILT_DEG, a_r=0.16)["sky"])
    memo: dict = {}

    def series(lat, lon, year, angle, aspect, loss):
        key = (lat, lon, year, angle, aspect, loss)
        if key not in memo:
            memo[key] = validation.series_parsed(lat, lon, year, angle, aspect, loss)
        return memo[key]

    def faiman(poa, temp_air, wind):
        return temperature.faiman(poa, temp_air, wind, u0=26.9, u1=6.2)

    def diffuse_iam(df, feed, lat, lon, alt, tilt, az, dc_model=None):
        f = feed.copy()
        f["poa_diffuse"] = f["poa_diffuse"] * sky
        return pv.convert(df, f, lat, lon, alt, tilt, az, dc_model=dc_model)[0].to_numpy()

    current = config.PV_HULD_K_VERSION
    variants = {
        "base": ("physical", None, None, current),
        "faiman": ("physical", faiman, None, current),
        "martin_ruiz_beam": ("martin_ruiz", None, None, current),
        "all": ("martin_ruiz", faiman, diffuse_iam, current),
        "all_2025": ("martin_ruiz", faiman, diffuse_iam, "pvgis6"),
    }
    saved = (config.PV_AOI_MODEL, pv.module_temperature, validation._convert_hourly, config.PV_HULD_K_VERSION)
    results = {"machine": machine(), "martin_ruiz_diffuse_sky": round(sky, 4), "points": {}}
    for name, p in val["points"].items():
        lat, lon, alt = p["lat"], p["lon"], p["altitude_m"]
        same = p["test_a"]["same_hours"]
        tmy = pvgis.tmy(lat, lon, reuse_failures=False)
        rows = {}
        for label, (aoi, temp, conv, k_version) in variants.items():
            try:
                config.PV_AOI_MODEL = aoi
                pv.module_temperature = temp or saved[1]
                validation._convert_hourly = conv or saved[2]
                config.PV_HULD_K_VERSION = k_version
                r = validation.compare_same_hours(lat, lon, alt, config.PV_FIXED_TILT_DEG, config.PV_FIXED_AZIMUTH_DEG, same["equivalent_loss_pct"], tmy["body"], series, dc_model="huld")
            finally:
                config.PV_AOI_MODEL, pv.module_temperature, validation._convert_hourly, config.PV_HULD_K_VERSION = saved
            rows[label] = {"diff_pct": r["diff_pct"], "conversion_diff_pct": r["conversion_diff_pct"]} if r else None
        rows["pvgis_l_spec_pct"] = p["test_a"]["mounts"][pv.FIXED]["pvgis"]["no_horizon"]["l_spec"]
        results["points"][name] = rows
        print(f"{name:14s} " + " | ".join(f"{k} %{v['conversion_diff_pct']:+.2f}" for k, v in rows.items() if isinstance(v, dict)) + f" | PVGIS spektral %{rows['pvgis_l_spec_pct']:+.2f}", flush=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Yazıldı: {out}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dc-model", choices=config.PV_DC_MODELS, default=config.PV_DC_MODEL)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--horizon-check", action="store_true", help="TMY and long-term horizontal irradiation with and without PVGIS's own horizon")
    parser.add_argument("--residual", action="store_true", help="what is left of the same-hours difference with Huld: temperature and angular loss models (after the Huld run)")
    args = parser.parse_args()
    import logging

    logging.basicConfig(level=logging.WARNING)
    if args.horizon_check:
        return horizon_check(args.out or ROOT / "data" / "benchmark" / "validation_horizon.json")
    if args.residual:
        return residual(args.out or ROOT / "data" / "benchmark" / "validation_residual.json")
    out = args.out or ROOT / "data" / "benchmark" / f"validation_{args.dc_model}.json"
    dc = args.dc_model
    config.PV_DC_MODEL = dc  # Test B goes through pv.pv; its cache key holds the DC model
    results = {"machine": machine(), "dc_model": pv.dc_model_info(dc), "points": {}}
    for name, (lat, lon, label) in POINTS.items():
        lat, lon = horizon.rounded(lat, lon)
        ground = terrain.terrain(lat, lon)
        alt = float(ground["elevation_m"])
        profile = validation.profile_for(lat, lon)
        tmy = pvgis.tmy(lat, lon, reuse_failures=False)
        if not tmy.get("available"):
            print(f"{name}: PVGIS TMY yok: {tmy.get('message')}")
            # Kept with an empty Test A so the overall gate reads "incomplete", never a pass without it.
            results["points"][name] = {"label": label, "lat": lat, "lon": lon, "test_a": {}, "error": tmy.get("message"), "gate": None}
            continue
        mounts = pv.mounts(ground["area_mean"])
        a = validation.compare_model(lat, lon, alt, profile, mounts, tmy["body"], validation.pvcalc_parsed, dc_model=dc)
        fixed = a["mounts"].get(pv.FIXED, {})
        if "equivalent_loss_pct" in fixed:
            same = validation.compare_same_hours(lat, lon, alt, fixed["tilt_deg"], fixed["azimuth_deg"], fixed["equivalent_loss_no_horizon_pct"], tmy["body"], validation.series_parsed, dc_model=dc)
            a["same_hours"] = same
            if same:
                print(
                    f"{name:14s} KAPI aynı saatler ({same['hours_matched']} sa): GL {same['gridlens_kwh_per_kwp']} PVGIS {same['pvgis_kwh_per_kwp']} (%{same['diff_pct']:+.2f}, kapı {same['gate']}) | "
                    f"POA GL {same['poa_gridlens_kwh_m2']} PVGIS {same['poa_pvgis_kwh_m2']} (%{same['poa_diff_pct']:+.2f}) | yalnız dönüşüm %{same['conversion_diff_pct']:+.2f} | saatlik MBE {same['hourly_mbe_w']} W, RMSE {same['hourly_rmse_w']} W | kayıp %{same['equivalent_loss_pct']}",
                    flush=True,
                )
        if dc == "huld":
            a["huld_2025_sensitivity"] = huld_2025_sensitivity(lat, lon, alt, tmy["body"])
            print(f"{name:14s} Huld 2025 katsayılarıyla %{a['huld_2025_sensitivity']['diff_pct']:+.2f}", flush=True)
        flat = validation.pvcalc_parsed(lat, lon, 0.0, 0.0, 14.0, None)
        if flat:
            a["tmy_representativeness"] = {"pvgis_long_term_ghi_kwh_m2": flat["H_i_y"], "tmy_ghi_kwh_m2": a["tmy_ghi_kwh_m2"], "tmy_vs_long_term_pct": validation.diff_pct(a["tmy_ghi_kwh_m2"], flat["H_i_y"])}
            print(f"{name:14s} TMY GHI {a['tmy_ghi_kwh_m2']} uzun dönem {flat['H_i_y']} (%{a['tmy_representativeness']['tmy_vs_long_term_pct']:+.2f})", flush=True)
        twelve = pv.pv(lat, lon)
        b = validation.compare_period(twelve, solar.solar(lat, lon), a)
        results["points"][name] = {"label": label, "lat": lat, "lon": lon, "altitude_m": alt, "horizon_max_deg": float(profile.elevation_deg.max()), "test_a": a, "test_b": b, "gate": validation.point_gate(a)}
        for mname, m in a["mounts"].items():
            g = m["gridlens"]
            p = m["pvgis"]
            if "diff_pct" not in m:
                print(f"{name:14s} {mname}: PVGIS PVcalc yok")
                continue
            print(
                f"{name:14s} {mname:16s} {m['tilt_deg']:5.1f}°/{m['azimuth_deg']:5.0f}° kayıp %{m['equivalent_loss_pct']:.2f} | bilgi (TMY ile PVcalc): "
                f"ufuksuz GL {g['no_horizon']['annual_kwh_per_kwp']:.1f} PVGIS {p['no_horizon']['E_y']:.1f} (%{m['diff_pct']['no_horizon']:+.2f}) | "
                f"ufuklu GL {g['horizon']['annual_kwh_per_kwp']:.1f} SVF {g['horizon_svf']['annual_kwh_per_kwp']:.1f} PVGIS {p['horizon']['E_y']:.1f} "
                f"(%{m['diff_pct']['horizon']:+.2f} / SVF %{m['diff_pct']['horizon_svf']:+.2f}) | ufuk kaybı GL %{m['horizon_loss_pct']['gridlens']:.2f} SVF %{m['horizon_loss_pct']['gridlens_svf']:.2f} PVGIS %{m['horizon_loss_pct']['pvgis']:.2f} | "
                f"POA %{m['poa_diff_pct']['horizon']:+.2f} | aylık nRMSE %{m['monthly']['horizon']['nrmse_pct']:.2f}",
                flush=True,
            )
        if b["yield_diff_pct"] is None:
            print(f"{name:14s} Test B: PVGIS yok")
            continue
        print(f"{name:14s} Test B: 12 ay {b['gridlens_12m_kwh_per_kwp']} uzun dönem {b['pvgis_long_term_kwh_per_kwp']} (%{b['yield_diff_pct']:+.2f}, z {b['z_score']}); GHI 12 ay {b['ghi_12m_kwh_m2']} uzun dönem {b['ghi_long_term_kwh_m2']} (%{b['ghi_diff_pct']:+.2f}); POA 12 ay {b['poa_12m_kwh_m2']} PVGIS {b['pvgis_poa_long_term_kwh_m2']} (%{b['poa_diff_pct']:+.2f})", flush=True)
    results["overall_gate"] = validation.overall_gate(results["points"])
    print(f"Kalite kapısı (aynı saatler, {dc}): {results['overall_gate']}")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Yazıldı: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
