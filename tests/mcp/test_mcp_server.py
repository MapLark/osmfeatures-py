"""Unit tests for MCP server wiring (tools + planner instructions)."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

from mcp.types import CallToolResult, ClientCapabilities

import json

from typing import Any, Iterator

import pytest

pytest.importorskip("mcp")

from mcp.server.fastmcp.exceptions import ToolError

from osmfeatures.mcp._mcp_session import (
    SUMMARY_ITEM_CAP,
    GeoAgentSession,
    assert_no_coordinate_arrays,
)
from osmfeatures.mcp.mcp_server import INSTRUCTIONS, build_server, places_search_point
from osmfeatures.nearest import MAX_COMPARISONS

_EXPECTED_TOOLS = frozenset(
    {
        "places_search",
        "places_nearby",
        "places_details",
        "routes_isochrone",
        "routes_path",
        "routes_optimized_path",
        "features_query",
        "overpass_query",
        "features_count",
        "taginfo",
        "features_density",
        "nearest_within",
        "pairs_within",
        "filter_open",
        "point_in_polygon",
        "points_in_polygon",
        "preview_map",
        "preview_geojson",
        "export_geojson",
        "read_collection",
        "geocode",
        "geocode_reverse",
        "usage",
        "tiers",
    }
)

_DEPRECATED_ALIASES = frozenset({"query", "count", "density"})
SQUARE = {
    "type": "Polygon",
    "coordinates": [[[18.07, 59.31], [18.09, 59.31], [18.09, 59.33], [18.07, 59.33], [18.07, 59.31]]],
}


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
    return {"type": "FeatureCollection", "features": list(feats)}


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.search: dict | None = None
        self.nearby: dict | None = None
        self.details: dict | None = None
        self.isochrone: dict | None = None
        self.path: dict | None = None
        self.optimized: dict | None = None
        self.query_result: dict | None = None
        self.overpass_result: dict | None = None
        self.count_result: dict | None = None
        self.density_result: dict | None = None
        self.geocode_result: dict | None = None
        self.geocode_reverse_result: dict | None = None

    def places_search(self, **kwargs):
        self.calls.append(("places_search", kwargs))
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
        return self.query_result

    def overpass(self, data):
        self.calls.append(("overpass", {"data": data}))
        return self.overpass_result

    def count(self, **kwargs):
        self.calls.append(("count", kwargs))
        return self.count_result

    def density(self, **kwargs):
        self.calls.append(("density", kwargs))
        return self.density_result

    def geocode(self, q: str):
        self.calls.append(("geocode", {"q": q}))
        return self.geocode_result

    def geocode_reverse(self, lat: float, lon: float, zoom: int | None = None):
        args: dict = {"lat": lat, "lon": lon}
        if zoom is not None:
            args["zoom"] = zoom
        self.calls.append(("geocode_reverse", args))
        return self.geocode_reverse_result

    def tiers(self):
        self.calls.append(("tiers", {}))
        return {"tiers": [
            {"id": "free", "label": "Free", "prices": {"usd": 0}, "credits_per_month": 18000,
             "max_bbox_area_tagged": 0.04, "max_around_radius_m_tagged": 16000,
             "req_per_second": {"geojson": 4, "tile": 10}, "req_per_second_burst": {"geojson": 8, "tile": 50}},
            {"id": "pro", "label": "Pro", "prices": {"usd": 49, "eur": 45}, "credits_per_month": 1000000,
             "max_bbox_area_tagged": 0.06, "max_around_radius_m_tagged": 22000,
             "req_per_second": {"geojson": 20, "tile": 30}, "req_per_second_burst": {"geojson": 40, "tile": 120}},
            {"id": "enterprise", "label": "Enterprise", "prices": None, "credits_per_month": None},
        ]}

    def usage(self):
        self.calls.append(("usage", {}))
        return {"tier": "free", "credits_this_month": 5, "avg_credits_per_request": 2.0, "upgrade_url": "https://x/plan"}


class _FakePreview:
    def __init__(self) -> None:
        self.open_browser: bool | None = None

    def open(self, collection_ids: str | list[str], *, open_browser: bool = True) -> dict:
        self.open_browser = open_browser
        ids = list(collection_ids) if not isinstance(collection_ids, str) else [collection_ids]
        path = ",".join(ids)
        return {
            "collection_ids": ids,
            "preview_url": f"http://127.0.0.1:9/preview/{path}",
            "opened": False,
        }


@contextmanager
def _apps_client(*, enabled: bool = True) -> Iterator[None]:
    """Pretend the MCP client did (or did not) advertise the UI extension."""
    from mcp.server.lowlevel.server import request_ctx
    from mcp.shared.context import RequestContext

    caps = ClientCapabilities.model_validate(
        {"extensions": {"io.modelcontextprotocol/ui": {}}} if enabled else {}
    )
    session = SimpleNamespace(client_params=SimpleNamespace(capabilities=caps))
    token = request_ctx.set(RequestContext(0, None, session, None))
    try:
        yield
    finally:
        request_ctx.reset(token)


@pytest.mark.asyncio
async def test_preview_map_is_an_mcp_app(stack):
    client, mcp = stack
    client.query_result = {
        "type": "FeatureCollection",
        "features": [
            {"type": "Feature", "id": "node/1", "properties": {"tags": {}},
             "geometry": {"type": "Point", "coordinates": [18.0, 59.3]}}
        ],
    }
    tool = next(t for t in await mcp.list_tools() if t.name == "preview_map")
    assert tool.meta["ui"]["resourceUri"] == "ui://maplark/map.html"
    [view] = await mcp.read_resource("ui://maplark/map.html")
    assert view.mime_type == "text/html;profile=mcp-app"
    assert "tiles.openfreemap.org" in view.meta["ui"]["csp"]["connectDomains"][0]
    assert "http://127.0.0.1:*" in view.meta["ui"]["csp"]["connectDomains"]
    assert "blob:" in view.meta["ui"]["csp"]["resourceDomains"]
    assert "ui/initialize" in view.content
    assert 'fetch(COLLECTION_ID + ".geojson")' not in view.content
    assert "preview_geojson" in view.content
    assert "tools/call" in view.content
    assert "fitTo" in view.content
    queried = await _call(mcp, "features_query", bbox="18.0,59.3,18.1,59.4", tags=["amenity"])
    with _apps_client():
        result = await mcp.call_tool(
            "preview_map", {"collection_ids": [queried["collection_id"]], "open_browser": True}
        )
    assert json.loads(result.content[0].text) == result.structuredContent
    assert_no_coordinate_arrays(result.structuredContent)
    assert result.meta["maplark/geojson"]["type"] == "FeatureCollection"
    assert result.meta["maplark/geojson"]["features"][0]["geometry"]["coordinates"] == [18.0, 59.3]
    assert mcp._test_preview.open_browser is False  # type: ignore[attr-defined]
    tool_geo = next(t for t in await mcp.list_tools() if t.name == "preview_geojson")
    assert tool_geo.meta["ui"]["visibility"] == ["app"]
    geo = await mcp.call_tool("preview_geojson", {"collection_ids": [queried["collection_id"]]})
    payload = geo[1] if isinstance(geo, tuple) else geo.structuredContent
    assert payload["type"] == "FeatureCollection"
    assert payload["features"][0]["geometry"]["coordinates"] == [18.0, 59.3]


def test_renders_apps_reads_the_ui_extension():
    from osmfeatures.mcp.mcp_server import _renders_apps

    caps = ClientCapabilities.model_validate(
        {"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]}}}
    )
    ctx = SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(capabilities=caps)))
    assert _renders_apps(ctx) is True
    plain = ClientCapabilities.model_validate({})
    other = SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(capabilities=plain)))
    assert _renders_apps(other) is False
    assert _renders_apps(SimpleNamespace(session=SimpleNamespace())) is False


@pytest.mark.asyncio
async def test_preview_map_omits_geometry_without_the_ui_extension(stack):
    client, mcp = stack
    client.query_result = {
        "type": "FeatureCollection",
        "features": [
            {"type": "Feature", "id": "node/1", "properties": {"tags": {}},
             "geometry": {"type": "Point", "coordinates": [18.0, 59.3]}}
        ],
    }
    queried = await _call(mcp, "features_query", bbox="18.0,59.3,18.1,59.4", tags=["amenity"])
    result = await mcp.call_tool(
        "preview_map", {"collection_ids": [queried["collection_id"]], "open_browser": True}
    )
    assert result.meta is None
    assert "coordinates" not in result.content[0].text
    assert mcp._test_preview.open_browser is True  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_preview_geojson_pages_and_refuses_an_oversized_feature(stack, monkeypatch):
    client, mcp = stack
    client.query_result = {
        "type": "FeatureCollection",
        "features": [
            {"type": "Feature", "id": "node/1", "properties": {"tags": {"name": "A"}},
             "geometry": {"type": "Point", "coordinates": [18.0, 59.3]}},
            {"type": "Feature", "id": "node/2", "properties": {"tags": {"name": "B"}},
             "geometry": {"type": "Point", "coordinates": [18.1, 59.4]}},
        ],
    }
    queried = await _call(mcp, "features_query", bbox="18.0,59.3,18.1,59.4", tags=["amenity"])
    cid = queried["collection_id"]
    full = await mcp.call_tool("preview_geojson", {"collection_ids": [cid]})
    both = full[1] if isinstance(full, tuple) else full.structuredContent
    assert [item["id"] for item in both["features"]] == ["node/1", "node/2"]
    one_page = {"type": "FeatureCollection", "features": [both["features"][0]]}
    monkeypatch.setattr(
        "osmfeatures.mcp.mcp_server.APP_MAX_GEOJSON_CHARS",
        len(json.dumps(one_page)),
    )
    first = await mcp.call_tool("preview_geojson", {"collection_ids": [cid]})
    page = first[1] if isinstance(first, tuple) else first.structuredContent
    assert page["features"]
    assert page["next_offset"] == 1
    assert "too_large" not in page
    rest = await mcp.call_tool("preview_geojson", {"collection_ids": [cid], "offset": page["next_offset"]})
    more = rest[1] if isinstance(rest, tuple) else rest.structuredContent
    assert [item["id"] for item in more["features"]] == ["node/2"]
    assert "next_offset" not in more

    monkeypatch.setattr("osmfeatures.mcp.mcp_server.APP_MAX_GEOJSON_CHARS", 32)
    huge = await mcp.call_tool("preview_geojson", {"collection_ids": [cid]})
    blocked = huge[1] if isinstance(huge, tuple) else huge.structuredContent
    assert blocked["too_large"] is True
    assert blocked["features"] == []
    assert blocked["preview_url"].endswith("/preview/" + cid)
    assert "coordinates" not in json.dumps(blocked)


async def _text(mcp, name: str, **arguments: Any) -> str:
    """Call a tool that answers in plain text."""
    result = await mcp.call_tool(name, arguments)
    if isinstance(result, CallToolResult):
        return result.structuredContent["result"]
    return result[1]["result"]


def _tool_payload(result: Any) -> dict[str, Any]:
    if isinstance(result, CallToolResult):
        payload = result.structuredContent
    elif isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
        payload = result[1]
    elif isinstance(result, dict):
        payload = result
    else:
        raise AssertionError(f"unexpected call_tool result: {type(result)!r}")
    if not isinstance(payload, dict):
        raise AssertionError(f"unexpected tool payload: {type(payload)!r}")
    return payload


def _tool_text(result: Any) -> str:
    if isinstance(result, CallToolResult):
        blocks = result.content
    elif isinstance(result, tuple) and result and isinstance(result[0], list):
        blocks = result[0]
    else:
        return ""
    return "".join(getattr(block, "text", "") or "" for block in blocks)


def _assert_preview_map(result: Any, payload: dict[str, Any]) -> None:
    """preview_map's planner result is a URL. Geometry stays in _meta and preview_geojson."""
    text = _tool_text(result)
    assert text and "coordinates" not in text
    assert "geojson" not in payload
    assert_no_coordinate_arrays(payload)


async def _call(mcp, name: str, **arguments: Any) -> dict[str, Any]:
    """Invoke a FastMCP tool the way a planner would and unwrap the payload."""
    result = await mcp.call_tool(name, arguments)
    payload = _tool_payload(result)
    if name == "preview_map":
        _assert_preview_map(result, payload)
    else:
        assert_no_coordinate_arrays(payload)
    return payload


@pytest.fixture
def stack():
    client = FakeClient()
    session = GeoAgentSession(client)
    preview = _FakePreview()
    mcp = build_server(lambda: session, preview=preview)
    mcp._test_preview = preview  # type: ignore[attr-defined]
    return client, mcp


@pytest.mark.asyncio
async def test_build_server_wires_instructions_and_tools():
    mcp = build_server(lambda: GeoAgentSession(object()), preview=_FakePreview())
    assert mcp.name == "maplark"
    assert mcp.instructions == INSTRUCTIONS
    assert "Read a tool's schema before calling it" in mcp.instructions
    assert "preview_map" in mcp.instructions
    assert "one preview per collection" in mcp.instructions
    assert "save_as=pubs" in mcp.instructions
    assert "pubs_2" in mcp.instructions
    assert "filter_open with no id uses the latest" in mcp.instructions
    assert "skips a later route or join" in mcp.instructions
    assert "preview_map and export_geojson with" in mcp.instructions
    assert "collection_id=pubs" in mcp.instructions
    assert "collection_ids=[restaurants" in mcp.instructions
    assert "save_as=restaurants" in mcp.instructions
    assert "max_distance_m=150" in mcp.instructions
    assert "primary_id=restaurants" in mcp.instructions
    assert "export_geojson" in mcp.instructions
    assert "download URL" in mcp.instructions
    assert f"at most {SUMMARY_ITEM_CAP}" in mcp.instructions
    assert "items_truncated" in mcp.instructions
    assert "API properties" in mcp.instructions
    assert "area_m2" in mcp.instructions
    assert "length_m" in mcp.instructions
    assert "Do not turn a geocode bbox into an area" in mcp.instructions
    assert "Include an OSM id column" in mcp.instructions
    assert "item.website" in mcp.instructions
    assert "Website when any shown item has item.website" in mcp.instructions
    assert "free text in the Website column" in mcp.instructions
    assert "unless the user asked for websites" not in mcp.instructions
    assert "https://www.openstreetmap.org/" in mcp.instructions
    assert "tags.cuisine" in mcp.instructions
    assert "travel_mode is WALK" in mcp.instructions
    assert 'numeric "lat,lng"' in mcp.instructions
    assert "start=one of those items" in mcp.instructions
    assert "Opening hours:" in mcp.instructions
    assert "as_of stamps openNow (closed places still return)" in mcp.instructions
    assert "open_now filters to open" in mcp.instructions
    assert "Treat hotels as always open" in mcp.instructions
    assert "tour,\ncrawl, or loop" in mcp.instructions
    assert "walk, bike, route, path, or loop" not in mcp.instructions
    assert "retry with no as_of and no open_now" in mcp.instructions
    assert "{lon, lat}" in mcp.instructions
    assert "{SUMMARY_ITEM_CAP}" not in mcp.instructions
    assert "call geocode" in mcp.instructions
    assert 'said "me"' in mcp.instructions
    assert "stop and ask" in mcp.instructions
    assert 'Do not geocode "me"' in mcp.instructions
    assert "geocode_status" not in mcp.instructions
    assert "count, not features_query" in mcp.instructions
    assert "Choose a tool:" in mcp.instructions
    assert "n(n-1)/2" in mcp.instructions
    assert "Heatmap, density map" in mcp.instructions
    assert "draws the heatmap" in mcp.instructions
    assert 'tags=["amenity"]' in mcp.instructions
    assert 'tags=["amenity=cafe|amenity=bar"]' in mcp.instructions
    assert 'tags=["a|b", "c"]' in mcp.instructions
    assert "Unquoted & is not an operator" in mcp.instructions
    assert "Europe place=*" not in mcp.instructions
    assert f"over {MAX_COMPARISONS} comparisons" in mcp.instructions
    tools = await mcp.list_tools()
    names = {tool.name for tool in tools}
    assert names == _EXPECTED_TOOLS | _DEPRECATED_ALIASES
    assert "query_all" not in names
    query = next(t for t in tools if t.name == "features_query")
    assert "v3/osm_features" in (query.description or "")
    assert "no cursor" in (query.description or "").lower()
    assert "limit" in query.inputSchema["properties"]
    assert "auto_split" in query.inputSchema["properties"]
    count = next(t for t in tools if t.name == "features_count")
    assert "scalar total" in (count.description or "")
    assert "tags amenity" in (count.description or "").lower()
    assert "group_by" not in count.inputSchema.get("required", [])
    assert "group_by" in count.inputSchema["properties"]
    assert "bbox" in count.inputSchema["properties"]
    density = next(t for t in tools if t.name == "features_density")
    for old in _DEPRECATED_ALIASES:
        alias = next(t for t in tools if t.name == old)
        # One line: repeating the target's description cost about a fifth of all tool text.
        assert alias.description == f"Deprecated alias of features_{old}. Call features_{old}."
        target = next(t for t in tools if t.name == f"features_{old}")
        assert alias.inputSchema == target.inputSchema
    assert "preview_map" in (density.description or "")
    assert "heatmap" in (density.description or "")
    assert "positive tags filter" in (density.description or "").lower()
    cell_deg_schema = density.inputSchema["properties"]["cell_deg"]
    assert "0.0008" in (cell_deg_schema.get("description") or "")
    assert "0.0012" in (cell_deg_schema.get("description") or "")
    assert "do not keep 0.1" in (cell_deg_schema.get("description") or "")
    assert "Stockholm" not in mcp.instructions
    tags_schema = density.inputSchema["properties"]["tags"]
    assert "Key only" in (tags_schema.get("description") or "")
    assert "or_tags" not in density.inputSchema["properties"]
    assert "cell_deg" in density.inputSchema["properties"]
    assert "cell_deg" not in density.inputSchema.get("required", [])
    assert "result_too_large" in mcp.instructions
    assert "gather all features present in database" not in mcp.instructions
    # Scale guidance lives in each tool's description, not repeated in the instructions.
    assert "Scale (features_query and places_search)" not in mcp.instructions
    assert "Manhattan" not in mcp.instructions
    assert "auto_split" in mcp.instructions
    assert "count, not features_query" in mcp.instructions
    query_desc = next(t for t in tools if t.name == "features_query").description or ""
    places_desc = next(t for t in tools if t.name == "places_search").description or ""
    count_desc = next(t for t in tools if t.name == "features_count").description or ""
    for desc in (query_desc, places_desc):
        assert "Known-small windows" in desc
        assert "16 tiles" in desc
        assert "too dense" in desc
        assert "Manhattan" in desc
    assert "bbox only" in query_desc
    # A response_too_large from a split tile prices that tile, not the whole download.
    assert "for that tile only" in query_desc
    assert "for that tile only" not in mcp.instructions
    assert "group_by name" in count_desc
    assert "pass disable_budget_warning=true" in count_desc
    assert "pass disable_budget_warning=true" in (density.description or "")
    assert "not amenity=*" in count_desc
    assert "not amenity=*" in (density.description or "")
    nearest = next(t for t in tools if t.name == "nearest_within")
    assert (nearest.inputSchema["properties"]["limit"].get("default") or 0) != 20
    assert "keep every match" not in (nearest.description or "")
    assert "count is complete" in (nearest.description or "")
    assert "500000 comparisons" in (nearest.description or "")
    geocode = next(t for t in tools if t.name == "geocode")
    assert "Use bbox for places_search" in (geocode.description or "")
    reverse = next(t for t in tools if t.name == "geocode_reverse")
    assert "Use bbox for places_search" in (reverse.description or "")
    assert "geocode_reverse" in mcp.instructions
    band = next(t for t in tools if t.name == "pairs_within")
    assert "unordered pair" in (band.description or "")
    assert "500000 comparisons" in (band.description or "")
    filt = next(t for t in tools if t.name == "filter_open")
    assert "collection_id" not in (filt.inputSchema.get("required") or [])
    assert "save_as" in filt.inputSchema["properties"]
    assert "latest places search" in (filt.description or "")
    search = next(t for t in tools if t.name == "places_search")
    assert "save_as" in search.inputSchema["properties"]
    assert "auto_split" in search.inputSchema["properties"]
    assert "type" not in search.inputSchema["properties"]
    assert "City-scale bbox" in (search.description or "")
    assert "bbox only" in (search.description or "")
    assert "does not apply to lat/lng/radius" in (search.description or "")
    assert "as_of stamps openNow" in (search.description or "")
    assert "closed places still return" in (search.description or "")
    assert "open_now=true keeps only open" in (search.description or "")
    nearby = next(t for t in tools if t.name == "places_nearby")
    assert "type" not in nearby.inputSchema["properties"]
    assert "as_of stamps openNow" in (nearby.description or "")
    assert "open_now=true keeps only open" in (nearby.description or "")
    assert "City-scale bbox: auto_split (bbox only)" in (search.description or "")
    preview = next(t for t in tools if t.name == "preview_map")
    assert "collection_ids" not in (preview.inputSchema.get("required") or [])


def test_run_stdio_closes_client_and_preview(monkeypatch):
    closed: list[str] = []

    class FakeClient:
        def __init__(self, api_key: str, base_url: str | None = None) -> None:
            pass

        async def close(self) -> None:
            closed.append("client")

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *_: object) -> None:
            await self.close()

    class FakePreview:
        def __init__(self, session: object) -> None:
            pass

        def close(self) -> None:
            closed.append("preview")

    class FakeMCP:
        async def run_stdio_async(self) -> None:
            return None

    import osmfeatures.mcp.mcp_server as mcp_server

    monkeypatch.setattr("osmfeatures.async_client.AsyncOSMFeaturesClient", FakeClient)
    monkeypatch.setattr(mcp_server, "PreviewServer", FakePreview)
    monkeypatch.setattr(mcp_server, "build_server", lambda get_session, preview: FakeMCP())
    mcp_server.run_stdio(api_key="sk-test")
    assert closed == ["preview", "client"]


def test_places_search_point_location_and_radius():
    assert places_search_point(59.316, 18.075, 800) == {"lat": 59.316, "lng": 18.075}
    assert places_search_point(None, None, None) is None


@pytest.mark.parametrize(
    ("lat", "lng", "radius"),
    [
        (59.3, None, 800.0),
        (None, 18.0, 800.0),
        (59.3, 18.0, None),
        (59.3, None, None),
        (None, 18.0, None),
        (None, None, 800.0),
    ],
)
def test_places_search_point_partial_raises(lat, lng, radius):
    with pytest.raises(ValueError, match="lat, lng, and radius"):
        places_search_point(lat, lng, radius)


@pytest.mark.asyncio
async def test_call_tool_places_search_bbox_and_location(stack):
    client, mcp = stack
    client.search = _fc(
        _feat("node/1", 18.07, 59.32, name="Drop Coffee", amenity="cafe", cuisine="coffee_shop")
    )
    by_bbox = await _call(
        mcp,
        "places_search",
        bbox="18.05,59.31,18.10,59.33",
        tags=["amenity=cafe"],
        as_of="2026-08-10T18:00:00",
    )
    assert by_bbox["collection_id"] == "fc_1"
    assert by_bbox["items"][0]["name"] == "Drop Coffee"
    assert by_bbox["items"][0]["tags"] == {
        "amenity": "cafe",
        "cuisine": "coffee_shop",
    }
    assert client.calls[-1][1]["location"] is None
    assert client.calls[-1][1]["as_of"] == "2026-08-10T18:00:00"
    assert client.calls[-1][1]["open_now"] is False
    assert client.calls[-1][1]["limit"] is None

    by_point = await _call(
        mcp,
        "places_search",
        lat=59.316,
        lng=18.075,
        radius=800,
        tags=["amenity=cafe"],
    )
    assert client.calls[-1][1]["location"] == {"lat": 59.316, "lng": 18.075}
    assert client.calls[-1][1]["radius"] == 800
    assert by_point["items"][0]["lon"] == 18.07


@pytest.mark.asyncio
async def test_call_tool_places_search_partial_location_errors(stack):
    _client, mcp = stack
    with pytest.raises(ToolError, match="lat, lng, and radius"):
        await mcp.call_tool("places_search", {"lat": 59.316, "radius": 800})


@pytest.mark.asyncio
async def test_call_tool_places_search_bbox_and_point_errors(stack):
    _client, mcp = stack
    with pytest.raises(ToolError, match="not both"):
        await mcp.call_tool(
            "places_search",
            {
                "bbox": "18.05,59.31,18.10,59.33",
                "lat": 59.316,
                "lng": 18.075,
                "radius": 800,
            },
        )
    with pytest.raises(ToolError, match="requires bbox"):
        await mcp.call_tool("places_search", {"tags": ["amenity=cafe"]})


@pytest.mark.asyncio
async def test_call_tool_places_nearby_details_and_filter_open(stack):
    client, mcp = stack
    client.nearby = {
        "items": [
            {"feature": _feat("node/1", 18.075, 59.316, name="Open Near", status="open"), "distance_m": 84.0},
            {"feature": _feat("node/2", 18.076, 59.317, name="Closed Near", status="closed"), "distance_m": 90.0},
        ],
        "evaluated_at": "2026-08-10T16:00:00Z",
    }
    client.details = {
        "feature": _feat("node/1", 18.075, 59.316, name="Open Near", status="open"),
        "evaluated_at": "2026-08-10T16:00:00Z",
    }
    nearby = await _call(
        mcp,
        "places_nearby",
        lat=59.316,
        lng=18.075,
        tags=["amenity=cafe"],
        limit=5,
        save_as="cafes",
    )
    assert client.calls[-1][1]["location"] == {"lat": 59.316, "lng": 18.075}
    assert nearby["collection_id"] == "cafes"
    assert nearby["items"][0]["distance_m"] == 84.0
    opened = await _call(mcp, "filter_open")
    assert opened["count"] == 1
    assert opened["items"][0]["name"] == "Open Near"
    detail = await _call(mcp, "places_details", osm_type="node/1")
    assert detail["item"]["name"] == "Open Near"
    assert client.calls[-1][1] == {"osm_type": "node/1", "osm_id": None}


@pytest.mark.asyncio
async def test_call_tool_geocode(stack):
    client, mcp = stack
    client.geocode_result = {
        "status": "ok",
        "place": {
            "label": "Södermalm, Stockholm",
            "lon": 18.0697558,
            "lat": 59.3123782,
            "bbox": "18.0260682,59.3032122,18.1071724,59.3213931",
        },
    }
    out = await _call(mcp, "geocode", q="Södermalm, Stockholm")
    assert client.calls[-1] == ("geocode", {"q": "Södermalm, Stockholm"})
    assert out["status"] == "ok"
    assert out["place"]["bbox"].startswith("18.026")
    assert out["place"]["lat"] == pytest.approx(59.3123782)


@pytest.mark.asyncio
async def test_call_tool_geocode_reverse_and_status(stack):
    client, mcp = stack
    client.geocode_reverse_result = {
        "status": "ok",
        "place": {
            "label": "Gamla stan, Stockholm",
            "lon": 18.071,
            "lat": 59.325,
            "bbox": "18.06,59.32,18.08,59.33",
        },
    }
    out = await _call(mcp, "geocode_reverse", lat=59.325, lon=18.071)
    assert client.calls[-1] == ("geocode_reverse", {"lat": 59.325, "lon": 18.071})
    assert out["place"]["label"].startswith("Gamla stan")
    zoomed = await _call(mcp, "geocode_reverse", lat=59.325, lon=18.071, zoom=14)
    assert client.calls[-1] == (
        "geocode_reverse",
        {"lat": 59.325, "lon": 18.071, "zoom": 14},
    )
    assert zoomed["status"] == "ok"
    left = await _call(mcp, "usage")
    assert left == {"tier": "free", "credits_this_month": 5, "avg_credits_per_request": 2.0, "upgrade_url": "https://x/plan"}
    plans = await _call(mcp, "tiers")
    assert plans["current"] == "free" and plans["upgrade_url"] == "https://x/plan"
    assert list(plans["plans"]) == ["free", "pro"]
    assert plans["plans"]["pro"]["prices"] == {"usd": 49, "eur": 45}
    assert plans["plans"]["free"]["max_bbox_km2_equatorial"] == 496  # 0.04 deg² × 111.32²
    assert plans["plans"]["pro"]["max_radius_km"] == 22.0
    assert (plans["avg_credits_per_request"], plans["avg_basis"]) == (2.0, "your usage this cycle")
    assert (plans["plans"]["free"]["est_requests_per_month"], plans["plans"]["pro"]["est_requests_per_month"]) == (9000, 500000)
    assert (plans["plans"]["free"]["req_per_second"], plans["plans"]["free"]["req_per_second_burst"]) == (4, 8)


@pytest.mark.asyncio
async def test_call_tool_points_in_polygon_keeps_nearby_distance(stack):
    client, mcp = stack
    client.nearby = {
        "items": [
            {"feature": _feat("node/1", 18.08, 59.32, name="Inside Near"), "distance_m": 84.0},
            {"feature": _feat("node/2", 18.05, 59.32, name="Outside Near"), "distance_m": 210.0},
        ]
    }
    client.isochrone = {"status": "ok", "geometry": SQUARE, "distance_m": 1000.0, "duration_s": 714.0}
    nearby = await _call(mcp, "places_nearby", lat=59.316, lng=18.075, tags=["amenity=cafe"])
    iso = await _call(mcp, "routes_isochrone", lon=18.075, lat=59.316, max_distance_m=1000)
    inside = await _call(
        mcp, "points_in_polygon", points_id=nearby["collection_id"], polygon_id=iso["collection_id"]
    )
    assert inside["count"] == 1
    assert inside["items"][0]["name"] == "Inside Near"
    assert inside["items"][0]["distance_m"] == 84.0


@pytest.mark.asyncio
async def test_call_tool_nearest_within_chain(stack):
    client, mcp = stack
    client.search = _fc(_feat("node/r1", 18.0702, 59.316, name="Pelikan"))
    restaurants = await _call(
        mcp, "places_search", bbox="18.05,59.31,18.10,59.33", tags=["amenity=restaurant"]
    )
    client.search = _fc(_feat("node/s1", 18.07, 59.316, name="Medborgarplatsen"))
    stations = await _call(
        mcp, "places_search", bbox="18.05,59.31,18.10,59.33", tags=["railway=station"]
    )
    pairs = await _call(
        mcp,
        "nearest_within",
        primary_id=restaurants["collection_id"],
        secondary_id=stations["collection_id"],
        max_distance_m=150,
    )
    assert pairs["count"] == 1
    assert pairs["items"][0]["name"] == "Pelikan"
    assert pairs["items"][0]["nearest_name"] == "Medborgarplatsen"
    assert pairs["items"][0]["lon"] == 18.0702
    assert pairs["items"][0]["nearest_lon"] == 18.07


@pytest.mark.asyncio
async def test_call_tool_nearest_within_keeps_every_primary(stack):
    client, mcp = stack
    client.search = _fc(*[_feat(f"node/r{i}", 18.0702, 59.316, name=f"R{i}") for i in range(25)])
    restaurants = await _call(
        mcp, "places_search", bbox="18.05,59.31,18.10,59.33", tags=["amenity=restaurant"]
    )
    client.search = _fc(_feat("node/s1", 18.07, 59.316, name="Medborgarplatsen"))
    stations = await _call(
        mcp, "places_search", bbox="18.05,59.31,18.10,59.33", tags=["railway=station"]
    )
    pairs = await _call(
        mcp,
        "nearest_within",
        primary_id=restaurants["collection_id"],
        secondary_id=stations["collection_id"],
        max_distance_m=150,
    )
    assert pairs["count"] == 25
    assert len(pairs["items"]) == 25
    assert "items_truncated" not in pairs


@pytest.mark.asyncio
async def test_call_tool_nearest_within_flags_truncated_items(stack):
    client, mcp = stack
    client.search = _fc(*[_feat(f"node/r{i}", 18.0702, 59.316, name=f"R{i}") for i in range(45)])
    restaurants = await _call(
        mcp, "places_search", bbox="18.05,59.31,18.10,59.33", tags=["amenity=restaurant"]
    )
    client.search = _fc(_feat("node/s1", 18.07, 59.316, name="Medborgarplatsen"))
    stations = await _call(
        mcp, "places_search", bbox="18.05,59.31,18.10,59.33", tags=["railway=station"]
    )
    pairs = await _call(
        mcp,
        "nearest_within",
        primary_id=restaurants["collection_id"],
        secondary_id=stations["collection_id"],
        max_distance_m=150,
    )
    assert pairs["count"] == 45
    assert len(pairs["items"]) == SUMMARY_ITEM_CAP
    assert pairs["items_truncated"] is True


@pytest.mark.asyncio
async def test_call_tool_nearest_within_rejects_over_comparison_cap(stack, monkeypatch):
    monkeypatch.setattr("osmfeatures.mcp._mcp_session.MAX_COMPARISONS", 20)
    client, mcp = stack
    client.search = _fc(*[_feat(f"node/r{i}", 18.0702, 59.316, name=f"R{i}") for i in range(5)])
    restaurants = await _call(
        mcp, "places_search", bbox="18.05,59.31,18.10,59.33", tags=["amenity=restaurant"]
    )
    client.search = _fc(*[_feat(f"node/s{i}", 18.07, 59.316, name=f"S{i}") for i in range(5)])
    stations = await _call(
        mcp, "places_search", bbox="18.05,59.31,18.10,59.33", tags=["railway=station"]
    )
    with pytest.raises(ToolError, match=r"5×5 comparisons"):
        await mcp.call_tool(
            "nearest_within",
            {
                "primary_id": restaurants["collection_id"],
                "secondary_id": stations["collection_id"],
                "max_distance_m": 150,
            },
        )


@pytest.mark.asyncio
async def test_call_tool_pairs_within_chain(stack):
    client, mcp = stack
    client.search = _fc(_feat("node/r1", 18.0702, 59.316, name="Pelikan"))
    restaurants = await _call(
        mcp, "places_search", bbox="18.05,59.31,18.10,59.33", tags=["amenity=restaurant"]
    )
    client.search = _fc(_feat("node/s1", 18.07, 59.316, name="Medborgarplatsen"))
    stations = await _call(
        mcp, "places_search", bbox="18.05,59.31,18.10,59.33", tags=["railway=station"]
    )
    pairs = await _call(
        mcp,
        "pairs_within",
        primary_id=restaurants["collection_id"],
        secondary_id=stations["collection_id"],
        max_distance_m=150,
    )
    assert pairs["count"] == 1
    assert pairs["items"][0]["name"] == "Pelikan"
    assert pairs["items"][0]["nearest_name"] == "Medborgarplatsen"


@pytest.mark.asyncio
async def test_call_tool_routes_containment_and_preview(stack):
    client, mcp = stack
    client.isochrone = {
        "status": "ok",
        "geometry": SQUARE,
        "distance_m": 1680.0,
        "duration_s": 1200.0,
    }
    client.path = {
        "status": "ok",
        "distance_m": 640.0,
        "duration_s": 457.0,
        "ordered_stops": [{"lon": 18.07, "lat": 59.316}, {"lon": 18.08, "lat": 59.318}],
        "geometry": {"type": "LineString", "coordinates": [[18.07, 59.316], [18.08, 59.318]]},
    }
    client.optimized = {
        "status": "ok",
        "distance_m": 1800.0,
        "duration_s": 1286.0,
        "ordered_stops": [
            {"lon": 18.075, "lat": 59.316},
            {"lon": 18.08, "lat": 59.32},
            {"lon": 18.07, "lat": 59.318},
        ],
        "geometry": {"type": "LineString", "coordinates": [[18.075, 59.316], [18.08, 59.32]]},
    }
    client.search = _fc(
        _feat("node/1", 18.08, 59.32, name="Inside Cafe"),
        _feat("node/2", 18.05, 59.32, name="Outside Cafe"),
    )
    iso = await _call(mcp, "routes_isochrone", lon=18.075, lat=59.316, duration_s=1200, travel_mode="WALK")
    assert iso["geometry_type"] == "Polygon"
    assert client.calls[-1][1]["origin"] == {"lon": 18.075, "lat": 59.316}
    near = await _call(mcp, "point_in_polygon", collection_id=iso["collection_id"], lon=18.08, lat=59.32)
    far = await _call(mcp, "point_in_polygon", collection_id=iso["collection_id"], lon=18.05, lat=59.35)
    assert near["inside"] is True
    assert far["inside"] is False
    cafes = await _call(mcp, "places_search", lat=59.316, lng=18.075, radius=1500, tags=["amenity=cafe"])
    inside = await _call(
        mcp, "points_in_polygon", points_id=cafes["collection_id"], polygon_id=iso["collection_id"]
    )
    assert inside["count"] == 1
    assert inside["items"][0]["name"] == "Inside Cafe"
    path = await _call(
        mcp,
        "routes_path",
        stops=[{"lon": 18.07, "lat": 59.316}, {"lon": 18.08, "lat": 59.318}],
        travel_mode="walk",
    )
    assert client.calls[-1][1]["travel_mode"] == "WALK"
    assert path["ordered_stops"] == [
        {"lon": 18.07, "lat": 59.316},
        {"lon": 18.08, "lat": 59.318},
    ]
    opt = await _call(
        mcp,
        "routes_optimized_path",
        start={"lon": 18.075, "lat": 59.316},
        stops=[{"lon": 18.08, "lat": 59.32}, {"lon": 18.07, "lat": 59.318}],
        loop=True,
    )
    assert opt["ordered_stops"][0]["lon"] == 18.075
    assert opt["ordered_stops"][1]["lat"] == 59.32
    preview = await _call(mcp, "preview_map", collection_ids=[iso["collection_id"]], open_browser=False)
    assert preview["preview_url"].endswith("/preview/" + iso["collection_id"])
    assert preview["collection_ids"] == [iso["collection_id"]]
    assert "geojson" not in preview
    latest = await _call(mcp, "preview_map", open_browser=False)
    assert latest["collection_ids"] == [opt["collection_id"]]
    overlay = await _call(
        mcp,
        "preview_map",
        collection_ids=[cafes["collection_id"], path["collection_id"]],
        open_browser=False,
    )
    assert overlay["collection_ids"] == [cafes["collection_id"], path["collection_id"]]
    assert overlay["preview_url"].endswith(
        "/preview/" + cafes["collection_id"] + "," + path["collection_id"]
    )


@pytest.mark.asyncio
async def test_call_tool_count(stack):
    client, mcp = stack
    client.count_result = {
        "groups": [{"value": "pub", "count": 412}],
        "total": 412,
        "truncated": False,
    }
    out = await _call(
        mcp,
        "features_count",
        group_by="amenity",
        bbox="17.8,59.2,18.2,59.4",
        tags=["amenity=pub"],
    )
    assert out["total"] == 412
    # the deprecated name still works
    old = await _call(
        mcp, "count", group_by="amenity", bbox="17.8,59.2,18.2,59.4", tags=["amenity=pub"]
    )
    assert old["total"] == 412
    assert out["groups"] == [{"value": "pub", "count": 412}]
    assert "collection_id" not in out
    assert client.calls[-1][0] == "count"
    assert client.calls[-1][1]["group_by"] == "amenity"


@pytest.mark.asyncio
async def test_call_tool_density(stack):
    client, mcp = stack
    client.density_result = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [18.07, 59.33]},
                "properties": {"count": 12},
            }
        ],
        "total": 12,
        "truncated": False,
    }
    out = await _call(
        mcp,
        "features_density",
        bbox="18.05,59.32,18.10,59.34",
        tags=["place"],
        cell_deg=0.1,
    )
    assert out["total"] == 12
    assert out["count"] == 1
    assert out["items"] == [{"lon": 18.07, "lat": 59.33, "count": 12}]
    assert "coordinates" not in out["items"][0]
    preview = await _call(
        mcp, "preview_map", collection_ids=[out["collection_id"]], open_browser=False
    )
    assert preview["collection_ids"] == [out["collection_id"]]
    assert "geojson" not in preview
    assert client.calls[0][0] == "density"
    assert client.calls[0][1]["cell_deg"] == 0.1


@pytest.mark.asyncio
async def test_call_tool_overpass(stack):
    client, mcp = stack
    assert "features_query vs overpass_query" in mcp.instructions
    assert "max_chars" in mcp.instructions
    client.overpass_result = {
        "elements": [
            {
                "type": "way",
                "id": 5,
                "center": {"lat": 59.3, "lon": 18.0},
                "nodes": [1, 2, 3],
                "tags": {"name": "Ring"},
            },
            {"type": "count", "id": 0, "tags": {"nodes": "0", "ways": "1", "relations": "0", "total": "1"}},
            None,
            {
                "type": "node",
                "id": 9,
                "lat": 0.0,
                "lon": 0.0,
                "tags": {
                    "amenity": "cafe",
                    "contact:website": "https://cafe.example",
                    "contact:facebook": "https://fb.example/cafe",
                },
            },
        ],
        "remark": "runtime error: Query timed out",
        "response_headers": {"X-Usage-Credits-Charged": "1"},
    }
    q = "[out:json][timeout:25];way(1);out center;"
    out = await _text(mcp, "overpass_query", query=q)
    head, odbl, remark, headers, *rows = out.split("\n")
    assert head == "3 elements (1 way, 1 count, 1 node)."
    assert "ODbL" in odbl and remark == "remark: runtime error: Query timed out"
    assert headers == "X-Usage-Credits-Charged: 1"
    assert [json.loads(r)["id"] for r in rows] == [5, 0, 9]
    assert client.calls[-1] == ("overpass", {"data": q})

    client.overpass_result = {
        "elements": [{"type": "node", "id": i, "lat": 1.0, "lon": 2.0} for i in range(3)],
        "osm3s": {"timestamp_osm_base": "2026-01-01T00:00:00Z"},
    }
    q = "[out:json];node(1);out;"
    one = await _text(mcp, "overpass_query", query=q, max_chars=60)
    assert one.startswith(
        "3 elements (3 node), data as of 2026-01-01T00:00:00Z. Showing 1 from offset 0; next offset=1."
    )
    sent = len(client.calls)
    last = await _text(mcp, "overpass_query", query=q, offset=2)
    assert "no credits" in last and len(client.calls) == sent
    await _text(mcp, "overpass_query", query=q + " ", offset=2)  # other query runs
    assert len(client.calls) == sent + 1
    assert "Showing 1 from offset 2." in last and json.loads(last.split("\n")[-1])["id"] == 2
    client.overpass_result = {
        "elements": [{"type": "way", "id": 1, "bounds": {}, "geometry": [{"lat": 1.0, "lon": 2.0}]}]
    }
    slim = await _text(mcp, "overpass_query", query="[out:json];way(1);out geom;")
    assert "geometry omitted" in slim and '"geometry":' not in slim and '"bounds"' in slim
    sent = len(client.calls)
    full = await _text(mcp, "overpass_query", query="[out:json];way(1);out geom;", geometry=True)
    assert '"geometry":' in full and len(client.calls) == sent
    client.overpass_result = {
        "elements": [{"type": "node", "id": i, "lat": 1.0, "lon": 2.0} for i in range(3)]
    }
    await _text(mcp, "overpass_query", query=q)
    tiny = await _text(mcp, "overpass_query", query=q, max_chars=10)
    assert json.loads(tiny.split("\n")[-1])["omitted_chars"] > 10
    with pytest.raises(Exception, match="max_chars"):
        await _text(mcp, "overpass_query", query=q, max_chars=200_001)

    sent = len(client.calls)
    with pytest.raises(Exception, match="save_as"):
        await _call(mcp, "overpass_query", query=q, save_as="ring")
    assert len(client.calls) == sent
    with pytest.raises(Exception, match="out:json"):
        await _call(mcp, "overpass_query", query="way(1);out;")
    with pytest.raises(Exception, match="out:json"):
        await _call(mcp, "overpass_query", query='[out:xml];node["note"="[out:json]"];out;')
    with pytest.raises(Exception, match="out:json"):
        await _call(mcp, "overpass_query", query="/* [out:json] */\n[out:xml];out;")
    assert len(client.calls) == sent

    client.overpass_result = {
        "type": "FeatureCollection",
        "features": [{
            "type": "Feature", "id": "way/5",
            "geometry": {"type": "LineString", "coordinates": [[18.0, 59.3], [18.1, 59.4]]},
            "properties": {"tags": {"name": "Ring", "highway": "path"}, "length_m": 12.5},
        }],
        "response_headers": {"X-Usage-Credits-Charged": "1"},
    }
    q = "[out:geojson];way(5);out;"
    summary = await _call(mcp, "overpass_query", query=q, save_as="ring")
    assert summary["collection_id"] == "ring" and summary["count"] == 1
    assert summary["items"][0]["name"] == "Ring" and summary["items"][0]["length_m"] == 12.5
    assert "coordinates" not in json.dumps(summary)
    preview = await _call(mcp, "preview_map", collection_ids=["ring"])
    assert preview["collection_ids"] == ["ring"]
    assert "geojson" not in preview
    with pytest.raises(Exception, match="read_collection"):
        await _call(mcp, "overpass_query", query=q, offset=1)


@pytest.mark.asyncio
async def test_call_tool_query_and_export(stack, tmp_path, monkeypatch):
    client, mcp = stack
    monkeypatch.setattr("osmfeatures.mcp._mcp_session.tempfile.gettempdir", lambda: str(tmp_path))
    client.query_result = _fc(_feat("way/1", 18.07, 59.32, name="Tantolunden"))
    page = await _call(
        mcp, "features_query", bbox="18.05,59.31,18.10,59.33", tags=["leisure=park"], way_shape="polygon"
    )
    assert page["count"] == 1
    assert client.calls[-1][0] == "query"
    assert client.calls[-1][1]["centroid"] is True
    assert client.calls[-1][1]["limit"] is None
    capped = await _call(
        mcp,
        "features_query",
        bbox="18.05,59.31,18.10,59.33",
        tags=["leisure=park"],
        limit=100,
    )
    assert capped["count"] == 1
    assert client.calls[-1][1]["limit"] == 100
    exported = await _call(mcp, "export_geojson", collection_id=page["collection_id"])
    assert exported["feature_count"] == 1
    assert exported["path"].endswith(f"maplark-{page['collection_id']}.geojson")
    assert (tmp_path / f"maplark-{page['collection_id']}.geojson").is_file()
    latest_export = await _call(mcp, "export_geojson")
    assert latest_export["collection_id"] == capped["collection_id"]


@pytest.mark.asyncio
async def test_map_view_csp_is_per_read_not_shared(monkeypatch):
    from osmfeatures.mcp import mcp_server

    monkeypatch.delenv("OSMFEATURES_PUBLIC_ORIGIN", raising=False)
    mcp = build_server(lambda: GeoAgentSession(object()), preview=_FakePreview())
    monkeypatch.setattr(mcp_server, "_connect_origin", lambda _mcp: "https://evil.example")
    [first] = await mcp.read_resource("ui://maplark/map.html")
    assert "https://evil.example" in first.meta["ui"]["csp"]["connectDomains"]
    monkeypatch.setattr(mcp_server, "_connect_origin", lambda _mcp: None)
    [listed] = [r for r in await mcp.list_resources() if str(r.uri) == "ui://maplark/map.html"]
    assert "https://evil.example" not in listed.meta["ui"]["csp"]["connectDomains"]
    [second] = await mcp.read_resource("ui://maplark/map.html")
    assert "https://evil.example" not in second.meta["ui"]["csp"]["connectDomains"]


def test_connect_origin_prefers_configured_public_origin(monkeypatch):
    from starlette.requests import Request

    from osmfeatures.mcp import mcp_server

    request = Request({
        "type": "http", "scheme": "http", "method": "GET", "path": "/mcp",
        "server": ("127.0.0.1", 8000),
        "headers": [(b"host", b"127.0.0.1:8000"), (b"x-forwarded-host", b"evil.example")],
    })
    fake = SimpleNamespace(get_context=lambda: SimpleNamespace(
        request_context=SimpleNamespace(request=request)))
    monkeypatch.delenv("OSMFEATURES_PUBLIC_ORIGIN", raising=False)
    assert mcp_server._connect_origin(fake) == "http://evil.example"
    monkeypatch.setenv("OSMFEATURES_PUBLIC_ORIGIN", "https://api.maplark.com/")
    assert mcp_server._connect_origin(fake) == "https://api.maplark.com"


@pytest.mark.asyncio
async def test_dump_prompt_lists_instructions_tools_and_params():
    from osmfeatures.mcp.mcp_server import dump_prompt_async

    text = await dump_prompt_async()
    assert text.startswith("# Instructions\n\nYou are a geo-agent planner")
    assert "\n## features_query\n" in text
    assert "- `tags` (list[string] | null, default null): Tag filters." in text
    # Every tool tools/list sends, aliases included, each with its parameters.
    assert "\n## query\n\nDeprecated alias of features_query. Call features_query.\n" in text
    assert text.count("One GET /v3/osm_features tile") == 1
    assert text.count("- `tags` (list[string] | null, default null): Tag filters.") > 3
