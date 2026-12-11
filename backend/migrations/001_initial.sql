-- 001 · Initial schema (V2-4a): projects, sites, their parameters and the metadata of their results.
-- docs/V2_DATA_MODEL.md describes every column. Steps are applied in order, each in its own transaction,
-- and are never edited once released: a change is a new numbered file. No step deletes data.

CREATE TABLE project (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,  -- AUTOINCREMENT: a deleted id is never handed out again
    name        TEXT NOT NULL CHECK (length(name) >= 1),  -- the length limit is checked in code (config)
    description TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,  -- ISO 8601 UTC, e.g. 2026-11-12T09:30:00Z
    updated_at  TEXT NOT NULL   -- also moves when one of its sites is added, changed or deleted
);

CREATE TABLE site (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id           INTEGER NOT NULL REFERENCES project (id) ON DELETE CASCADE,
    name                 TEXT NOT NULL CHECK (length(name) >= 1),
    geometry_geojson     TEXT NOT NULL,  -- normalised RFC 7946 Polygon, [lon, lat], exactly as validated
    geometry_hash        TEXT NOT NULL,  -- sha256 of the normalised GeoJSON; results record the one they used
    geometry_method      TEXT NOT NULL,  -- config.GEOMETRY_METHOD_VERSION when the metrics were computed
    area_m2              REAL NOT NULL CHECK (area_m2 > 0),  -- canonical area, site-centred AEQD
    perimeter_m          REAL NOT NULL CHECK (perimeter_m > 0),  -- outer ring
    centroid_lat         REAL NOT NULL,  -- area centroid = centre of the site's AEQD projection
    centroid_lon         REAL NOT NULL,
    location_lat         REAL NOT NULL,  -- point for point-based data (V1 Turkey check, weather, horizon)
    location_lon         REAL NOT NULL,
    location_kind        TEXT NOT NULL CHECK (location_kind IN ('centroid', 'point_on_surface')),
    boundary_json        TEXT NOT NULL DEFAULT '{}',  -- share inside Turkey, area outside (sea, abroad)
    warnings_json        TEXT NOT NULL DEFAULT '[]',  -- geometry warnings, [{"code", "message"}]
    analysis_params_json TEXT NOT NULL DEFAULT '{}',  -- analysis settings (keys defined in V2-5)
    panel_params_json    TEXT NOT NULL DEFAULT '{}',  -- panel and layout settings (keys defined in V2-6)
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

CREATE INDEX site_by_project ON site (project_id);

-- Metadata of a computed result (terrain statistics, suitability, layout, production; V2-5 to V2-7).
-- Large outputs stay in the file cache; this row records what they were computed from, so a result is
-- current only while the site's geometry_hash and the parameters' hash still match.
CREATE TABLE site_result (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    site_id        INTEGER NOT NULL REFERENCES site (id) ON DELETE CASCADE,
    kind           TEXT NOT NULL,  -- checked in code (store.RESULT_KINDS), so a new kind needs no table rebuild
    method_version TEXT NOT NULL,  -- e.g. the PV cache version
    geometry_hash  TEXT NOT NULL,
    params_hash    TEXT NOT NULL,
    period_start   TEXT,           -- meteorological period, when the result has one (YYYY-MM-DD)
    period_end     TEXT,
    summary_json   TEXT NOT NULL DEFAULT '{}',  -- a few headline values
    created_at     TEXT NOT NULL
);

CREATE INDEX site_result_by_site ON site_result (site_id, kind);
