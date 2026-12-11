"""Local MapLibre preview server (no live tiles, no browser)."""

from __future__ import annotations

import json
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest

from osmfeatures.mcp._mcp_session import GeoAgentSession, assert_no_coordinate_arrays
from osmfeatures.mcp._preview import (
    PreviewServer,
    feature_osm_id,
    geojson_for_map,
    geojson_for_map_many,
    is_density_grid,
    normalize_save_as,
    parse_collection_ids,
    preview_html,
    validate_collection_id,
)


def _feat(fid: str, lon: float, lat: float, *, name: str, **extra_tags: str) -> dict:
    return {
        "type": "Feature",
        "id": fid,
        "geometry": {"type": "Point", "coordinates": [lon, lat]},
        "properties": {"tags": {"name": name, **extra_tags}},
    }


@pytest.fixture
def preview():
    client = type("C", (), {})()
    session = GeoAgentSession(client)
    session._put(
        {
            "type": "FeatureCollection",
            "features": [
                _feat("node/1", 18.075, 59.316, name="Drop Coffee", amenity="cafe", cuisine="coffee_shop")
            ],
        }
    )
    server = PreviewServer(session)
    try:
        yield session, server
    finally:
        server.close()


def test_validate_collection_id():
    assert validate_collection_id("fc_1") == "fc_1"
    assert validate_collection_id("pubs") == "pubs"
    assert validate_collection_id("berlin_pubs") == "berlin_pubs"
    with pytest.raises(ValueError):
        validate_collection_id("../secret")
    with pytest.raises(ValueError):
        validate_collection_id("fc_1/extra")
    with pytest.raises(ValueError):
        validate_collection_id("pubs-open")
    with pytest.raises(ValueError):
        validate_collection_id("1pubs")


def test_normalize_save_as():
    assert normalize_save_as("pubs") == "pubs"
    assert normalize_save_as("pubs-open") == "pubs_open"
    assert normalize_save_as("pubs in Berlin") == "pubs_in_Berlin"
    with pytest.raises(ValueError):
        normalize_save_as("../secret")
    with pytest.raises(ValueError):
        normalize_save_as("1pubs")


def test_parse_collection_ids():
    assert parse_collection_ids("fc_1") == ["fc_1"]
    assert parse_collection_ids("fc_2,fc_1,fc_2") == ["fc_2", "fc_1"]
    assert parse_collection_ids(["fc_3", "fc_4"]) == ["fc_3", "fc_4"]
    assert parse_collection_ids("pubs,stations") == ["pubs", "stations"]
    with pytest.raises(ValueError):
        parse_collection_ids("")
    with pytest.raises(ValueError):
        parse_collection_ids("fc_1,../secret")


def test_preview_html_uses_openfreemap_and_relative_geojson():
    html = preview_html("fc_3")
    assert "tiles.openfreemap.org/styles/liberty" in html
    # The id is the last segment of the preview URL, not baked into the document.
    assert "location.pathname" in html
    assert '"fc_3"' not in html
    assert 'fetch(COLLECTION_ID + ".geojson")' in html
    assert "/collections/" not in html
    assert '"type": "FeatureCollection"' not in html
    assert "JSON.parse(tags)" in html
    assert "popupTable" in html
    assert "SKIP_PROP_KEYS" in html
    assert "openNow" in html
    assert "distance_m" in html
    assert "osm_id" in html
    assert "openstreetmap.org" in html
    assert "isWebsiteKey" in html
    assert "safeHttpHref" in html
    assert "noopener noreferrer" in html
    assert "pointLonLat" not in html
    assert "search_origin" in html
    assert "ml-origin-marker" in html
    assert "ml-popup-tags" in html
    assert "setDOMContent" in html
    assert "textContent" in html
    assert 'name="referrer" content="no-referrer"' in html
    # Origin marker popup puts lon/lat in text nodes, through the same table as features.
    assert '["lon", fc.search_origin.lng]' in html
    assert '["lat", fc.search_origin.lat]' in html
    assert 'fc.kind === "density"' in html
    assert 'id: "overlay-heat"' in html
    assert 'type: "heatmap"' in html
    assert 'id="heat-controls"' in html
    assert 'id="heat-intensity"' in html
    assert 'id="heat-radius"' in html
    assert "applyHeatPaint" in html
    assert "heatmap-intensity" in html
    assert "heatmap-radius" in html
    assert "Scale with zoom" in html
    assert 'id="bar-title"' in html
    # Dark chat hosts set body color to a light --vscode-editor-foreground.
    # The white badge must paint its own ink, including against !important host color.
    assert "color: #1a1a1a !important" in html
    assert "-webkit-text-fill-color: #1a1a1a !important" in html
    assert 'style="color:#1a1a1a;-webkit-text-fill-color:#1a1a1a"' in html


def test_geojson_for_map_marks_density_heatmap():
    fc = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [18.1, 59.3]},
                "properties": {"count": 12},
            }
        ],
        "total": 12,
        "truncated": False,
    }
    assert is_density_grid(fc)
    out = geojson_for_map(fc)
    assert out["kind"] == "density"
    assert out["total"] == 12
    assert out["truncated"] is False
    assert out["features"][0]["properties"]["count"] == 12


def test_geojson_for_map_promotes_tags_name():
    fc = {
        "type": "FeatureCollection",
        "features": [
            _feat("node/1", 18.075, 59.316, name="Drop Coffee", amenity="cafe", cuisine="coffee_shop")
        ],
        "search_origin": {"lat": 59.316, "lng": 18.075},
    }
    out = geojson_for_map(fc)
    assert out["features"][0]["properties"]["name"] == "Drop Coffee"
    assert out["features"][0]["properties"]["osm_id"] == "node/1"
    assert out["features"][0]["properties"]["tags"] == {
        "name": "Drop Coffee",
        "amenity": "cafe",
        "cuisine": "coffee_shop",
    }
    assert out["search_origin"] == {"lat": 59.316, "lng": 18.075}
    assert fc["features"][0]["properties"].get("name") is None
    assert fc["features"][0]["properties"].get("osm_id") is None


def test_feature_osm_id():
    assert feature_osm_id({"id": "node/1"}) == "node/1"
    assert feature_osm_id({"id": "WAY/99"}) == "way/99"
    assert feature_osm_id({"id": "relation/155790"}) == "relation/155790"
    assert feature_osm_id({"id": 1}) is None
    assert feature_osm_id({"id": "node/0"}) is None
    assert feature_osm_id({"id": "fc_1"}) is None


def test_preview_open_returns_url_without_geometry(preview, monkeypatch):
    session, server = preview
    monkeypatch.setattr("osmfeatures.mcp._preview.webbrowser.open", lambda url: True)
    out = server.open("fc_1", open_browser=True)
    assert_no_coordinate_arrays(out)
    assert out["collection_ids"] == ["fc_1"]
    assert out["preview_url"] == f"{server.base_url}/preview/fc_1"
    assert out["opened"] is True


def test_http_preview_and_geojson(preview):
    _session, server = preview
    with urlopen(f"{server.base_url}/preview/fc_1", timeout=2) as resp:
        html = resp.read().decode()
        assert resp.status == 200
        assert "tiles.openfreemap.org/styles/liberty" in html
        assert "search_origin" in html
        assert "SKIP_PROP_KEYS" in html
        assert 'fetch(COLLECTION_ID + ".geojson")' in html
    with urlopen(f"{server.base_url}/preview/fc_1.geojson", timeout=2) as resp:
        body = json.loads(resp.read())
        assert body["features"][0]["geometry"]["coordinates"] == [18.075, 59.316]
        assert body["features"][0]["properties"]["name"] == "Drop Coffee"
        assert body["features"][0]["properties"]["osm_id"] == "node/1"
        assert body["features"][0]["properties"]["tags"] == {
            "name": "Drop Coffee",
            "amenity": "cafe",
            "cuisine": "coffee_shop",
        }
    with urlopen(f"{server.base_url}/collections/fc_1.geojson", timeout=2) as resp:
        body = json.loads(resp.read())
        assert resp.headers.get("Access-Control-Allow-Origin") == "*"
        assert body["features"][0]["geometry"]["coordinates"] == [18.075, 59.316]
        assert body["features"][0]["properties"]["name"] == "Drop Coffee"
        assert body["features"][0]["properties"]["osm_id"] == "node/1"
        assert body["features"][0]["properties"]["tags"] == {
            "name": "Drop Coffee",
            "amenity": "cafe",
            "cuisine": "coffee_shop",
        }


def test_http_geojson_includes_search_origin():
    client = type("C", (), {})()
    session = GeoAgentSession(client)
    session._put(
        {
            "type": "FeatureCollection",
            "features": [_feat("node/1", 18.075, 59.316, name="Drop Coffee")],
            "search_origin": {"lat": 59.316, "lng": 18.075},
        }
    )
    server = PreviewServer(session)
    try:
        with urlopen(f"{server.base_url}/collections/fc_1.geojson", timeout=2) as resp:
            body = json.loads(resp.read())
        assert body["search_origin"] == {"lat": 59.316, "lng": 18.075}
    finally:
        server.close()


def test_http_unknown_and_invalid(preview):
    _session, server = preview
    with pytest.raises(HTTPError) as missing:
        urlopen(f"{server.base_url}/preview/fc_9", timeout=2)
    assert missing.value.code == 404
    with pytest.raises(HTTPError) as invalid:
        urlopen(f"{server.base_url}/preview/not-an-id", timeout=2)
    assert invalid.value.code == 404


def test_preview_unknown_collection(preview):
    _session, server = preview
    with pytest.raises(KeyError):
        server.open("fc_9", open_browser=False)


def test_http_route_geojson_pins_places_like_cafe_search():
    client = type("C", (), {})()
    session = GeoAgentSession(client)
    session._put(
        {
            "type": "FeatureCollection",
            "features": [
                _feat("node/1", 18.07, 59.316, name="Akkurat", amenity="pub"),
                _feat("node/2", 18.08, 59.318, name="Oliver Twist", amenity="pub"),
            ],
        }
    )
    session._put(
        {
            "status": "ok",
            "distance_m": 640.0,
            "ordered_stops": [
                {"lon": 18.07, "lat": 59.316},
                {"lon": 18.08, "lat": 59.318},
            ],
            "geometry": {"type": "LineString", "coordinates": [[18.07, 59.316], [18.08, 59.318]]},
        }
    )
    server = PreviewServer(session)
    try:
        with urlopen(f"{server.base_url}/collections/fc_2.geojson", timeout=2) as resp:
            body = json.loads(resp.read())
        points = [f for f in body["features"] if f["geometry"]["type"] == "Point"]
        assert len(points) == 2
        assert points[0]["properties"]["name"] == "Akkurat"
        assert points[0]["properties"]["tags"]["amenity"] == "pub"
        assert points[1]["properties"]["name"] == "Oliver Twist"
        assert any(f["geometry"]["type"] == "LineString" for f in body["features"])
    finally:
        server.close()


def test_geojson_for_map_many_concatenates_and_keeps_first_origin():
    places = {
        "type": "FeatureCollection",
        "features": [_feat("node/1", 18.075, 59.316, name="Drop Coffee")],
        "search_origin": {"lat": 59.316, "lng": 18.075},
    }
    route = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": [[18.07, 59.316], [18.08, 59.318]]},
                "properties": {"name": "walk"},
            }
        ],
    }
    out = geojson_for_map_many([places, route])
    assert [f["geometry"]["type"] for f in out["features"]] == ["Point", "LineString"]
    assert out["features"][0]["properties"]["name"] == "Drop Coffee"
    assert out["features"][0]["properties"]["osm_id"] == "node/1"
    assert out["search_origin"] == {"lat": 59.316, "lng": 18.075}


def test_http_combined_places_and_route(preview):
    session, server = preview
    session._put(
        {
            "status": "ok",
            "distance_m": 640.0,
            "geometry": {"type": "LineString", "coordinates": [[18.07, 59.316], [18.08, 59.318]]},
        }
    )
    with urlopen(f"{server.base_url}/preview/fc_1,fc_2", timeout=2) as resp:
        html = resp.read().decode()
        assert "location.pathname" in html
        assert 'fetch(COLLECTION_ID + ".geojson")' in html
    with urlopen(f"{server.base_url}/collections/fc_1,fc_2.geojson", timeout=2) as resp:
        body = json.loads(resp.read())
    kinds = {f["geometry"]["type"] for f in body["features"]}
    assert kinds == {"Point", "LineString"}
    names = [f["properties"].get("name") for f in body["features"]]
    assert "Drop Coffee" in names
    combined = server.open(["fc_1", "fc_2"], open_browser=False)
    assert combined["collection_ids"] == ["fc_1", "fc_2"]
    assert combined["preview_url"].endswith("/preview/fc_1,fc_2")


def test_http_density_geojson_is_heatmap_kind():
    client = type("C", (), {})()
    session = GeoAgentSession(client)
    session._put(
        {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [18.1, 59.3]},
                    "properties": {"count": 12},
                }
            ],
            "total": 12,
            "truncated": False,
        }
    )
    server = PreviewServer(session)
    try:
        with urlopen(f"{server.base_url}/preview/fc_1", timeout=2) as resp:
            html = resp.read().decode()
        assert 'type: "heatmap"' in html
        assert 'id="heat-intensity"' in html
        assert 'id="heat-radius"' in html
        assert "applyHeatPaint" in html
        with urlopen(f"{server.base_url}/collections/fc_1.geojson", timeout=2) as resp:
            body = json.loads(resp.read())
        assert body["kind"] == "density"
        assert body["total"] == 12
        assert body["features"][0]["properties"]["count"] == 12
        preview = server.open("fc_1", open_browser=False)
        assert_no_coordinate_arrays(preview)
    finally:
        server.close()
