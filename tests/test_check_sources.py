import importlib.util
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_sources.py"
spec = importlib.util.spec_from_file_location("check_sources", SCRIPT)
check_sources = importlib.util.module_from_spec(spec)
sys.modules["check_sources"] = check_sources  # dataclasses look the module up here
spec.loader.exec_module(check_sources)


@pytest.mark.parametrize(
    "today, expected",
    [
        (date(2026, 11, 6), (date(2025, 11, 1), date(2026, 10, 31))),
        (date(2026, 1, 1), (date(2025, 1, 1), date(2025, 12, 31))),
        (date(2028, 3, 15), (date(2027, 3, 1), date(2028, 2, 29))),
    ],
)
def test_last_full_months(today, expected):
    assert check_sources.last_full_months(today) == expected


def test_tile_names_and_xy():
    assert check_sources.dem_tile_name(36.95, 38.95) == "N36_00_E038_00"
    assert check_sources.dem_tile_name(39.92, 32.85) == "N39_00_E032_00"
    assert check_sources.tile_xy(36.95, 38.95, 12) == (2491, 1594)


@pytest.mark.network
def test_all_sources_respond():
    result = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stdout + result.stderr
