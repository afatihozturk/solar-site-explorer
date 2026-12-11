"""SQLite persistence for projects and sites (V2-4a). Python's own sqlite3, no ORM, no migration tool.

Schema version: the `schema_version` table and numbered SQL steps in backend/migrations (001_initial.sql,
002_...). Missing steps are applied in order when the app starts and on the first connection of a process,
each step in its own transaction together with its schema_version row, so a step is either fully applied
or not at all. Steps never delete data. A database at a newer version than the code knows is left untouched.
Data model: docs/V2_DATA_MODEL.md.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from backend import config
from backend.errors import ApiError

log = logging.getLogger("gridlens.store")

RESULT_KINDS = ("terrain", "suitability", "layout", "production")  # V2-5 to V2-7
PARAM_KINDS = ("analysis", "panel")
MSG_UNAVAILABLE = "Proje kayıtları şu an açılamıyor. Birkaç dakika sonra tekrar deneyin."

_STEP_FILE = re.compile(r"^(\d{3})_([a-z0-9_]+)\.sql$")

_path: Path = config.DB_PATH
_migrations_dir: Path = config.MIGRATIONS_DIR
_clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)  # noqa: E731
_ready: set[tuple[Path, Path]] = set()  # (database, migrations) already brought up to date in this process
_lock = threading.Lock()


class SchemaError(RuntimeError):
    """The database cannot be used by this code (newer schema, broken numbering)."""


def configure(path: Path | None = None, migrations_dir: Path | None = None, clock=None) -> None:
    """Point the store somewhere else (tests use a temporary file) or swap the clock."""
    global _path, _migrations_dir, _clock
    _path = Path(path) if path else config.DB_PATH
    _migrations_dir = Path(migrations_dir) if migrations_dir else config.MIGRATIONS_DIR
    _clock = clock or (lambda: datetime.now(timezone.utc))


def database_path() -> Path:
    return _path


def now() -> str:
    return _clock().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- Schema version -------------------------------------------------------------------------------------


def steps(directory: Path | None = None) -> list[tuple[int, str, str]]:
    """(version, name, sql) of every numbered step, in order. The numbers must run 1, 2, 3 ... without gaps."""
    directory = directory or _migrations_dir
    found = []
    for path in sorted(directory.glob("*.sql")):
        match = _STEP_FILE.match(path.name)
        if not match:
            raise SchemaError(f"unexpected file in {directory}: {path.name}")
        found.append((int(match.group(1)), match.group(2), path.read_text(encoding="utf-8")))
    numbers = [version for version, _, _ in found]
    if numbers != list(range(1, len(found) + 1)):
        raise SchemaError(f"migration steps must be numbered 1..n without gaps, found {numbers}")
    return found


def _open(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    # autocommit=True: no implicit transactions; every write below opens its own BEGIN ... COMMIT.
    conn = sqlite3.connect(path, timeout=config.DB_BUSY_TIMEOUT_SECONDS, autocommit=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")  # per connection in SQLite; ON DELETE CASCADE needs it
    return conn


def current_version(conn: sqlite3.Connection) -> int:
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'").fetchone()
    if not exists:
        return 0
    return int(conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_version").fetchone()[0])


def migrate(path: Path | None = None, directory: Path | None = None) -> int:
    """Apply the missing steps in order; return the schema version. Raises SchemaError or sqlite3.Error."""
    path = Path(path) if path else _path
    numbered = steps(directory)
    latest = numbered[-1][0] if numbered else 0
    conn = _open(path)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_version ("
            "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )
        version = current_version(conn)
        if version > latest:
            raise SchemaError(f"database {path.name} is at schema version {version}, this code knows {latest}")
        for number, name, sql in numbered:
            if number <= version:
                continue
            conn.execute("BEGIN IMMEDIATE")  # takes the write lock: a second process waits, then re-reads
            try:
                # Another process may have moved the database on while this one waited, possibly past
                # the steps this code knows: the version read under the lock is the one that counts.
                version = current_version(conn)
                if version > latest:
                    raise SchemaError(
                        f"database {path.name} is at schema version {version}, this code knows {latest}"
                    )
                if version >= number:
                    conn.execute("ROLLBACK")
                    continue
                conn.executescript(sql)  # with autocommit=True it runs inside the transaction above
                conn.execute(
                    "INSERT INTO schema_version (version, name, applied_at) VALUES (?, ?, ?)", (number, name, now())
                )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            log.info("database %s: applied schema step %03d_%s", path.name, number, name)
            version = number
        return version
    finally:
        conn.close()


def startup() -> None:
    """At app start: bring the database up to date. A failure is logged and V1 keeps working; project
    endpoints then answer store_unavailable."""
    try:
        _ensure_ready()
    except ApiError:
        pass


def _ensure_ready() -> None:
    key = (_path, _migrations_dir)
    if key in _ready:
        return
    with _lock:
        if key in _ready:
            return
        try:
            migrate(_path, _migrations_dir)
        except (SchemaError, sqlite3.Error, OSError) as exc:
            log.error("database %s unusable: %s", _path, exc)
            raise ApiError("store_unavailable", MSG_UNAVAILABLE, 503) from None
        _ready.add(key)


@contextmanager
def _transaction(write: bool) -> Iterator[sqlite3.Connection]:
    _ensure_ready()
    try:
        conn = _open(_path)
    except (sqlite3.Error, OSError) as exc:
        log.error("database %s cannot be opened: %s", _path, exc)
        raise ApiError("store_unavailable", MSG_UNAVAILABLE, 503) from None
    try:
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield conn
        conn.execute("COMMIT")
    except sqlite3.Error as exc:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        log.error("database %s error: %s", _path, exc)
        raise ApiError("store_unavailable", MSG_UNAVAILABLE, 503) from None
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


# --- Rows -----------------------------------------------------------------------------------------------


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def params_hash(params: dict) -> str:
    return hashlib.sha256(_json(params).encode("utf-8")).hexdigest()


def _project(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "description": row["description"],
        "site_count": row["site_count"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _site(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "project_id": row["project_id"],
        "name": row["name"],
        "geometry": json.loads(row["geometry_geojson"]),
        "geometry_hash": row["geometry_hash"],
        "geometry_method": row["geometry_method"],
        "area_m2": row["area_m2"],
        "perimeter_m": row["perimeter_m"],
        "centroid": {"lat": row["centroid_lat"], "lon": row["centroid_lon"]},
        "location": {"lat": row["location_lat"], "lon": row["location_lon"], "kind": row["location_kind"]},
        "boundary": json.loads(row["boundary_json"]),
        "warnings": json.loads(row["warnings_json"]),
        "analysis_params": json.loads(row["analysis_params_json"]),
        "panel_params": json.loads(row["panel_params_json"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


_PROJECT_SELECT = (
    "SELECT p.*, (SELECT COUNT(*) FROM site s WHERE s.project_id = p.id) AS site_count FROM project p"
)
# Columns a site's geometry fills (geometry.SiteGeometry via projects.site_columns).
GEOMETRY_COLUMNS = (
    "geometry_geojson", "geometry_hash", "geometry_method", "area_m2", "perimeter_m", "centroid_lat",
    "centroid_lon", "location_lat", "location_lon", "location_kind", "boundary_json", "warnings_json",
)


# --- Projects -------------------------------------------------------------------------------------------


def create_project(name: str, description: str) -> dict:
    stamp = now()
    with _transaction(write=True) as conn:
        cursor = conn.execute(
            "INSERT INTO project (name, description, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (name, description, stamp, stamp),
        )
        row = conn.execute(f"{_PROJECT_SELECT} WHERE p.id = ?", (cursor.lastrowid,)).fetchone()
    return _project(row)


def list_projects() -> list[dict]:
    with _transaction(write=False) as conn:
        rows = conn.execute(f"{_PROJECT_SELECT} ORDER BY p.updated_at DESC, p.id DESC").fetchall()
    return [_project(row) for row in rows]


def get_project(project_id: int) -> dict | None:
    with _transaction(write=False) as conn:
        row = conn.execute(f"{_PROJECT_SELECT} WHERE p.id = ?", (project_id,)).fetchone()
    return _project(row) if row else None


def get_project_with_sites(project_id: int) -> tuple[dict, list[dict]] | None:
    """The project and its sites from one read transaction, so site_count always matches the sites even
    while other requests add or delete sites. None when the project does not exist."""
    with _transaction(write=False) as conn:
        row = conn.execute(f"{_PROJECT_SELECT} WHERE p.id = ?", (project_id,)).fetchone()
        if not row:
            return None
        sites = conn.execute("SELECT * FROM site WHERE project_id = ? ORDER BY id", (project_id,)).fetchall()
    return _project(row), [_site(site) for site in sites]


def update_project(project_id: int, fields: dict) -> dict | None:
    """fields: any of name, description (already validated)."""
    allowed = {key: fields[key] for key in ("name", "description") if key in fields}
    with _transaction(write=True) as conn:
        if not conn.execute("SELECT 1 FROM project WHERE id = ?", (project_id,)).fetchone():
            return None
        if allowed:
            assignments = ", ".join(f"{key} = ?" for key in allowed)
            conn.execute(
                f"UPDATE project SET {assignments}, updated_at = ? WHERE id = ?",
                (*allowed.values(), now(), project_id),
            )
        row = conn.execute(f"{_PROJECT_SELECT} WHERE p.id = ?", (project_id,)).fetchone()
    return _project(row)


def delete_project(project_id: int) -> bool:
    """Deletes the project with its sites and their result rows (ON DELETE CASCADE)."""
    with _transaction(write=True) as conn:
        return conn.execute("DELETE FROM project WHERE id = ?", (project_id,)).rowcount > 0


# --- Sites ----------------------------------------------------------------------------------------------


def _touch_project(conn: sqlite3.Connection, project_id: int, stamp: str) -> None:
    conn.execute("UPDATE project SET updated_at = ? WHERE id = ?", (stamp, project_id))


def create_site(project_id: int, name: str, columns: dict) -> dict | None:
    """None when the project does not exist. columns: GEOMETRY_COLUMNS."""
    stamp = now()
    names = ", ".join(GEOMETRY_COLUMNS)
    marks = ", ".join("?" for _ in GEOMETRY_COLUMNS)
    with _transaction(write=True) as conn:
        if not conn.execute("SELECT 1 FROM project WHERE id = ?", (project_id,)).fetchone():
            return None
        cursor = conn.execute(
            f"INSERT INTO site (project_id, name, {names}, created_at, updated_at) VALUES (?, ?, {marks}, ?, ?)",
            (project_id, name, *(columns[key] for key in GEOMETRY_COLUMNS), stamp, stamp),
        )
        _touch_project(conn, project_id, stamp)
        row = conn.execute("SELECT * FROM site WHERE id = ?", (cursor.lastrowid,)).fetchone()
    return _site(row)


def list_sites(project_id: int) -> list[dict] | None:
    """None when the project does not exist."""
    with _transaction(write=False) as conn:
        if not conn.execute("SELECT 1 FROM project WHERE id = ?", (project_id,)).fetchone():
            return None
        rows = conn.execute("SELECT * FROM site WHERE project_id = ? ORDER BY id", (project_id,)).fetchall()
    return [_site(row) for row in rows]


def get_site(site_id: int) -> dict | None:
    with _transaction(write=False) as conn:
        row = conn.execute("SELECT * FROM site WHERE id = ?", (site_id,)).fetchone()
    return _site(row) if row else None


def update_site(site_id: int, name: str | None = None, columns: dict | None = None) -> dict | None:
    """Rename and/or replace the geometry (columns: GEOMETRY_COLUMNS). None when the site does not exist.
    Result rows are kept; they record the geometry hash they were computed for (list_results)."""
    values: dict = {}
    if name is not None:
        values["name"] = name
    if columns is not None:
        values.update({key: columns[key] for key in GEOMETRY_COLUMNS})
    with _transaction(write=True) as conn:
        row = conn.execute("SELECT project_id FROM site WHERE id = ?", (site_id,)).fetchone()
        if not row:
            return None
        if values:
            stamp = now()
            assignments = ", ".join(f"{key} = ?" for key in values)
            conn.execute(f"UPDATE site SET {assignments}, updated_at = ? WHERE id = ?", (*values.values(), stamp, site_id))
            _touch_project(conn, row["project_id"], stamp)
        row = conn.execute("SELECT * FROM site WHERE id = ?", (site_id,)).fetchone()
    return _site(row)


def delete_site(site_id: int) -> bool:
    with _transaction(write=True) as conn:
        row = conn.execute("SELECT project_id FROM site WHERE id = ?", (site_id,)).fetchone()
        if not row:
            return False
        conn.execute("DELETE FROM site WHERE id = ?", (site_id,))
        _touch_project(conn, row["project_id"], now())
        return True


def set_site_params(site_id: int, kind: str, params: dict) -> dict | None:
    """Store a site's analysis or panel parameters (a JSON object). Their keys and checks come with the
    steps that read them (V2-5, V2-6); this layer only stores. None when the site does not exist."""
    if kind not in PARAM_KINDS:
        raise ValueError(f"unknown parameter kind {kind!r}")
    if not isinstance(params, dict):
        raise ValueError("parameters must be a JSON object")
    text = _json(params)  # raises ValueError on NaN or values JSON cannot hold
    with _transaction(write=True) as conn:
        row = conn.execute("SELECT project_id FROM site WHERE id = ?", (site_id,)).fetchone()
        if not row:
            return None
        stamp = now()
        conn.execute(f"UPDATE site SET {kind}_params_json = ?, updated_at = ? WHERE id = ?", (text, stamp, site_id))
        _touch_project(conn, row["project_id"], stamp)
        row = conn.execute("SELECT * FROM site WHERE id = ?", (site_id,)).fetchone()
    return _site(row)


# --- Result metadata ------------------------------------------------------------------------------------


def add_result(
    site_id: int,
    kind: str,
    method_version: str,
    params: dict,
    summary: dict | None = None,
    period: tuple[str, str] | None = None,
    geometry_hash: str | None = None,
) -> dict | None:
    """Record that a result of `kind` was computed for the site's current geometry with `params`.
    None when the site does not exist. geometry_hash: the hash of the geometry the result was actually
    computed for (read before a long computation); when the site's geometry changed in the meantime the row
    keeps that hash and is therefore not current. Omitted: the site's hash at insert time."""
    if kind not in RESULT_KINDS:
        raise ValueError(f"unknown result kind {kind!r}")
    start, end = period if period else (None, None)
    with _transaction(write=True) as conn:
        site = conn.execute("SELECT geometry_hash FROM site WHERE id = ?", (site_id,)).fetchone()
        if not site:
            return None
        cursor = conn.execute(
            "INSERT INTO site_result (site_id, kind, method_version, geometry_hash, params_hash, period_start, "
            "period_end, summary_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (site_id, kind, method_version, geometry_hash or site["geometry_hash"], params_hash(params), start, end,
             _json(summary or {}), now()),
        )
        row = conn.execute(_RESULT_SELECT + " WHERE r.id = ?", (cursor.lastrowid,)).fetchone()
    return _result(row)


_RESULT_SELECT = (
    "SELECT r.*, (r.geometry_hash = s.geometry_hash) AS geometry_current "
    "FROM site_result r JOIN site s ON s.id = r.site_id"
)


def _result(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "site_id": row["site_id"],
        "kind": row["kind"],
        "method_version": row["method_version"],
        "geometry_hash": row["geometry_hash"],
        "params_hash": row["params_hash"],
        "geometry_current": bool(row["geometry_current"]),
        "period": {"start": row["period_start"], "end": row["period_end"]} if row["period_start"] else None,
        "summary": json.loads(row["summary_json"]),
        "created_at": row["created_at"],
    }


def list_results(site_id: int, kind: str | None = None) -> list[dict]:
    """Newest first. `geometry_current` is false once the site's geometry changed after the result."""
    query = _RESULT_SELECT + " WHERE r.site_id = ?"
    args: tuple = (site_id,)
    if kind is not None:
        query += " AND r.kind = ?"
        args += (kind,)
    with _transaction(write=False) as conn:
        rows = conn.execute(query + " ORDER BY r.id DESC", args).fetchall()
    return [_result(row) for row in rows]
