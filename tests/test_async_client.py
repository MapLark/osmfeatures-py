"""Tests for AsyncOSMFeaturesClient — happy path, pagination, and retry behaviour."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from osmfeatures import (
    BinaryQueryResult,
    OSMFeaturesAuthError,
    OSMFeaturesAPIError,
    OSMFeaturesForbiddenError,
    OSMFeaturesRateLimitError,
    OSMFeaturesTooDenseError,
    OSMFeaturesTooManyTilesError,
    OSMFeatureCollection,
    RetryConfig,
)
from osmfeatures.async_client import AsyncOSMFeaturesClient
from osmfeatures.chunking import split_bbox_tiles
from tests.conftest import (
    BASE_URL,
    FAKE_API_KEY,
    FREE_TIER_MAX_LIMIT,
    make_account_tier,
    make_test_feature,
    make_feature_collection,
    features_page,
)

# ---------------------------------------------------------------------------
# Mock transport helpers
# ---------------------------------------------------------------------------

_ResponseTuple = (
    tuple[int, dict[str, Any] | bytes]
    | tuple[int, dict[str, Any] | bytes, dict[str, str]]
)


class _MockTransport(httpx.AsyncBaseTransport):
    """Queue-based async mock transport for httpx.

    Each call to ``handle_async_request`` pops the next
    ``(status, body)`` or ``(status, body, headers)`` triple.
    ``body`` may be a JSON-serializable dict or raw ``bytes``.
    """

    def __init__(self, responses: list[_ResponseTuple]) -> None:
        self._queue = list(responses)
        self._idx = 0
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self._idx >= len(self._queue):
            raise RuntimeError("_MockTransport ran out of queued responses")
        item = self._queue[self._idx]
        self._idx += 1
        if len(item) == 2:
            status, body = item
            extra_headers: dict[str, str] = {}
        else:
            status, body, extra_headers = item
        if isinstance(body, (bytes, bytearray)):
            content = bytes(body)
            default_ct = "application/octet-stream"
        else:
            content = json.dumps(body).encode()
            default_ct = "application/json"
        return httpx.Response(
            status,
            content=content,
            headers={"content-type": default_ct, **extra_headers},
            request=request,
        )

    @property
    def call_count(self) -> int:
        return self._idx


def _make_client(
    transport: _MockTransport,
    *,
    max_retries: int = 0,
) -> AsyncOSMFeaturesClient:
    """Return an AsyncOSMFeaturesClient wired to *transport*.

    By pre-populating ``_client`` we bypass the lazy ``_get_client()`` so the
    mock transport is used for every request.
    """
    client = AsyncOSMFeaturesClient(
        api_key=FAKE_API_KEY,
        base_url=BASE_URL,
        retry_config=RetryConfig(max_retries=max_retries, backoff_base=0.0, jitter=False),
    )
    # Inject the mock directly — mirrors how _get_client() would build it.
    client._client = httpx.AsyncClient(
        headers=client._headers,
        transport=transport,
    )
    return client


async def test_async_overpass_posts_form_and_returns_json():
    transport = _MockTransport([(200, {"elements": []}, {"X-Usage-Credits-Charged": "1"})])
    client = _make_client(transport)

    async with client:
        result = await client.overpass_async("[out:json];node(1);out;")

    req = transport.requests[0]
    assert req.method == "POST"
    assert req.url.path == "/api/interpreter"
    assert req.content == b"data=%5Bout%3Ajson%5D%3Bnode%281%29%3Bout%3B"
    assert result["elements"] == []
    assert result["response_headers"]["x-usage-credits-charged"] == "1"


async def test_async_overpass_rejects_non_json_settings_and_non_object_body():
    transport = _MockTransport([(200, b"[]")])
    client = _make_client(transport)

    async with client:
        with pytest.raises(ValueError, match="out:json"):
            await client.overpass_async('[out:xml];node["note"="[out:json]"];out;')
        assert transport.requests == []
        with pytest.raises(ValueError, match="JSON object"):
            await client.overpass_async("[out:json];out;")


# ---------------------------------------------------------------------------
# query()
# ---------------------------------------------------------------------------


async def test_async_query_returns_feature_collection():
    features = [make_test_feature("way/1"), make_test_feature("way/2")]
    transport = _MockTransport([(200, make_feature_collection(features))])
    client = _make_client(transport)

    async with client:
        result = await client.query_async(bbox="18.06,59.32,18.09,59.34")

    assert isinstance(result, OSMFeatureCollection)
    assert len(result.features) == 2
    assert result.features[0].id == "way/1"
    assert result.features[0].osm_type == "way"
    assert result.features[0].osm_id == 1


async def test_async_query_forwards_response_headers():
    features = [make_test_feature("way/1")]
    transport = _MockTransport(
        [
            (
                200,
                make_feature_collection(features),
                {"X-Usage-Credits-Charged": "9", "X-Returned": "1", "X-Has-More": "false"},
            )
        ]
    )
    client = _make_client(transport)

    async with client:
        result = await client.query_async(bbox="18.06,59.32,18.09,59.34")

    # httpx lowercases response header names.
    headers = {k.lower(): v for k, v in result["response_headers"].items()}
    assert headers["x-usage-credits-charged"] == "9"


async def test_async_query_sends_auth_header():
    transport = _MockTransport([(200, make_feature_collection([]))])
    client = _make_client(transport)

    async with client:
        await client.query_async(bbox="18.06,59.32,18.09,59.34")

    assert transport.requests[0].headers["authorization"] == f"Bearer {FAKE_API_KEY}"


async def test_async_query_binary_accept_returns_bytes():
    body = b"id,geometry\nway/1,POINT(18 59)\n"
    transport = _MockTransport([(200, body, {"content-type": "text/csv"})])
    client = _make_client(transport)

    async with client:
        result = await client.query_async(
            bbox="18.06,59.32,18.09,59.34",
            accept="text/csv",
        )

    assert isinstance(result, BinaryQueryResult)
    assert result.content == body
    assert transport.requests[0].headers["accept"] == "text/csv"


async def test_async_query_raises_auth_error_on_401():
    transport = _MockTransport([(401, {"error": "unauthorized"})])
    client = _make_client(transport)

    async with client:
        with pytest.raises(OSMFeaturesAuthError):
            await client.query_async(bbox="18.06,59.32,18.09,59.34")


async def test_async_query_raises_api_error_on_500():
    transport = _MockTransport([(500, {"error": "internal"})])
    client = _make_client(transport)

    async with client:
        with pytest.raises(OSMFeaturesAPIError) as exc_info:
            await client.query_async(bbox="18.06,59.32,18.09,59.34")

    assert exc_info.value.status_code == 500


async def test_async_query_meta_populated():
    transport = _MockTransport(
        [features_page([make_test_feature()], has_more=False)]
    )
    client = _make_client(transport)

    async with client:
        result = await client.query_async(bbox="18.06,59.32,18.09,59.34")

    assert result.meta.has_more is False
    assert result.meta.next_cursor is None


async def test_async_query_forwards_zoom_length_and_area_filters():
    transport = _MockTransport([(200, make_feature_collection([]))])
    client = _make_client(transport)

    async with client:
        await client.query_async(
            bbox="18.06,59.32,18.09,59.34",
            type="way",
            way_shape="line",
            zoom=11,
            min_length_m=150,
            max_length_m=1500,
            min_area_m2=400,
            max_area_m2=4000,
        )

    params = dict(transport.requests[0].url.params)
    assert params["zoom"] == "11"
    assert params["min_length_m"] == "150"
    assert params["max_length_m"] == "1500"
    assert params["min_area_m2"] == "400"
    assert params["max_area_m2"] == "4000"


async def test_async_query_sends_location_and_radius_not_around():
    transport = _MockTransport([(200, make_feature_collection([]))])
    client = _make_client(transport)

    async with client:
        await client.query_async(
            location="59.334,18.063", radius=500, tags=["amenity=cafe"]
        )

    params = dict(transport.requests[0].url.params)
    assert params["location"] == "59.334,18.063"
    assert params["radius"] == "500"
    assert "around" not in params
    assert "bbox" not in params


# ---------------------------------------------------------------------------
# query_all()
# ---------------------------------------------------------------------------


def _too_large() -> tuple[int, dict[str, Any]]:
    return (
        400,
        {
            "error": "bad_request",
            "detail": "result exceeds the 100000 feature limit",
            "status_code": 400,
            "subtype": "result_too_large",
        },
    )


def _stats_total(total: int) -> tuple[int, dict[str, Any]]:
    return (
        200,
        {
            "groups": [{"value": "yes", "count": total}],
            "total": total,
            "truncated": False,
        },
    )


def _account_tier(max_limit: int = FREE_TIER_MAX_LIMIT, *, tier_id: str = "free") -> tuple[int, dict[str, Any]]:
    return (200, make_account_tier(max_limit=max_limit, tier_id=tier_id))


def _bboxes(transport: _MockTransport, path: str) -> list[str]:
    out: list[str] = []
    for req in transport.requests:
        if req.url.path != path:
            continue
        out.append(str(req.url.params["bbox"]))
    return out


async def test_async_query_rejects_cursor():
    transport = _MockTransport([(200, make_feature_collection([]))])
    client = _make_client(transport)
    async with client:
        with pytest.raises(TypeError, match="cursor"):
            await client.query_async(bbox="18.06,59.32,18.09,59.34", cursor="abc")
    assert transport.call_count == 0


async def test_async_query_sends_disable_budget_warning():
    """v3 reads it: it lifts the response size limit (HTTP 400 response_too_large)."""
    transport = _MockTransport([(200, make_feature_collection([]))])
    client = _make_client(transport)
    async with client:
        await client.query_async(
            bbox="18.06,59.32,18.09,59.34", disable_budget_warning=True
        )
    assert dict(transport.requests[0].url.params)["disable_budget_warning"] == "true"


async def test_async_query_binary_rejects_auto_split():
    transport = _MockTransport([(200, b"id,geometry\n")])
    client = _make_client(transport)
    async with client:
        with pytest.raises(ValueError, match="GeoJSON"):
            await client.query_async(
                bbox="18.06,59.32,18.09,59.34",
                accept="application/flatgeobuf",
                auto_split=True, auto_split_skip_count=False,
            )
    assert transport.call_count == 0


async def test_async_query_bbox_tiles_requires_bbox():
    transport = _MockTransport([])
    client = _make_client(transport)
    async with client:
        with pytest.raises(ValueError, match="bbox_tiles requires bbox"):
            await client.query_async(
                within="relation/155790", bbox_tiles=2, tags=["amenity"]
            )


async def test_async_query_bbox_tiles_splits_upfront():
    bbox = "0,0,2,1"
    tiles = split_bbox_tiles(bbox, 2)
    transport = _MockTransport(
        [
            features_page([make_test_feature("way/1")]),
            features_page([make_test_feature("way/2")]),
        ]
    )
    client = _make_client(transport)
    async with client:
        result = await client.query_async(bbox=bbox, bbox_tiles=2, tags=["building"])
    assert [f.id for f in result.features] == ["way/1", "way/2"]
    assert _bboxes(transport, "/v3/osm_features") == tiles


async def test_async_query_counts_before_feature_then_jumps_density():
    bbox = "0,0,2,2"
    tiles = split_bbox_tiles(bbox, 4)
    overflow = tiles[2]
    leaves = split_bbox_tiles(overflow, 4)

    queued: list[_ResponseTuple] = [_account_tier()]

    def _count(total: int) -> None:
        queued.append(_stats_total(total))

    def _feat(fid: str) -> None:
        queued.append(features_page([make_test_feature(fid)]))

    _count(1)
    _feat("way/0")
    _count(1)
    _feat("way/1")
    _count(200_000)
    _count(1)
    _feat("way/3")
    for fid in ("way/20", "way/21", "way/22", "way/23"):
        _count(1)
        _feat(fid)
    transport = _MockTransport(queued)
    client = _make_client(transport)
    async with client:
        result = await client.query_async(
            bbox=bbox, bbox_tiles=4, tags=["building"], auto_split=True, auto_split_skip_count=False,
        )

    assert {f.id for f in result.features} == {
        "way/0", "way/1", "way/3", "way/20", "way/21", "way/22", "way/23",
    }
    feature_bboxes = _bboxes(transport, "/v3/osm_features")
    assert feature_bboxes == [tiles[0], tiles[1], tiles[3], *leaves]
    assert overflow not in feature_bboxes
    assert _bboxes(transport, "/v2/osm_features/count") == [*tiles, *leaves]


async def test_async_query_auto_split_aborts_when_match_count_exceeds_16_tiles():
    transport = _MockTransport([_account_tier(), _stats_total(3_000_000)])
    client = _make_client(transport)
    async with client:
        with pytest.raises(OSMFeaturesTooDenseError, match="too dense"):
            await client.query_async(
                bbox="0,0,20,20",
                tags=["building"],
                auto_split=True, auto_split_skip_count=False,
            )
    assert transport.call_count == 2
    assert transport.requests[0].url.path.endswith("/v1/account/tier")
    assert transport.requests[1].url.path.endswith("/v2/osm_features/count")


def _too_big(mb: float) -> _ResponseTuple:
    return (400, {"detail": f"response_too_large: This response is {mb} MB",
                  "status_code": 400, "subtype": "response_too_large"})


@pytest.mark.parametrize("skip_count", [True, False])
async def test_async_query_auto_split_raises_response_too_large_without_splitting(skip_count):
    """The size limit asks the caller whether to download that much (clip, disable_budget_warning
    or narrow). Splitting would fetch the same bytes, or more when a long feature crosses every
    tile, without that answer, so the 400 reaches the caller as-is."""
    bbox = "0,0,2,2"
    responses = [_account_tier(), _too_big(31.0)]
    if not skip_count:
        responses.insert(1, _stats_total(1))
    transport = _MockTransport(responses)
    client = _make_client(transport)
    async with client:
        with pytest.raises(OSMFeaturesAPIError, match="31.0 MB") as excinfo:
            await client.query_async(
                bbox=bbox, tags=["waterway=river"], auto_split=True,
                auto_split_skip_count=skip_count,
            )
    assert "tile" not in str(excinfo.value)  # one request: the API's numbers are the whole query
    assert _bboxes(transport, "/v3/osm_features") == [bbox]
    assert transport.call_count == len(responses)


async def test_async_query_auto_split_raises_response_too_large_on_area_split_tile():
    """A tile from the area-cap split is not halved either; the walk stops at its 400."""
    bbox = "0,0,2,2"
    halves = split_bbox_tiles(bbox, 2)
    tier = (200, make_account_tier(max_bbox_area_tagged=2.0))
    transport = _MockTransport([tier, features_page([make_test_feature("way/1")]), _too_big(31.0)])
    client = _make_client(transport)
    async with client:
        with pytest.raises(OSMFeaturesAPIError, match="response_too_large") as excinfo:
            await client.query_async(bbox=bbox, tags=["waterway=river"], auto_split=True)
    assert _bboxes(transport, "/v3/osm_features") == halves
    # The API priced one tile; the caller must not quote it as the whole download.
    message = str(excinfo.value)
    assert "31.0 MB" in message
    assert "tile 2 of 2" in message
    assert "for this tile only" in message
    assert "1 earlier tile was fetched and billed but not returned" in message
    assert excinfo.value.status_code == 400


async def test_async_query_auto_split_names_first_tile_of_split_on_response_too_large():
    """Failing on the first of several tiles: no earlier tiles to report, but the size is still per tile."""
    bbox = "0,0,2,2"
    tier = (200, make_account_tier(max_bbox_area_tagged=2.0))
    transport = _MockTransport([tier, _too_big(31.0)])
    client = _make_client(transport)
    async with client:
        with pytest.raises(OSMFeaturesAPIError) as excinfo:
            await client.query_async(bbox=bbox, tags=["waterway=river"], auto_split=True)
    message = str(excinfo.value)
    assert "tile 1 of 2" in message
    assert "earlier" not in message


async def test_async_query_auto_split_forwards_disable_budget_warning_to_every_tile():
    """The 400 tells callers to send disable_budget_warning; a tiled retry must send it on every fetch."""
    bbox = "0,0,2,2"
    halves = split_bbox_tiles(bbox, 2)
    tier = (200, make_account_tier(max_bbox_area_tagged=2.0))
    transport = _MockTransport([
        tier,
        features_page([make_test_feature("way/1")]),
        features_page([make_test_feature("way/2")]),
    ])
    client = _make_client(transport)
    async with client:
        result = await client.query_async(
            bbox=bbox, tags=["waterway=river"], auto_split=True, disable_budget_warning=True,
        )
    assert [f.id for f in result.features] == ["way/1", "way/2"]
    v3 = [r for r in transport.requests if r.url.path == "/v3/osm_features"]
    assert [r.url.params.get("bbox") for r in v3] == halves
    assert all(r.url.params.get("disable_budget_warning") == "true" for r in v3)


async def test_async_query_auto_split_uses_paid_tier_max_limit():
    bbox = "0,0,2,2"
    leaves = split_bbox_tiles(bbox, 4)
    queued: list[_ResponseTuple] = [_account_tier(1_000_000, tier_id="enterprise")]
    queued.append(_stats_total(3_000_000))
    for fid in ("way/0", "way/1", "way/2", "way/3"):
        queued.append(_stats_total(1))
        queued.append(features_page([make_test_feature(fid)]))
    transport = _MockTransport(queued)
    client = _make_client(transport)
    async with client:
        result = await client.query_async(
            bbox=bbox, tags=["building"], auto_split=True, auto_split_skip_count=False,
        )
    assert [f.id for f in result.features] == ["way/0", "way/1", "way/2", "way/3"]
    assert _bboxes(transport, "/v3/osm_features") == leaves
    assert transport.requests[0].url.path.endswith("/v1/account/tier")


async def test_async_query_auto_split_aborts_when_area_jump_exceeds_16_tiles():
    transport = _MockTransport(
        [
            _account_tier(),
            (
                400,
                {
                    "error": "bad_request",
                    "detail": (
                        "bbox area 400.000000 exceeds the tagged tier "
                        "limit 0.040000 for the 'free' tier."
                    ),
                    "status_code": 400,
                },
            )
        ]
    )
    client = _make_client(transport)
    async with client:
        with pytest.raises(OSMFeaturesTooManyTilesError, match="too large"):
            await client.query_async(
                bbox="0,0,20,20",
                tags=["building"],
                auto_split=True, auto_split_skip_count=False,
            )
    assert transport.call_count == 2
    assert transport.requests[0].url.path.endswith("/v1/account/tier")
    assert transport.requests[1].url.path.endswith("/v2/osm_features/count")


async def test_async_query_overflow_is_the_api_error():
    transport = _MockTransport([_too_large()])
    client = _make_client(transport)
    async with client:
        with pytest.raises(OSMFeaturesAPIError, match="result_too_large") as exc:
            await client.query_async(bbox="0,0,2,2", tags=["building"])
    assert "auto_split" not in str(exc.value)
    assert transport.call_count == 1


async def test_async_query_all_forwards_to_query():
    features = [make_test_feature(f"way/{i}") for i in range(3)]
    transport = _MockTransport([features_page(features, has_more=False)])
    client = _make_client(transport)

    async with client:
        result = await client.query_all_async(bbox="18.06,59.32,18.09,59.34")

    assert len(result.features) == 3
    assert transport.call_count == 1
    assert "/v3/osm_features" in str(transport.requests[0].url)


# ---------------------------------------------------------------------------
# Retry behaviour
# ---------------------------------------------------------------------------


async def test_async_retries_on_429_then_succeeds():
    """Transient 429 (rate_limit_second) should be retried and succeed."""
    fc = make_feature_collection([make_test_feature()])
    transport = _MockTransport(
        [
            (429, {"error": "too_many_requests", "subtype": "rate_limit_second", "detail": "too fast"}),
            (200, fc),
        ]
    )
    client = _make_client(transport, max_retries=3)

    async with client:
        result = await client.query_async(bbox="18.06,59.32,18.09,59.34")

    assert len(result.features) == 1
    assert transport.call_count == 2


async def test_async_retries_exhausted_raises_rate_limit_error():
    """All attempts returning 429 (retryable) should raise OSMFeaturesRateLimitError."""
    transport = _MockTransport(
        [
            (429, {"error": "too_many_requests", "subtype": "rate_limit_second", "detail": "too fast", "tier": "free"}),
            (429, {"error": "too_many_requests", "subtype": "rate_limit_second", "detail": "too fast", "tier": "free"}),
            (429, {"error": "too_many_requests", "subtype": "rate_limit_second", "detail": "too fast", "tier": "free"}),
            (429, {"error": "too_many_requests", "subtype": "rate_limit_second", "detail": "too fast", "tier": "free"}),
        ]
    )
    client = _make_client(transport, max_retries=3)

    async with client:
        with pytest.raises(OSMFeaturesRateLimitError) as exc_info:
            await client.query_async(bbox="18.06,59.32,18.09,59.34")

    assert exc_info.value.error_code == "too_many_requests"
    assert transport.call_count == 4


async def test_async_monthly_quota_403_not_retried():
    """Monthly quota is 403 quota_exceeded: ForbiddenError on the first attempt, no retry."""
    quota = {"error": "quota_exceeded", "detail": "Monthly credit budget exhausted."}
    transport = _MockTransport(
        [
            (403, quota),
            # Extra entries that must never be reached:
            (403, quota),
            (403, quota),
            (403, quota),
        ]
    )
    client = _make_client(transport, max_retries=3)

    async with client:
        with pytest.raises(OSMFeaturesForbiddenError, match="quota_exceeded"):
            await client.query_async(bbox="18.06,59.32,18.09,59.34")

    assert transport.call_count == 1


async def test_async_401_not_retried():
    """401 is not in retry_on_status — only one attempt should be made."""
    transport = _MockTransport(
        [
            (401, {"error": "unauthorized"}),
            (200, make_feature_collection([])),  # Must never be reached.
        ]
    )
    client = _make_client(transport, max_retries=3)

    async with client:
        with pytest.raises(OSMFeaturesAuthError):
            await client.query_async(bbox="18.06,59.32,18.09,59.34")

    assert transport.call_count == 1


async def test_async_places_post_500_is_not_retried():
    """Places POSTs may already be billed; do not retry 5xx."""
    transport = _MockTransport(
        [
            (500, {"error": "internal"}),
            (200, {"type": "FeatureCollection", "features": []}),
        ]
    )
    client = _make_client(transport, max_retries=3)

    async with client:
        with pytest.raises(OSMFeaturesAPIError) as exc_info:
            await client.places_search_async(
                bbox="18.05,59.31,18.10,59.33",
                tags=["amenity=cafe"],
            )

    assert exc_info.value.status_code == 500
    assert transport.call_count == 1


async def test_async_places_post_429_second_is_retried():
    """Transient per-second 429 on POST is still safe to retry."""
    transport = _MockTransport(
        [
            (
                429,
                {
                    "error": "too_many_requests",
                    "subtype": "rate_limit_second",
                    "detail": "too fast",
                },
            ),
            (200, {"type": "FeatureCollection", "features": []}),
        ]
    )
    client = _make_client(transport, max_retries=3)

    async with client:
        out = await client.places_search_async(
            bbox="18.05,59.31,18.10,59.33",
            tags=["amenity=cafe"],
        )

    assert out["type"] == "FeatureCollection"
    assert transport.call_count == 2


async def test_async_usage():
    transport = _MockTransport([(200, {"tier": "standard", "credits_this_month": 1})])
    client = _make_client(transport)
    async with client:
        out = await client.usage_async()
    assert out["tier"] == "standard"
    assert transport.requests[0].url.path.endswith("/v1/usage")


async def test_async_count_forwards_group_by():
    from urllib.parse import parse_qs, urlsplit

    transport = _MockTransport(
        [(200, {"groups": [{"value": "cafe", "count": 12}], "total": 12, "truncated": False})]
    )
    client = _make_client(transport)
    async with client:
        out = await client.count_async(
            group_by="amenity", bbox="18.06,59.32,18.09,59.34", tags=["amenity"]
        )
    assert out["total"] == 12
    parsed = parse_qs(urlsplit(str(transport.requests[0].url)).query)
    assert parsed["group_by"] == ["amenity"]
    assert transport.requests[0].url.path.endswith("/v2/osm_features/count")


async def test_async_density_forwards_cell_deg():
    from urllib.parse import parse_qs, urlsplit

    from osmfeatures import DensityFeatureCollection

    transport = _MockTransport(
        [
            (
                200,
                {
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "geometry": {"type": "Point", "coordinates": [18.1, 59.3]},
                            "properties": {"count": 4},
                        }
                    ],
                    "total": 4,
                    "truncated": False,
                },
            )
        ]
    )
    client = _make_client(transport)
    async with client:
        out = await client.density_async(
            bbox="18.06,59.32,18.09,59.34",
            tags=["place"],
            cell_deg=0.1,
        )
    assert isinstance(out, DensityFeatureCollection)
    assert out.total == 4
    assert out["features"][0]["properties"]["count"] == 4
    assert out["features"][0].get("id") is None
    parsed = parse_qs(urlsplit(str(transport.requests[0].url)).query)
    assert transport.requests[0].url.path.endswith("/v2/osm_features/density")
    assert parsed["cell_deg"] == ["0.1"]
    assert "group_by" not in parsed


# ---------------------------------------------------------------------------
# places_search tiling
# ---------------------------------------------------------------------------


def _places_post_bboxes(transport: _MockTransport) -> list[str]:
    out: list[str] = []
    for req in transport.requests:
        if req.url.path.endswith("/v1/places/search"):
            out.append(json.loads(req.content)["bbox"])
    return out


def _place_fc(fid: str) -> dict[str, Any]:
    return {
        "type": "FeatureCollection",
        "features": [
            {"type": "Feature", "id": fid, "geometry": None, "properties": {}}
        ],
    }


def _places_bbox_too_large() -> dict[str, Any]:
    return {
        "error": "bad_request",
        "detail": (
            "bbox area 4.000000 exceeds the tagged tier limit 1.000000 "
            "for the 'free' tier."
        ),
        "status_code": 400,
    }


async def test_async_places_search_bbox_tiles_splits_upfront():
    bbox = "0,0,2,1"
    tiles = split_bbox_tiles(bbox, 2)
    transport = _MockTransport(
        [(200, _place_fc("node/1")), (200, _place_fc("node/2"))]
    )
    client = _make_client(transport)
    async with client:
        result = await client.places_search_async(
            bbox=bbox, tags=["amenity=cafe"], bbox_tiles=2
        )
    assert [f["id"] for f in result["features"]] == ["node/1", "node/2"]
    assert _places_post_bboxes(transport) == tiles


async def test_async_places_search_bbox_tiles_requires_bbox():
    transport = _MockTransport([])
    client = _make_client(transport)
    async with client:
        with pytest.raises(ValueError, match="bbox_tiles only applies to bbox search"):
            await client.places_search_async(
                location={"lat": 59.3, "lng": 18.0},
                radius=500,
                tags=["amenity=cafe"],
                bbox_tiles=2,
            )


async def test_async_places_search_auto_split_counts_then_quarters_area_overflow():
    bbox = "0,0,2,2"
    quarters = split_bbox_tiles(bbox, 4)
    queued: list[_ResponseTuple] = [
        _account_tier(),
        _stats_total(1),
        (400, _places_bbox_too_large()),
    ]
    for i in range(4):
        queued.append(_stats_total(1))
        queued.append((200, _place_fc(f"node/{i}")))
    transport = _MockTransport(queued)
    client = _make_client(transport)
    async with client:
        result = await client.places_search_async(
            bbox=bbox, tags=["amenity=cafe"], auto_split=True, auto_split_skip_count=False
        )
    assert {f["id"] for f in result["features"]} == {
        "node/0", "node/1", "node/2", "node/3",
    }
    assert _places_post_bboxes(transport) == [bbox, *quarters]
    assert transport.requests[0].url.path.endswith("/v1/account/tier")
    assert transport.requests[1].url.path.endswith("/v2/osm_features/count")
    assert all(
        not req.url.path.endswith("/v1/places/count")
        for req in transport.requests
    )


async def test_async_count_scalar_places_set():
    from urllib.parse import parse_qs, urlsplit

    transport = _MockTransport(
        [(200, {"groups": [], "total": 12, "truncated": False})]
    )
    client = _make_client(transport)
    async with client:
        out = await client.count_async(
            bbox="18.05,59.31,18.10,59.33",
            tags=["amenity=cafe"],
            way_shape="polygon",
        )
    assert out["total"] == 12
    assert out["groups"] == []
    assert transport.requests[0].url.path.endswith("/v2/osm_features/count")
    parsed = parse_qs(urlsplit(str(transport.requests[0].url)).query)
    assert parsed["tags"] == ["amenity=cafe"]
    assert parsed["way_shape"] == ["polygon"]
    assert "group_by" not in parsed


async def test_async_places_search_auto_split_hours_reads_account_tier():
    transport = _MockTransport(
        [_account_tier(), _stats_total(100), (200, _place_fc("node/1"))]
    )
    client = _make_client(transport)
    async with client:
        result = await client.places_search_async(
            bbox="0,0,1,1",
            tags=["amenity=cafe"],
            as_of="2026-08-10T18:00:00+02:00",
            auto_split=True, auto_split_skip_count=False,
        )
    assert [f["id"] for f in result["features"]] == ["node/1"]
    assert transport.requests[0].url.path.endswith("/v1/account/tier")
    assert transport.requests[1].url.path.endswith("/v2/osm_features/count")


async def test_async_places_search_auto_split_open_now_splits_on_scan_cap():
    bbox = "0,0,1,1"
    tiles = split_bbox_tiles(bbox, 2)
    transport = _MockTransport(
        [
            _account_tier(),
            _stats_total(15_000),
            _stats_total(100),
            (200, _place_fc("node/0")),
            _stats_total(100),
            (200, _place_fc("node/1")),
        ]
    )
    client = _make_client(transport)
    async with client:
        result = await client.places_search_async(
            bbox=bbox,
            tags=["amenity=cafe"],
            open_now=True,
            auto_split=True, auto_split_skip_count=False,
        )
    assert {f["id"] for f in result["features"]} == {"node/0", "node/1"}
    assert _places_post_bboxes(transport) == tiles


async def test_async_places_search_auto_split_string_tags_not_character_split():
    from urllib.parse import parse_qs, urlsplit

    transport = _MockTransport(
        [_account_tier(), _stats_total(1), (200, _place_fc("node/1"))]
    )
    client = _make_client(transport)
    async with client:
        result = await client.places_search_async(
            bbox="0,0,1,1", tags="amenity=cafe", auto_split=True, auto_split_skip_count=False
        )
    assert [f["id"] for f in result["features"]] == ["node/1"]
    count_req = next(
        req for req in transport.requests if req.url.path.endswith("/v2/osm_features/count")
    )
    parsed = parse_qs(urlsplit(str(count_req.url)).query)
    assert parsed["tags"] == ["amenity=cafe"]
    search_req = next(
        req for req in transport.requests if req.url.path.endswith("/v1/places/search")
    )
    assert json.loads(search_req.content)["tags"] == ["amenity=cafe"]


async def test_async_places_nearby_string_tags_same_as_one_list_item():
    transport = _MockTransport([(200, {"status": "ok", "items": []})])
    client = _make_client(transport)
    async with client:
        await client.places_nearby_async(
            location={"lat": 59.3, "lng": 18.0}, tags="amenity=cafe"
        )
    body = json.loads(transport.requests[0].content)
    assert body["tags"] == ["amenity=cafe"]
    assert "type" not in body
