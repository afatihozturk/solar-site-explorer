"""FastAPI app: /api/* endpoints and the static front end."""

from __future__ import annotations

import logging
import mimetypes
from contextlib import asynccontextmanager
from typing import Annotated

# Module scripts need a JavaScript MIME type; some Windows setups map .js to text/plain.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/css", ".css")

from fastapi import FastAPI, Path, Request  # noqa: E402
from fastapi.exceptions import RequestValidationError  # noqa: E402
from fastapi.responses import JSONResponse, Response  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from starlette.exceptions import HTTPException as StarletteHTTPException  # noqa: E402

from backend import (  # noqa: E402
    basemap, config, geocode, horizon, http_client, imagery, projects, pv, solar, store, suggest, suitability, terrain,
)
from backend.errors import ApiError  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    store.startup()  # v2: brings the project database up to date; a failure never stops V1
    yield


app = FastAPI(title="GridLens Solar Demo", version=config.APP_VERSION, lifespan=lifespan)


@app.exception_handler(ApiError)
async def handle_api_error(_request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=exc.to_dict())


MSG_INVALID_REQUEST = "İstek geçersiz. Girdiğiniz değerleri kontrol edin."


@app.exception_handler(RequestValidationError)
async def handle_validation_error(_request: Request, _exc: RequestValidationError) -> JSONResponse:
    error = ApiError("invalid_request", MSG_INVALID_REQUEST, 422)
    return JSONResponse(status_code=error.status_code, content=error.to_dict())


MSG_INTERNAL = "İstek işlenemedi. Birkaç dakika sonra tekrar deneyin."


@app.middleware("http")
async def answer_unexpected_errors(request: Request, call_next):
    """Last resort: an unforeseen error still answers in the shared format, with nothing internal in it.

    A middleware rather than an Exception handler: Starlette re-raises after such a handler answers, and
    uvicorn would then log the raw traceback, secrets in the message included. Here the error ends here
    and is logged once, redacted. ApiError and HTTP errors never get this far (their handlers sit inside).
    """
    try:
        return await call_next(request)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("gridlens.api").error(
            "unexpected error on %s: %s", request.url.path, http_client.redact(f"{type(exc).__name__}: {exc}")
        )
        error = ApiError("internal_error", MSG_INTERNAL, 500)
        return JSONResponse(status_code=error.status_code, content=error.to_dict())


@app.exception_handler(StarletteHTTPException)
async def handle_http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    if request.url.path.startswith("/api/") and exc.status_code == 404:
        error = ApiError("not_found", "İstenen adres bulunamadı.", 404)
    elif request.url.path.startswith("/api/") and exc.status_code == 400:
        # FastAPI's answer to a request body it could not read (JSON that is not UTF-8, e.g. cp1254 text):
        # the same client error as malformed JSON, not a "try again later". Only v2 routes take a body.
        error = ApiError("invalid_request", MSG_INVALID_REQUEST, 422)
    elif request.url.path.startswith("/api/"):
        error = ApiError("http_error", "İstek işlenemedi. Birkaç dakika sonra tekrar deneyin.", exc.status_code)
    else:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    return JSONResponse(status_code=error.status_code, content=error.to_dict())


@app.get("/api/geocode")
def api_geocode(q: str = "") -> dict:
    return geocode.geocode(q)


@app.get("/api/suggest")
def api_suggest(q: str = "") -> dict:
    return suggest.suggest(q)


@app.get("/api/imagery")
def api_imagery(lat: float, lon: float) -> dict:
    return imagery.imagery(lat, lon)


@app.get("/api/location")
def api_location(lat: float, lon: float) -> dict:
    return geocode.location(lat, lon)


@app.get("/api/terrain")
def api_terrain(lat: float, lon: float) -> dict:
    return terrain.terrain(lat, lon)


@app.get("/api/horizon")
def api_horizon(lat: float, lon: float) -> dict:
    return horizon.horizon(lat, lon)


@app.get("/api/solar")
def api_solar(lat: float, lon: float) -> dict:
    return solar.solar(lat, lon)


@app.get("/api/solar.csv")
def api_solar_csv(lat: float, lon: float, format: str = "standard") -> Response:  # noqa: A002
    body, filename = solar.csv_export(lat, lon, format)
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/pv")
def api_pv(lat: float, lon: float) -> dict:
    return pv.pv(lat, lon)


@app.get("/api/pv.csv")
def api_pv_csv(lat: float, lon: float, format: str = "standard") -> Response:  # noqa: A002
    body, filename = pv.csv_export(lat, lon, format)
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/basemap")
def api_basemap() -> dict:
    return basemap.basemap_info()


@app.get("/api/tiles/esri/{z}/{y}/{x}")
def api_esri_tile(z: int, y: int, x: int) -> Response:
    body, content_type, cache_control = basemap.fetch_esri_tile(z, y, x)
    return Response(content=body, media_type=content_type, headers={"Cache-Control": cache_control or "max-age=86400"})


# v2 · Projects, sites and polygons (V2-4a). docs/V2_DATA_MODEL.md and docs/V2_GEOMETRY.md.
RowId = Annotated[int, Path(ge=1, le=2**63 - 1)]  # SQLite INTEGER range; anything else is invalid_request


@app.post("/api/projects", status_code=201)
def api_create_project(body: projects.ProjectCreate) -> dict:
    return projects.create_project(body)


@app.get("/api/projects")
def api_list_projects() -> dict:
    return projects.list_projects()


@app.get("/api/projects/{project_id}")
def api_get_project(project_id: RowId) -> dict:
    return projects.get_project(project_id)


@app.patch("/api/projects/{project_id}")
def api_update_project(project_id: RowId, body: projects.ProjectUpdate) -> dict:
    return projects.update_project(project_id, body)


@app.delete("/api/projects/{project_id}", status_code=204)
def api_delete_project(project_id: RowId) -> Response:
    projects.delete_project(project_id)
    return Response(status_code=204)


@app.post("/api/projects/{project_id}/sites", status_code=201)
def api_create_site(project_id: RowId, body: projects.SiteCreate) -> dict:
    return projects.create_site(project_id, body)


@app.get("/api/projects/{project_id}/sites")
def api_list_sites(project_id: RowId) -> dict:
    return projects.list_sites(project_id)


@app.get("/api/sites/{site_id}")
def api_get_site(site_id: RowId) -> dict:
    return projects.get_site(site_id)


@app.patch("/api/sites/{site_id}")
def api_update_site(site_id: RowId, body: projects.SiteUpdate) -> dict:
    return projects.update_site(site_id, body)


@app.delete("/api/sites/{site_id}", status_code=204)
def api_delete_site(site_id: RowId) -> Response:
    projects.delete_site(site_id)
    return Response(status_code=204)


@app.post("/api/geometry/validate")
def api_validate_geometry(body: projects.GeometryCheck) -> dict:
    return projects.validate_geometry(body)


# v2 · Terrain statistics and suitability score (V2-5). docs/V2_SUITABILITY.md.
@app.post("/api/suitability")
def api_suitability(body: projects.SuitabilityRequest) -> dict:
    return projects.suitability_for(body)


@app.get("/api/sites/{site_id}/terrain")
def api_site_terrain(site_id: RowId) -> dict:
    return suitability.stored_site_terrain(site_id)


@app.post("/api/sites/{site_id}/suitability")
def api_site_suitability(site_id: RowId, body: projects.SiteSuitabilityRequest | None = None) -> dict:
    return suitability.stored_site_suitability(site_id, body.weights if body else None)


class FrontendFiles(StaticFiles):
    """The front end with "Cache-Control: no-cache": the browser asks every time whether a file changed
    (ETag, an empty 304 answer when it did not), so a plain reload shows an update."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


# API routes go above this line; the static mount must stay last.
app.mount("/", FrontendFiles(directory=config.FRONTEND_DIR, html=True), name="frontend")
