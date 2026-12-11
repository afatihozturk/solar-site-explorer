import pytest

from backend import boundaries
from backend.boundaries import STATUS_OK, STATUS_OUTSIDE, STATUS_SEA


@pytest.mark.parametrize(
    "lat, lon, expected",
    [
        (36.95, 38.95, STATUS_OK),  # Harran Ovası
        (41.02, 40.52, STATUS_OK),  # Rize, 1.9 km inside the 1:10m coast
        (38.56, 35.447, STATUS_OK),  # Erciyes north slope
        (38.50, 35.447, STATUS_OK),  # Erciyes south slope
        (39.92, 32.85, STATUS_OK),  # Ankara, Kızılay
        (39.92, 44.04, STATUS_OK),  # Iğdır, a tile missing from GLO-30 but still Turkey
        (38.65, 42.85, STATUS_OK),  # Lake Van: lakes count as Turkey in v1 (decision 4)
        (37.98, 23.73, STATUS_OUTSIDE),  # Athens
        (32.85, 39.92, STATUS_OUTSIDE),  # swapped Ankara, lands in Saudi Arabia
        (52.52, 13.40, STATUS_OUTSIDE),  # Berlin, outside the region box
        (-33.9, 18.4, STATUS_OUTSIDE),  # Cape Town, far outside the box
        (40.75, 28.25, STATUS_SEA),  # Marmara Sea
        (34.50, 30.50, STATUS_SEA),  # eastern Mediterranean
        (43.00, 34.00, STATUS_SEA),  # Black Sea
    ],
)
def test_classify(lat, lon, expected):
    assert boundaries.classify(lat, lon) == expected


def test_swap_suggested_for_swapped_ankara():
    assert boundaries.swap_suggested(32.85, 39.92, STATUS_OUTSIDE) is True


@pytest.mark.parametrize(
    "lat, lon",
    [
        (37.98, 23.73),  # Athens: swapped point is not in Turkey either
        (40.75, 28.25),  # Marmara: swapped (28.25, 40.75) is in the Arabian desert
    ],
)
def test_no_swap_when_swapped_point_is_not_turkey(lat, lon):
    assert boundaries.swap_suggested(lat, lon, boundaries.classify(lat, lon)) is False


@pytest.mark.parametrize("lat, lon", [(36.95, 38.95), (41.02, 40.52)])
def test_no_swap_for_valid_points_even_if_swap_is_also_turkey(lat, lon):
    # Harran and Rize swapped also fall inside Turkey; a valid point must never get the offer.
    assert boundaries.classify(lon, lat) == STATUS_OK
    assert boundaries.swap_suggested(lat, lon, STATUS_OK) is False


def test_swap_ignores_longitudes_that_cannot_be_latitudes():
    assert boundaries.swap_suggested(10.0, 120.0, STATUS_OUTSIDE) is False
