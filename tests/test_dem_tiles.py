"""The DEM tile list: v1 fields are pinned (characterisation), v2 adds horizon_tiles beside them."""

import hashlib
import json

from backend import config, terrain

V1_AVAILABLE_SHA256 = "134974e3b1b9f5b93ba0d543e87ae08476731afaa4f906e758bae445adf528fa"
V1_MISSING = ["N39_00_E044_00", "N40_00_E043_00", "N40_00_E044_00", "N41_00_E043_00"]


def _tile_file() -> dict:
    return json.loads((config.BOUNDARIES_DIR / "dem_tiles_tr.json").read_text(encoding="utf-8"))


def test_v1_tile_fields_are_unchanged():
    data = _tile_file()
    available = data["glo30_available"]
    assert len(available) == 113
    assert hashlib.sha256(",".join(available).encode()).hexdigest() == V1_AVAILABLE_SHA256
    assert data["glo30_missing_use_glo90"] == V1_MISSING


def test_v1_terrain_reads_only_the_v1_fields():
    terrain._tile_lists.cache_clear()
    available, missing = terrain._tile_lists()
    data = _tile_file()
    assert available == frozenset(data["glo30_available"])
    assert missing == frozenset(V1_MISSING)
