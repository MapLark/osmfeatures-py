"""Fake-host tests for the geo-agent MCP session (no live LLM, no HTTP)."""

from __future__ import annotations

import json

import pytest

from osmfeatures.mcp._mcp_session import (
    GeoAgentSession,
    SUMMARY_ITEM_CAP,
    _place_item,
    assert_no_coordinate_arrays,
    with_search_origin,
)
from osmfeatures.geometry import point_in_geometry
from osmfeatures.mcp._preview import geojson_for_map
from osmfeatures.models import (
    DensityFeatureCollection,
    OSMFeature,
    OSMFeatureCollection,
    OSMFeaturesAPIError,
    ResponseMeta,
)


def _feat(
    fid: str,
    lon: float,
    lat: float,
    *,
    name: str | None = None,
    status: str = "unknown",
    **extra_tags: str,
) -> dict:
    tags = dict(extra_tags)
    if name:
        tags["name"] = name
    props: dict = {"tags": tags}
    if status == "open":
        props["openNow"] = True
    elif status == "closed":
        props["openNow"] = False
    return {
        "type": "Feature",
        "id": fid,
        "geometry": {"type": "Point", "coordinates": [lon, lat]},
        "properties": props,
    }


def _fc(*feats: dict) -> dict:
    return {
        "type": "FeatureCollection",
        "features": list(feats),
        "metadata": {"credits": 1, "evaluated_at": "2026-08-10T18:00:00Z"},
    }


SQUARE = {
    "type": "Polygon",
    "coordinates": [[[18.07, 59.31], [18.09, 59.31], [18.09, 59.33], [18.07, 59.33], [18.07, 59.31]]],
}

# Hole around the square's centre (18.08, 59.32).
SQUARE_WITH_HOLE = {
    "type": "Polygon",
    "coordinates": [
        SQUARE["coordinates"][0],
        [[18.075, 59.315], [18.085, 59.315], [18.085, 59.325], [18.075, 59.325], [18.075, 59.315]],
    ],
}

WEST_SQUARE = {
    "type": "Polygon",
    "coordinates": [[[18.00, 59.31], [18.02, 59.31], [18.02, 59.33], [18.00, 59.33], [18.00, 59.31]]],
}


def _poly_feat(
    fid: str,
    geom: dict,
    *,
    name: str | None = None,
    centroid: tuple[float, float] | None = None,
    area_m2: float | None = None,
    length_m: float | None = None,
) -> dict:
    tags = {"name": name} if name else {}
    props: dict = {"tags": tags}
    if centroid is not None:
        props["centroid"] = {"type": "Point", "coordinates": [centroid[0], centroid[1]]}
    if area_m2 is not None:
        props["area_m2"] = area_m2
    if length_m is not None:
        props["length_m"] = length_m
    return {"type": "Feature", "id": fid, "geometry": geom, "properties": props}


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.search: dict | None = None
        self.search_errors: list[BaseException] = []
        self.nearby: dict | None = None
        self.details: dict | None = None
        self.isochrone: dict | None = None
        self.path: dict | None = None
        self.optimized: dict | None = None
        self.query_result: dict | None = None
        self.query_errors: list[BaseException] = []
        self.count_result: dict | None = None
        self.density_result: dict | None = None

    def places_search(self, **kwargs):
        self.calls.append(("places_search", kwargs))
        if self.search_errors:
            raise self.search_errors.pop(0)
        return self.search

    def places_nearby(self, **kwargs):
        self.calls.append(("places_nearby", kwargs))
        return self.nearby

    def places_details(self, osm_type, osm_id=None):
        self.calls.append(("places_details", {"osm_type": osm_type, "osm_id": osm_id}))
        return self.details

    def routes_isochrone(self, **kwargs):
        self.calls.append(("routes_isochrone", kwargs))
        return self.isochrone

    def routes_path(self, **kwargs):
        self.calls.append(("routes_path", kwargs))
        return self.path

    def routes_optimized_path(self, **kwargs):
        self.calls.append(("routes_optimized_path", kwargs))
        return self.optimized

    def query(self, **kwargs):
        self.calls.append(("query", kwargs))
        if self.query_errors:
            raise self.query_errors.pop(0)
        return self.query_result

    def count(self, **kwargs):
        self.calls.append(("count", kwargs))
        return self.count_result

    def density(self, **kwargs):
        self.calls.append(("density", kwargs))
        return self.density_result


async def test_point_in_geometry_square():
    assert point_in_geometry(18.08, 59.32, SQUARE) is True
    assert point_in_geometry(18.05, 59.32, SQUARE) is False
    assert point_in_geometry(18.08, 59.32, {"type": "LineString", "coordinates": []}) is False


async def test_point_in_geometry_hole_and_multipolygon():
    assert point_in_geometry(18.08, 59.32, SQUARE_WITH_HOLE) is False
    assert point_in_geometry(18.072, 59.312, SQUARE_WITH_HOLE) is True
    multi = {"type": "MultiPolygon", "coordinates": [WEST_SQUARE["coordinates"], SQUARE["coordinates"]]}
    assert point_in_geometry(18.01, 59.32, multi) is True
    assert point_in_geometry(18.08, 59.32, multi) is True
    assert point_in_geometry(18.05, 59.32, multi) is False
    holed_multi = {"type": "MultiPolygon", "coordinates": [SQUARE_WITH_HOLE["coordinates"]]}
    assert point_in_geometry(18.08, 59.32, holed_multi) is False


async def test_with_search_origin_preserves_feature_collection_metadata():
    feat = OSMFeature.from_dict(_feat("node/1", 18.075, 59.316, name="Drop Coffee"))
    fc = OSMFeatureCollection(
        features=[feat],
        evaluated_at="2026-08-10T16:00:00Z",
        timezone="Europe/Stockholm",
        credits=1,
    )
    out = with_search_origin(fc, {"lat": 59.316, "lng": 18.075})
    assert out["search_origin"] == {"lat": 59.316, "lng": 18.075}
    assert out["evaluated_at"] == "2026-08-10T16:00:00Z"
    assert out["timezone"] == "Europe/Stockholm"
    assert out["credits"] == 1
    assert "search_origin" not in fc


async def test_cafes_near_me_place_list():
    client = FakeClient()
    client.nearby = {
        "status": "ok",
        "items": [
            {"feature": _feat("node/1", 18.075, 59.316, name="Drop Coffee"), "distance_m": 84.0},
            {"feature": _feat("node/2", 18.076, 59.317, name="Cafe Pascal"), "distance_m": 210.0},
        ],
        "credits": 2,
        "evaluated_at": "2026-08-10T16:00:00Z",
    }
    session = GeoAgentSession(client)
    out = await session.places_nearby(location={"lat": 59.316, "lng": 18.075}, tags=["amenity=cafe"], limit=5)
    assert_no_coordinate_arrays(out)
    assert out["collection_id"] == "fc_1"
    assert out["count"] == 2
    assert out["evaluated_at"] == "2026-08-10T16:00:00Z"
    assert out["credits"] == 2
    assert out["items"][0]["name"] == "Drop Coffee"
    assert out["items"][0]["tags"] == {}
    assert out["items"][0]["distance_m"] == 84.0
    assert out["items"][0]["lon"] == 18.075
    assert "items_truncated" not in out
    exported = session.export_geojson("fc_1")
    assert exported["features"][0]["geometry"]["coordinates"] == [18.075, 59.316]
    assert exported["features"][0]["properties"]["distance_m"] == 84.0
    assert exported["search_origin"] == {"lat": 59.316, "lng": 18.075}
    stored = session.get("fc_1")
    assert stored["search_origin"] == {"lat": 59.316, "lng": 18.075}
    assert "search_origin" not in client.nearby


async def test_summaries_include_osm_tags():
    client = FakeClient()
    client.search = _fc(
        _feat(
            "node/1",
            18.0702,
            59.316,
            name="Pelikan",
            amenity="restaurant",
            cuisine="swedish",
        ),
        _feat(
            "node/2",
            18.071,
            59.317,
            name="Hermitage",
            amenity="restaurant",
            cuisine="vegetarian",
            **{"diet:vegan": "yes"},
        ),
    )
    session = GeoAgentSession(client)
    out = await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["amenity=restaurant"])
    assert_no_coordinate_arrays(out)
    assert out["items"][0]["tags"] == {
        "amenity": "restaurant",
        "cuisine": "swedish",
    }
    assert out["items"][1]["tags"]["cuisine"] == "vegetarian"
    assert out["items"][1]["tags"]["diet:vegan"] == "yes"
    stored = session.get(out["collection_id"])["features"][0]["properties"]["tags"]
    out["items"][0]["tags"]["cuisine"] = "mutated"
    assert stored["cuisine"] == "swedish"


async def test_vegan_count_and_names():
    client = FakeClient()
    client.search = _fc(
        _feat("node/10", 18.07, 59.32, name="Hermitage"),
        _feat("node/11", 18.071, 59.321, name="Kaffeverket"),
    )
    session = GeoAgentSession(client)
    out = await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["amenity=restaurant", "diet:vegan=yes"])
    assert_no_coordinate_arrays(out)
    assert out["count"] == 2
    assert out["evaluated_at"] == "2026-08-10T18:00:00Z"
    assert [i["name"] for i in out["items"]] == ["Hermitage", "Kaffeverket"]


async def test_places_search_rejects_bbox_and_location_or_neither():
    session = GeoAgentSession(FakeClient())
    with pytest.raises(ValueError, match="not both"):
        await session.places_search(
            bbox="18.05,59.31,18.10,59.33",
            location={"lat": 59.316, "lng": 18.075},
            radius=800,
        )
    with pytest.raises(ValueError, match="requires bbox"):
        await session.places_search()


async def test_restaurants_near_stations_pairs():
    client = FakeClient()
    session = GeoAgentSession(client)
    client.search = _fc(
        _feat("node/r1", 18.0702, 59.316, name="Pelikan", amenity="restaurant", cuisine="swedish")
    )
    restaurants = await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["amenity=restaurant"])
    client.search = _fc(
        _feat("node/s1", 18.07, 59.316, name="Medborgarplatsen", railway="station")
    )
    stations = await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["railway=station"])
    pairs = session.nearest_within(restaurants["collection_id"], stations["collection_id"], max_distance_m=150)
    assert_no_coordinate_arrays(pairs)
    assert pairs["count"] == 1
    assert pairs["items"][0]["name"] == "Pelikan"
    assert pairs["items"][0]["tags"] == {
        "amenity": "restaurant",
        "cuisine": "swedish",
    }
    assert pairs["items"][0]["nearest_name"] == "Medborgarplatsen"
    assert pairs["items"][0]["nearest_tags"] == {
        "railway": "station",
    }
    assert pairs["items"][0]["distance_m"] < 150
    assert pairs["items"][0]["lon"] == 18.0702
    assert pairs["items"][0]["lat"] == 59.316
    assert pairs["items"][0]["nearest_lon"] == 18.07
    assert pairs["items"][0]["nearest_lat"] == 59.316
    exported = session.export_geojson(pairs["collection_id"])
    ids = {f["id"] for f in exported["features"]}
    assert ids == {"node/r1", "node/s1"}
    primary = next(f for f in exported["features"] if f["id"] == "node/r1")
    secondary = next(f for f in exported["features"] if f["id"] == "node/s1")
    assert primary["properties"]["nearest_id"] == "node/s1"
    assert primary["properties"]["distance_m"] < 150
    assert secondary["properties"]["pair_primary_id"] == "node/r1"


async def test_nearest_within_keeps_every_primary_and_caps_items():
    client = FakeClient()
    session = GeoAgentSession(client)
    client.search = _fc(*[_feat(f"node/r{i}", 18.0702, 59.316, name=f"R{i}") for i in range(45)])
    restaurants = await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["amenity=restaurant"])
    client.search = _fc(_feat("node/s1", 18.07, 59.316, name="Medborgarplatsen"))
    stations = await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["railway=station"])
    pairs = session.nearest_within(restaurants["collection_id"], stations["collection_id"], max_distance_m=150)
    assert_no_coordinate_arrays(pairs)
    assert pairs["count"] == 45
    assert len(pairs["items"]) == SUMMARY_ITEM_CAP
    assert pairs["items_truncated"] is True


async def test_nearest_within_rejects_over_comparison_cap(monkeypatch):
    monkeypatch.setattr("osmfeatures.mcp._mcp_session.MAX_COMPARISONS", 20)
    client = FakeClient()
    session = GeoAgentSession(client)
    client.search = _fc(*[_feat(f"node/r{i}", 18.0702, 59.316, name=f"R{i}") for i in range(5)])
    restaurants = await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["amenity=restaurant"])
    client.search = _fc(*[_feat(f"node/s{i}", 18.07, 59.316, name=f"S{i}") for i in range(5)])
    stations = await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["railway=station"])
    with pytest.raises(ValueError, match=r"5×5 comparisons"):
        session.nearest_within(restaurants["collection_id"], stations["collection_id"], max_distance_m=150)


async def test_pairs_within_two_sets_and_self_join():
    client = FakeClient()
    session = GeoAgentSession(client)
    client.search = _fc(
        _feat("node/r1", 18.0702, 59.316, name="Pelikan"),
        _feat("node/r2", 18.0703, 59.316, name="Other"),
    )
    restaurants = await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["amenity=restaurant"])
    client.search = _fc(_feat("node/s1", 18.07, 59.316, name="Medborgarplatsen"))
    stations = await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["railway=station"])
    pairs = session.pairs_within(
        restaurants["collection_id"], stations["collection_id"], max_distance_m=150
    )
    assert_no_coordinate_arrays(pairs)
    assert pairs["count"] == 2
    self_pairs = session.pairs_within(
        restaurants["collection_id"], restaurants["collection_id"], max_distance_m=150
    )
    assert self_pairs["count"] == 1
    ids = {self_pairs["items"][0]["id"], self_pairs["items"][0]["nearest_id"]}
    assert ids == {"node/r1", "node/r2"}


async def test_open_at_clock_filter():
    client = FakeClient()
    client.search = _fc(
        _feat("node/1", 18.07, 59.316, name="Open Bar", status="open"),
        _feat("node/2", 18.071, 59.316, name="Closed Bar", status="closed"),
        _feat("node/3", 18.072, 59.316, name="Unknown Pub", status="unknown"),
    )
    session = GeoAgentSession(client)
    page = await session.places_search(
        location={"lat": 59.316, "lng": 18.075},
        radius=1200,
        tags=["amenity=bar|amenity=pub"],
        as_of="2026-08-10T20:00:00",
        open_now=False,
    )
    assert_no_coordinate_arrays(page)
    assert page["evaluated_at"] == "2026-08-10T18:00:00Z"
    opened = session.filter_open(page["collection_id"])
    assert_no_coordinate_arrays(opened)
    assert opened["count"] == 1
    assert opened["evaluated_at"] == "2026-08-10T18:00:00Z"
    assert opened["items"][0]["name"] == "Open Bar"
    assert client.calls[0][1]["as_of"] == "2026-08-10T20:00:00"
    assert client.calls[0][1]["open_now"] is False


async def test_filter_open_keeps_nearby_distance():
    client = FakeClient()
    client.nearby = {
        "status": "ok",
        "items": [
            {"feature": _feat("node/1", 18.075, 59.316, name="Open Near", status="open"), "distance_m": 84.0},
            {"feature": _feat("node/2", 18.076, 59.317, name="Closed Near", status="closed"), "distance_m": 90.0},
            {"feature": _feat("node/3", 18.08, 59.32, name="Open Far", status="open"), "distance_m": 210.0},
        ],
        "credits": 3,
        "evaluated_at": "2026-08-10T16:00:00Z",
    }
    session = GeoAgentSession(client)
    nearby = await session.places_nearby(location={"lat": 59.316, "lng": 18.075}, tags=["amenity=cafe"])
    opened = session.filter_open(nearby["collection_id"])
    assert_no_coordinate_arrays(opened)
    assert opened["count"] == 2
    assert opened["evaluated_at"] == "2026-08-10T16:00:00Z"
    assert [i["name"] for i in opened["items"]] == ["Open Near", "Open Far"]
    assert opened["items"][0]["distance_m"] == 84.0
    assert opened["items"][1]["distance_m"] == 210.0
    exported = session.export_geojson(opened["collection_id"])
    assert exported["features"][0]["properties"]["distance_m"] == 84.0
    assert exported["features"][1]["properties"]["distance_m"] == 210.0
    assert exported["search_origin"] == {"lat": 59.316, "lng": 18.075}


async def test_walk_time_yes_no():
    client = FakeClient()
    client.isochrone = {
        "status": "ok",
        "geometry": SQUARE,
        "distance_m": 1680.0,
        "duration_s": 1200.0,
    }
    session = GeoAgentSession(client)
    iso = await session.routes_isochrone(origin={"lon": 18.075, "lat": 59.316}, duration_s=1200, travel_mode="WALK")
    assert_no_coordinate_arrays(iso)
    assert iso["status"] == "ok"
    assert iso["geometry_type"] == "Polygon"
    near = session.point_in_polygon(iso["collection_id"], 18.08, 59.32)
    far = session.point_in_polygon(iso["collection_id"], 18.05, 59.35)
    assert near["inside"] is True
    assert far["inside"] is False
    exported = session.export_geojson(iso["collection_id"])
    assert len(exported["features"]) == 1
    assert exported["features"][0]["geometry"]["type"] == "Polygon"
    assert exported["search_origin"] == {"lat": 59.316, "lng": 18.075}
    assert "search_origin" not in exported["features"][0]["properties"]
    assert "search_origin" not in client.isochrone


async def test_path_and_optimized_route_summary():
    client = FakeClient()
    client.path = {
        "status": "ok",
        "distance_m": 640.0,
        "duration_s": 457.0,
        "stop_distances_m": [640.0],
        "ordered_stops": [{"lon": 18.07, "lat": 59.316}, {"lon": 18.08, "lat": 59.318}],
        "geometry": {"type": "LineString", "coordinates": [[18.07, 59.316], [18.08, 59.318]]},
    }
    # Wire format from /v1/routes/optimized_path: lon/lat only, visit order.
    client.optimized = {
        "status": "ok",
        "distance_m": 1800.0,
        "duration_s": 1286.0,
        "stop_distances_m": [400.0, 500.0, 900.0],
        "ordered_stops": [
            {"lon": 18.075, "lat": 59.316},
            {"lon": 18.08, "lat": 59.32},
            {"lon": 18.07, "lat": 59.318},
        ],
        "geometry": {"type": "LineString", "coordinates": [[18.07, 59.316], [18.08, 59.32]]},
    }
    session = GeoAgentSession(client)
    path = await session.routes_path(stops=[{"lon": 18.07, "lat": 59.316}, {"lon": 18.08, "lat": 59.318}])
    assert_no_coordinate_arrays(path)
    assert path["distance_m"] == 640.0
    assert path["stop_distances_m"] == [640.0]
    assert path["ordered_stops"] == [
        {"lon": 18.07, "lat": 59.316},
        {"lon": 18.08, "lat": 59.318},
    ]
    opt = await session.routes_optimized_path(
        start={"lon": 18.075, "lat": 59.316},
        stops=[{"lon": 18.08, "lat": 59.32}, {"lon": 18.07, "lat": 59.318}],
        loop=True,
    )
    assert_no_coordinate_arrays(opt)
    assert opt["ordered_stop_count"] == 3
    assert opt["ordered_stops"] == [
        {"lon": 18.075, "lat": 59.316},
        {"lon": 18.08, "lat": 59.32},
        {"lon": 18.07, "lat": 59.318},
    ]


async def test_optimized_route_summary_keeps_id_and_lon_lat():
    client = FakeClient()
    client.optimized = {
        "status": "ok",
        "distance_m": 1800.0,
        "duration_s": 1286.0,
        "ordered_stops": [
            {"id": "start", "lon": 18.075, "lat": 59.316},
            {"id": "node/1", "name": "Bar A", "lon": 18.08, "lat": 59.32},
        ],
        "geometry": {"type": "LineString", "coordinates": [[18.075, 59.316], [18.08, 59.32]]},
    }
    session = GeoAgentSession(client)
    opt = await session.routes_optimized_path(
        start={"lon": 18.075, "lat": 59.316},
        stops=[{"lon": 18.08, "lat": 59.32}],
        loop=False,
    )
    assert_no_coordinate_arrays(opt)
    assert opt["ordered_stops"][0]["id"] == "start"
    assert opt["ordered_stops"][1]["name"] == "Bar A"
    assert opt["ordered_stops"][1]["lon"] == 18.08


async def test_route_failure_summary_keeps_reason():
    client = FakeClient()
    client.optimized = {
        "status": "no_path_within_area",
        "reason": "Could not form a complete distance matrix between stops. Retry with a larger search_buffer_m (used 500.0).",
        "search_buffer_m": 500.0,
        "credits": 7,
        "geometry": {"type": "LineString", "coordinates": []},
    }
    client.isochrone = {
        "status": "start_unreachable",
        "reason": "Start has no walkable edge within snap radius.",
        "snap_radius_m": 75.0,
        "nearest_edge_distance_m": 210.0,
        "search_buffer_m": 500.0,
    }
    session = GeoAgentSession(client)
    opt = await session.routes_optimized_path(
        start={"lon": 18.075, "lat": 59.316},
        stops=[{"lon": 18.08, "lat": 59.32}],
        travel_mode="walk",
    )
    assert_no_coordinate_arrays(opt)
    assert opt["status"] == "no_path_within_area"
    assert "search_buffer_m" in opt["reason"]
    assert opt["search_buffer_m"] == 500.0
    assert opt["credits"] == 7
    assert client.calls[-1][1]["travel_mode"] == "WALK"
    iso = await session.routes_isochrone(origin={"lon": 18.075, "lat": 59.316}, max_distance_m=800)
    assert iso["status"] == "start_unreachable"
    assert iso["reason"] == "Start has no walkable edge within snap radius."
    assert iso["snap_radius_m"] == 75.0
    assert iso["nearest_edge_distance_m"] == 210.0


async def test_travel_mode_rejects_unknown():
    session = GeoAgentSession(FakeClient())
    with pytest.raises(ValueError, match="WALK or BICYCLE"):
        await session.routes_path(
            stops=[{"lon": 18.07, "lat": 59.316}, {"lon": 18.08, "lat": 59.318}],
            travel_mode="drive",
        )


async def test_export_route_pins_matching_places():
    client = FakeClient()
    client.search = _fc(
        _feat("node/1", 18.07, 59.316, name="Akkurat", amenity="pub"),
        _feat("node/2", 18.08, 59.318, name="Oliver Twist", amenity="pub"),
        _feat("node/3", 18.09, 59.32, name="Not on crawl", amenity="pub"),
    )
    client.optimized = {
        "status": "ok",
        "distance_m": 1800.0,
        "duration_s": 1286.0,
        "ordered_stops": [
            {"lon": 18.07, "lat": 59.316},
            {"lon": 18.08, "lat": 59.318},
            {"lon": 18.07, "lat": 59.316},
        ],
        "geometry": {"type": "LineString", "coordinates": [[18.07, 59.316], [18.08, 59.318]]},
    }
    session = GeoAgentSession(client)
    await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["amenity=pub"])
    opt = await session.routes_optimized_path(
        start={"lon": 18.07, "lat": 59.316},
        stops=[{"lon": 18.08, "lat": 59.318}],
        loop=True,
    )
    exported = session.export_geojson(opt["collection_id"])
    geoms = [f["geometry"]["type"] for f in exported["features"]]
    assert geoms.count("LineString") == 1
    points = [f for f in exported["features"] if f["geometry"]["type"] == "Point"]
    assert [f["id"] for f in points] == ["node/1", "node/2"]
    assert [f["properties"]["tags"]["name"] for f in points] == ["Akkurat", "Oliver Twist"]
    assert "ordered_stops" not in exported["features"][0]["properties"]
    assert "Not on crawl" not in [f["properties"]["tags"]["name"] for f in points]
    assert opt["ordered_stops"][0]["name"] == "Akkurat"
    assert opt["ordered_stops"][1]["id"] == "node/2"


async def test_export_route_stop_points_without_places():
    client = FakeClient()
    client.path = {
        "status": "ok",
        "distance_m": 640.0,
        "duration_s": 457.0,
        "ordered_stops": [
            {"id": "start", "lon": 18.07, "lat": 59.316},
            {"id": "node/1", "name": "Bar A", "lon": 18.08, "lat": 59.318},
        ],
        "geometry": {"type": "LineString", "coordinates": [[18.07, 59.316], [18.08, 59.318]]},
    }
    session = GeoAgentSession(client)
    path = await session.routes_path(stops=[{"lon": 18.07, "lat": 59.316}, {"lon": 18.08, "lat": 59.318}])
    exported = session.export_geojson(path["collection_id"])
    points = [f for f in exported["features"] if f["geometry"]["type"] == "Point"]
    assert len(points) == 2
    assert points[1]["id"] == "node/1"
    assert points[1]["properties"]["name"] == "Bar A"
    assert points[1]["properties"]["tags"]["name"] == "Bar A"


async def test_points_in_polygon_filters_search():
    client = FakeClient()
    client.search = _fc(
        _feat("node/1", 18.08, 59.32, name="Inside Cafe"),
        _feat("node/2", 18.05, 59.32, name="Outside Cafe"),
    )
    client.isochrone = {"status": "ok", "geometry": SQUARE, "distance_m": 1000.0, "duration_s": 714.0}
    session = GeoAgentSession(client)
    cafes = await session.places_search(location={"lat": 59.316, "lng": 18.075}, radius=1500, tags=["amenity=cafe"])
    iso = await session.routes_isochrone(origin={"lon": 18.075, "lat": 59.316}, max_distance_m=1000)
    inside = session.points_in_polygon(cafes["collection_id"], iso["collection_id"])
    assert_no_coordinate_arrays(inside)
    assert inside["count"] == 1
    assert inside["items"][0]["name"] == "Inside Cafe"
    exported = session.export_geojson(inside["collection_id"])
    assert exported["search_origin"] == {"lat": 59.316, "lng": 18.075}


async def test_points_in_polygon_keeps_nearby_distance():
    client = FakeClient()
    client.nearby = {
        "status": "ok",
        "items": [
            {"feature": _feat("node/1", 18.08, 59.32, name="Inside Near"), "distance_m": 84.0},
            {"feature": _feat("node/2", 18.05, 59.32, name="Outside Near"), "distance_m": 210.0},
        ],
        "evaluated_at": "2026-08-10T16:00:00Z",
    }
    client.isochrone = {"status": "ok", "geometry": SQUARE, "distance_m": 1000.0, "duration_s": 714.0}
    session = GeoAgentSession(client)
    nearby = await session.places_nearby(location={"lat": 59.316, "lng": 18.075}, tags=["amenity=cafe"])
    iso = await session.routes_isochrone(origin={"lon": 18.075, "lat": 59.316}, max_distance_m=1000)
    inside = session.points_in_polygon(nearby["collection_id"], iso["collection_id"])
    assert_no_coordinate_arrays(inside)
    assert inside["count"] == 1
    assert inside["items"][0]["name"] == "Inside Near"
    assert inside["items"][0]["distance_m"] == 84.0
    exported = session.export_geojson(inside["collection_id"])
    assert exported["features"][0]["properties"]["distance_m"] == 84.0
    assert exported["search_origin"] == {"lat": 59.316, "lng": 18.075}


async def test_count_summarizes_histogram():
    extra = [{"value": f"x{i}", "count": 1} for i in range(SUMMARY_ITEM_CAP)]
    client = FakeClient()
    client.count_result = {
        "groups": [{"value": "pub", "count": 412}] + extra,
        "total": 412 + SUMMARY_ITEM_CAP,
        "truncated": False,
    }
    session = GeoAgentSession(client)
    out = await session.count(
        group_by="amenity",
        bbox="17.8,59.2,18.2,59.4",
        tags=["amenity=pub"],
    )
    assert_no_coordinate_arrays(out)
    assert "collection_id" not in out
    assert "items_truncated" not in out
    assert out["total"] == 412 + SUMMARY_ITEM_CAP
    assert out["truncated"] is False
    assert len(out["groups"]) == 1 + SUMMARY_ITEM_CAP
    assert out["groups"][0] == {"value": "pub", "count": 412}
    assert out["groups"][-1] == extra[-1]
    assert client.calls[0] == (
        "count",
        {
            "group_by": "amenity",
            "bbox": "17.8,59.2,18.2,59.4",
            "location": None,
            "radius": None,
            "type": None,
            "way_shape": None,
            "tags": ["amenity=pub"],
            "within": None,
            "limit": None,
            "disable_budget_warning": False,
        },
    )


def _bin(lon: float, lat: float, count: int) -> dict:
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [lon, lat]},
        "properties": {"count": count},
    }


async def test_density_stores_bins_and_summarizes_scalars():
    client = FakeClient()
    features = [_bin(18.1, 59.3, 40)] + [_bin(18.0 + i * 0.01, 59.2, 1) for i in range(SUMMARY_ITEM_CAP)]
    client.density_result = {
        "type": "FeatureCollection",
        "features": features,
        "total": 80,
        "truncated": False,
        "response_headers": {"X-Usage-Credits-Charged": "12"},
    }
    session = GeoAgentSession(client)
    out = await session.density(
        bbox="-26,33,52,72",
        tags=["place"],
        cell_deg=0.1,
        disable_budget_warning=True,
        save_as="europe_place",
    )
    assert_no_coordinate_arrays(out)
    assert out["collection_id"] == "europe_place"
    assert out["count"] == 1 + SUMMARY_ITEM_CAP
    assert out["total"] == 80
    assert out["truncated"] is False
    assert out["items_truncated"] is True
    assert out["items"][0] == {"lon": 18.1, "lat": 59.3, "count": 40}
    assert len(out["items"]) == SUMMARY_ITEM_CAP
    assert "coordinates" not in out["items"][0]
    exported = session.export_geojson(out["collection_id"])
    assert exported["features"][0]["properties"]["count"] == 40
    assert exported["kind"] == "density"
    assert exported["total"] == 80
    assert client.calls[0][0] == "density"
    assert client.calls[0][1]["cell_deg"] == 0.1
    assert client.calls[0][1]["disable_budget_warning"] is True
    assert client.calls[0][1]["tags"] == ["place"]
    assert out["response_headers"] == {"X-Usage-Credits-Charged": "12"}


async def test_density_summarizes_typed_collection():
    client = FakeClient()
    client.density_result = DensityFeatureCollection.from_api(
        {
            "type": "FeatureCollection",
            "features": [_bin(18.1, 59.3, 40)],
            "total": 40,
            "truncated": False,
        }
    )
    session = GeoAgentSession(client)
    out = await session.density(bbox="18.06,59.32,18.09,59.34", tags=["amenity"])
    assert_no_coordinate_arrays(out)
    assert out["total"] == 40
    assert out["items"] == [{"lon": 18.1, "lat": 59.3, "count": 40}]
    exported = session.export_geojson(out["collection_id"])
    assert exported["kind"] == "density"
    assert exported["type"] == "FeatureCollection"


async def test_query_and_details_summaries():
    client = FakeClient()
    client.query_result = _fc(_feat("way/1", 18.07, 59.32, name="Tantolunden"))
    client.details = {
        "status": "ok",
        "feature": _feat("node/1", 18.075, 59.316, name="Drop Coffee", status="open"),
        "credits": 1,
        "evaluated_at": "2026-08-10T16:00:00Z",
        "timezone": "Europe/Stockholm",
    }
    session = GeoAgentSession(client)
    parks = await session.query(bbox="18.05,59.31,18.10,59.33", tags=["leisure=park"], way_shape="polygon")
    assert_no_coordinate_arrays(parks)
    assert parks["count"] == 1
    assert client.calls[0][1]["centroid"] is True
    detail = await session.places_details("node", 1)
    assert_no_coordinate_arrays(detail)
    assert detail["item"]["name"] == "Drop Coffee"
    assert detail["item"]["tags"] == {}
    assert detail["evaluated_at"] == "2026-08-10T16:00:00Z"
    assert detail["timezone"] == "Europe/Stockholm"
    assert detail["credits"] == 1
    exported = session.export_geojson(detail["collection_id"])
    assert exported["features"][0]["id"] == "node/1"
    assert exported["features"][0]["geometry"]["coordinates"] == [18.075, 59.316]


async def test_query_summaries_forward_api_properties_without_coordinates():
    client = FakeClient()
    park = _poly_feat(
        "way/10",
        SQUARE,
        name="Park",
        centroid=(18.08, 59.32),
        area_m2=7687.2368003257,
    )
    park["properties"]["osm_id"] = "way/10"
    park["properties"]["extra_metric"] = 42
    path = _poly_feat(
        "way/11",
        {
            "type": "LineString",
            "coordinates": [[18.07, 59.31], [18.09, 59.33]],
        },
        name="Path",
        length_m=5021.5,
    )
    client.query_result = _fc(park, path, _feat("node/12", 18.08, 59.32, name="Bench"))
    session = GeoAgentSession(client)
    out = await session.query(bbox="18.05,59.31,18.10,59.33", tags=["leisure=park"])
    assert_no_coordinate_arrays(out)
    by_id = {item["id"]: item for item in out["items"]}
    assert by_id["way/10"]["area_m2"] == pytest.approx(7687.2368003257)
    assert "osm_id" not in by_id["way/10"]
    assert by_id["way/10"]["extra_metric"] == 42
    assert "centroid" not in by_id["way/10"]
    assert "length_m" not in by_id["way/10"]
    assert by_id["way/11"]["length_m"] == pytest.approx(5021.5)
    assert "area_m2" not in by_id["way/11"]
    assert "area_m2" not in by_id["node/12"]
    assert "length_m" not in by_id["node/12"]


async def test_query_summaries_include_has_more():
    client = FakeClient()
    truncated = OSMFeatureCollection(
        features=[OSMFeature.from_dict(_feat("way/1", 18.07, 59.32, name="Park A"))],
        meta=ResponseMeta(returned=1, has_more=True),
    )
    client.query_result = truncated
    session = GeoAgentSession(client)
    page = await session.query(bbox="18.05,59.31,18.10,59.33", tags=["leisure=park"])
    assert page["has_more"] is True
    assert client.calls[-1][0] == "query"


async def test_query_forwards_within():
    client = FakeClient()
    fc = _fc(_feat("node/1", 18.07, 59.32, name="Cafe"))
    client.query_result = fc
    session = GeoAgentSession(client)
    await session.query(within="relation/155790", type="node", tags=["amenity"])
    assert client.calls[0][0] == "query"
    assert client.calls[0][1]["within"] == "relation/155790"
    assert client.calls[0][1]["limit"] is None
    assert client.calls[0][1]["auto_split"] is False
    assert "timeout" not in client.calls[0][1]
    await session.query(within="relation/155790", type="node", tags=["amenity"], limit=50)
    assert client.calls[-1][1]["limit"] == 50


async def test_query_forwards_auto_split():
    client = FakeClient()
    client.query_result = _fc(_feat("way/1", 18.07, 59.32, name="Tantolunden"))
    session = GeoAgentSession(client)
    await session.query(
        bbox="18.05,59.31,18.10,59.33",
        tags=["leisure=park"],
        auto_split=True,
    )
    assert client.calls[0][1]["auto_split"] is True


async def test_places_search_forwards_auto_split():
    client = FakeClient()
    client.search = _fc(_feat("node/1", 18.07, 59.32, name="Cafe"))
    session = GeoAgentSession(client)
    await session.places_search(
        bbox="18.05,59.31,18.10,59.33",
        tags=["amenity=cafe"],
        auto_split=True,
    )
    assert client.calls[0][1]["auto_split"] is True
    assert "timeout" not in client.calls[0][1]


async def test_places_search_does_not_retry_bbox_area():
    client = FakeClient()
    client.search_errors = [
        OSMFeaturesAPIError(
            "API error (HTTP 400): bbox area 5.009167 exceeds the tagged tier limit 0.040000",
            400,
        )
    ]
    session = GeoAgentSession(client)
    with pytest.raises(OSMFeaturesAPIError, match="bbox area"):
        await session.places_search(
            bbox="17.24,58.48,20.00,60.30", tags=["amenity=cafe"]
        )
    assert len(client.calls) == 1
    assert client.calls[0][1]["auto_split"] is False


async def test_query_does_not_retry_result_too_large():
    client = FakeClient()
    client.query_errors = [
        OSMFeaturesAPIError("API error (HTTP 400): result_too_large", 400)
    ]
    session = GeoAgentSession(client)
    with pytest.raises(OSMFeaturesAPIError, match="result_too_large"):
        await session.query(bbox="18.05,59.31,18.10,59.33", tags=["leisure=park"])
    assert len(client.calls) == 1
    assert client.calls[0][1]["auto_split"] is False


async def test_query_does_not_retry_bbox_area():
    client = FakeClient()
    client.query_errors = [
        OSMFeaturesAPIError(
            "API error (HTTP 400): bbox area 5.009167 exceeds the tagged tier limit 0.040000",
            400,
        )
    ]
    session = GeoAgentSession(client)
    with pytest.raises(OSMFeaturesAPIError, match="bbox area"):
        await session.query(bbox="17.24,58.48,20.00,60.30", tags=["leisure=park"])
    assert len(client.calls) == 1
    assert client.calls[0][1]["auto_split"] is False


async def test_query_summary_caps_items_not_count():
    client = FakeClient()
    client.query_result = _fc(*[_feat(f"way/{i}", 18.07, 59.32, name=f"Park {i}") for i in range(45)])
    client.search = _fc(*[_feat(f"node/{i}", 18.07, 59.32, name=f"Cafe {i}") for i in range(45)])
    session = GeoAgentSession(client)
    parks = await session.query(bbox="18.05,59.31,18.10,59.33", tags=["leisure=park"])
    assert parks["count"] == 45
    assert len(parks["items"]) == SUMMARY_ITEM_CAP
    assert parks["items_truncated"] is True
    cafes = await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["amenity=cafe"])
    assert cafes["count"] == 45
    assert len(cafes["items"]) == SUMMARY_ITEM_CAP
    assert cafes["items_truncated"] is True


async def test_query_polygons_join_via_centroid():
    client = FakeClient()
    client.query_result = _fc(
        _poly_feat("way/park", SQUARE, name="Tantolunden", centroid=(18.0702, 59.316)),
        _poly_feat("way/far", WEST_SQUARE, name="Far Park", centroid=(18.01, 59.32)),
    )
    session = GeoAgentSession(client)
    parks = await session.query(bbox="18.00,59.31,18.10,59.33", tags=["leisure=park"], way_shape="polygon")
    client.search = _fc(_feat("node/s1", 18.07, 59.316, name="Medborgarplatsen"))
    stations = await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["railway=station"])
    pairs = session.nearest_within(parks["collection_id"], stations["collection_id"], max_distance_m=150)
    assert_no_coordinate_arrays(pairs)
    assert pairs["count"] == 1
    assert pairs["items"][0]["name"] == "Tantolunden"
    assert parks["items"][0]["lon"] == 18.0702


async def test_point_in_polygon_query_collection():
    client = FakeClient()
    client.query_result = _fc(_poly_feat("way/park", SQUARE, name="Tantolunden", centroid=(18.08, 59.32)))
    session = GeoAgentSession(client)
    parks = await session.query(bbox="18.05,59.31,18.10,59.33", tags=["leisure=park"], way_shape="polygon")
    inside = session.point_in_polygon(parks["collection_id"], 18.08, 59.32)
    outside = session.point_in_polygon(parks["collection_id"], 18.05, 59.32)
    assert inside["inside"] is True
    assert outside["inside"] is False


async def test_points_in_polygon_uses_centroid_fallback():
    client = FakeClient()
    client.query_result = _fc(
        _poly_feat("way/in", SQUARE, name="Inside Park", centroid=(18.08, 59.32)),
        _poly_feat("way/out", WEST_SQUARE, name="Outside Park", centroid=(18.01, 59.32)),
    )
    client.isochrone = {"status": "ok", "geometry": SQUARE, "distance_m": 1000.0, "duration_s": 714.0}
    session = GeoAgentSession(client)
    parks = await session.query(bbox="18.00,59.31,18.10,59.33", tags=["leisure=park"], way_shape="polygon")
    iso = await session.routes_isochrone(origin={"lon": 18.075, "lat": 59.316}, max_distance_m=1000)
    inside = session.points_in_polygon(parks["collection_id"], iso["collection_id"])
    assert_no_coordinate_arrays(inside)
    assert inside["count"] == 1
    assert inside["items"][0]["name"] == "Inside Park"


async def test_unknown_collection_and_missing_polygon():
    session = GeoAgentSession(FakeClient())
    with pytest.raises(KeyError, match="fc_9"):
        session.get("fc_9")
    client = FakeClient()
    client.search = _fc(_feat("node/1", 18.07, 59.32, name="Cafe"))
    session = GeoAgentSession(client)
    page = await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["amenity=cafe"])
    with pytest.raises(ValueError, match="Polygon"):
        session.point_in_polygon(page["collection_id"], 18.07, 59.32)


async def test_export_geojson_file_returns_path_not_geometry(tmp_path):
    client = FakeClient()
    client.details = {
        "status": "ok",
        "feature": _feat("node/1", 18.075, 59.316, name="Drop Coffee", status="open"),
    }
    session = GeoAgentSession(client)
    detail = await session.places_details("node", 1)
    out = session.export_geojson_file(detail["collection_id"], directory=tmp_path)
    assert_no_coordinate_arrays(out)
    assert out["collection_id"] == detail["collection_id"]
    assert out["feature_count"] == 1
    saved = json.loads((tmp_path / f"maplark-{detail['collection_id']}.geojson").read_text())
    assert saved["features"][0]["geometry"]["coordinates"] == [18.075, 59.316]


async def test_session_store_evicts_lru_collections():
    client = FakeClient()
    client.search = _fc(_feat("node/1", 18.07, 59.32, name="Cafe"))
    session = GeoAgentSession(client, max_collections=2)
    first = await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["amenity=cafe"])
    second = await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["amenity=cafe"])
    session.get(first["collection_id"])
    third = await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["amenity=cafe"])
    session.get(first["collection_id"])
    session.get(third["collection_id"])
    with pytest.raises(KeyError):
        session.get(second["collection_id"])

    unused = GeoAgentSession(client, max_collections=2)
    a = await unused.places_search(bbox="18.05,59.31,18.10,59.33", tags=["amenity=cafe"])
    b = await unused.places_search(bbox="18.05,59.31,18.10,59.33", tags=["amenity=cafe"])
    c = await unused.places_search(bbox="18.05,59.31,18.10,59.33", tags=["amenity=cafe"])
    with pytest.raises(KeyError):
        unused.get(a["collection_id"])
    unused.get(b["collection_id"])
    unused.get(c["collection_id"])


async def test_save_as_names_collection_from_planner():
    client = FakeClient()
    client.search = _fc(
        _feat("node/1", 18.07, 59.316, name="Open Bar", status="open"),
        _feat("node/2", 18.071, 59.316, name="Closed Bar", status="closed"),
    )
    session = GeoAgentSession(client)
    page = await session.places_search(
        bbox="18.05,59.31,18.10,59.33",
        tags=["amenity=pub"],
        as_of="2026-08-10T20:00:00",
        save_as="pubs",
    )
    assert page["collection_id"] == "pubs"
    opened = session.filter_open("pubs", save_as="open_pubs")
    assert opened["collection_id"] == "open_pubs"
    assert opened["count"] == 1
    assert session.get("pubs") is not None


async def test_save_as_reuse_keeps_earlier_collection():
    client = FakeClient()
    session = GeoAgentSession(client)
    client.search = _fc(_feat("node/1", 13.4, 52.5, name="Noon Pub", amenity="pub"))
    noon = await session.places_search(
        bbox="13.3,52.4,13.5,52.6",
        tags=["amenity=pub"],
        as_of="2026-08-10T12:00:00",
        save_as="pubs",
    )
    client.search = _fc(_feat("node/2", 13.41, 52.51, name="Evening Pub", amenity="pub", status="open"))
    evening = await session.places_search(
        bbox="13.3,52.4,13.5,52.6",
        tags=["amenity=pub"],
        as_of="2026-08-10T18:00:00",
        save_as="pubs",
    )
    assert noon["collection_id"] == "pubs"
    assert evening["collection_id"] == "pubs_2"
    assert session.get("pubs")["features"][0]["properties"]["tags"]["name"] == "Noon Pub"
    assert session.get("pubs_2")["features"][0]["properties"]["tags"]["name"] == "Evening Pub"
    assert session.latest_collection_id() == "pubs_2"
    opened = session.filter_open()
    assert opened["items"][0]["name"] == "Evening Pub"

    client.search = _fc(_feat("node/3", 13.42, 52.52, name="Late Pub", amenity="pub"))
    taken = await session.places_search(
        bbox="13.3,52.4,13.5,52.6",
        tags=["amenity=pub"],
        save_as="pubs_2",
    )
    assert taken["collection_id"] == "pubs_2_2"
    assert session.get("pubs_2")["features"][0]["properties"]["tags"]["name"] == "Evening Pub"
    third = await session.places_search(
        bbox="13.3,52.4,13.5,52.6",
        tags=["amenity=pub"],
        save_as="pubs",
    )
    assert third["collection_id"] == "pubs_3"
    assert session.get("pubs")["features"][0]["properties"]["tags"]["name"] == "Noon Pub"


async def test_filter_open_defaults_to_latest_collection():
    client = FakeClient()
    client.search = _fc(
        _feat("node/1", 18.07, 59.316, name="Open Bar", status="open"),
        _feat("node/2", 18.071, 59.316, name="Closed Bar", status="closed"),
    )
    session = GeoAgentSession(client)
    with pytest.raises(KeyError, match="no stored places collection"):
        session.filter_open()
    await session.places_search(
        bbox="18.05,59.31,18.10,59.33",
        tags=["amenity=pub"],
        as_of="2026-08-10T20:00:00",
    )
    opened = session.filter_open()
    assert opened["count"] == 1
    assert opened["items"][0]["name"] == "Open Bar"
    with pytest.raises(ValueError, match="invalid collection_id"):
        await session.places_search(
            bbox="18.05,59.31,18.10,59.33",
            tags=["amenity=pub"],
            save_as="../secret",
        )


async def test_save_as_slugifies_hyphens_and_spaces():
    client = FakeClient()
    client.search = _fc(_feat("node/1", 18.07, 59.316, name="Pub"))
    session = GeoAgentSession(client)
    spaced = await session.places_search(
        bbox="18.05,59.31,18.10,59.33",
        tags=["amenity=pub"],
        save_as="pubs in Berlin",
    )
    assert spaced["collection_id"] == "pubs_in_Berlin"
    hyphen = await session.places_search(
        bbox="18.05,59.31,18.10,59.33",
        tags=["amenity=pub"],
        save_as="open-pubs",
    )
    assert hyphen["collection_id"] == "open_pubs"


async def test_save_as_long_reuse_does_not_alias_prefix():
    client = FakeClient()
    client.search = _fc(_feat("node/1", 18.07, 59.316, name="Pub"))
    session = GeoAgentSession(client)
    long_id = "a" * 64
    first = await session.places_search(
        bbox="18.05,59.31,18.10,59.33", tags=["amenity=pub"], save_as=long_id
    )
    second = await session.places_search(
        bbox="18.05,59.31,18.10,59.33", tags=["amenity=pub"], save_as=long_id
    )
    assert first["collection_id"] == long_id
    assert second["collection_id"] != long_id
    assert second["collection_id"].startswith("s_")
    assert session.get(long_id) is not None
    assert session.get(second["collection_id"]) is not None


async def test_filter_open_rejects_join_and_route():
    client = FakeClient()
    session = GeoAgentSession(client)
    client.search = _fc(
        _feat("node/1", 18.0702, 59.316, name="Pelikan"),
        _feat("node/2", 18.0703, 59.316, name="Other"),
    )
    restaurants = await session.places_search(
        bbox="18.05,59.31,18.10,59.33", tags=["amenity=restaurant"]
    )
    client.search = _fc(_feat("node/s1", 18.07, 59.316, name="Medborgarplatsen"))
    stations = await session.places_search(
        bbox="18.05,59.31,18.10,59.33", tags=["railway=station"]
    )
    pairs = session.nearest_within(
        restaurants["collection_id"], stations["collection_id"], max_distance_m=150
    )
    with pytest.raises(ValueError, match="nearest_within"):
        session.filter_open(pairs["collection_id"])
    client.isochrone = {
        "status": "ok",
        "geometry": SQUARE,
        "distance_m": 1000.0,
        "duration_s": 714.0,
    }
    iso = await session.routes_isochrone(origin={"lon": 18.075, "lat": 59.316}, max_distance_m=1000)
    with pytest.raises(ValueError, match="route or isochrone"):
        session.filter_open(iso["collection_id"])
    with pytest.raises(ValueError, match="points_in_polygon"):
        session.points_in_polygon(pairs["collection_id"], iso["collection_id"])


async def test_filter_open_omitted_id_skips_later_route():
    client = FakeClient()
    client.search = _fc(
        _feat("node/1", 18.07, 59.316, name="Open Bar", status="open"),
        _feat("node/2", 18.071, 59.316, name="Closed Bar", status="closed"),
    )
    client.path = {
        "status": "ok",
        "distance_m": 640.0,
        "duration_s": 457.0,
        "ordered_stops": [{"lon": 18.07, "lat": 59.316}, {"lon": 18.08, "lat": 59.318}],
        "geometry": {"type": "LineString", "coordinates": [[18.07, 59.316], [18.08, 59.318]]},
    }
    session = GeoAgentSession(client)
    pubs = await session.places_search(
        bbox="18.05,59.31,18.10,59.33",
        tags=["amenity=pub"],
        as_of="2026-08-10T20:00:00",
    )
    path = await session.routes_path(
        stops=[{"lon": 18.07, "lat": 59.316}, {"lon": 18.08, "lat": 59.318}]
    )
    assert session.latest_collection_id() == path["collection_id"]
    opened = session.filter_open()
    assert opened["count"] == 1
    assert opened["items"][0]["name"] == "Open Bar"
    assert session.get(pubs["collection_id"]) is not None
    only_route = GeoAgentSession(client)
    await only_route.routes_path(
        stops=[{"lon": 18.07, "lat": 59.316}, {"lon": 18.08, "lat": 59.318}]
    )
    with pytest.raises(KeyError, match="no stored places collection"):
        only_route.filter_open()


async def test_invoke_client_prefers_async_methods():
    class AsyncOnly:
        def __init__(self) -> None:
            self.called = 0

        async def places_search_async(self, **kwargs):
            self.called += 1
            return _fc(_feat("node/1", 18.07, 59.316, name="Drop Coffee"))

    client = AsyncOnly()
    session = GeoAgentSession(client)
    out = await session.places_search(
        bbox="18.05,59.31,18.10,59.33", tags=["amenity=cafe"]
    )
    assert client.called == 1
    assert out["items"][0]["name"] == "Drop Coffee"


async def test_export_geojson_file_defaults_to_latest(tmp_path):
    client = FakeClient()
    client.search = _fc(_feat("node/1", 18.07, 59.32, name="Cafe"))
    session = GeoAgentSession(client)
    first = await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["amenity=cafe"])
    second = await session.places_search(
        bbox="18.05,59.31,18.10,59.33", tags=["amenity=cafe"], save_as="cafes"
    )
    out = session.export_geojson_file(directory=tmp_path)
    assert out["collection_id"] == second["collection_id"] == "cafes"
    named = session.export_geojson_file(first["collection_id"], directory=tmp_path)
    assert named["collection_id"] == first["collection_id"]


def test_place_item_drops_bare_coordinates_property() -> None:
    feat = {
        "type": "Feature",
        "id": "node/9",
        "geometry": {"type": "Point", "coordinates": [18.075, 59.316]},
        "properties": {
            "name": "Drop Coffee",
            "coordinates": [18.075, 59.316],
            "centroid": {"type": "Point", "coordinates": [18.075, 59.316]},
        },
    }
    item = _place_item(feat)
    assert "coordinates" not in item
    assert "centroid" not in item
    assert item["name"] == "Drop Coffee"
    assert (item["lon"], item["lat"]) == (18.075, 59.316)
    assert_no_coordinate_arrays(item)


def test_place_item_drops_duplicate_fields() -> None:
    feat = {
        "type": "Feature",
        "id": "node/9",
        "geometry": {"type": "Point", "coordinates": [18.075, 59.316]},
        "properties": {
            "osm_id": "node/9",
            "openNow": True,
            "tags": {
                "name": "Drop Coffee",
                "cuisine": "coffee_shop",
                "website": "https://drop.example",
                "opening_hours": "Mo-Su 08:00-18:00",
            },
        },
    }
    item = _place_item(feat)
    assert item["id"] == "node/9"
    assert item["name"] == "Drop Coffee"
    assert item["openNow"] is True
    assert "osm_id" not in item
    assert item["website"] == "https://drop.example"
    assert item["tags"] == {"cuisine": "coffee_shop"}
    assert feat["properties"]["tags"]["name"] == "Drop Coffee"  # source untouched


def test_place_item_promotes_contact_website_and_keeps_a_different_one() -> None:
    def feat(tags):
        return {
            "type": "Feature",
            "id": "node/9",
            "geometry": {"type": "Point", "coordinates": [18.075, 59.316]},
            "properties": {"tags": tags},
        }

    contact = _place_item(
        feat({"contact:website": "  https://cafe.example  ", "contact:facebook": "https://fb.example"})
    )
    assert contact["website"] == "https://cafe.example"
    assert contact["tags"] == {"contact:facebook": "https://fb.example"}

    both = _place_item(
        feat({"website": "https://official.example", "contact:website": "https://other.example"})
    )
    assert both["website"] == "https://official.example"
    assert both["tags"] == {"contact:website": "https://other.example"}

    blank = _place_item(feat({"website": "  ", "amenity": "cafe"}))
    assert "website" not in blank
    assert blank["tags"]["website"] == "  "
    script = _place_item(feat({"website": "javascript:alert(1)", "amenity": "cafe"}))
    assert "website" not in script
    assert script["tags"]["website"] == "javascript:alert(1)"
    bare = _place_item(feat({"website": "cafe.example/menu"}))
    assert bare["website"] == "https://cafe.example/menu"
    assert "website" not in bare["tags"]


def test_place_item_keeps_hours_without_open_now_and_distinct_osm_id() -> None:
    feat = {
        "type": "Feature",
        "id": "node/9",
        "geometry": {"type": "Point", "coordinates": [18.075, 59.316]},
        "properties": {"osm_id": 123, "tags": {"opening_hours": "24/7"}},
    }
    item = _place_item(feat)
    assert item["osm_id"] == 123
    assert item["tags"] == {"opening_hours": "24/7"}


@pytest.mark.asyncio
async def test_export_keeps_full_tags_after_item_slimming():
    client = FakeClient()
    feat = _feat("node/1", 18.07, 59.32, name="Drop Coffee", amenity="cafe", opening_hours="24/7")
    feat["properties"]["openNow"] = True
    client.search = _fc(feat)
    session = GeoAgentSession(client)
    out = await session.places_search(bbox="18.05,59.31,18.10,59.33", tags=["amenity=cafe"])
    assert "name" not in out["items"][0]["tags"]
    exported = session.export_geojson(out["collection_id"])
    tags = exported["features"][0]["properties"]["tags"]
    assert tags["name"] == "Drop Coffee"
    assert tags["opening_hours"] == "24/7"
    mapped = geojson_for_map(exported)
    props = mapped["features"][0]["properties"]
    assert props["name"] == "Drop Coffee"
    assert props["osm_id"] == "node/1"


def test_place_item_keeps_tags_name_when_property_name_empty_or_different() -> None:
    def feat(prop_name):
        return {
            "type": "Feature",
            "id": "node/9",
            "geometry": {"type": "Point", "coordinates": [18.075, 59.316]},
            "properties": {"name": prop_name, "tags": {"name": "Drop Coffee"}},
        }

    empty = _place_item(feat(""))
    assert empty["name"] == "Drop Coffee"
    assert "name" not in empty["tags"]
    differs = _place_item(feat("Other"))
    assert differs["name"] == "Other"
    assert differs["tags"]["name"] == "Drop Coffee"


def test_place_item_drops_numeric_osm_id_matching_id_suffix() -> None:
    feat = {
        "type": "Feature",
        "id": "node/9",
        "geometry": {"type": "Point", "coordinates": [18.075, 59.316]},
        "properties": {"osm_id": 9},
    }
    assert "osm_id" not in _place_item(feat)
    feat["properties"]["osm_id"] = 10
    assert _place_item(feat)["osm_id"] == 10


def test_overpass_page_keeps_tags_when_vertices_exceed_max_chars():
    from osmfeatures.mcp._mcp_session import _overpass_page

    vertices = [{"lat": 59.1, "lon": 18.1}] * 40
    payload = {
        "elements": [{
            "type": "relation",
            "id": 7,
            "tags": {"name": "Boundary"},
            "bounds": {"minlat": 59.0, "minlon": 18.0, "maxlat": 59.2, "maxlon": 18.2},
            "members": [
                {"type": "way", "ref": 9, "role": "outer", "geometry": vertices},
                "not-a-dict",
            ],
        }]
    }
    slim = _overpass_page(payload, 0, 500)
    row = json.loads(slim.split("\n")[-1])
    assert row["tags"]["name"] == "Boundary"
    assert row["bounds"]["minlat"] == 59.0
    assert row["members"][0] == {"type": "way", "ref": 9, "role": "outer"}
    assert row["members"][1] == "not-a-dict"
    assert "geometry" not in row
    assert "geometry omitted" in slim
    assert "vertex list exceeds" not in slim

    asked = _overpass_page(payload, 0, 500, geometry=True)
    row = json.loads(asked.split("\n")[-1])
    assert row["tags"]["name"] == "Boundary"
    assert row["members"][0] == {"type": "way", "ref": 9, "role": "outer"}
    assert "vertex list exceeds max_chars" in asked

    full = _overpass_page(payload, 0, 20_000, geometry=True)
    row = json.loads(full.split("\n")[-1])
    assert row["members"][0]["geometry"][0] == {"lat": 59.1, "lon": 18.1}
    assert "vertex list exceeds" not in full

    huge = {
        "elements": [{
            "type": "way",
            "id": 1,
            "tags": {"name": "x" * 80},
            "geometry": [{"lat": 59.1, "lon": 18.1}] * 30,
        }]
    }
    stubbed = _overpass_page(huge, 0, 80, geometry=True)
    reduced = json.loads(stubbed.split("\n")[-1])
    assert reduced == {"type": "way", "id": 1, "omitted_chars": reduced["omitted_chars"]}
    assert "tags" not in reduced
    assert "reduced to type, id, and omitted_chars" in stubbed
    assert "vertex list exceeds" not in stubbed


@pytest.mark.asyncio
async def test_overpass_offset_stays_free_after_a_store(monkeypatch):
    from osmfeatures.mcp import _mcp_session

    monkeypatch.setattr(_mcp_session, "_STORE_MAX_FEATURES", 3)

    class Client:
        def __init__(self) -> None:
            self.n = 0

        def overpass(self, data: str) -> dict:
            self.n += 1
            return {"elements": [{"type": "node", "id": i, "lat": 1.0, "lon": 2.0} for i in range(4)]}

    client = Client()
    session = _mcp_session.GeoAgentSession(client=client)
    query = "[out:json];node(1);out;"
    await session.overpass(query, max_chars=80)
    session._put({"type": "FeatureCollection", "features": [{}] * 2}, save_as="a")
    session._put({"type": "FeatureCollection", "features": [{}] * 2}, save_as="b")
    assert list(session._store) == ["b"]
    page = await session.overpass(query, offset=3, max_chars=80)
    assert client.n == 1
    assert "no credits" in page
    assert json.loads(page.split("\n")[-1])["id"] == 3
    with pytest.raises(ValueError, match="save_as"):
        await session.overpass(query, save_as="ring")
    assert client.n == 1
    # geometry=true at offset 0 re-reads the stored body.
    again = await session.overpass(query, geometry=True, max_chars=80)
    assert client.n == 1
    assert "no credits" in again


@pytest.mark.asyncio
async def test_overpass_drops_vertices_over_the_store_cap(monkeypatch):
    from osmfeatures.mcp import _mcp_session

    monkeypatch.setattr(_mcp_session, "_STORE_MAX_FEATURES", 3)

    class Client:
        def __init__(self) -> None:
            self.n = 0

        def overpass(self, data: str) -> dict:
            self.n += 1
            return {
                "elements": [{
                    "type": "way",
                    "id": 1,
                    "tags": {"name": "Ring"},
                    "geometry": [{"lat": 1.0, "lon": 2.0}] * 5,
                }]
            }

    client = Client()
    session = _mcp_session.GeoAgentSession(client=client)
    query = "[out:json];way(1);out geom;"
    page = await session.overpass(query)
    assert client.n == 1
    assert "session store" in page
    assert '"geometry"' not in page
    assert json.loads(page.split("\n")[-1])["tags"]["name"] == "Ring"
    again = await session.overpass(query, geometry=True)
    assert client.n == 1
    assert "session store" in again
    assert '"geometry"' not in again


def test_store_counts_route_vertices(monkeypatch):
    from osmfeatures.mcp import _mcp_session

    monkeypatch.setattr(_mcp_session, "_STORE_MAX_FEATURES", 5)
    session = _mcp_session.GeoAgentSession(client=None)
    line = {"type": "LineString", "coordinates": [[0.0, 0.0]] * 6}
    session._put({"status": "ok", "geometry": line}, save_as="route_a")
    assert list(session._store) == ["route_a"]
    session._put(
        {"status": "ok", "geometry": {"type": "LineString", "coordinates": [[1.0, 1.0]] * 6}},
        save_as="route_b",
    )
    assert list(session._store) == ["route_b"]


def test_store_feature_cap(monkeypatch):
    from osmfeatures.mcp import _mcp_session

    monkeypatch.setattr(_mcp_session, "_STORE_MAX_FEATURES", 3)
    session = _mcp_session.GeoAgentSession(client=None)

    def fc(n):
        return {"type": "FeatureCollection", "features": [{}] * n}

    session._put(fc(2), save_as="a")
    session._put(fc(1), save_as="b")
    session._put(fc(1), save_as="c")
    assert list(session._store) == ["b", "c"]
    session._put(fc(9), save_as="big")
    assert list(session._store) == ["big"]


def test_store_big_collection_keeps_small_join_inputs(monkeypatch):
    from osmfeatures.mcp import _mcp_session

    monkeypatch.setattr(_mcp_session, "_STORE_MAX_FEATURES", 100)
    session = _mcp_session.GeoAgentSession(client=None)

    def fc(n):
        return {"type": "FeatureCollection", "features": [{}] * n}

    cafes = session._put(fc(4))
    roads = session._put(fc(80))
    bars = session._put(fc(3))
    # Over the cap: the largest older collection goes, not the oldest.
    rivers = session._put(fc(30))
    assert list(session._store) == [cafes, bars, rivers]
    # A collection over the cap alone keeps older ones within the reserve (10).
    huge = session._put(fc(500))
    assert list(session._store) == [cafes, bars, huge]
    session.get(cafes)
    assert roads not in session._store


def test_read_collection_pages():
    from osmfeatures.mcp._mcp_session import GeoAgentSession

    session = GeoAgentSession(client=None)
    features = [
        {"type": "Feature", "id": f"node/{i}", "properties": {"tags": {"amenity": "cafe", "x": "y"}},
         "geometry": {"type": "Point", "coordinates": [0, 0]}}
        for i in range(2)
    ]
    cid = session._put({"type": "FeatureCollection", "features": features})
    page = session.read_collection(cid, limit=1, tags=["amenity"])
    assert page["count"] == 2 and page["next_offset"] == 1
    rest = session.read_collection(offset=1, tags=["amenity"])
    assert rest["items"][0]["id"] == "node/1" and rest["items"][0]["tags"] == {"amenity": "cafe"}
    assert "next_offset" not in rest
    pair = {"feature": features[0], "nearest": features[1], "distance_m": 0.0}
    session._put({"type": "PairList", "pairs": [pair]})
    joined = session.read_collection(tags=["amenity"])
    assert joined["items"][0]["nearest_id"] == "node/1"
    assert joined["items"][0]["tags"] == {"amenity": "cafe"}
    assert joined["items"][0]["nearest_tags"] == {"amenity": "cafe"}
