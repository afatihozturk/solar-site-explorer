"""Projects and sites API (V2-4a): request bodies, checks and answers. Geometry in backend/geometry.py,
persistence in backend/store.py. Every error uses V1's shape {"error_code", "message"}."""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator

from backend import config, geometry, store
from backend.errors import ApiError

MSG_PROJECT_NOT_FOUND = "Proje bulunamadı."
MSG_SITE_NOT_FOUND = "Saha bulunamadı."
MSG_NAME_EMPTY = {"project": "Proje adı boş olamaz.", "site": "Saha adı boş olamaz."}
MSG_NAME_TOO_LONG = {
    "project": "Proje adı en fazla {max} karakter olabilir.",
    "site": "Saha adı en fazla {max} karakter olabilir.",
}
MSG_NAME_CONTROL = "Ad, satır sonu ya da görünmeyen denetim karakteri içeremez."
MSG_NAME_INVALID_CHARACTER = "Ad geçersiz bir karakter içeriyor."
MSG_DESCRIPTION_TOO_LONG = "Açıklama en fazla {max} karakter olabilir."
MSG_DESCRIPTION_CONTROL = "Açıklama görünmeyen denetim karakteri içeremez."
MSG_DESCRIPTION_INVALID_CHARACTER = "Açıklama geçersiz bir karakter içeriyor."

# Control characters C0, DEL and C1 (U+0085 NEL among them) and Unicode's line and paragraph separators
# (U+2028, U+2029): both break a name into lines. A description keeps "\n" as its only line break.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_CONTROL_EXCEPT_NEWLINE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u2028\u2029]")
# A lone UTF-16 surrogate: JSON can carry "\ud800", UTF-8 (the database, the answer) cannot.
_SURROGATE = re.compile(r"[\ud800-\udfff]")


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a misspelt field is an error, not silently ignored


class ProjectCreate(_Body):
    name: str
    description: str = ""


class ProjectUpdate(_Body):
    name: str | None = None
    description: str | None = None


class SiteCreate(_Body):
    name: str
    geometry: Any  # checked by geometry.analyse, so a bad shape gets a specific message


class SiteUpdate(_Body):
    name: str | None = None
    geometry: Any = None


class GeometryCheck(_Body):
    geometry: Any


class SuitabilityRequest(_Body):
    """V2-5: an unsaved site (geometry) or a point (lat, lon); weights optional, checked by suitability."""

    geometry: Any = None
    lat: float | None = None
    lon: float | None = None
    weights: Any = None

    @field_validator("lat", "lon", mode="before")
    @classmethod
    def _no_bool(cls, value):
        if isinstance(value, bool):  # JSON true/false would otherwise become 1.0/0.0
            raise ValueError("a coordinate is a number")
        return value


class SiteSuitabilityRequest(_Body):
    weights: Any = None


def _name(value: str | None, kind: str) -> str:
    text = (value or "").strip()
    if not text:
        raise ApiError("invalid_name", MSG_NAME_EMPTY[kind])
    if len(text) > config.NAME_MAX_LENGTH:
        raise ApiError("invalid_name", MSG_NAME_TOO_LONG[kind].format(max=config.NAME_MAX_LENGTH))
    if _SURROGATE.search(text):
        raise ApiError("invalid_name", MSG_NAME_INVALID_CHARACTER)
    if _CONTROL.search(text):
        raise ApiError("invalid_name", MSG_NAME_CONTROL)
    return text


def _description(value: str | None) -> str:
    text = (value or "").strip()
    if len(text) > config.DESCRIPTION_MAX_LENGTH:
        raise ApiError(
            "invalid_description",
            MSG_DESCRIPTION_TOO_LONG.format(max=geometry.tr_number(config.DESCRIPTION_MAX_LENGTH)),
        )
    if _SURROGATE.search(text):
        raise ApiError("invalid_description", MSG_DESCRIPTION_INVALID_CHARACTER)
    if _CONTROL_EXCEPT_NEWLINE.search(text):
        raise ApiError("invalid_description", MSG_DESCRIPTION_CONTROL)
    return text


def _project_or_404(project: dict | None) -> dict:
    if project is None:
        raise ApiError("project_not_found", MSG_PROJECT_NOT_FOUND, 404)
    return project


def _site_or_404(site: dict | None) -> dict:
    if site is None:
        raise ApiError("site_not_found", MSG_SITE_NOT_FOUND, 404)
    return site


def site_columns(site: geometry.SiteGeometry) -> dict:
    """store.GEOMETRY_COLUMNS from a validated geometry."""
    return {
        "geometry_geojson": json.dumps(site.geojson, separators=(",", ":")),
        "geometry_hash": site.hash,
        "geometry_method": config.GEOMETRY_METHOD_VERSION,
        "area_m2": site.area_m2,
        "perimeter_m": site.perimeter_m,
        "centroid_lat": site.center[0],
        "centroid_lon": site.center[1],
        "location_lat": site.location[0],
        "location_lon": site.location[1],
        "location_kind": site.location_kind,
        "boundary_json": json.dumps(site.boundary, separators=(",", ":")),
        "warnings_json": json.dumps(site.warnings, ensure_ascii=False, separators=(",", ":")),
    }


def site_answer(site: dict) -> dict:
    """A stored site as the API returns it: the same geometry fields as /api/geometry/validate."""
    coordinates = site["geometry"]["coordinates"]
    xs = [x for ring in coordinates for x, _ in ring]
    ys = [y for ring in coordinates for _, y in ring]
    return {
        "id": site["id"],
        "project_id": site["project_id"],
        "name": site["name"],
        "geometry": site["geometry"],
        "area_m2": round(site["area_m2"], 1),
        "area_donum": round(site["area_m2"] / 1000.0, 4),
        "perimeter_m": round(site["perimeter_m"], 1),
        "centroid": site["centroid"],
        "location": site["location"],
        "bbox": [min(xs), min(ys), max(xs), max(ys)],
        "vertex_count": sum(len(ring) - 1 for ring in coordinates),
        "hole_count": len(coordinates) - 1,
        "boundary": site["boundary"],
        "warnings": site["warnings"],
        "geometry_method": site["geometry_method"],
        "created_at": site["created_at"],
        "updated_at": site["updated_at"],
    }


# --- Projects -------------------------------------------------------------------------------------------


def create_project(body: ProjectCreate) -> dict:
    return store.create_project(_name(body.name, "project"), _description(body.description))


def list_projects() -> dict:
    return {"projects": store.list_projects()}


def get_project(project_id: int) -> dict:
    found = store.get_project_with_sites(project_id)  # one read: site_count and sites always agree
    if found is None:
        raise ApiError("project_not_found", MSG_PROJECT_NOT_FOUND, 404)
    project, sites = found
    return {**project, "sites": [site_answer(site) for site in sites]}


def update_project(project_id: int, body: ProjectUpdate) -> dict:
    _project_or_404(store.get_project(project_id))
    fields = {}
    if "name" in body.model_fields_set:
        fields["name"] = _name(body.name, "project")
    if "description" in body.model_fields_set:
        fields["description"] = _description(body.description)
    return _project_or_404(store.update_project(project_id, fields))


def delete_project(project_id: int) -> None:
    if not store.delete_project(project_id):
        raise ApiError("project_not_found", MSG_PROJECT_NOT_FOUND, 404)


# --- Sites ----------------------------------------------------------------------------------------------


def create_site(project_id: int, body: SiteCreate) -> dict:
    _project_or_404(store.get_project(project_id))  # a missing project answers 404 before any field check
    name = _name(body.name, "site")
    analysed = geometry.analyse(body.geometry)
    site = store.create_site(project_id, name, site_columns(analysed))
    return site_answer(_project_or_404(site))


def list_sites(project_id: int) -> dict:
    sites = store.list_sites(project_id)
    if sites is None:
        raise ApiError("project_not_found", MSG_PROJECT_NOT_FOUND, 404)
    return {"sites": [site_answer(site) for site in sites]}


def get_site(site_id: int) -> dict:
    return site_answer(_site_or_404(store.get_site(site_id)))


def update_site(site_id: int, body: SiteUpdate) -> dict:
    _site_or_404(store.get_site(site_id))
    name = _name(body.name, "site") if "name" in body.model_fields_set else None
    columns = None
    if "geometry" in body.model_fields_set:
        columns = site_columns(geometry.analyse(body.geometry))
    return site_answer(_site_or_404(store.update_site(site_id, name=name, columns=columns)))


def delete_site(site_id: int) -> None:
    if not store.delete_site(site_id):
        raise ApiError("site_not_found", MSG_SITE_NOT_FOUND, 404)


def suitability_for(body: SuitabilityRequest) -> dict:
    """POST /api/suitability: exactly one of geometry or lat and lon."""
    from backend import suitability

    has_point = body.lat is not None or body.lon is not None
    if (body.geometry is None) == (not has_point) or (has_point and (body.lat is None or body.lon is None)):
        raise ApiError("invalid_request", suitability.MSG_BODY, 422)
    if body.geometry is not None:
        return suitability.evaluate(geometry=body.geometry, weights=body.weights)
    return suitability.evaluate(lat=body.lat, lon=body.lon, weights=body.weights)


def validate_geometry(body: GeometryCheck) -> dict:
    return {"valid": True, **geometry.analyse(body.geometry).summary()}
