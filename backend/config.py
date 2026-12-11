"""Application settings, external endpoints and shared constants."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = ROOT_DIR / "frontend"
DATA_DIR = ROOT_DIR / "data"
BOUNDARIES_DIR = DATA_DIR / "boundaries"
CACHE_DIR = DATA_DIR / "cache"

load_dotenv(ROOT_DIR / ".env")

APP_NAME = "gridlens-solar-demo"
APP_VERSION = "0.1"

CONTACT_EMAIL = os.getenv("CONTACT_EMAIL", "").strip()
NOMINATIM_BASE_URL = os.getenv("NOMINATIM_BASE_URL", "https://nominatim.openstreetmap.org").strip().rstrip("/")
# The usage policy requires that the service can be turned off without a software update:
# an empty NOMINATIM_BASE_URL in .env switches every Nominatim call off.
NOMINATIM_ENABLED = bool(NOMINATIM_BASE_URL)

# Nominatim usage policy: at most 1 request per second for the whole app (retries included).
NOMINATIM_MIN_INTERVAL_SECONDS = 1.1
REVERSE_CACHE_TTL_SECONDS = 30 * 24 * 3600
SEARCH_CACHE_TTL_SECONDS = 30 * 24 * 3600
SEARCH_MAX_RESULTS = 5
# Decision 19: ask for more, merge candidates that point at the same place, show at most 5.
SEARCH_FETCH_LIMIT = 10
SEARCH_CACHE_VERSION = "v2"  # bump when the stored candidate format or merge rule changes
DEDUPE_SAME_NAME_KM = 5.0
DEDUPE_ANY_NAME_KM = 1.0
SEARCH_MAX_LENGTH = 200
REVERSE_CACHE_DECIMALS = 3  # 0.001 degrees, about 100 m
TRANSIENT_FAILURE_CACHE_SECONDS = 600  # do not hammer the service while it is failing

# Nominatim requires an identifying User-Agent; the contact address goes only there.
NOMINATIM_USER_AGENT = (
    f"{APP_NAME}/{APP_VERSION} ({CONTACT_EMAIL})" if CONTACT_EMAIL else f"{APP_NAME}/{APP_VERSION}"
)
# Photon (komoot): suggestions while typing (Decision 20). Nominatim's policy forbids autocomplete.
# An empty PHOTON_BASE_URL in .env switches suggestions off.
PHOTON_BASE_URL = os.getenv("PHOTON_BASE_URL", "https://photon.komoot.io").strip().rstrip("/")
PHOTON_ENABLED = bool(PHOTON_BASE_URL)
PHOTON_MIN_INTERVAL_SECONDS = 0.2  # fair use on the public server
PHOTON_PAUSE_AFTER_FAILURE_SECONDS = 60
SUGGEST_MIN_CHARS = 3
SUGGEST_FETCH_LIMIT = 10
SUGGEST_CACHE_TTL_SECONDS = 30 * 24 * 3600
# Turkey's bounding box (west, south, east, north); the front end opens on the same box.
TURKEY_BBOX = (25.6, 35.8, 44.9, 42.2)

# Every other service gets an app-specific User-Agent without the e-mail address.
DEFAULT_USER_AGENT = f"{APP_NAME}/{APP_VERSION}"

# Open-Meteo
OPEN_METEO_SATELLITE_URL = "https://satellite-api.open-meteo.com/v1/archive"
OPEN_METEO_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
OPEN_METEO_ELEVATION_URL = "https://api.open-meteo.com/v1/elevation"
SOLAR_TIMEZONE = "Europe/Istanbul"
# Turkey has stayed on UTC+3 all year since 2016; Open-Meteo's utc_offset_seconds is checked against this.
SOLAR_UTC_OFFSET_SECONDS = 3 * 3600
ERA5_MODEL = "era5"
# Decision 1 (measured in M0): SARAH3 was 94.27 % complete, below the 95 % rule, so MSG is the main source.
SOLAR_SATELLITE_MODEL = "eumetsat_lsa_saf_msg"
SOLAR_MIN_COMPLETENESS_PCT = 95.0
SOLAR_CACHE_TTL_SECONDS = 24 * 3600
SOLAR_COORD_DECIMALS = 2  # 0.01 deg, about 1 km; the MSG pixel is about 5 km
# ERA5 grid point for temperature and wind only (user decision, 11 Nov 2026). Open-Meteo picks a land
# cell whose elevation suits the point and may skip the nearest one; the nearest is at most 0.125 deg
# away per axis, a neighbour of it at most 0.375 deg. Measured at 400 random points in Turkey
# (scripts/measure_era5_grid.py): 99th percentile 0.18 deg, maximum 0.24 deg; 0.7 % beyond 0.2 deg.
# Beyond 0.2 deg the ERA5 answer gives temperature and wind but never fills irradiance (v1 rule kept).
ERA5_TEMP_WIND_MAX_OFFSET_DEG = 0.375

# Copernicus DEM (GLO-30 primary, GLO-90 only for the tiles missing from GLO-30)
DEM_GLO30_BASE_URL = "https://copernicus-dem-30m.s3.amazonaws.com"
DEM_GLO90_BASE_URL = "https://copernicus-dem-90m.s3.amazonaws.com"
# Terrain windows snap to a 0.01 deg grid with a margin that always holds the 100 m disc and
# Horn's 3x3 neighbourhood (0.003 deg is about 270-330 m in Turkey).
DEM_WINDOW_CELL_DEG = 0.01
DEM_WINDOW_MARGIN_DEG = 0.003

# v2 · Terrain horizon (V2-1). Method and the measurements behind the chosen values:
# docs/V2_PLAN.md 5.2 and docs/V2_HORIZON_BENCHMARK.md.
HORIZON_RADIUS_KM = 40.0  # how far terrain is searched (20 km missed Ağrı Dağı from Doğubayazıt)
HORIZON_NEAR_RADIUS_KM = 5.0  # GLO-30 first inside, GLO-90 first beyond
HORIZON_NEAR_EXCLUSION_M = 100.0  # DSM trees and roofs right next to the point are not terrain horizon
HORIZON_OBSERVER_HEIGHT_M = 1.5  # above the DEM surface, about the middle of a ground-mounted module
HORIZON_REFRACTION_K = 0.13  # standard terrestrial refraction coefficient; drop = d^2 (1 - k) / 2R
EARTH_RADIUS_M = 6_371_000.0  # mean Earth radius
HORIZON_BIN_DEG = 1.0  # azimuth step of the profile
HORIZON_COAST_BAND_M = 1_600.0  # Natural Earth 1:10m coast vs GLO-30: 99th percentile 1,530 m at 12 coastal sites
# Highest terrain the search can reach (Ağrı Dağı, 5,137 m). A missing pixel can only lower the
# horizon where even terrain this high there would stay below the computed angle.
HORIZON_MAX_TERRAIN_M = 5_200.0
HORIZON_CELL_DEG = {"glo30": 0.05, "glo90": 0.1}  # cache cells: whole multiples of both pixel sizes
HORIZON_COORD_DECIMALS = 4  # about 10 m; the profile is computed at the rounded point
HORIZON_TILE_MARGIN_KM = 60.0  # dem_tiles_tr.json lists every tile this close to Turkey (> radius)
HORIZON_CACHE_VERSION = "h1"  # bump when the method or a parameter changes
HORIZON_SUN_STEP_MINUTES = 10  # sampling of the 12-month blocked-daylight share
HORIZON_PATH_STEP_MINUTES = 1  # sampling of the solstice days (sunrise and first-visible times)

# v2 · PV production (V2-2). Formulas, sources and the measurements behind the values:
# docs/V2_PV_METHOD.md. Everything is per 1 kWp of DC nameplate (kWh/kWp).
PV_CAPACITY_KWP = 1.0
# South-facing fixed rack. 30 deg is close to the annual-energy optimum at Turkish latitudes
# (36-42 N; Jacobson & Jadhav 2018 give about 29-33 deg). The sweep in docs/V2_PV_METHOD.md puts the
# best tilt at 30-35 deg at all test points, 30 deg within 0.4 % of it and 25-35 deg within 1.4 %.
# V2-6 may pick lower tilts for row spacing.
PV_FIXED_TILT_DEG = 30.0
PV_FIXED_AZIMUTH_DEG = 180.0
# DC power model (user decision after Part 3, 11 Nov 2026): Huld et al. (2011), the model PVGIS uses,
# from pvlib (pvarray.huld); PVWatts stays as a named alternative. docs/V2_PV_METHOD.md section 7.
PV_DC_MODELS = ("huld", "pvwatts")
PV_DC_MODEL = "huld"
# Huld coefficients: crystalline silicon, the "CSi Current" set of PVGIS's documentation (pvlib k_version
# "pvgis5"). That PVGIS 5.3 uses it for pvtechchoice=crystSi (its default) is inferred from the names; the
# PVGIS pages do not say so (docs/V2_VALIDATION.md section 3.3 has the measurement). Fitted at JRC ESTI on modules
# of about 2010; the "2025" set (crystSi2025, pvlib "pvgis6", Chatzipanagi et al. 2025) loses less in
# low light, so this choice may be a little pessimistic for modern modules.
PV_HULD_CELL_TYPE = "csi"
PV_HULD_K_VERSION = "pvgis5"
PV_GAMMA_PDC = -0.0037  # 1/degC, PVWatts alternative only; "Standard" crystalline module, 19 % (NREL SAM help, PVWatts v5-v8)
PV_DC_AC_RATIO = 1.2  # NREL: default 1.10, typical 1.10-1.25, large plants up to 1.50; ground plants sit high
PV_INVERTER_EFF_NOM = 0.96  # PVWatts default nominal inverter efficiency
# PVWatts loss categories in %, combined as 1 - prod(1 - l_i). PVWatts defaults (Dobos 2014; pvlib
# pvwatts_losses), except shading = 0: terrain horizon is modelled explicitly (V2-1) and row-to-row
# shading belongs to the layout (V2-6). Total 11.42 %.
PV_LOSSES = {
    "soiling": 2.0,
    "shading": 0.0,
    "snow": 0.0,
    "mismatch": 2.0,
    "wiring": 2.0,
    "connections": 0.5,
    "lid": 1.5,
    "nameplate_rating": 1.0,
    "age": 0.0,
    "availability": 3.0,
}
# Temperature: SAPM (King et al. 2004), open rack, glass/polymer back sheet; wind at 10 m (ERA5). Huld
# takes the module (back-surface) temperature T_m of SAPM, PVWatts the cell temperature T_c = T_m + dT E/1000.
PV_TEMPERATURE_MODEL = ("sapm", "open_rack_glass_polymer")
PV_ALBEDO = 0.20  # ground reflectance; pvlib albedo.SURFACE_ALBEDOS["grass"]
PV_TRANSPOSITION = "perez"  # Perez et al. 1990, allsitescomposite1990 coefficients
PV_AOI_MODEL = "physical"  # Fresnel/Snell reflection losses of the glass cover
PV_SUBSTEP_MINUTES = 5  # horizon visibility within each hour
PV_SVF_ZENITH_STEP_DEG = 0.25  # sky grid of the optional sky view factor (azimuth step = horizon step)
PV_CACHE_TTL_SECONDS = 24 * 3600  # follows the solar data
PV_CACHE_VERSION = "p5"  # bump when the method or a parameter changes (p5: Huld DC model); the DC model is in the key too
# The card shows the result with the sky view factor as a second figure where the horizon loss is above
# this (user decision, Part 3). The main figure never includes it (Decision 30).
PV_SVF_SHOW_MIN_HORIZON_LOSS_PCT = 2.0

# PVGIS (JRC), horizon comparison only; never a dependency of a GridLens result
PVGIS_BASE_URL = "https://re.jrc.ec.europa.eu/api/v5_3"
PVGIS_CACHE_TTL_SECONDS = 30 * 24 * 3600
PVGIS_WAIT_SECONDS = 8.0
# userhorizon is sent at 5 deg steps (72 values): with 360 values the JRC web firewall rejected some
# requests (HTTP 403 "Request Rejected", 11 Nov 2026); PVGIS's own horizon has 48 directions.
PVGIS_USERHORIZON_STEP_DEG = 5.0
PVGIS_PAUSE_SECONDS = 2.0  # between validation requests, to stay gentle with the service  # the horizon answer does not wait longer for PVGIS; it is cached for next time

# v2 · Projects, sites and polygons (V2-4a). Method and reasons: docs/V2_GEOMETRY.md, data model:
# docs/V2_DATA_MODEL.md. The database file stays out of the repository (.gitignore); tests use a temporary one.
# GRIDLENS_DB_PATH (optional) points the app at another file; scripts/smoke_frontend.py uses a temporary one.
DB_PATH = Path(os.getenv("GRIDLENS_DB_PATH", "").strip() or DATA_DIR / "gridlens.sqlite3")
DB_BUSY_TIMEOUT_SECONDS = 5.0
MIGRATIONS_DIR = ROOT_DIR / "backend" / "migrations"
# Stored with every site; bump when validation, area or location rules change. g2 (review, 12 Nov 2026): the
# location check runs before the size checks, the boundary shares use the densified boundary, `boundary`
# carries the tolerance. g3 (V2-4b, 13 Nov 2026): the location point is checked after rounding against the
# stored polygon and is always strictly inside it.
GEOMETRY_METHOD_VERSION = "g3"
GEOMETRY_COORD_DECIMALS = 7  # about 1 cm; coordinates are rounded first, so what is stored is what was validated
# RFC 7946: an edge is a straight line in [lon, lat]. A straight line in the AEQD plane is close to a geodesic
# instead; along a 10 km east-west edge at 39 N the two are about 1.6 m apart in the middle. Edges are split
# into pieces of at most this many degrees (about 100 m; gap below 1 mm) before projecting.
GEOMETRY_DENSIFY_DEG = 0.001
# Smallest site: 1 dönüm. Below this a drawing is far more likely an accidental click than a ground-mounted
# plant, and a GLO-30 pixel is already about 740 m² at 39 N, so V2-5's polygon statistics would rest on one
# or two pixels. A GridLens choice, not a regulatory threshold.
SITE_MIN_AREA_M2 = 1_000.0
# Largest site: 100 km² (100,000 dönüm), a sanity bound against a polygon drawn at country zoom; it keeps the
# DEM reads of V2-5 bounded. Also not a regulatory threshold.
SITE_MAX_AREA_M2 = 100_000_000.0
# No vertex may lie farther than this from the site centre: bounds the DEM window of a long thin polygon
# that passes the area check, and keeps the AEQD scale error below 2e-6 ((d/R)^2 / 6 at 20 km).
SITE_MAX_EXTENT_M = 20_000.0
SITE_MAX_VERTICES = 5_000  # hand-drawn sites have tens to hundreds; bounds work per request
# Natural Earth 1:10m is coarse: V2-1 measured its coast against GLO-30 at 12 coastal sites, 99th percentile
# 1,530 m (docs/V2_HORIZON_BENCHMARK.md). A site whose location point is in Turkey may reach this far past
# the drawn boundary (sea or abroad) and is accepted with a warning; farther, it is rejected.
SITE_BOUNDARY_TOLERANCE_M = 1_600.0
NAME_MAX_LENGTH = 120  # project and site names
DESCRIPTION_MAX_LENGTH = 2_000

# v2 · Terrain statistics and suitability score (V2-5). Formulas, thresholds and reasons: docs/V2_SUITABILITY.md.
# None of the thresholds or weights below is an industry standard; each is a named, documented GridLens assumption,
# returned with every answer and changeable here (weights also per request).
SUITABILITY_METHOD_VERSION = "s2"  # s1: before the review, never committed. Bump when a formula, threshold or the sampling changes (also the cache key)
# Default weights (project assumption): energy carries half, slope a third, aspect the rest. Not a standard.
SUITABILITY_DEFAULT_WEIGHTS = {"slope": 0.35, "aspect": 0.15, "energy": 0.50}
SUITABILITY_WEIGHT_SUM_TOLERANCE = 1e-6  # |sum - 1| above this is a 422, never silently renormalised
# Slope component, per DEM pixel, piecewise linear: 100 up to FULL, 0 from ZERO, linear in between.
# FULL 3 deg (5.2 %): GIS site-selection studies for ground-mounted PV commonly keep the ground slope below about
# 5 % (secondary citation only: Int. J. Photoenergy 2017, doi:10.1155/2017/7452715, full text not read; the exact
# value differs per study).
# ZERO 15 deg (27 %): GridLens assumption; above it, earthworks and rack foundations dominate and the 100 m
# DEM slope is a poor guide for the rows. Both are documented as assumptions, not regulation.
SUITABILITY_SLOPE_FULL_DEG = 3.0
SUITABILITY_SLOPE_ZERO_DEG = 15.0
# Aspect component, per pixel: penalty p(d) for the deviation d of the aspect from south, scaled by g(slope).
# p = 0 up to FREE, then linear to 1 at 180 deg. FREE 45 deg is a GridLens assumption, not derived: the noon
# row-spacing formula alone would allow 90 deg (the cross-slope term tan(s) cos(A - 180) stays >= 0 up to east
# and west); the narrower limit is meant to cover the along-row slope of east and west slopes roughly. Pending
# the user's approval (Parça 5 independent review).
# g = 0 below terrain.FLAT_SLOPE_DEG (flat ground: full score, aspect undefined), linear to 1 at SLOPE_FULL.
# 10 deg: on a north slope of 10 deg the row pitch for the winter-solstice noon sun at 39 N (elevation 27.6 deg)
# grows by about 50 % against flat ground (row-spacing formula, see suitability.py). Assumptions.
SUITABILITY_ASPECT_FREE_DEG = 45.0
SUITABILITY_ASPECT_SLOPE_FULL_DEG = 10.0
# Energy component: annual kWh/kWp of the south-facing fixed rack with the terrain horizon (V2-2, Huld), at the
# site's representative point; piecewise linear between ZERO and FULL.
# FULL 1,642.5 = 4.5 kWh/kWp/day x 365: the World Bank/ESMAP (2020) "Global Photovoltaic Power Potential by
# Country" threshold for "excellent conditions" (long-term daily PVOUT above 4.5 kWh/kWp; 3.5-4.5 favourable).
# ZERO 1,000 (2.7 kWh/kWp/day): GridLens assumption just below the lowest GridLens result measured in Turkey
# (İkizdere 1,020 kWh/kWp, Huld, docs/V2_PROGRESS.md), so the whole Turkish range stays distinguishable.
# Caveat: ESMAP's PVOUT is long-term (Solargis); GridLens uses the last 12 months.
SUITABILITY_ENERGY_ZERO_KWH_KWP = 1_000.0
SUITABILITY_ENERGY_FULL_KWH_KWP = 1_642.5
# Representative points for the energy component: 1 = the site's location point (measured on a large rugged
# site, Parça 5; docs/V2_PROGRESS.md and docs/V2_SUITABILITY.md give the numbers behind this choice).
SUITABILITY_ENERGY_POINTS = 1
# Slope distribution classes (deg): shares of the pixels in [0, 2), [2, 5), [5, 10), [10, 15), [15, inf).
SUITABILITY_SLOPE_CLASSES_DEG = (2.0, 5.0, 10.0, 15.0)
# Confidence (separate from the score; the lowest level any rule gives wins, every lowering has a reason):
# - sample count: fewer valid pixels than LOW -> low, than MEDIUM -> medium. A 100 m disc holds about 40
#   GLO-30 pixels (V1), the smallest site (1,000 m²) one or two.
SUITABILITY_CONF_PIXELS_LOW = 10
SUITABILITY_CONF_PIXELS_MEDIUM = 30
# - missing DEM pixels: any -> medium, more than this share -> low. GLO-90 fallback (Decision 3) -> low.
SUITABILITY_CONF_MISSING_DEM_LOW_PCT = 5.0
# - weather: usable daylight hours below this -> low (same threshold as the production card's warning);
#   ERA5-filled share of GHI above ERA5_MEDIUM -> medium; any month without data -> low.
SUITABILITY_CONF_COVERAGE_LOW_PCT = 95.0
SUITABILITY_CONF_ERA5_SHARE_MEDIUM_PCT = 5.0
# - heterogeneity: p90 minus median slope above this (deg) -> medium: one point and one mean describe the site
#   less well.
SUITABILITY_CONF_HETEROGENEITY_MEDIUM_DEG = 5.0

# Map layers
TERRARIUM_TILE_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
EOX_CAPABILITIES_URL = "https://tiles.maps.eox.at/wmts/1.0.0/WMTSCapabilities.xml"
EOX_TILE_URL = "https://tiles.maps.eox.at/wmts/1.0.0/{layer}/default/GoogleMapsCompatible/{z}/{y}/{x}.jpg"
EOX_LAYER = "s2cloudless-2025_3857"
EOX_YEAR = "2025"
EOX_MAXZOOM = 14
EOX_ATTRIBUTION = (
    'EOxCloudless <a href="https://cloudless.eox.at" target="_blank" rel="noopener">https://cloudless.eox.at</a> by '
    '<a href="https://eox.at" target="_blank" rel="noopener">EOX IT Services GmbH</a> '
    f"(Contains modified Copernicus Sentinel data {EOX_YEAR})"
)

# Esri World Imagery (ArcGIS Location Platform). The only service with a key: an approved
# exception to the "no keys" rule. The key never leaves the server: the browser loads tiles
# from /api/tiles/esri/... and the key is masked in every log line.
ESRI_API_KEY = os.getenv("ESRI_API_KEY", "").strip()
ESRI_IMAGERY_SERVICE_URL = "https://ibasemaps-api.arcgis.com/arcgis/rest/services/World_Imagery/MapServer"
ESRI_IMAGERY_MAXZOOM = 19
# Data attribution from the service's copyrightText; check_sources.py compares it with the live value.
ESRI_IMAGERY_COPYRIGHT = (
    "Source: Esri, Vantor, GeoEye, Earthstar Geographics, CNES/Airbus DS, USDA, USGS, AeroGRID, IGN, "
    "and the GIS User Community"
)
ESRI_ATTRIBUTION = (
    'Powered by <a href="https://www.esri.com" target="_blank" rel="noopener">Esri</a> · ' + ESRI_IMAGERY_COPYRIGHT
)

# Capture date of the imagery at a point (Decision 21): Esri's keyless World Imagery Metadata service.
# Its address changes with every Wayback release, so the newest one is read from the Wayback config.
ESRI_WAYBACK_CONFIG_URL = "https://s3-us-west-2.amazonaws.com/config.maptiles.arcgis.com/waybackconfig.json"
ESRI_WAYBACK_CACHE_TTL_SECONDS = 24 * 3600
IMAGERY_DATE_CACHE_TTL_SECONDS = 30 * 24 * 3600

# Values that must never appear in logs, error messages or API responses.
SECRET_VALUES = [value for value in (ESRI_API_KEY,) if value]
OSM_TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"

# Natural Earth, pinned to one commit for reproducible boundary files
NATURAL_EARTH_COMMIT = "ca96624a56bd078437bca8184e78163e5039ad19"
NATURAL_EARTH_RAW_URL = (
    "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/" + NATURAL_EARTH_COMMIT + "/geojson/{name}"
)

# Front-end libraries pinned on jsDelivr
MAPLIBRE_VERSION = "6.15.0"
CHARTJS_VERSION = "4.6.1"

# Network rules: timeout on every call, at most 3 attempts on 429 and 5xx
HTTP_TIMEOUT_SECONDS = 20.0
HTTP_CONNECT_TIMEOUT_SECONDS = 10.0
HTTP_MAX_ATTEMPTS = 3
HTTP_BACKOFF_BASE_SECONDS = 1.0

# GDAL reads the DEM over HTTP itself (not through httpx), so it gets the same rules here.
GDAL_ENV = {
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
    "GDAL_HTTP_TIMEOUT": str(int(HTTP_TIMEOUT_SECONDS)),
    "GDAL_HTTP_CONNECTTIMEOUT": str(int(HTTP_CONNECT_TIMEOUT_SECONDS)),
    "GDAL_HTTP_MAX_RETRY": str(HTTP_MAX_ATTEMPTS - 1),
    "GDAL_HTTP_RETRY_DELAY": str(int(HTTP_BACKOFF_BASE_SECONDS)),
}
for _key, _value in GDAL_ENV.items():
    os.environ.setdefault(_key, _value)
