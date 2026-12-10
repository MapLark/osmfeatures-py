"""Worldwide taginfo lookup: no MapLark client, no live network."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

pytest.importorskip("mcp")

from osmfeatures.mcp._mcp_session import GeoAgentSession, assert_no_coordinate_arrays
from osmfeatures.mcp._taginfo import (
    KeyQuery,
    TagQuery,
    USER_AGENT,
    parse_taginfo_query,
    taginfo_client,
    taginfo_lookup,
)
from osmfeatures.mcp.mcp_server import INSTRUCTIONS, build_server

_STATS = {
    "data_until": "2026-11-30",
    "data": [
        {"type": "all", "count": 100, "values": 12},
        {"type": "nodes", "count": 70},
        {"type": "ways", "count": 25},
        {"type": "relations", "count": 5},
    ],
}
_VALUES = {
    "data_until": "2026-11-30",
    "total": 12,
    "data": [
        {"value": "parking", "count": 40, "fraction": 0.4},
        {"value": "cafe", "count": 10, "fraction": 0.1},
        {"value": "", "count": 1, "fraction": 0.0},
    ],
}
_KEY_COMBINATIONS = {
    "data_until": "2026-11-30",
    "total": 40,
    "data": [
        {
            "other_key": "name",
            "together_count": 80,
            "to_fraction": 0.8,
            "from_fraction": 0.01,
        }
    ],
}
_TAG_COMBINATIONS = {
    "total": 15,
    "data": [
        {
            "other_key": "cuisine",
            "other_value": "coffee",
            "together_count": 3,
            "to_fraction": 0.3,
        },
        {
            "other_key": "name",
            "other_value": "",
            "together_count": 9,
            "to_fraction": 0.9,
        },
    ],
}
_KEY_PAYLOADS = {
    "/api/4/key/stats": _STATS,
    "/api/4/key/values": _VALUES,
    "/api/4/key/combinations": _KEY_COMBINATIONS,
}
_TAG_PAYLOADS = {
    "/api/4/tag/stats": _STATS,
    "/api/4/tag/combinations": _TAG_COMBINATIONS,
}


def _transport(
    payloads: dict[str, dict[str, Any]],
) -> tuple[list[httpx.Request], httpx.MockTransport]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = payloads.get(request.url.path)
        if body is None:
            return httpx.Response(404, json={"path": request.url.path})
        return httpx.Response(200, json=body)

    return seen, httpx.MockTransport(handler)


async def _call(mcp: Any, name: str, **arguments: Any) -> dict[str, Any]:
    result = await mcp.call_tool(name, arguments)
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
        payload = result[1]
    elif isinstance(result, dict):
        payload = result
    else:
        raise AssertionError(f"unexpected call_tool result: {type(result)!r}")
    assert_no_coordinate_arrays(payload)
    return payload


def test_parse_trims_a_tag():
    assert parse_taginfo_query(" amenity = cafe ") == TagQuery("amenity", "cafe")
    assert parse_taginfo_query("addr:city") == KeyQuery("addr:city")


@pytest.mark.parametrize("query", ["amenity=*", "cafés in Zürich", "", "   ", "amenity|cafe"])
async def test_bad_queries_do_not_call_taginfo(query: str):
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected HTTP {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError, match="amenity=cafe"):
            await taginfo_lookup(query, client=client)


async def test_key_returns_counts_values_and_combinations():
    seen, transport = _transport(_KEY_PAYLOADS)
    async with httpx.AsyncClient(transport=transport) as client:
        out = await taginfo_lookup("amenity", client=client)
    assert {request.url.path for request in seen} == set(_KEY_PAYLOADS)
    values = next(request for request in seen if request.url.path.endswith("/key/values"))
    assert values.url.params["key"] == "amenity"
    assert values.url.params["sortname"] == "count_all"
    assert values.url.params["sortorder"] == "desc"
    assert values.url.params["rp"] == "10"
    assert out == {
        "query": "amenity",
        "kind": "key",
        "key": "amenity",
        "data_until": "2026-11-30",
        "counts": {"all": 100, "nodes": 70, "ways": 25, "relations": 5},
        "common_values": [
            {"value": "parking", "count": 40, "fraction": 0.4, "tag": "amenity=parking"},
            {"value": "cafe", "count": 10, "fraction": 0.1, "tag": "amenity=cafe"},
        ],
        "common_values_total": 12,
        "used_with": [{"key": "name", "count": 80, "fraction": 0.8}],
        "used_with_total": 40,
        "taginfo_url": "https://taginfo.openstreetmap.org/keys/amenity",
    }


async def test_tag_skips_key_values_and_keeps_cooccurring_tags():
    seen, transport = _transport(_TAG_PAYLOADS)
    async with httpx.AsyncClient(transport=transport) as client:
        out = await taginfo_lookup("amenity=cafe", client=client)
    paths = {request.url.path for request in seen}
    assert paths == set(_TAG_PAYLOADS)
    assert "/api/4/key/values" not in paths
    assert out["kind"] == "tag"
    assert out["value"] == "cafe"
    assert out["query"] == "amenity=cafe"
    assert out["counts"]["all"] == 100
    assert out["used_with"] == [
        {"key": "cuisine", "value": "coffee", "count": 3, "fraction": 0.3},
        {"key": "name", "count": 9, "fraction": 0.9},
    ]
    assert out["used_with_total"] == 15
    assert len(out["used_with"]) < out["used_with_total"]
    assert out["taginfo_url"] == "https://taginfo.openstreetmap.org/tags/amenity=cafe"
    assert "common_values" not in out
    assert "common_values_total" not in out


async def test_missing_page_total_stays_unset():
    payloads = {
        "/api/4/key/stats": _STATS,
        "/api/4/key/values": {"data": _VALUES["data"], "total": True},
        "/api/4/key/combinations": {"data": _KEY_COMBINATIONS["data"]},
    }
    _seen, transport = _transport(payloads)
    async with httpx.AsyncClient(transport=transport) as client:
        out = await taginfo_lookup("amenity", client=client)
    assert out["common_values_total"] is None
    assert out["used_with_total"] is None
    assert out["common_values"]


async def test_limit_is_capped_at_25():
    seen, transport = _transport(_KEY_PAYLOADS)
    async with httpx.AsyncClient(transport=transport) as client:
        await taginfo_lookup("amenity", limit=100, client=client)
    assert {request.url.params.get("rp") for request in seen} == {"25", None}
    values = next(request for request in seen if request.url.path.endswith("/key/values"))
    assert values.url.params["rp"] == "25"


async def test_http_failure_is_a_tool_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "busy"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RuntimeError, match=r"taginfo request failed for /api/4/key/"):
            await taginfo_lookup("amenity", client=client)


async def test_transport_error_names_the_cause():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("name resolution failed")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RuntimeError, match=r"name resolution failed"):
            await taginfo_lookup("amenity", client=client)


async def test_one_failure_cancels_the_other_requests():
    ready = asyncio.Event()
    arrived = 0
    cancelled: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal arrived
        if request.url.path == "/api/4/key/stats":
            await ready.wait()
            return httpx.Response(503, json={"error": "busy"})
        arrived += 1
        if arrived == 2:
            ready.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(request.url.path)
            raise
        raise AssertionError(f"{request.url.path} finished after the failure")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RuntimeError, match=r"HTTP 503"):
            await asyncio.wait_for(taginfo_lookup("amenity", client=client), timeout=2)
    assert sorted(cancelled) == [
        "/api/4/key/combinations",
        "/api/4/key/values",
    ]


async def test_client_identifies_osmfeatures():
    client = taginfo_client()
    try:
        assert client.headers["user-agent"] == USER_AGENT
        assert "https://maplark.com" in client.headers["user-agent"]
    finally:
        await client.aclose()


async def test_mcp_taginfo_does_not_call_maplark(monkeypatch):
    seen, transport = _transport(_KEY_PAYLOADS)

    def factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    monkeypatch.setattr("osmfeatures.mcp._taginfo.taginfo_client", factory)

    class _Preview:
        def open(self, collection_ids: str | list[str], *, open_browser: bool = True) -> dict:
            return {"preview_url": "http://127.0.0.1/preview/x", "opened": False}

    mcp = build_server(lambda: GeoAgentSession(object()), preview=_Preview())
    out = await _call(mcp, "taginfo", query="amenity", limit=5)
    assert out["kind"] == "key"
    assert out["common_values"][0]["tag"] == "amenity=parking"
    assert out["common_values_total"] == 12
    assert len(out["common_values"]) < out["common_values_total"]
    assert out["used_with_total"] == 40
    assert {request.url.path for request in seen} == set(_KEY_PAYLOADS)
    assert "not spend credits" in INSTRUCTIONS
    assert "A count inside a named place stays features_count" in INSTRUCTIONS
    tools = await mcp.list_tools()
    tool = next(item for item in tools if item.name == "taginfo")
    assert "does not spend credits" in (tool.description or "")
    assert "use features_count" in (tool.description or "")
    assert "common_values_total" in (tool.description or "")
    assert "used_with_total" in (tool.description or "")
    assert "a row with no value is a key" in (tool.description or "")
    assert "common_values_total and used_with_total are the full" in INSTRUCTIONS
    assert "A used_with row with no value is a key" in INSTRUCTIONS
