"""Shared test setup. Every test session gets its own temporary project database, so no test ever writes
data/gridlens.sqlite3 (V2-4a); tests that need a clean database use the `db` fixture in their module."""

import pytest

from backend import store


@pytest.fixture(autouse=True, scope="session")
def _temporary_project_database(tmp_path_factory):
    store.configure(path=tmp_path_factory.mktemp("db") / "session.sqlite3")
    yield
    store.configure()
