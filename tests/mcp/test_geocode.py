"""MapLark geocode (no live HTTP)."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import responses as rsps

from osmfeatures._geocode import (
    NOMINATIM_REVERSE_PATH,
    NOMINATIM_SEARCH_PATH,
    NOMINATIM_STATUS_PATH,
)
from osmfeatures.async_client import AsyncOSMFeaturesClient
from osmfeatures.mcp._mcp_session import GeoAgentSession, assert_no_coordinate_arrays
from osmfeatures.models import OSMFeaturesAPIError
from osmfeatures.retry import RetryConfig
from tests.conftest import BASE_URL, FAKE_API_KEY

GEOCODE_URL = f"{BASE_URL}{NOMINATIM_SEARCH_PATH}"
REVERSE_URL = f"{BASE_URL}{NOMINATIM_REVERSE_PATH}"
STATUS_URL = f"{BASE_URL}{NOMINATIM_STATUS_PATH}"

_REVERSE_HIT = {
    "lat": "59.325",
    "lon": "18.071",
    "display_name": "Gamla stan, Stockholm, Sverige",
    "boundingbox": ["59.322", "59.328", "18.063", "18.080"],
    "osm_type": "relation",
    "osm_id": 1234567,
}


@rsps.activate
def test_geocode_maps_bbox_and_point(client):
    rsps.add(
        rsps.GET,
        GEOCODE_URL,
        json=[
            {
                "lat": "59.3123782",
                "lon": "18.0697558",
                "display_name": "Södermalm, Stockholm, Sverige",
                "boundingbox": ["59.3032122", "59.3213931", "18.0260682", "18.1071724"],
                "osm_type": "relation",
                "osm_id": 2017432,
            }
        ],
    )
    out = client.geocode("Södermalm, Stockholm")
    assert out["status"] == "ok"
    place = out["place"]
    assert place["lat"] == pytest.approx(59.3123782)
    assert place["lon"] == pytest.approx(18.0697558)
    assert place["bbox"] == "18.0260682,59.3032122,18.1071724,59.3213931"
    assert place["label"] == "Södermalm, Stockholm, Sverige"
    assert place["osm_type"] == "relation"
    assert place["osm_id"] == 2017432
    req = rsps.calls[0].request
    parsed = parse_qs(urlsplit(req.url).query)
    assert parsed["q"] == ["Södermalm, Stockholm"]
    assert parsed["format"] == ["json"]
    assert parsed["limit"] == ["1"]
    assert req.headers["Authorization"] == "Bearer sk-test-1234"
    assert req.url.startswith(GEOCODE_URL)


@rsps.activate
def test_geocode_empty_and_no_hits(client):
    assert client.geocode("  ") == {
        "status": "no_results",
        "reason": "Empty query.",
        "place": None,
    }
    assert len(rsps.calls) == 0
    rsps.add(rsps.GET, GEOCODE_URL, json=[])
    out = client.geocode("nowhere-that-exists-xyz")
    assert out["status"] == "no_results"
    assert out["place"] is None


async def test_geocode_async_uses_nominatim_search():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json=[
                {
                    "lat": "59.33",
                    "lon": "18.07",
                    "display_name": "Stockholm",
                    "boundingbox": ["59.2", "59.4", "17.8", "18.2"],
                }
            ],
        )

    client = AsyncOSMFeaturesClient(
        api_key=FAKE_API_KEY,
        base_url=BASE_URL,
        retry_config=RetryConfig(max_retries=0),
    )
    client._client = httpx.AsyncClient(
        headers=client._headers,
        transport=httpx.MockTransport(handler),
    )
    async with client:
        out = await client.geocode_async("Stockholm")
    assert out["status"] == "ok"
    assert out["place"]["bbox"] == "17.8,59.2,18.2,59.4"
    assert seen[0].url.path == NOMINATIM_SEARCH_PATH
    assert seen[0].headers["authorization"] == "Bearer sk-test-1234"


@rsps.activate
def test_geocode_reverse_maps_bbox_and_point(client):
    rsps.add(rsps.GET, REVERSE_URL, json=_REVERSE_HIT)
    out = client.geocode_reverse(59.325, 18.071)
    assert out["status"] == "ok"
    place = out["place"]
    assert place["lat"] == pytest.approx(59.325)
    assert place["lon"] == pytest.approx(18.071)
    assert place["bbox"] == "18.063,59.322,18.080,59.328"
    assert place["label"] == "Gamla stan, Stockholm, Sverige"
    assert place["osm_type"] == "relation"
    assert place["osm_id"] == 1234567
    parsed = parse_qs(urlsplit(rsps.calls[0].request.url).query)
    assert parsed["lat"] == ["59.325"]
    assert parsed["lon"] == ["18.071"]
    assert parsed["format"] == ["json"]
    assert "zoom" not in parsed


@rsps.activate
def test_geocode_reverse_forwards_zoom_and_maps_no_hit(client):
    rsps.add(rsps.GET, REVERSE_URL, json=_REVERSE_HIT)
    client.geocode_reverse(59.325, 18.071, zoom=10)
    parsed = parse_qs(urlsplit(rsps.calls[0].request.url).query)
    assert parsed["zoom"] == ["10"]
    rsps.reset()
    rsps.add(rsps.GET, REVERSE_URL, json={"error": "Unable to geocode"})
    out = client.geocode_reverse(0, -30)
    assert out == {
        "status": "no_results",
        "reason": "Unable to geocode",
        "place": None,
    }


@rsps.activate
def test_geocode_status_ok_and_unavailable(client):
    rsps.add(
        rsps.GET,
        STATUS_URL,
        json={
            "status": 0,
            "message": "OK",
            "data_updated": "2026-01-01T00:00:00.000+0000",
        },
    )
    out = client.geocode_status()
    assert out == {
        "status": "ok",
        "message": "OK",
        "data_updated": "2026-01-01T00:00:00.000+0000",
    }
    parsed = parse_qs(urlsplit(rsps.calls[0].request.url).query)
    assert parsed["format"] == ["json"]
    rsps.reset()
    rsps.add(
        rsps.GET,
        STATUS_URL,
        json={"status": 700, "message": "Geocoder unavailable"},
        status=503,
    )
    with pytest.raises(OSMFeaturesAPIError, match="503"):
        client.geocode_status()


async def test_geocode_async_reverse_and_status():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == NOMINATIM_REVERSE_PATH:
            return httpx.Response(200, json=_REVERSE_HIT)
        if request.url.path == NOMINATIM_STATUS_PATH:
            return httpx.Response(
                200, json={"status": 0, "message": "OK", "data_updated": "2026-01-01"}
            )
        return httpx.Response(404, json={"detail": "not found"})

    client = AsyncOSMFeaturesClient(
        api_key=FAKE_API_KEY,
        base_url=BASE_URL,
        retry_config=RetryConfig(max_retries=0),
    )
    client._client = httpx.AsyncClient(
        headers=client._headers,
        transport=httpx.MockTransport(handler),
    )
    async with client:
        rev = await client.geocode_reverse_async(59.325, 18.071, zoom=14)
        health = await client.geocode_status_async()
    assert rev["status"] == "ok"
    assert rev["place"]["bbox"] == "18.063,59.322,18.080,59.328"
    assert health["status"] == "ok"
    assert seen[0].url.path == NOMINATIM_REVERSE_PATH
    assert seen[0].url.params["zoom"] == "14"
    assert seen[1].url.path == NOMINATIM_STATUS_PATH
    assert seen[1].url.params["format"] == "json"


async def test_session_geocode_does_not_store_a_collection():
    class _Client:
        def geocode(self, q: str) -> dict:
            assert q == "Södermalm"
            return {
                "status": "ok",
                "place": {
                    "label": "Södermalm, Stockholm",
                    "lon": 18.07,
                    "lat": 59.31,
                    "bbox": "18.02,59.30,18.10,59.32",
                },
            }

    session = GeoAgentSession(_Client())
    out = await session.geocode("Södermalm")
    assert_no_coordinate_arrays(out)
    assert out["place"]["bbox"].startswith("18.02")
    with pytest.raises(KeyError):
        session.get("fc_1")


async def test_session_geocode_reverse_and_status_do_not_store_a_collection():
    class _Client:
        def geocode_reverse(self, lat: float, lon: float, zoom: int | None = None) -> dict:
            assert lat == 59.325
            assert lon == 18.071
            assert zoom == 10
            return {
                "status": "ok",
                "place": {
                    "label": "Gamla stan",
                    "lon": lon,
                    "lat": lat,
                    "bbox": "18.06,59.32,18.08,59.33",
                },
            }

        def geocode_status(self) -> dict:
            return {"status": "ok", "message": "OK"}

    session = GeoAgentSession(_Client())
    rev = await session.geocode_reverse(59.325, 18.071, zoom=10)
    health = await session.geocode_status()
    assert_no_coordinate_arrays(rev)
    assert_no_coordinate_arrays(health)
    assert rev["place"]["label"] == "Gamla stan"
    assert health["status"] == "ok"
    with pytest.raises(KeyError):
        session.get("fc_1")
