"""Persistence (V2-4a): schema version, numbered steps, data kept across restarts and upgrades."""

import shutil
import sqlite3
import subprocess
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from backend import config, geometry, projects, store
from backend.errors import ApiError
from tests.polygons import HARRAN, rect


@pytest.fixture
def db(tmp_path):
    """A fresh database file in a temporary directory, real migration steps."""
    previous = store.database_path()
    path = tmp_path / "test.sqlite3"
    store.configure(path=path)
    yield path
    store.configure(path=previous)


def restart(path, migrations_dir=None):
    """What a new process sees: nothing cached about the database."""
    store._ready.clear()
    store.configure(path=path, migrations_dir=migrations_dir)


def columns(path, table):
    conn = sqlite3.connect(path)
    try:
        return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
    finally:
        conn.close()


def tables(path):
    conn = sqlite3.connect(path)
    try:
        return sorted(row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'"))
    finally:
        conn.close()


def site_columns(width=400, height=300):
    return projects.site_columns(geometry.analyse(rect(*HARRAN, width, height)))


@pytest.fixture
def steps_dir(tmp_path):
    """A copy of the real steps that a test may extend."""
    directory = tmp_path / "migrations"
    shutil.copytree(config.MIGRATIONS_DIR, directory)
    return directory


# --- Schema version -------------------------------------------------------------------------------------


def test_tests_never_use_the_real_database():
    assert store.database_path() != config.DB_PATH


def test_database_file_lives_under_data_and_is_ignored_by_git():
    assert config.DB_PATH.parent == config.DATA_DIR
    try:
        result = subprocess.run(
            ["git", "check-ignore", "-q", str(config.DB_PATH)], cwd=config.ROOT_DIR, capture_output=True, timeout=10
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pytest.skip("git not available")
    assert result.returncode == 0


def test_steps_are_numbered_from_one_without_gaps():
    numbered = store.steps()
    assert [n for n, _, _ in numbered] == list(range(1, len(numbered) + 1))
    assert numbered[0][1] == "initial"


def test_fresh_database_gets_every_step(db):
    assert store.migrate(db) == len(store.steps())
    assert tables(db) == ["project", "schema_version", "site", "site_result", "sqlite_sequence"]
    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT version, name FROM schema_version ORDER BY version").fetchall()
    conn.close()
    assert rows == [(n, name) for n, name, _ in store.steps()]
    site = columns(db, "site")
    for column in ("geometry_geojson", "geometry_hash", "area_m2", "centroid_lat", "location_lat",
                   "analysis_params_json", "panel_params_json", "boundary_json", "warnings_json"):
        assert column in site
    assert {"kind", "method_version", "geometry_hash", "params_hash", "period_start", "summary_json"} <= set(
        columns(db, "site_result")
    )


def test_migrating_again_changes_nothing(db):
    store.migrate(db)
    project = store.create_project("Ova", "")
    restart(db)
    assert store.migrate(db) == len(store.steps())
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == len(store.steps())
    conn.close()
    assert store.get_project(project["id"]) == project


def test_new_step_upgrades_an_old_database_and_keeps_its_data(db, steps_dir):
    restart(db, steps_dir)
    project = store.create_project("Ova", "ilk sürüm")
    site = store.create_site(project["id"], "Saha 1", site_columns())
    (steps_dir / "002_project_tag.sql").write_text("ALTER TABLE project ADD COLUMN tag TEXT NOT NULL DEFAULT '';\n")
    restart(db, steps_dir)
    assert store.get_site(site["id"]) == site  # the first use applies step 2
    assert store.get_project(project["id"])["name"] == "Ova"
    assert "tag" in columns(db, "project")
    conn = sqlite3.connect(db)
    assert [r[0] for r in conn.execute("SELECT version FROM schema_version ORDER BY version")] == [1, 2]
    conn.close()


def test_a_failing_step_is_rolled_back_whole(db, steps_dir):
    restart(db, steps_dir)
    project = store.create_project("Ova", "")
    (steps_dir / "002_broken.sql").write_text("CREATE TABLE extra (x INTEGER);\nCREATE TABLE broken (;\n")
    with pytest.raises(sqlite3.Error):
        store.migrate(db, steps_dir)
    assert "extra" not in tables(db)  # the first statement of the step did not stay behind
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 1
    conn.close()
    restart(db, steps_dir)
    with pytest.raises(ApiError) as caught:  # the app refuses to use it, in the shared format
        store.get_project(project["id"])
    assert caught.value.status_code == 503 and caught.value.error_code == "store_unavailable"
    (steps_dir / "002_broken.sql").unlink()
    restart(db, steps_dir)
    assert store.get_project(project["id"])["name"] == "Ova"  # nothing was lost


def test_database_newer_than_the_code_is_left_untouched(db):
    store.migrate(db)
    project = store.create_project("Ova", "")
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO schema_version VALUES (99, 'from_a_newer_version', '2027-01-01T00:00:00Z')")
    conn.commit()
    conn.close()
    before = db.read_bytes()
    with pytest.raises(store.SchemaError):
        store.migrate(db)
    restart(db)
    with pytest.raises(ApiError) as caught:
        store.get_project(project["id"])
    assert caught.value.error_code == "store_unavailable"
    assert db.read_bytes() == before


def _another_process_migrates_after_the_first_read(monkeypatch, path, other_steps):
    """Deterministic interleaving of two starts: right after this process reads the version (before it
    takes the write lock), another process brings the same file up to date with its own steps."""
    original = store.current_version
    state = {"first": True}

    def current_version(conn):
        version = original(conn)
        if state["first"]:
            state["first"] = False
            monkeypatch.setattr(store, "current_version", original)
            store.migrate(path, other_steps)
            monkeypatch.setattr(store, "current_version", current_version)
        return version

    monkeypatch.setattr(store, "current_version", current_version)


def test_migrate_reports_the_version_another_process_reached(db, monkeypatch):
    """Review finding: the step was skipped under the lock, but migrate answered the stale 0."""
    _another_process_migrates_after_the_first_read(monkeypatch, db, config.MIGRATIONS_DIR)
    assert store.migrate(db) == len(store.steps())


def test_migrate_refuses_a_database_another_process_took_past_this_code(db, steps_dir, monkeypatch):
    """Review finding: if the other process knew a newer step, this one went on as if the database were
    usable, and would have written to a schema it does not know."""
    (steps_dir / "002_newer.sql").write_text("CREATE TABLE newer (id INTEGER PRIMARY KEY);\n", encoding="utf-8")
    _another_process_migrates_after_the_first_read(monkeypatch, db, steps_dir)
    with pytest.raises(store.SchemaError):
        store.migrate(db)
    conn = sqlite3.connect(db)
    assert [row[0] for row in conn.execute("SELECT version FROM schema_version ORDER BY version")] == [1, 2]
    conn.close()


@pytest.mark.parametrize("names", [["001_initial.sql", "003_skip.sql"], ["001_initial.sql", "2_short.sql"]])
def test_bad_step_numbering_is_refused(tmp_path, names):
    directory = tmp_path / "steps"
    directory.mkdir()
    for name in names:
        (directory / name).write_text("SELECT 1;\n")
    with pytest.raises(store.SchemaError):
        store.steps(directory)


# --- Persistence ----------------------------------------------------------------------------------------


def test_projects_and_sites_survive_a_restart(db):
    project = store.create_project("Şanlıurfa ova sahaları", "Harran çevresi")
    site = store.create_site(project["id"], "Saha 1", site_columns())
    restart(db)
    assert store.get_site(site["id"]) == site
    assert store.get_project(project["id"])["site_count"] == 1
    assert store.list_sites(project["id"]) == [site]
    assert site["geometry"] == geometry.analyse(rect(*HARRAN, 400, 300)).geojson  # stored exactly as validated


def test_deleting_a_project_deletes_its_sites_and_results(db):
    project = store.create_project("Ova", "")
    site = store.create_site(project["id"], "Saha 1", site_columns())
    store.add_result(site["id"], "terrain", "t1", {})
    other = store.create_project("Dağ", "")
    kept = store.create_site(other["id"], "Saha 2", site_columns())
    assert store.delete_project(project["id"]) is True
    assert store.get_site(site["id"]) is None and store.list_results(site["id"]) == []
    assert store.get_site(kept["id"]) == kept
    assert store.delete_project(project["id"]) is False


def test_project_answer_comes_from_one_consistent_read(db, monkeypatch):
    """Review finding: GET /api/projects/{id} read the project and its sites in two transactions, so a site
    deleted in between gave site_count 1 with no sites (and a deleted project a 200 with none). Here another
    writer deletes the sites as soon as any read transaction ends."""
    project = store.create_project("Ova", "")
    store.create_site(project["id"], "Saha 1", site_columns())
    original = store._transaction

    @contextmanager
    def then_another_writer_deletes_the_sites(write):
        with original(write) as conn:
            yield conn
        other = sqlite3.connect(db)
        other.execute("DELETE FROM site")
        other.commit()
        other.close()

    monkeypatch.setattr(store, "_transaction", then_another_writer_deletes_the_sites)
    answer = projects.get_project(project["id"])
    assert answer["site_count"] == len(answer["sites"]) == 1


def test_deleted_ids_are_never_reused(db):
    first = store.create_project("Bir", "")
    store.delete_project(first["id"])
    assert store.create_project("İki", "")["id"] > first["id"]


def test_foreign_keys_are_enforced(db):
    store.migrate(db)
    conn = store._open(db)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO site (project_id, name, geometry_geojson, geometry_hash, geometry_method, area_m2, "
            "perimeter_m, centroid_lat, centroid_lon, location_lat, location_lon, location_kind, created_at, "
            "updated_at) VALUES (999, 'x', '{}', 'h', 'g1', 1, 1, 0, 0, 0, 0, 'centroid', 't', 't')"
        )
    conn.close()


def test_site_changes_move_the_project_timestamp(db):
    clock = {"t": datetime(2026, 11, 12, 9, 0, tzinfo=timezone.utc)}
    store.configure(path=db, clock=lambda: clock["t"])
    project = store.create_project("Ova", "")
    clock["t"] += timedelta(minutes=5)
    site = store.create_site(project["id"], "Saha 1", site_columns())
    assert store.get_project(project["id"])["updated_at"] == "2026-11-12T09:05:00Z"
    clock["t"] += timedelta(minutes=5)
    store.update_site(site["id"], name="Saha 1b")
    assert store.get_project(project["id"])["updated_at"] == "2026-11-12T09:10:00Z"
    assert store.get_project(project["id"])["created_at"] == "2026-11-12T09:00:00Z"
    clock["t"] += timedelta(minutes=5)
    store.delete_site(site["id"])
    assert store.get_project(project["id"])["updated_at"] == "2026-11-12T09:15:00Z"


# --- Parameters and result metadata ---------------------------------------------------------------------


def test_site_parameters_are_stored_and_read_back(db):
    project = store.create_project("Ova", "")
    site = store.create_site(project["id"], "Saha 1", site_columns())
    assert site["analysis_params"] == {} and site["panel_params"] == {}
    updated = store.set_site_params(site["id"], "panel", {"module_wp": 550, "tilt_deg": 25.0})
    assert updated["panel_params"] == {"module_wp": 550, "tilt_deg": 25.0}
    restart(db)
    assert store.get_site(site["id"])["panel_params"] == {"module_wp": 550, "tilt_deg": 25.0}
    with pytest.raises(ValueError):
        store.set_site_params(site["id"], "panel", {"x": float("nan")})
    with pytest.raises(ValueError):
        store.set_site_params(site["id"], "panel", [1, 2])
    with pytest.raises(ValueError):
        store.set_site_params(site["id"], "colour", {})
    assert store.set_site_params(10_000, "analysis", {}) is None


def test_result_metadata_knows_when_the_geometry_changed(db):
    project = store.create_project("Ova", "")
    site = store.create_site(project["id"], "Saha 1", site_columns())
    result = store.add_result(site["id"], "production", "p5", {"b": 1, "a": 2}, {"annual_kwh": 1.0},
                              period=("2025-11-01", "2026-10-31"))
    assert result["geometry_current"] is True and result["geometry_hash"] == site["geometry_hash"]
    assert result["params_hash"] == store.params_hash({"a": 2, "b": 1})  # key order does not matter
    assert result["period"] == {"start": "2025-11-01", "end": "2026-10-31"}
    store.update_site(site["id"], name="Saha 1b")  # a rename keeps results current
    assert store.list_results(site["id"])[0]["geometry_current"] is True
    store.update_site(site["id"], columns=site_columns(500, 300))
    stale = store.list_results(site["id"], "production")
    assert len(stale) == 1 and stale[0]["geometry_current"] is False  # kept, but marked as not current
    with pytest.raises(ValueError):
        store.add_result(site["id"], "colour", "x", {})
    assert store.add_result(10_000, "terrain", "t1", {}) is None
