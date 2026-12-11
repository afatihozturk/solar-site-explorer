"""Site polygons (V2-4a): validation, canonical area, reversed-coordinate guard and the Turkey boundary edge.
What each group checks is defined in docs/V2_GEOMETRY.md ("Testler")."""

import math

import pytest
import shapely
from shapely.geometry import Point, shape

from backend import boundaries, config, geometry
from backend.errors import ApiError
from tests.polygons import (
    AKCAKALE_BORDER, ANKARA, ATHENS, GEOD, HARRAN, LAKE_VAN, MARMARA, MERSIN_COAST, NUSAYBIN_BORDER, cell,
    cell_area_m2, geodesic_area_m2, offset, rect, ring, swapped,
)


def rejected(obj) -> ApiError:
    with pytest.raises(ApiError) as caught:
        geometry.analyse(obj)
    assert caught.value.status_code == 400
    return caught.value


# --- Valid polygons and the canonical area --------------------------------------------------------------


@pytest.mark.parametrize(
    "south, west, size",
    [(39.0, 35.0, 0.001), (39.0, 35.0, 0.01), (36.9, 38.9, 0.05), (41.0, 27.5, 0.02), (39.0, 33.0, 0.09)],
)
def test_area_of_a_latitude_longitude_cell_matches_the_closed_form(south, west, size):
    """Known shape: a cell between two parallels and two meridians has an exact area on the ellipsoid.
    Its edges along parallels are straight in [lon, lat] (RFC 7946): without densifying, the 0.09 deg cell
    (about 78 km²) would come out 2e-7 too small; with it the error is the AEQD scale error, below 1e-7."""
    site = geometry.analyse(cell(south, west, size))
    exact = cell_area_m2(south, south + size, size)
    assert site.area_m2 == pytest.approx(exact, rel=1e-7)
    assert site.summary()["area_donum"] == pytest.approx(exact / 1000, rel=1e-6)


def test_area_and_perimeter_match_the_geodesic_computation_for_an_irregular_polygon():
    lat, lon = HARRAN
    obj = {"type": "Polygon", "coordinates": [ring(lat, lon, [(-400, -300), (500, -350), (650, 200), (100, 50), (-200, 450)])]}
    site = geometry.analyse(obj)
    area, perimeter = geodesic_area_m2(site.geojson)
    assert site.area_m2 == pytest.approx(area, rel=1e-6)
    assert site.perimeter_m == pytest.approx(perimeter, rel=1e-6)
    assert site.area_m2 > 300_000  # the shape is not degenerate


def test_one_donum_is_one_thousand_square_metres():
    summary = geometry.analyse(rect(*HARRAN, 250, 100)).summary()
    assert summary["area_donum"] == pytest.approx(summary["area_m2"] / 1000, abs=1e-4)
    assert summary["area_m2"] == pytest.approx(25_000, rel=1e-4)


def test_valid_polygon_is_normalised_to_rfc7946():
    clockwise = cell(39.0, 35.0, 0.01, clockwise=True)
    site = geometry.analyse(clockwise)
    out = site.geojson
    assert out["type"] == "Polygon"
    outer = out["coordinates"][0]
    assert outer[0] == outer[-1]  # closed
    assert shapely.is_ccw(shapely.LinearRing(outer))  # right-hand rule: exterior counterclockwise
    assert {tuple(p) for p in outer} == {tuple(p) for p in clockwise["coordinates"][0]}  # same corners, [lon, lat]
    assert site.vertex_count == 4 and site.hole_count == 0
    assert site.summary()["geometry_method"] == config.GEOMETRY_METHOD_VERSION


def test_feature_input_gives_the_same_site_as_its_geometry():
    obj = rect(*HARRAN, 400, 300)
    feature = {"type": "Feature", "properties": {"mode": "polygon"}, "geometry": obj}
    assert geometry.analyse(feature).summary() == geometry.analyse(obj).summary()


def test_coordinates_are_rounded_and_repeated_vertices_merged():
    obj = rect(*HARRAN, 400, 300)
    outer = obj["coordinates"][0]
    outer.insert(2, list(outer[1]))  # a double click
    outer[3] = [outer[3][0] + 1e-9, outer[3][1]]  # below the rounding step
    site = geometry.analyse(obj)
    assert site.vertex_count == 4
    assert [w["code"] for w in site.warnings] == ["vertices_merged"]
    assert all(round(v, config.GEOMETRY_COORD_DECIMALS) == v for p in site.geojson["coordinates"][0] for v in p)


def test_altitude_in_positions_is_dropped_with_a_warning():
    obj = rect(*HARRAN, 400, 300)
    obj["coordinates"][0] = [[x, y, 412.0] for x, y in obj["coordinates"][0]]
    site = geometry.analyse(obj)
    assert all(len(p) == 2 for p in site.geojson["coordinates"][0])
    assert "extra_dimensions_dropped" in [w["code"] for w in site.warnings]


def test_same_input_gives_the_same_geometry_and_hash():
    a, b = geometry.analyse(rect(*HARRAN, 400, 300)), geometry.analyse(rect(*HARRAN, 400, 300))
    assert a.geojson == b.geojson and a.hash == b.hash and a.area_m2 == b.area_m2
    assert geometry.analyse(rect(*HARRAN, 401, 300)).hash != a.hash


# --- Self-intersecting, zero-area and degenerate polygons --------------------------------------------


def test_self_intersecting_polygon_is_rejected_with_the_crossing_point():
    lat, lon = HARRAN
    bowtie = {"type": "Polygon", "coordinates": [ring(lat, lon, [(-300, -300), (300, 300), (300, -300), (-300, 300)])]}
    error = rejected(bowtie)
    assert error.error_code == "polygon_self_intersection"
    assert error.message.startswith("Poligon geçerli değil: kenarlar kesişiyor")
    assert "enlem 36,95" in error.message and "boylam 38,95" in error.message  # the crossing is at the centre


def test_ring_touching_itself_is_rejected():
    lat, lon = HARRAN
    obj = {"type": "Polygon", "coordinates": [ring(lat, lon, [(-300, -300), (300, -300), (300, 300), (0, -300), (-300, 300)])]}
    assert rejected(obj).error_code == "polygon_self_intersection"


def test_polygon_with_collinear_corners_has_zero_area():
    lat, lon = HARRAN
    obj = {"type": "Polygon", "coordinates": [ring(lat, lon, [(0, 0), (100, 0), (300, 0)])]}
    error = rejected(obj)
    assert error.error_code == "polygon_zero_area"
    assert error.message == geometry.MSG_ZERO_AREA


@pytest.mark.parametrize(
    "outer",
    [
        [[38.95, 36.95], [38.95, 36.95], [38.95, 36.95], [38.95, 36.95]],  # one point repeated
        [[38.95, 36.95], [38.96, 36.95], [38.95, 36.95]],  # three positions
        [[38.95, 36.95], [38.96, 36.95], [38.96, 36.95], [38.95, 36.95]],  # two distinct corners
    ],
)
def test_fewer_than_three_distinct_corners_is_rejected(outer):
    assert rejected({"type": "Polygon", "coordinates": [outer]}).error_code == "polygon_too_few_vertices"


def test_ring_that_is_not_closed_is_rejected():
    obj = rect(*HARRAN, 400, 300)
    obj["coordinates"][0].pop()
    assert rejected(obj).error_code == "polygon_not_closed"


# --- Very small and very large polygons ----------------------------------------------------------------


def test_very_small_polygon_is_rejected_with_its_area():
    error = rejected(rect(*HARRAN, 30, 30))
    assert error.error_code == "polygon_too_small"
    assert "(900 m²)" in error.message and "1.000 m²" in error.message


def test_tiny_polygon_of_a_few_square_metres_is_too_small_not_zero():
    error = rejected(rect(*HARRAN, 2, 1.5))
    assert error.error_code == "polygon_too_small" and "(3,0 m²)" in error.message


@pytest.mark.parametrize("side_m, accepted", [(31.5, False), (31.7, True)])
def test_minimum_area_edge(side_m, accepted):
    """config.SITE_MIN_AREA_M2 is 1,000 m²: 31.5 m square ≈ 992 m², 31.7 m ≈ 1,005 m²."""
    obj = rect(*HARRAN, side_m, side_m)
    if accepted:
        assert geometry.analyse(obj).area_m2 >= config.SITE_MIN_AREA_M2
    else:
        assert rejected(obj).error_code == "polygon_too_small"


def test_very_large_polygon_is_rejected():
    error = rejected(cell(38.0, 32.4, 0.12))  # Konya plain, about 140 km²
    assert error.error_code == "polygon_too_large" and "100 km²" in error.message


def test_long_thin_polygon_is_rejected_by_its_extent():
    lat, lon = 37.9, 32.6
    obj = rect(lat, lon, 45_000, 1_000)  # 45 km² (under the area bound), ends 22.5 km from the centre
    error = rejected(obj)
    assert error.error_code == "polygon_too_wide"


@pytest.mark.parametrize(
    "obj, code, shown",
    [
        (rect(*HARRAN, 31.63, 31.6), "polygon_too_small", "(999,9 m²)"),  # 999.94 m², once shown as "1.000 m²"
        (rect(37.9, 32.6, 10_002, 10_000), "polygon_too_large", "(100,02 km²)"),  # once "100,0 km²"
        (rect(37.9, 32.6, 40_040, 500), "polygon_too_wide", "20,02 km uzakta"),  # once "20,0 km"
    ],
)
def test_size_messages_never_show_the_limit_they_failed(obj, code, shown):
    """Review finding: the check used the exact value, the text a rounded one that read as the limit."""
    error = rejected(obj)
    assert error.error_code == code and shown in error.message


def test_minimum_area_message_follows_the_configured_value(monkeypatch):
    """The dönüm figure comes from config.SITE_MIN_AREA_M2, not a fixed "(1 dönüm)"."""
    monkeypatch.setattr(config, "SITE_MIN_AREA_M2", 2_000.0)
    assert rejected(rect(*HARRAN, 40, 40)).message == (
        "Saha alanı çok küçük (1.600 m²). En az 2.000 m² (2 dönüm) olmalı."
    )
    monkeypatch.setattr(config, "SITE_MIN_AREA_M2", 1_500.0)
    assert "En az 1.500 m² (1,5 dönüm) olmalı." in rejected(rect(*HARRAN, 30, 30)).message


def test_too_many_vertices_is_rejected_before_any_work():
    lat, lon = HARRAN
    n = config.SITE_MAX_VERTICES + 1
    corners = [(500 * math.cos(2 * math.pi * k / n), 500 * math.sin(2 * math.pi * k / n)) for k in range(n)]
    obj = {"type": "Polygon", "coordinates": [[[lon + e / 89_000, lat + nn / 111_000] for e, nn in corners]]}
    obj["coordinates"][0].append(obj["coordinates"][0][0])
    assert rejected(obj).error_code == "polygon_too_many_vertices"


# --- Holes ----------------------------------------------------------------------------------------------


def test_polygon_with_a_hole_is_accepted_and_the_hole_is_not_counted():
    lat, lon = HARRAN
    outer = ring(lat, lon, [(-250, -250), (250, -250), (250, 250), (-250, 250)])
    hole = ring(lat, lon, [(-50, -50), (50, -50), (50, 50), (-50, 50)])  # counterclockwise: will be reversed
    with_hole = geometry.analyse({"type": "Polygon", "coordinates": [outer, hole]})
    solid = geometry.analyse({"type": "Polygon", "coordinates": [outer]})
    assert with_hole.hole_count == 1 and with_hole.vertex_count == 8
    assert solid.area_m2 - with_hole.area_m2 == pytest.approx(10_000, rel=1e-4)
    assert not shapely.is_ccw(shapely.LinearRing(with_hole.geojson["coordinates"][1]))  # holes clockwise
    area, _ = geodesic_area_m2(with_hole.geojson)
    assert with_hole.area_m2 == pytest.approx(area, rel=1e-6)


def test_hole_touching_the_outer_ring_at_one_point_is_valid():
    lat, lon = HARRAN
    outer = ring(lat, lon, [(-250, -250), (250, -250), (250, 250), (-250, 250)])
    hole = [outer[0], *ring(lat, lon, [(0, -150), (0, 0)])[:2], outer[0]]  # shares the outer ring's first corner
    site = geometry.analyse({"type": "Polygon", "coordinates": [outer, hole]})
    assert site.hole_count == 1


@pytest.mark.parametrize(
    "hole, phrase",
    [
        ([[39.02, 37.02], [39.03, 37.02], [39.03, 37.03]], "dış sınırın dışında"),  # outside the outer ring
        ([[38.995, 36.952], [39.002, 36.952], [39.002, 36.953], [38.995, 36.953]], "kenarlar kesişiyor"),  # crosses it
        ([[38.99, 36.955], [38.995, 36.95], [39.0, 36.955], [38.995, 36.96]], "ayrı parçalara"),  # cuts the interior
        ([[38.992, 36.952], [38.993, 36.953], [38.994, 36.954]], "alanı sıfır"),  # degenerate hole
    ],
)
def test_invalid_holes_are_rejected(hole, phrase):
    outer = cell(36.95, 38.99, 0.01)["coordinates"][0]  # 0.01 deg square, exact degrees so holes can touch it
    error = rejected({"type": "Polygon", "coordinates": [outer, hole + [hole[0]]]})
    assert error.error_code in ("polygon_invalid_hole", "polygon_self_intersection")
    assert phrase in error.message


def test_nested_holes_are_rejected():
    lat, lon = HARRAN
    outer = ring(lat, lon, [(-250, -250), (250, -250), (250, 250), (-250, 250)])
    big = ring(lat, lon, [(-200, -200), (200, -200), (200, 200), (-200, 200)])
    small = ring(lat, lon, [(-50, -50), (50, -50), (50, 50), (-50, 50)])
    error = rejected({"type": "Polygon", "coordinates": [outer, big, small]})
    assert error.error_code == "polygon_invalid_hole" and "iç içe" in error.message


# --- Wrong types and malformed GeoJSON -----------------------------------------------------------------


def test_multipolygon_is_rejected_with_its_part_count():
    a, b = rect(*HARRAN, 300, 300), rect(36.96, 38.96, 300, 300)
    error = rejected({"type": "MultiPolygon", "coordinates": [a["coordinates"], b["coordinates"]]})
    assert error.error_code == "multipolygon_not_supported" and "2 parçadan" in error.message


@pytest.mark.parametrize(
    "obj, code",
    [
        ({"type": "Point", "coordinates": [38.95, 36.95]}, "unsupported_geometry"),
        ({"type": "LineString", "coordinates": [[38.95, 36.95], [38.96, 36.95]]}, "unsupported_geometry"),
        ({"type": "FeatureCollection", "features": []}, "unsupported_geometry"),
        ({"type": "Feature", "geometry": None, "properties": {}}, "invalid_geojson"),
        ({"type": "Feature", "geometry": {"type": "Feature", "geometry": None}}, "invalid_geojson"),
        ({"coordinates": [[[38.95, 36.95]]]}, "invalid_geojson"),
        ({"type": "Polygon"}, "invalid_geojson"),
        ({"type": "Polygon", "coordinates": []}, "invalid_geojson"),
        ({"type": "Polygon", "coordinates": [[["38.95", "36.95"]] * 4]}, "invalid_geojson"),
        ({"type": "Polygon", "coordinates": [[[True, False]] * 4]}, "invalid_geojson"),
        ({"type": "Polygon", "coordinates": [[[float("nan"), 36.95]] * 4]}, "invalid_geojson"),
        ({"type": "Polygon", "coordinates": [[[10**400, 36.95]] * 4]}, "invalid_geojson"),  # too big for a float
        ({"type": "Polygon", "coordinates": [[[38.95]] * 4]}, "invalid_geojson"),
        ({"type": "Polygon", "coordinates": [[38.95, 36.95]]}, "invalid_geojson"),
        ("POLYGON((38.95 36.95, ...))", "invalid_geojson"),
        ([[38.95, 36.95]], "invalid_geojson"),
        (None, "invalid_geojson"),
    ],
)
def test_wrong_types_and_malformed_geojson(obj, code):
    assert rejected(obj).error_code == code


def test_coordinates_out_of_range_use_the_v1_message():
    obj = rect(*HARRAN, 400, 300)
    obj["coordinates"][0][1] = [200.0, 36.95]
    error = rejected(obj)
    assert error.error_code == "coordinate_out_of_range"
    from backend.geocode import MSG_OUT_OF_RANGE

    assert error.message == MSG_OUT_OF_RANGE


# --- Reversed coordinates guard ------------------------------------------------------------------------


def test_lat_lon_order_that_lands_outside_turkey_is_reported_not_swapped():
    """Ankara written [lat, lon] lands in the Arabian desert; swapped back it is in Turkey (V1's swap rule).
    The code says so; the text is V1's own outcome, as /api/location keeps status and swap_suggested apart."""
    error = rejected(swapped(rect(*ANKARA, 500, 500)))
    assert error.error_code == "coordinates_swapped"
    assert error.message == geometry.MSG_NOT_IN_TURKEY["outside_turkey"]


def test_lat_lon_order_without_a_turkish_alternative_is_plain_outside():
    error = rejected(swapped(rect(*ATHENS, 500, 500)))  # neither order is in Turkey
    assert error.error_code == "not_in_turkey"


@pytest.mark.parametrize(
    "place, status",
    [((42.5, 37.5), "sea"), ((36.2, 37.15), "outside_turkey")],  # Black Sea; Syria near Aleppo
)
def test_swap_guard_keeps_v1s_sea_and_abroad_texts(place, status):
    """Review finding: every swap-suggested site used to read "Türkiye dışında; [enlem, boylam] ...", a sea
    site too. V1 keeps the outcome and the swap suggestion apart; so does the polygon check now."""
    lat, lon = place
    assert boundaries.classify(lat, lon) == status and boundaries.swap_suggested(lat, lon, status)
    error = rejected(rect(lat, lon, 500, 500))
    assert error.error_code == "coordinates_swapped"
    assert error.message == geometry.MSG_NOT_IN_TURKEY[status]


def test_correctly_drawn_site_across_the_border_gets_v1s_text_and_no_swap_advice():
    """A polygon drawn on the map in [lon, lat] whose middle is 2 km into Syria: V1's abroad text, nothing
    about the coordinate order in it (V1 offers a swap for typed coordinates only, never for the map)."""
    lon, lat = offset(*AKCAKALE_BORDER, 0, -2000)
    error = rejected(rect(lat, lon, 600, 400))
    assert error.message == "Saha Türkiye sınırları dışında. Türkiye içinde bir alan seçin."
    assert "enlem" not in error.message and "boylam" not in error.message


@pytest.mark.parametrize(
    "place, width_m",
    [((37.58, 43.74), 32.5), ((41.67, 26.56), 9_600.0)],  # Hakkari, a 1,056 m² square; Edirne, 92 km²
)
def test_swap_guard_runs_before_the_size_checks(place, width_m):
    """Review finding: written [lat, lon], the area changes with cos(lat) (Hakkari 1,056 -> 964 m², Edirne
    92 -> 110 km²), and the answer used to be "too small" or "too large", the wrong advice."""
    obj = rect(*place, width_m, width_m)
    assert geometry.analyse(obj).boundary["inside_turkey_pct"] == 100.0  # fine as written
    assert rejected(swapped(obj)).error_code == "coordinates_swapped"


def test_swapped_order_that_also_lands_in_turkey_is_kept_as_written():
    """Harran written [lat, lon] lands near Kahramanmaraş, inside Turkey: indistinguishable from a real site
    there, so it is accepted exactly as written and never swapped silently (docs/V2_GEOMETRY.md)."""
    site = geometry.analyse(swapped(rect(*HARRAN, 500, 500)))
    assert site.center[0] == pytest.approx(HARRAN[1], abs=0.01)  # latitude = the second number given
    assert site.center[1] == pytest.approx(HARRAN[0], abs=0.01)


def test_answer_names_lat_and_lon_and_geojson_stays_lon_lat():
    lat, lon = HARRAN
    summary = geometry.analyse(rect(lat, lon, 500, 400)).summary()
    assert summary["centroid"]["lat"] == pytest.approx(lat, abs=1e-6)
    assert summary["centroid"]["lon"] == pytest.approx(lon, abs=1e-6)
    assert summary["location"] == {**summary["centroid"], "kind": "centroid"}
    xs = [p[0] for p in summary["geometry"]["coordinates"][0]]
    ys = [p[1] for p in summary["geometry"]["coordinates"][0]]
    assert min(xs) < lon < max(xs) and min(ys) < lat < max(ys)  # x is longitude, y latitude
    west, south, east, north = summary["bbox"]
    assert west < lon < east and south < lat < north


def test_local_projection_axes_are_east_and_north():
    """always_xy=True: EPSG:4326's own axis order is (lat, lon); a slip would swap or scramble these."""
    to_local, to_lonlat = geometry.local_transformers(39.0, 35.0)
    east = GEOD.inv(35.0, 39.0, 35.01, 39.0)[2]
    north = GEOD.inv(35.0, 39.0, 35.0, 39.01)[2]
    x, y = to_local.transform(35.01, 39.0)
    assert x == pytest.approx(east, abs=0.01) and abs(y) < 2.0  # a parallel bends slightly north of the chord
    x, y = to_local.transform(35.0, 39.01)
    assert abs(x) < 1e-6 and y == pytest.approx(north, abs=0.001)
    lon, lat = to_lonlat.transform(0.0, 0.0)
    assert (lat, lon) == pytest.approx((39.0, 35.0), abs=1e-9)


def test_local_geometry_is_centred_on_the_area_centroid():
    site = geometry.analyse(rect(*HARRAN, 600, 300))
    c = site.local.centroid
    assert abs(c.x) < 0.01 and abs(c.y) < 0.01  # rounding the centre to 1e-7 deg moves it by under 1 cm


# --- Turkey boundary edge -------------------------------------------------------------------------------


def test_site_next_to_the_border_but_inside_has_no_warning():
    lat, lon = AKCAKALE_BORDER
    site = geometry.analyse(rect(lat, lon, 1000, 500, south_offset_m=300))
    assert site.warnings == [] and site.boundary["inside_turkey_pct"] == 100.0


def test_site_reaching_a_little_past_the_land_border_is_accepted_with_a_warning():
    lat, lon = AKCAKALE_BORDER
    site = geometry.analyse(rect(lat, lon, 1000, 800, south_offset_m=-100))
    warning = {w["code"]: w["message"] for w in site.warnings}["near_boundary"]
    assert "yurt dışında" in warning and "denizde" not in warning
    assert site.boundary["abroad_m2"] > 50_000 and site.boundary["sea_m2"] == 0.0
    assert 80 < site.boundary["inside_turkey_pct"] < 95


def test_site_reaching_past_the_tolerance_over_the_land_border_is_rejected():
    lat, lon = AKCAKALE_BORDER
    error = rejected(rect(lat, lon, 1000, 8000, south_offset_m=-3000))  # 3 km into Syria, centre in Turkey
    assert error.error_code == "polygon_crosses_border"
    assert error.message == geometry.MSG_CROSSES["outside_turkey"].format(tol="1.600")


def test_coastal_site_reaching_a_little_into_the_sea_is_accepted_with_a_warning():
    lat, lon = MERSIN_COAST
    site = geometry.analyse(rect(lat, lon, 600, 800, south_offset_m=-100))
    warning = {w["code"]: w["message"] for w in site.warnings}["near_boundary"]
    assert "denizde" in warning
    assert site.boundary["sea_m2"] > 0 and site.boundary["abroad_m2"] == 0.0


def test_coastal_site_reaching_far_into_the_sea_is_rejected():
    lat, lon = MERSIN_COAST
    error = rejected(rect(lat, lon, 600, 8000, south_offset_m=-3000))
    assert error.error_code == "polygon_crosses_border"
    assert error.message == geometry.MSG_CROSSES["sea"].format(tol="1.600")


def test_tolerance_edge_follows_the_configured_distance(monkeypatch):
    """The same site passes with the 1,600 m tolerance and fails when the tolerance is below its reach."""
    lat, lon = AKCAKALE_BORDER
    obj = rect(lat, lon, 1000, 3000, south_offset_m=-1000)  # reaches about 1 km past the border
    assert geometry.analyse(obj).boundary["abroad_m2"] > 0
    monkeypatch.setattr(config, "SITE_BOUNDARY_TOLERANCE_M", 500.0)
    assert rejected(obj).error_code == "polygon_crosses_border"


@pytest.mark.parametrize("width_m, height_m, south_m", [(1_000, 700, -100), (3_000, 1_000, -150), (6_000, 700, -100)])
def test_outside_share_follows_the_boundary_as_v1_reads_it(width_m, height_m, south_m):
    """Review finding: along a long straight Natural Earth edge (38 km near Nusaybin) the projected boundary
    was a chord, and a strip V1's classify calls Turkey counted as outside (+1.4 % at 1 km). Reference: the
    part outside Turkey taken in degrees, as V1 reads the boundary, measured with Geod."""
    site = geometry.analyse(rect(*NUSAYBIN_BORDER, width_m, height_m, south_offset_m=south_m))
    outside = shapely.difference(site.polygon, boundaries.turkey_polygon())
    reference = abs(GEOD.geometry_area_perimeter(shapely.segmentize(outside, 0.00002))[0])
    assert reference > 50_000
    assert site.boundary["outside_m2"] == pytest.approx(reference, rel=1e-5)
    assert site.boundary["abroad_m2"] == pytest.approx(reference, rel=1e-5)


def test_tolerance_is_in_the_answer_and_in_the_texts(monkeypatch):
    """Review finding: the 1,600 m tolerance decides acceptance; it is now visible (V2 rule C)."""
    lat, lon = AKCAKALE_BORDER
    assert geometry.analyse(rect(*HARRAN, 400, 300)).boundary["tolerance_m"] == 1_600.0
    near = geometry.analyse(rect(lat, lon, 1000, 800, south_offset_m=-100))
    assert near.boundary["tolerance_m"] == 1_600.0
    assert "en fazla 1.600 m ötesine" in near.warnings[0]["message"]
    assert "1.600 m'den fazla" in rejected(rect(lat, lon, 1000, 8000, south_offset_m=-3000)).message
    monkeypatch.setattr(config, "SITE_BOUNDARY_TOLERANCE_M", 500.0)
    assert geometry.analyse(rect(lat, lon, 1000, 800, south_offset_m=-100)).boundary["tolerance_m"] == 500.0
    assert "500 m'den fazla" in rejected(rect(lat, lon, 1000, 3000, south_offset_m=-1000)).message


@pytest.mark.parametrize(
    "place, message",
    [(MARMARA, "Saha denizde. Kara üzerinde bir alan seçin."),
     (ATHENS, "Saha Türkiye sınırları dışında. Türkiye içinde bir alan seçin.")],
)
def test_site_whose_location_is_at_sea_or_abroad_is_rejected_like_v1(place, message):
    error = rejected(rect(*place, 500, 500))
    assert error.error_code == "not_in_turkey" and error.message == message


def test_lakes_count_as_turkey_as_in_v1():
    assert geometry.analyse(rect(*LAKE_VAN, 500, 500)).boundary["inside_turkey_pct"] == 100.0


def test_concave_site_gets_a_location_inside_itself():
    lat, lon = HARRAN
    u_shape = [(-300, -300), (300, -300), (300, 300), (100, 300), (100, -200), (-100, -200), (-100, 300), (-300, 300)]
    site = geometry.analyse({"type": "Polygon", "coordinates": [ring(lat, lon, u_shape)]})
    assert site.location_kind == "point_on_surface"
    assert not site.polygon.contains(Point(site.center[1], site.center[0]))  # the centroid is in the notch
    assert site.polygon.contains(Point(site.location[1], site.location[0]))


def strictly_inside(site) -> bool:
    """The location point against the polygon as stored ([lon, lat], RFC 7946 straight edges): inside, not
    on an edge and not in a hole."""
    return shape(site.geojson).contains(Point(site.location[1], site.location[0]))


def test_convex_site_keeps_its_centroid_as_the_location():
    site = geometry.analyse(rect(*HARRAN, 500, 400))
    assert site.location_kind == "centroid"
    assert site.location == site.center
    assert strictly_inside(site)


def test_l_shaped_site_gets_a_location_inside_itself():
    """Arms 600 m long and 100 m wide: the centroid is at about (186 m, 186 m) from the corner, in the empty
    square between the arms."""
    lat, lon = HARRAN
    l_shape = [(0, 0), (600, 0), (600, 100), (100, 100), (100, 600), (0, 600)]
    site = geometry.analyse({"type": "Polygon", "coordinates": [ring(lat, lon, l_shape)]})
    assert site.location_kind == "point_on_surface"
    assert not site.polygon.contains(Point(site.center[1], site.center[0]))
    assert strictly_inside(site)


def test_site_with_a_hole_in_the_middle_gets_a_location_outside_the_hole():
    lat, lon = HARRAN
    outer = ring(lat, lon, [(-300, -300), (300, -300), (300, 300), (-300, 300)])
    hole = ring(lat, lon, [(-200, -200), (-200, 200), (200, 200), (200, -200)])
    site = geometry.analyse({"type": "Polygon", "coordinates": [outer, hole]})
    assert site.location_kind == "point_on_surface"
    assert shapely.Polygon(hole).contains(Point(site.center[1], site.center[0]))  # the centroid is in the hole
    assert strictly_inside(site)


@pytest.mark.parametrize("seed", range(40))
def test_location_is_strictly_inside_concave_sites(seed):
    """Random star-shaped sites (deep notches), combs and thin C shapes: the location point is always strictly
    inside the stored polygon, whichever candidate it comes from."""
    import random

    rng = random.Random(seed)
    lat, lon = ANKARA if seed % 2 else HARRAN
    kind = seed % 3
    if kind == 0:  # star with 5-12 spikes, inner radius 10-40 % of the outer one
        n = rng.randint(5, 12)
        outer_r, inner_r = rng.uniform(200, 900), rng.uniform(0.1, 0.4)
        corners = []
        for i in range(2 * n):
            a = math.pi * i / n + rng.uniform(-0.1, 0.1)
            r = outer_r * (1.0 if i % 2 == 0 else inner_r)
            corners.append((r * math.cos(a), r * math.sin(a)))
    elif kind == 1:  # comb: teeth hanging from a top bar
        teeth, w, gap, depth = rng.randint(2, 6), rng.uniform(20, 60), rng.uniform(20, 80), rng.uniform(100, 400)
        x_end = teeth * w + (teeth - 1) * gap
        corners = [(0, 30), (x_end, 30)]
        x = x_end
        for t in range(teeth):
            corners += [(x, -depth), (x - w, -depth)]
            x -= w
            if t < teeth - 1:
                corners += [(x, 0), (x - gap, 0)]
                x -= gap
    else:  # C shape: a thick ring with an opening, centroid in the empty middle
        r_out, thick = rng.uniform(200, 600), rng.uniform(15, 60)
        start, end = rng.uniform(0.3, 0.8), 2 * math.pi - rng.uniform(0.3, 0.8)
        steps = 40
        arc = [start + (end - start) * i / steps for i in range(steps + 1)]
        corners = [(r_out * math.cos(a), r_out * math.sin(a)) for a in arc]
        corners += [((r_out - thick) * math.cos(a), (r_out - thick) * math.sin(a)) for a in reversed(arc)]
    site = geometry.analyse({"type": "Polygon", "coordinates": [ring(lat, lon, corners)]})
    assert strictly_inside(site)


def test_location_falls_back_when_the_rounded_point_leaves_the_polygon():
    """A candidate that is inside before rounding but not after is skipped; with no candidate inside, the
    site is refused instead of getting a point outside itself."""
    from pyproj import Transformer

    identity = Transformer.from_crs("EPSG:4326", "EPSG:4326", always_xy=True)
    # 1 km long, 3e-8 deg (about 3 mm) tall, between 1e-8 and 4e-8: rounded to 7 decimals every y is 0 or 1e-7.
    thin = shapely.Polygon([(35.0, 39.00000001), (35.01, 39.00000001), (35.01, 39.00000004), (35.0, 39.00000004)])
    with pytest.raises(ApiError) as caught:
        geometry._location(thin, thin, (39.0000000, 35.005), identity, 7)
    assert caught.value.error_code == "polygon_invalid"
    box = shapely.box(35.0, 39.0, 35.01, 39.01)
    # The "centroid" handed in lies outside the polygon in [lon, lat]: the next candidate is used.
    location, kind = geometry._location(box, box.buffer(1.0), (39.5, 35.5), identity, 7)
    assert kind == "point_on_surface" and box.contains(Point(location[1], location[0]))


def test_geometry_checks_use_shape_semantics_of_rfc7946():
    """The stored GeoJSON reads back (shapely) as the polygon that was measured."""
    site = geometry.analyse(rect(*HARRAN, 500, 400))
    assert shape(site.geojson).equals(site.polygon)
