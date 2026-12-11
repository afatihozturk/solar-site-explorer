"""PV production per 1 kWp at a point (v2, V2-2). Method and formulas: docs/V2_PV_METHOD.md.

Inputs, all from v1/v2 modules and never fetched here:
- weather: solar.hourly_dataframe() (LSA SAF MSG irradiance, ERA5 gaps, temperature and 10 m wind).
  Labels mark the END of the hour; the model runs at label - 30 min and results go back to the label.
- terrain: the 100 m area mean of terrain.terrain() for the terrain-parallel mount.
- horizon: the cached V2-1 profile; the share of each hour the sun is above the terrain scales the
  direct beam on the plane.

Two mounts: a south-facing fixed rack (config tilt) and a mount parallel to the terrain. Each is run
with and without the horizon, so the horizon loss is reported. The sky view factor (SVF) is an
option, off by default (user rule, Decision 30): it is a diagnostic until it is validated.
"""

from __future__ import annotations

import logging
import math
import threading
import time

import numpy as np

from backend import cache, config, horizon, solar, terrain
from backend.errors import ApiError

log = logging.getLogger("gridlens.pv")

CACHE_NAMESPACE = "pv"
MSG_UNAVAILABLE = "Üretim tahmini şu an hesaplanamıyor. Birkaç dakika sonra tekrar deneyin."
MSG_PERIOD = "Bu tahmin seçilen meteorolojik dönemi temsil eder. Son 12 aylık veri uzun dönem klimatolojik normal değildir."
MSG_MISSING_IRRADIANCE = "{n} saat için ışınım verisi yok; bu saatler toplama girmedi."
MSG_MISSING_WEATHER = "{n} saat için sıcaklık ya da rüzgâr verisi yok (ERA5); bu saatler toplama girmedi."
MSG_NO_WEATHER = (
    "Bu nokta için sıcaklık ve rüzgâr verisi (ERA5) alınamadığı için üretim hesaplanamıyor. "
    "Güneş kartındaki uyarıya bakın."
)
MSG_LOW_COVERAGE = "Gündüz saatlerinin yalnızca %{pct} kadarı hesaba girebildi; yıllık değerler eksik kalır."
MIN_COVERAGE_PCT = 95.0  # same threshold as the solar completeness warning
MSG_SVF_NOTE = (
    "Yaygın ışınım kaybı (gökyüzü görüş faktörü) doğrulanmamış bir yaklaşımdır; ana değerlere dahil değildir, "
    "ufuk kaybı belirgin sahalarda ikinci bir değer olarak gösterilir."
)

FIXED, PARALLEL = "fixed_south", "terrain_parallel"
BASIS_SATELLITE, BASIS_ERBS, BASIS_ERA5, BASIS_MISSING = "satellite", "erbs", "era5", "missing"
SOURCE_DERIVED = f"{config.SOLAR_SATELLITE_MODEL}_derived"


# Sky view factor -----------------------------------------------------------------------------


def svf_ratio(profile: horizon.Profile, tilt_deg: float, azimuth_deg: float, zenith_step_deg: float | None = None) -> float:
    """Share of the isotropic sky diffuse irradiance on a tilted plane that the terrain leaves.

    Numerical integration over the sky: each sky element (zenith t, azimuth p) adds
    cos(incidence) sin(t) dt dp where cos(incidence) = cos t cos b + sin t sin b cos(p - a) > 0;
    the element counts only if its elevation 90 - t is above the terrain horizon h(p).
    Ratio = blocked-sky integral / open-sky integral. For a horizontal plane under a uniform horizon h
    this is cos^2 h, the sky view factor of Dozier & Frew (1990).
    """
    step = zenith_step_deg or config.PV_SVF_ZENITH_STEP_DEG
    theta = np.radians(np.arange(step / 2, 90.0, step))
    phi_deg = np.arange(len(profile.elevation_deg)) * profile.bin_deg
    phi = np.radians(phi_deg)
    b, a = math.radians(tilt_deg), math.radians(azimuth_deg)
    t2, p2 = np.meshgrid(theta, phi, indexing="ij")
    cos_inc = np.cos(t2) * math.cos(b) + np.sin(t2) * math.sin(b) * np.cos(p2 - a)
    weight = np.clip(cos_inc, 0.0, None) * np.sin(t2)
    open_sky = weight.sum()
    if open_sky <= 0:
        return 1.0
    above = (90.0 - np.degrees(t2)) > profile.elevation_deg[np.newaxis, :]
    return float((weight * above).sum() / open_sky)


# Model ------------------------------------------------------------------------------------------


def mounts(area: dict) -> dict:
    """Tilt and azimuth of the two mounts. The terrain-parallel one follows the 100 m area mean;
    flat ground (aspect null, slope under 2 deg) gives a horizontal plane."""
    slope, aspect = area.get("slope_deg"), area.get("aspect_deg")
    parallel = {"tilt_deg": 0.0, "azimuth_deg": 180.0, "flat": True}
    if aspect is not None and slope is not None:
        parallel = {"tilt_deg": float(slope), "azimuth_deg": float(aspect), "flat": False}
    return {
        FIXED: {"tilt_deg": config.PV_FIXED_TILT_DEG, "azimuth_deg": config.PV_FIXED_AZIMUTH_DEG, "flat": False},
        PARALLEL: parallel,
    }


def dc_model_name(name: str | None = None) -> str:
    """The DC power model by name: config.PV_DC_MODEL unless given; one of config.PV_DC_MODELS."""
    name = (name or config.PV_DC_MODEL).lower()
    if name not in config.PV_DC_MODELS:
        raise ValueError(f"unknown DC model {name!r}; expected one of {config.PV_DC_MODELS}")
    return name


def huld_k() -> tuple:
    """Huld's k'1..k'6 (relative to P_dc0) for the configured cell type and coefficient set (pvlib)."""
    from pvlib import pvarray

    return tuple(round(k, 6) for k in pvarray._infer_k_huld(config.PV_HULD_CELL_TYPE, 1.0, config.PV_HULD_K_VERSION))


def dc_model_info(name: str | None = None) -> dict:
    name = dc_model_name(name)
    if name == "huld":
        return {
            "dc_model": "huld",
            "dc_model_label": "Huld ve diğerleri (2011), PVGIS c-Si katsayıları",
            "huld": {
                "cell_type": config.PV_HULD_CELL_TYPE,
                "k_version": config.PV_HULD_K_VERSION,
                "k_relative": list(huld_k()),
                "temperature_input": "SAPM modül (arka yüzey) sıcaklığı",
            },
        }
    return {"dc_model": "pvwatts", "dc_model_label": "PVWatts", "gamma_pdc_per_c": config.PV_GAMMA_PDC}


def model_info(dc_model: str | None = None) -> dict:
    import pvlib

    from pvlib import pvsystem, temperature

    family, kind = config.PV_TEMPERATURE_MODEL
    return {
        "library": f"pvlib {pvlib.__version__}",
        "solar_position": "NREL SPA (pvlib), aralığın ortasında: etiket − 30 dk",
        "decomposition": "Erbs (yalnızca eumetsat_lsa_saf_msg_derived saatleri)",
        "transposition": f"{config.PV_TRANSPOSITION} (allsitescomposite1990)",
        "aoi_model": config.PV_AOI_MODEL,
        "spectral_model": "no_loss",
        "temperature_model": f"{family} {kind}",
        "temperature_parameters": temperature.TEMPERATURE_MODEL_PARAMETERS[family][kind],
        **dc_model_info(dc_model),
        "losses_model": "pvwatts",
        "losses_pct": config.PV_LOSSES,
        "losses_total_pct": round(float(pvsystem.pvwatts_losses(**config.PV_LOSSES)), 2),
        "ac_model": "pvwatts",
        "inverter_eff_nominal": config.PV_INVERTER_EFF_NOM,
        "dc_ac_ratio": config.PV_DC_AC_RATIO,
        "albedo": config.PV_ALBEDO,
        "capacity_kwp": config.PV_CAPACITY_KWP,
        "horizon_mask": f"doğrudan ışınım × (ufkun üstünde geçen süre / gündüz süresi), {config.PV_SUBSTEP_MINUTES} dk alt adımlar",
    }


def prepare_weather(weather, lat: float, lon: float, altitude_m: float):
    """Solar position at the middle of each hour and Erbs for the dusk hours that carry no DNI/DHI.

    Returns a DataFrame indexed by the labels with ghi, dni, dhi, temp_air, wind_speed, source, basis,
    apparent_zenith, zenith, azimuth (at label - 30 min) and usable.
    """
    import pandas as pd
    import pvlib

    df = weather.copy()
    mid = df.index - pd.Timedelta(minutes=30)
    pos = pvlib.solarposition.get_solarposition(mid, lat, lon, altitude=altitude_m)
    df["apparent_zenith"] = pos["apparent_zenith"].to_numpy()
    df["zenith"] = pos["zenith"].to_numpy()
    df["azimuth"] = pos["azimuth"].to_numpy()
    df["ghi"], df["dni"], df["dhi"] = df["ghi_wm2"], df["dni_wm2"], df["dhi_wm2"]
    derived = (df["source"] == SOURCE_DERIVED).to_numpy()
    if derived.any():
        split = pvlib.irradiance.erbs(
            df.loc[derived, "ghi"].to_numpy(dtype=float), df.loc[derived, "zenith"].to_numpy(dtype=float), mid[derived].day_of_year.to_numpy()
        )
        df.loc[derived, "dni"] = np.asarray(split["dni"], dtype=float)
        df.loc[derived, "dhi"] = np.asarray(split["dhi"], dtype=float)
    source = df["source"].to_numpy()
    df["basis"] = np.select(
        [source == config.SOLAR_SATELLITE_MODEL, derived, source == "era5"],
        [BASIS_SATELLITE, BASIS_ERBS, BASIS_ERA5],
        BASIS_MISSING,
    )
    # ERA5 temperature and wind are instantaneous at the label; the hour is the mean over the interval,
    # so the value at mid-hour is the mean of the interval's two ends (one end when the other is missing).
    df["temp_air"] = pd.concat([df["temp_c"], df["temp_c"].shift(1)], axis=1).mean(axis=1, skipna=True)
    df["wind_speed"] = pd.concat([df["wind_ms"], df["wind_ms"].shift(1)], axis=1).mean(axis=1, skipna=True)
    irr_ok = df[["ghi", "dni", "dhi"]].notna().all(axis=1)
    met_ok = df[["temp_air", "wind_speed"]].notna().all(axis=1)
    df["irradiance_ok"], df["weather_ok"] = irr_ok, met_ok
    df["usable"] = irr_ok & met_ok
    return df


def plane_irradiance(df, tilt: float, azimuth: float, beam_ratio=None, sky_ratio: float | None = None):
    """Irradiance on the plane (W/m2): Perez sky diffuse from the unmasked DNI (the sky brightness
    coefficients describe the real sky), then the direct beam (and, with the SVF option, the circumsolar
    part) times beam_ratio, the isotropic and horizon-band parts times sky_ratio."""
    import pandas as pd
    import pvlib

    from pvlib import irradiance

    mid = df.index - pd.Timedelta(minutes=30)
    zen, azi = df["apparent_zenith"], df["azimuth"]
    dni, dhi, ghi = df["dni"].fillna(0.0), df["dhi"].fillna(0.0), df["ghi"].fillna(0.0)
    dni_extra = irradiance.get_extra_radiation(mid)
    airmass = pvlib.atmosphere.get_relative_airmass(zen)
    sky = irradiance.perez(tilt, azimuth, dhi, dni, pd.Series(np.asarray(dni_extra), index=df.index), zen, azi, airmass, return_components=True)
    sky = sky.fillna(0.0)
    beam = irradiance.beam_component(tilt, azimuth, zen, azi, dni).fillna(0.0)
    ground = irradiance.get_ground_diffuse(tilt, ghi, albedo=config.PV_ALBEDO).fillna(0.0)
    iso, circ, hor = sky["poa_isotropic"].copy(), sky["poa_circumsolar"], sky["poa_horizon"]
    # Sun below the horizon at mid-hour but light measured (dawn, dusk): Perez has no air mass there and
    # returns nothing; the sky is taken as isotropic instead (independent review, 11 Nov 2026).
    dusk = (zen >= 90.0) & (dhi > 0)
    iso[dusk] = (dhi * (1.0 + math.cos(math.radians(tilt))) / 2.0)[dusk]
    if beam_ratio is not None:
        beam = beam * beam_ratio
    if sky_ratio is not None:
        iso, hor = iso * sky_ratio, hor * sky_ratio
        if beam_ratio is not None:
            circ = circ * beam_ratio
    diffuse = iso + circ + hor + ground
    return pd.DataFrame({"poa_global": beam + diffuse, "poa_direct": beam, "poa_diffuse": diffuse}, index=df.index)


def inverter_dc_limit_w() -> float:
    """DC input limit of the PVWatts inverter so that its AC rating is P_dc0 / (DC/AC ratio)."""
    return 1000.0 * config.PV_CAPACITY_KWP / config.PV_DC_AC_RATIO / config.PV_INVERTER_EFF_NOM


def run_mount(df, lat: float, lon: float, altitude_m: float, tilt: float, azimuth: float, beam_ratio=None, sky_ratio=None, with_dc: bool = False, dc_model: str | None = None):
    """AC energy per hour (Wh per kWp) and cell temperature for one mount; unusable hours are NaN.
    with_dc also returns the DC power after the system losses (W), the inverter's input (V2-3).
    dc_model: "huld" or "pvwatts"; config.PV_DC_MODEL when None."""
    poa = plane_irradiance(df, tilt, azimuth, beam_ratio, sky_ratio)
    ac, cell, dc = convert(df, poa, lat, lon, altitude_m, tilt, azimuth, dc_model=dc_model)
    if with_dc:
        return ac, cell, poa, dc
    return ac, cell, poa


def module_temperature(poa_global, temp_air, wind_speed):
    """SAPM module back-surface temperature T_m = E exp(a + b WS) + T_a (King et al. 2004), the
    temperature Huld's model takes; SAPM's cell temperature is T_m + dT E / 1000 (pvlib sapm_cell)."""
    from pvlib import temperature

    family, kind = config.PV_TEMPERATURE_MODEL
    p = temperature.TEMPERATURE_MODEL_PARAMETERS[family][kind]
    return temperature.sapm_module(poa_global, temp_air, wind_speed, p["a"], p["b"])


def huld_dc_power(effective_irradiance, temp_module, pdc0: float):
    """Huld et al. (2011) DC power (W) with pvlib's implementation and the configured coefficients.
    Below about 6 W/m2 the logarithmic terms make the polynomial negative; DC is then 0, not negative."""
    from pvlib import pvarray

    g = np.asarray(effective_irradiance, dtype=float)
    t = np.asarray(temp_module, dtype=float)
    p = pvarray.huld(g, t, pdc0, cell_type=config.PV_HULD_CELL_TYPE, k_version=config.PV_HULD_K_VERSION)
    return np.clip(np.nan_to_num(p, nan=0.0), 0.0, None)


def _huld_model(mc):
    """ModelChain DC model (pvlib's ModelChain has no built-in Huld option): Huld on the effective
    irradiance (after AOI) and the SAPM module temperature from the same plane irradiance, air
    temperature and wind ModelChain gives its SAPM cell temperature."""
    import pandas as pd

    poa_global = mc.results.total_irrad["poa_global"]
    t_mod = module_temperature(poa_global, mc.results.weather["temp_air"], mc.results.weather["wind_speed"])
    pdc0 = float(mc.system.arrays[0].module_parameters["pdc0"])
    eff = mc.results.effective_irradiance
    mc.results.dc = pd.Series(huld_dc_power(eff, t_mod, pdc0), index=eff.index)
    return mc


def convert(df, poa, lat: float, lon: float, altitude_m: float, tilt: float, azimuth: float, dc_model: str | None = None):
    """The PV chain from plane irradiance to AC (AOI, SAPM temperature, Huld or PVWatts DC, losses and
    inverter), run mid-hour. poa: poa_global, poa_direct, poa_diffuse on df's labels. Returns AC (W),
    cell temperature and DC after losses, NaN where df is not usable. Separate so V2-3 can feed PVGIS's
    own plane irradiance."""
    import pandas as pd

    from pvlib import location, modelchain, pvsystem, temperature

    dc_name = dc_model_name(dc_model)
    family, kind = config.PV_TEMPERATURE_MODEL
    pdc0 = 1000.0 * config.PV_CAPACITY_KWP
    array = pvsystem.Array(
        pvsystem.FixedMount(surface_tilt=tilt, surface_azimuth=azimuth),
        module_parameters={"pdc0": pdc0, "gamma_pdc": config.PV_GAMMA_PDC},
        temperature_model_parameters=temperature.TEMPERATURE_MODEL_PARAMETERS[family][kind],
        albedo=config.PV_ALBEDO,
    )
    system = pvsystem.PVSystem(
        arrays=[array],
        # pvlib's PVWatts inverter takes its DC input limit; its AC limit is eta_nom * pdc0. PVWatts defines
        # the AC rating as array pdc0 / (DC/AC ratio), so the DC limit is that over eta_nom (review finding).
        inverter_parameters={"pdc0": inverter_dc_limit_w(), "eta_inv_nom": config.PV_INVERTER_EFF_NOM},
        losses_parameters=config.PV_LOSSES,
    )
    site = location.Location(lat, lon, tz="Etc/GMT-3", altitude=altitude_m)  # fixed UTC+3 (POSIX sign is inverted)
    mc = modelchain.ModelChain(
        system,
        site,
        aoi_model=config.PV_AOI_MODEL,
        spectral_model="no_loss",
        temperature_model=family,
        dc_model=_huld_model if dc_name == "huld" else "pvwatts",
        ac_model="pvwatts",
        losses_model="pvwatts",
    )
    usable = df["usable"].to_numpy()
    data = poa.loc[usable].copy()
    data["temp_air"] = df.loc[usable, "temp_air"]
    data["wind_speed"] = df.loc[usable, "wind_speed"]
    data.index = data.index - pd.Timedelta(minutes=30)  # the model (solar position, AOI) runs mid-hour
    ac = pd.Series(np.nan, index=df.index)
    cell = pd.Series(np.nan, index=df.index)
    dc = pd.Series(np.nan, index=df.index)
    if len(data):
        mc.run_model_from_poa(data)
        ac.loc[usable] = np.asarray(mc.results.ac, dtype=float)
        cell.loc[usable] = np.asarray(mc.results.cell_temperature, dtype=float)
        dc.loc[usable] = np.asarray(mc.results.dc, dtype=float)  # after the PVWatts losses
    return ac, cell, dc


# Aggregation ------------------------------------------------------------------------------------


def _round(values, digits=2):
    return [None if v is None or not np.isfinite(v) else round(float(v), digits) for v in values]


def summarise_series(ac_wh, months_of_hour, months: list[str], daylight=None) -> dict:
    """Annual and monthly kWh/kWp from hourly Wh/kWp. NaN hours are left out and counted; a month
    without a single usable daylight hour is "missing" (kwh_per_kwp None), never 0 (v1 rule)."""
    kwh = np.asarray(ac_wh, dtype=float) / 1000.0
    day = np.ones(kwh.shape, dtype=bool) if daylight is None else np.asarray(daylight, dtype=bool)
    monthly = []
    for m in months:
        sel = months_of_hour == m
        values = kwh[sel]
        missing = int(np.isnan(values).sum())
        has_data = bool((np.isfinite(values) & day[sel]).any())
        monthly.append({"month": m, "kwh_per_kwp": round(float(np.nansum(values)), 2) if has_data else None, "missing_hours": missing, "missing": not has_data})
    return {"annual_kwh_per_kwp": round(float(np.nansum(kwh)), 1), "monthly": monthly}


def _share(values, mask) -> float:
    total = float(np.nansum(values))
    return round(100.0 * float(np.nansum(np.where(mask, values, 0.0))) / total, 3) if total > 0 else 0.0


def compute(lat: float, lon: float, dc_model: str | None = None) -> dict:
    """The full result for a checked, rounded point, hourly series included (cached by the caller).
    dc_model: config.PV_DC_MODEL when None (the measurement scripts run the PVWatts alternative too)."""
    import pandas as pd

    dc_model = dc_model_name(dc_model)
    started = time.perf_counter()
    weather = solar.hourly_dataframe(lat, lon)  # raises ApiError (503) when the satellite data is missing
    ground = terrain.terrain(lat, lon)  # raises ApiError (503) when the DEM cannot be read
    hz = horizon.core(lat, lon)  # raises ApiError (503) when the horizon cannot be computed
    profile = horizon.profile_of(hz)
    altitude = float(ground["elevation_m"])
    period = solar.last_full_months(solar._today())

    df = prepare_weather(weather, lat, lon, altitude)
    if not df["usable"].any():
        if df["irradiance_ok"].any():
            raise ApiError("pv_weather_unavailable", MSG_NO_WEATHER, 503)
        raise ApiError("pv_unavailable", MSG_UNAVAILABLE, 503)
    vis = horizon.visible_fraction(profile, lat, lon, altitude, df.index, step_minutes=config.PV_SUBSTEP_MINUTES)
    daylight = vis["daylight_fraction"].to_numpy()
    with np.errstate(invalid="ignore", divide="ignore"):
        ratio = np.where(daylight > 0, vis["visible_fraction"].to_numpy() / daylight, 0.0)
    beam_ratio = pd.Series(ratio, index=df.index)
    day_hours = daylight > 0  # hours with the sun up for at least one sub-step
    months_of_hour = np.asarray((df.index - pd.Timedelta(minutes=30)).strftime("%Y-%m"))
    months = period.months()

    geometry = mounts(ground["area_mean"])
    results, hourly = {}, {"time": [t.isoformat() for t in df.index]}
    for name, m in geometry.items():
        tilt, az = m["tilt_deg"], m["azimuth_deg"]
        shaded, cell, poa = run_mount(df, lat, lon, altitude, tilt, az, beam_ratio=beam_ratio, dc_model=dc_model)
        open_, _, poa_open = run_mount(df, lat, lon, altitude, tilt, az, dc_model=dc_model)
        s_shaded = summarise_series(shaded, months_of_hour, months, day_hours)
        s_open = summarise_series(open_, months_of_hour, months, day_hours)
        loss = 100.0 * (1.0 - s_shaded["annual_kwh_per_kwp"] / s_open["annual_kwh_per_kwp"]) if s_open["annual_kwh_per_kwp"] > 0 else 0.0
        r_iso = svf_ratio(profile, tilt, az)
        entry = {
            "tilt_deg": round(tilt, 2),
            "azimuth_deg": round(az, 1),
            "flat": m["flat"],
            "annual_kwh_per_kwp": s_shaded["annual_kwh_per_kwp"],
            "annual_kwh_per_kwp_no_horizon": s_open["annual_kwh_per_kwp"],
            "horizon_loss_pct": round(loss, 2),
            "annual_poa_kwh_m2": round(float(np.nansum(np.where(df["usable"], poa["poa_global"], np.nan))) / 1000.0, 1),
            "monthly": [
                {**a, "kwh_per_kwp_no_horizon": b["kwh_per_kwp"]} for a, b in zip(s_shaded["monthly"], s_open["monthly"])
            ],
            # Secondary result with the sky view factor (user decision, Part 3): never the main figure
            # (Decision 30); the card shows it where the horizon loss is marked.
            "svf": {"isotropic_sky_ratio": round(r_iso, 4), "applied": False},
        }
        hourly[f"{name}_wh"] = _round(shaded.to_numpy())
        hourly[f"{name}_wh_no_horizon"] = _round(open_.to_numpy())
        hourly[f"{name}_cell_c"] = _round(cell.to_numpy(), 1)
        with_svf, _, _ = run_mount(df, lat, lon, altitude, tilt, az, beam_ratio=beam_ratio, sky_ratio=r_iso, dc_model=dc_model)
        s_svf = summarise_series(with_svf, months_of_hour, months, day_hours)
        entry["svf"]["annual_kwh_per_kwp"] = s_svf["annual_kwh_per_kwp"]
        entry["svf"]["extra_loss_pct"] = round(100.0 * (1.0 - s_svf["annual_kwh_per_kwp"] / s_shaded["annual_kwh_per_kwp"]), 2) if s_shaded["annual_kwh_per_kwp"] > 0 else 0.0
        entry["svf"]["show_in_card"] = entry["horizon_loss_pct"] > config.PV_SVF_SHOW_MIN_HORIZON_LOSS_PCT
        results[name] = entry

    ghi = df["ghi"].to_numpy(dtype=float)
    basis = df["basis"].to_numpy()
    dusk = (df["apparent_zenith"].to_numpy() >= 90.0) & (np.nan_to_num(ghi) > 0)
    quality = {
        "hours": int(len(df)),
        "hours_by_basis": {k: int((basis == k).sum()) for k in (BASIS_SATELLITE, BASIS_ERBS, BASIS_ERA5, BASIS_MISSING)},
        "ghi_share_pct_by_basis": {k: _share(ghi, basis == k) for k in (BASIS_SATELLITE, BASIS_ERBS, BASIS_ERA5)},
        "missing_irradiance_hours": int((~df["irradiance_ok"]).sum()),
        "missing_weather_hours": int((df["irradiance_ok"] & ~df["weather_ok"]).sum()),
        "used_hours": int(df["usable"].sum()),
        "daylight_hours": int(day_hours.sum()),
        "used_daylight_pct": round(100.0 * float((day_hours & df["usable"].to_numpy()).sum()) / float(day_hours.sum()), 2) if day_hours.any() else 0.0,
        "dusk_ghi_share_pct": _share(ghi, dusk),
        "dusk_note": "Aralığın ortasında güneş ufkun altındayken ölçülen ışınım; gök yaygını bu saatlerde izotropik kabul edilir.",
    }
    warnings = [MSG_PERIOD]
    if quality["missing_irradiance_hours"]:
        warnings.append(MSG_MISSING_IRRADIANCE.format(n=quality["missing_irradiance_hours"]))
    if quality["missing_weather_hours"]:
        warnings.append(MSG_MISSING_WEATHER.format(n=quality["missing_weather_hours"]))
    if quality["used_daylight_pct"] < MIN_COVERAGE_PCT:
        warnings.append(MSG_LOW_COVERAGE.format(pct=f"{quality['used_daylight_pct']:.1f}".replace(".", ",")))
    solar_summary = solar.solar(lat, lon)
    era5_far = next((w["message"] for w in solar_summary["warnings"] if w["code"] == "era5_far_grid"), None)
    if era5_far:
        warnings.append(era5_far)

    hourly.update(
        {
            "source": df["source"].tolist(),
            "basis": basis.tolist(),
            "ghi_wm2": _round(ghi, 1),
            "dni_wm2": _round(df["dni"].to_numpy(dtype=float), 1),
            "dhi_wm2": _round(df["dhi"].to_numpy(dtype=float), 1),
            "temp_c": _round(df["temp_air"].to_numpy(dtype=float), 1),
            "wind_ms": _round(df["wind_speed"].to_numpy(dtype=float), 1),
            "sun_elevation_mid_deg": _round(90.0 - df["apparent_zenith"].to_numpy(dtype=float), 2),
            "horizon_visible_ratio": _round(ratio, 3),
        }
    )
    return {
        "lat": lat,
        "lon": lon,
        "period": {"start": period.start.isoformat(), "end": period.end.isoformat()},
        "mounts": results,
        "horizon": {"max_deg": hz["max"]["elevation_deg"], "max_label": hz["max"]["label"], "radius_km": hz["params"]["radius_km"]},
        "terrain": {"elevation_m": ground["elevation_m"], "source": ground["source"]},
        "solar_source": solar_summary["source"]["description"],
        "era5_grid": solar_summary["grid"].get("era5"),
        "data_quality": quality,
        "model": model_info(dc_model),
        "warnings": warnings,
        "svf_note": MSG_SVF_NOTE,
        "compute_s": round(time.perf_counter() - started, 2),
        "hourly": hourly,
    }


# API --------------------------------------------------------------------------------------------

_inflight_guard = threading.Lock()
_inflight: dict[str, threading.Lock] = {}


def _key_lock(key: str) -> threading.Lock:
    with _inflight_guard:
        return _inflight.setdefault(key, threading.Lock())


def load(lat: float, lon: float) -> dict:
    """The cached full result (with hourly series). Cached for a day like the solar data; for ten
    minutes when ERA5 hours are missing, so temperature and wind come back soon."""
    solar._check_point(lat, lon)
    lat_r, lon_r = horizon.rounded(lat, lon)
    period = solar.last_full_months(solar._today())
    dc_model = dc_model_name()
    key = f"{config.PV_CACHE_VERSION}|{dc_model}|{lat_r:.4f},{lon_r:.4f}|{period.start}"
    with _key_lock(key):
        cached = cache.get(CACHE_NAMESPACE, key, config.PV_CACHE_TTL_SECONDS)
        if cached is not cache.MISS and isinstance(cached, dict) and "mounts" in cached:
            return cached
        try:
            result = compute(lat_r, lon_r, dc_model)
        except ApiError:
            raise
        except Exception:  # noqa: BLE001  never a 500
            log.exception("PV computation failed")
            raise ApiError("pv_unavailable", MSG_UNAVAILABLE, 503) from None
        short = result["data_quality"]["missing_weather_hours"] > 0
        cache.set(CACHE_NAMESPACE, key, result, expires_in=config.TRANSIENT_FAILURE_CACHE_SECONDS if short else None)
        return result


def pv(lat: float, lon: float) -> dict:
    """GET /api/pv: everything except the hourly series."""
    result = load(lat, lon)
    return {k: v for k, v in result.items() if k != "hourly"}


CSV_COLUMNS = [
    "time", "source", "basis", "ghi_wm2", "dni_wm2", "dhi_wm2", "temp_c", "wind_ms", "sun_elevation_mid_deg",
    "horizon_visible_ratio", "fixed_south_wh", "fixed_south_wh_no_horizon", "fixed_south_cell_c",
    "terrain_parallel_wh", "terrain_parallel_wh_no_horizon", "terrain_parallel_cell_c",
]


def csv_export(lat: float, lon: float, fmt: str = "standard") -> tuple[bytes, str]:
    """Hourly production as CSV, in v1's two formats (Decision 18): standard, or excel (semicolon,
    decimal comma, UTF-8 BOM). Wh per kWp; the time label is the end of the hour."""
    if fmt not in ("standard", "excel"):
        raise ApiError("invalid_request", solar.MSG_BAD_FORMAT, 422)
    h = load(lat, lon)["hourly"]
    excel = fmt == "excel"
    sep = ";" if excel else ","
    lines = [sep.join(CSV_COLUMNS)]
    for i in range(len(h["time"])):
        row = []
        for col in CSV_COLUMNS:
            value = h[col][i]
            if isinstance(value, float):
                text = repr(value)
                row.append(text.replace(".", ",") if excel else text)
            else:
                row.append("" if value is None else str(value))
        lines.append(sep.join(row))
    body = ("\r\n" if excel else "\n").join(lines) + ("\r\n" if excel else "\n")
    data = body.encode("utf-8")
    if excel:
        data = "﻿".encode("utf-8") + data
    lat_r, lon_r = horizon.rounded(lat, lon)
    name = f"gridlens_uretim_{lat_r:.4f}_{lon_r:.4f}{'_excel' if excel else ''}.csv"
    return data, name
