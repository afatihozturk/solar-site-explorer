import pytest
from fastapi.testclient import TestClient

from backend import geocode
from backend.main import app

client = TestClient(app)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("39.92, 32.85", (39.92, 32.85)),
        ("39.92,32.85", (39.92, 32.85)),
        ("39.92 32.85", (39.92, 32.85)),
        ("39.920770, 32.854110", (39.92077, 32.85411)),  # copied from Google Maps
        ("39,92 32,85", (39.92, 32.85)),  # Turkish decimal comma, space separator
        ("39,92; 32,85", (39.92, 32.85)),  # Turkish decimal comma, semicolon separator
        ("39.92;32.85", (39.92, 32.85)),
        ("  36.95 ,  38.95  ", (36.95, 38.95)),
        ("39 32", (39.0, 32.0)),
        ("39, 32", (39.0, 32.0)),
        ("-12.5, 130", (-12.5, 130.0)),
        ("−12.5 130", (-12.5, 130.0)),  # Unicode minus sign
    ],
)
def test_accepted_formats(text, expected):
    assert geocode.parse_coordinates(text) == pytest.approx(expected)


def test_order_is_latitude_then_longitude():
    # Never swapped silently; the swap suggestion comes from the Turkey check (M1b).
    assert geocode.parse_coordinates("32.85, 39.92") == (32.85, 39.92)


@pytest.mark.parametrize(
    "text",
    ["39,92,32,85", "39,92, 32,85", "39.92", "39,92", "39,32", "39.92 32.85 10", "39.92,, 32.85", "39..92 32.85"],
)
def test_ambiguous_or_broken_numbers_are_not_coordinates(text):
    assert geocode.parse_coordinates(text) is None
    assert geocode.looks_like_coordinates(text)


@pytest.mark.parametrize("text", ["Kızılay, Ankara", "Harran 63", "Rize"])
def test_addresses_do_not_look_like_coordinates(text):
    assert not geocode.looks_like_coordinates(text)


def test_api_returns_single_candidate_for_coordinates():
    response = client.get("/api/geocode", params={"q": "39,92 32,85"})
    assert response.status_code == 200
    assert response.json() == {"candidates": [{"name": "39.92, 32.85", "lat": 39.92, "lon": 32.85, "kind": "coordinate"}]}


@pytest.mark.parametrize(
    "q, code, message",
    [
        ("39,92,32,85", "invalid_coordinate_format", geocode.MSG_INVALID_FORMAT),
        ("95, 32", "coordinate_out_of_range", geocode.MSG_OUT_OF_RANGE),
        ("39, 200", "coordinate_out_of_range", geocode.MSG_OUT_OF_RANGE),
        ("   ", "empty_query", geocode.MSG_EMPTY_QUERY),
    ],
)
def test_api_errors_use_common_shape(q, code, message):
    response = client.get("/api/geocode", params={"q": q})
    assert response.status_code == 400
    assert response.json() == {"error_code": code, "message": message}


def test_approved_format_message_text():
    assert geocode.MSG_INVALID_FORMAT == (
        "Koordinat biçimi tanınmadı. Önce enlemi, sonra boylamı yazın; ör. 39.92, 32.85 ya da 39,92 32,85."
    )
