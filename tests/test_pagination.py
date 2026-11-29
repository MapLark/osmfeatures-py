"""Tests for GET /v3/osm_features via query() / query_all()."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest
import responses as rsps

from osmfeatures import (
    OSMFeaturesAPIError,
    OSMFeaturesClient,
    OSMFeaturesTooDenseError,
    OSMFeaturesTooManyTilesError,
    split_bbox_tiles,
)
from osmfeatures._query import QUERY_DOC
from osmfeatures.async_client import AsyncOSMFeaturesClient
from tests.conftest import (
    FEATURES_V3_URL,
    STATS_URL,
    add_account_tier_response,
    add_features_response,
    make_test_feature,
)


def test_query_doc_auto_split_is_scalar_count():
    assert "scalar ``GET /v2/osm_features/count``" in QUERY_DOC
    assert "no ``group_by``" in QUERY_DOC
    assert "is the count ``group_by``" not in QUERY_DOC
    assert OSMFeaturesClient.query.__doc__ == QUERY_DOC
    assert AsyncOSMFeaturesClient.query_async.__doc__ == QUERY_DOC


def test_query_rejects_non_positive_limit(client):
    with pytest.raises(ValueError, match="positive"):
        client.query(bbox="18.06,59.32,18.09,59.34", limit=0)


@rsps.activate
def test_query_forwards_limit_above_default(client):
    add_features_response([make_test_feature("way/1")], url=FEATURES_V3_URL)
    client.query(bbox="0,0,1,1", tags=["building"], limit=200_000)
    assert parse_qs(urlsplit(rsps.calls[0].request.url).query)["limit"] == ["200000"]


@rsps.activate
def test_query_forwards_limit_and_keeps_truncation(client):
    add_features_response([make_test_feature("way/1")], has_more=True, url=FEATURES_V3_URL)
    result = client.query(bbox="0,0,1,1", tags=["building"], limit=10)
    assert [f.id for f in result.features] == ["way/1"]
    assert result.meta.has_more is True
    assert parse_qs(urlsplit(rsps.calls[0].request.url).query)["limit"] == ["10"]


@rsps.activate
def test_query_all_forwards_to_query(client):
    add_features_response([make_test_feature("way/1")], url=FEATURES_V3_URL)
    result = client.query_all(bbox="0,0,1,1", tags=["building"])
    assert [f.id for f in result.features] == ["way/1"]
    assert urlsplit(rsps.calls[0].request.url).path == "/v3/osm_features"


@rsps.activate
def test_query_v3_fit_does_not_count(client):
    add_features_response([make_test_feature("way/1")], url=FEATURES_V3_URL)

    result = client.query(bbox="0,0,1,1", tags=["building"])

    assert [f.id for f in result.features] == ["way/1"]
    assert all(urlsplit(c.request.url).path != "/v2/osm_features/count" for c in rsps.calls)


@rsps.activate
def test_query_forwards_response_headers(client):
    """One-request query returns the API collection as-is (usage headers included)."""
    from tests.conftest import make_feature_collection, pagination_headers

    rsps.add(
        rsps.GET,
        FEATURES_V3_URL,
        json=make_feature_collection([make_test_feature("way/1")]),
        headers={
            **pagination_headers([make_test_feature("way/1")]),
            "X-Usage-Credits-Charged": "7",
        },
    )
    result = client.query(bbox="0,0,1,1", tags=["building"])
    assert result["response_headers"]["X-Usage-Credits-Charged"] == "7"


@rsps.activate
def test_query_within_forwards_response_headers(client):
    from tests.conftest import make_feature_collection, pagination_headers

    rsps.add(
        rsps.GET,
        FEATURES_V3_URL,
        json=make_feature_collection([make_test_feature("node/1")]),
        headers={
            **pagination_headers([make_test_feature("node/1")]),
            "X-Usage-Credits-Charged": "4",
        },
    )
    result = client.query(within="relation/155790", type="node", tags=["amenity"])
    assert result["response_headers"]["X-Usage-Credits-Charged"] == "4"


@rsps.activate
def test_query_bbox_tiles_splits_upfront(client):
    bbox = "0,0,2,1"
    tiles = split_bbox_tiles(bbox, 2)
    add_features_response([make_test_feature("way/1")], url=FEATURES_V3_URL)
    add_features_response([make_test_feature("way/2")], url=FEATURES_V3_URL)

    result = client.query(bbox=bbox, bbox_tiles=2, tags=["building"])

    assert [f.id for f in result.features] == ["way/1", "way/2"]
    assert _bboxes("/v3/osm_features") == tiles


@rsps.activate
def test_query_bbox_tiles_sums_usage_headers(client):
    from tests.conftest import make_feature_collection, pagination_headers

    bbox = "0,0,2,1"
    tiles = split_bbox_tiles(bbox, 2)
    for fid, units in (("way/1", "3"), ("way/2", "5")):
        rsps.add(
            rsps.GET,
            FEATURES_V3_URL,
            json=make_feature_collection([make_test_feature(fid)]),
            headers={
                **pagination_headers([make_test_feature(fid)]),
                "X-Usage-Credits-Charged": units,
            },
        )

    result = client.query(bbox=bbox, bbox_tiles=2, tags=["building"])

    assert [f.id for f in result.features] == ["way/1", "way/2"]
    assert _bboxes("/v3/osm_features") == tiles
    assert result["response_headers"]["X-Usage-Credits-Charged"] == "8"


def test_query_bbox_tiles_requires_bbox(client):
    with pytest.raises(ValueError, match="bbox_tiles requires bbox"):
        client.query(within="relation/155790", bbox_tiles=2, tags=["amenity"])


def test_query_auto_split_requires_bbox(client):
    with pytest.raises(ValueError, match="auto_split requires bbox"):
        client.query(location="0,0", radius=100, auto_split=True, auto_split_skip_count=False)
    assert len(rsps.calls) == 0


def _add_too_large() -> None:
    rsps.add(
        rsps.GET,
        FEATURES_V3_URL,
        json={
            "error": "bad_request",
            "detail": "result exceeds the 100000 feature limit",
            "status_code": 400,
            "subtype": "result_too_large",
        },
        status=400,
    )


def _add_stats_total(total: int) -> None:
    rsps.add(
        rsps.GET,
        STATS_URL,
        json={
            "groups": [{"value": "yes", "count": total}],
            "total": total,
            "truncated": False,
        },
    )


def _bboxes(path: str) -> list[str]:
    out: list[str] = []
    for call in rsps.calls:
        parts = urlsplit(call.request.url)
        if parts.path != path:
            continue
        out.append(parse_qs(parts.query)["bbox"][0])
    return out


@rsps.activate
def test_query_v3_counts_before_feature_then_jumps_density(client):
    bbox = "0,0,2,2"
    tiles = split_bbox_tiles(bbox, 4)
    overflow = tiles[2]
    leaves = split_bbox_tiles(overflow, 4)

    add_account_tier_response()
    _add_stats_total(1)
    _add_stats_total(1)
    _add_stats_total(200_000)
    _add_stats_total(1)
    for _ in range(4):
        _add_stats_total(1)

    add_features_response([make_test_feature("way/0")], url=FEATURES_V3_URL)
    add_features_response([make_test_feature("way/1")], url=FEATURES_V3_URL)
    add_features_response([make_test_feature("way/3")], url=FEATURES_V3_URL)
    for fid in ("way/20", "way/21", "way/22", "way/23"):
        add_features_response([make_test_feature(fid)], url=FEATURES_V3_URL)

    result = client.query(
        bbox=bbox, bbox_tiles=4, tags=["building"], auto_split=True, auto_split_skip_count=False,
    )

    assert {f.id for f in result.features} == {
        "way/0", "way/1", "way/3", "way/20", "way/21", "way/22", "way/23",
    }
    feature_bboxes = _bboxes("/v3/osm_features")
    assert feature_bboxes == [tiles[0], tiles[1], tiles[3], *leaves]
    assert overflow not in feature_bboxes
    assert _bboxes("/v2/osm_features/count") == [*tiles, *leaves]


@rsps.activate
def test_query_auto_split_density_jumps_to_two_tiles(client):
    bbox = "0,0,2,1"
    leaves = split_bbox_tiles(bbox, 2)
    add_account_tier_response()
    _add_stats_total(80_001)
    _add_stats_total(1)
    _add_stats_total(1)
    add_features_response([make_test_feature("way/0")], url=FEATURES_V3_URL)
    add_features_response([make_test_feature("way/1")], url=FEATURES_V3_URL)
    result = client.query(bbox=bbox, tags=["building"], auto_split=True, auto_split_skip_count=False)
    assert [f.id for f in result.features] == ["way/0", "way/1"]
    assert _bboxes("/v3/osm_features") == leaves
    assert _bboxes("/v2/osm_features/count") == [bbox, *leaves]


@rsps.activate
def test_query_auto_split_one_extra_jump_on_dense_leaf(client):
    bbox = "0,0,2,1"
    leaves = split_bbox_tiles(bbox, 2)
    grand = split_bbox_tiles(leaves[0], 2)
    add_account_tier_response()
    _add_stats_total(80_001)
    _add_stats_total(80_001)
    _add_stats_total(1)
    _add_stats_total(1)
    _add_stats_total(1)
    add_features_response([make_test_feature("way/sparse")], url=FEATURES_V3_URL)
    add_features_response([make_test_feature("way/g0")], url=FEATURES_V3_URL)
    add_features_response([make_test_feature("way/g1")], url=FEATURES_V3_URL)
    result = client.query(bbox=bbox, tags=["building"], auto_split=True, auto_split_skip_count=False)
    assert [f.id for f in result.features] == ["way/sparse", "way/g0", "way/g1"]
    assert _bboxes("/v3/osm_features") == [leaves[1], *grand]
    assert _bboxes("/v2/osm_features/count") == [bbox, leaves[0], leaves[1], *grand]


@rsps.activate
def test_query_auto_split_third_density_jump_is_too_dense(client):
    bbox = "0,0,2,1"
    leaves = split_bbox_tiles(bbox, 2)
    grand = split_bbox_tiles(leaves[0], 2)
    add_account_tier_response()
    _add_stats_total(80_001)
    _add_stats_total(80_001)
    _add_stats_total(0)
    _add_stats_total(80_001)
    with pytest.raises(OSMFeaturesTooDenseError, match="too dense") as exc:
        client.query(bbox=bbox, tags=["building"], auto_split=True, auto_split_skip_count=False)
    assert exc.value.total == 80_001
    assert _bboxes("/v2/osm_features/count") == [
        bbox, leaves[0], leaves[1], grand[0],
    ]


@rsps.activate
def test_query_auto_split_result_too_large_after_fit_count_is_too_dense(client):
    add_account_tier_response()
    _add_stats_total(1)
    _add_too_large()
    with pytest.raises(OSMFeaturesTooDenseError, match="too dense"):
        client.query(bbox="0,0,1,1", tags=["building"], auto_split=True, auto_split_skip_count=False)
    assert [urlsplit(c.request.url).path for c in rsps.calls] == [
        "/v1/account/tier",
        "/v2/osm_features/count",
        "/v3/osm_features",
    ]


@rsps.activate
def test_query_auto_split_does_not_split_for_page_limit(client):
    """limit=10 truncates; 20 matches is not result_too_large."""
    add_account_tier_response()
    _add_stats_total(20)
    add_features_response([make_test_feature("way/1")], has_more=True, url=FEATURES_V3_URL)
    result = client.query(
        bbox="0,0,1,1",
        tags=["building"],
        limit=10,
        auto_split=True, auto_split_skip_count=False,
    )
    assert [f.id for f in result.features] == ["way/1"]
    assert result.meta.has_more is True
    assert _bboxes("/v3/osm_features") == ["0,0,1,1"]
    assert _bboxes("/v2/osm_features/count") == ["0,0,1,1"]


@rsps.activate
def test_query_auto_split_counts_tags(client):
    add_account_tier_response()
    _add_stats_total(1)
    add_features_response([make_test_feature("way/1")], url=FEATURES_V3_URL)
    client.query(bbox="0,0,1,1", tags=["amenity=cafe"], auto_split=True, auto_split_skip_count=False)
    count_call = next(
        c for c in rsps.calls
        if urlsplit(c.request.url).path == "/v2/osm_features/count"
    )
    assert urlsplit(rsps.calls[0].request.url).path == "/v1/account/tier"
    parsed = parse_qs(urlsplit(count_call.request.url).query)
    assert parsed["tags"] == ["amenity=cafe"]
    assert "group_by" not in parsed


@rsps.activate
def test_query_auto_split_count_gets_the_same_joined_tags(client):
    add_account_tier_response()
    _add_stats_total(1)
    add_features_response([make_test_feature("way/1")], url=FEATURES_V3_URL)
    client.query(
        bbox="0,0,1,1", tags=["amenity=cafe|amenity=bar", "!access=private"], auto_split=True, auto_split_skip_count=False,
    )
    count_call = next(
        c for c in rsps.calls
        if urlsplit(c.request.url).path == "/v2/osm_features/count"
    )
    parsed = parse_qs(urlsplit(count_call.request.url).query)
    assert parsed["tags"] == ["amenity=cafe|amenity=bar,!access=private"]


@rsps.activate
def test_query_auto_split_counts_without_tags(client):
    add_account_tier_response()
    _add_stats_total(1)
    add_features_response([make_test_feature("way/1")], url=FEATURES_V3_URL)
    client.query(bbox="0,0,1,1", auto_split=True, auto_split_skip_count=False)
    count_call = next(
        c for c in rsps.calls
        if urlsplit(c.request.url).path == "/v2/osm_features/count"
    )
    parsed = parse_qs(urlsplit(count_call.request.url).query)
    assert parsed["bbox"] == ["0,0,1,1"]
    assert "group_by" not in parsed
    assert "tags" not in parsed


@rsps.activate
def test_query_auto_split_aborts_when_match_count_exceeds_16_tiles(client):
    add_account_tier_response()
    _add_stats_total(3_000_000)
    with pytest.raises(OSMFeaturesTooDenseError, match="too dense") as exc:
        client.query(
            bbox="0,0,20,20",
            tags=["building"],
            auto_split=True, auto_split_skip_count=False,
        )
    assert exc.value.total == 3_000_000
    assert exc.value.tiles == 64
    assert [urlsplit(c.request.url).path for c in rsps.calls] == [
        "/v1/account/tier",
        "/v2/osm_features/count",
    ]


@rsps.activate
def test_query_auto_split_leftover_area_jump_is_too_many_tiles(client):
    """Area children plus remaining queue over 16 is too-many-tiles, not too-dense."""
    bbox = "0,0,16,1"
    add_account_tier_response()
    _add_stats_total(1)
    rsps.add(
        rsps.GET,
        FEATURES_V3_URL,
        json={
            "error": "bad_request",
            "detail": (
                "bbox area 1.000000 exceeds the tagged tier limit 0.040000 "
                "for the 'free' tier."
            ),
            "status_code": 400,
        },
        status=400,
    )
    with pytest.raises(OSMFeaturesTooManyTilesError, match="too large") as exc:
        client.query(
            bbox=bbox,
            tags=["building"],
            bbox_tiles=16,
            auto_split=True, auto_split_skip_count=False,
        )
    assert exc.value.tiles > 16
    assert exc.value.max_tiles == 16
    assert "too dense" not in str(exc.value).lower()


@rsps.activate
def test_query_auto_split_aborts_when_area_jump_exceeds_16_tiles(client):
    add_account_tier_response()
    rsps.add(
        rsps.GET,
        STATS_URL,
        json={
            "error": "bad_request",
            "detail": (
                "bbox area 400.000000 exceeds the tagged tier limit 0.040000 "
                "for the 'free' tier."
            ),
            "status_code": 400,
        },
        status=400,
    )
    with pytest.raises(OSMFeaturesTooManyTilesError, match="too large") as exc:
        client.query(
            bbox="0,0,20,20",
            tags=["building"],
            auto_split=True, auto_split_skip_count=False,
        )
    assert exc.value.tiles > 16
    assert exc.value.total is None
    assert [urlsplit(c.request.url).path for c in rsps.calls] == [
        "/v1/account/tier",
        "/v2/osm_features/count",
    ]


@rsps.activate
def test_query_auto_split_area_jump_includes_parent_match_total(client):
    add_account_tier_response()
    _add_stats_total(59)
    rsps.add(
        rsps.GET,
        FEATURES_V3_URL,
        json={
            "error": "bad_request",
            "detail": (
                "bbox area 5.009167 exceeds the tagged tier limit 0.040000 "
                "for the 'free' tier."
            ),
            "status_code": 400,
        },
        status=400,
    )
    with pytest.raises(OSMFeaturesTooManyTilesError, match="59 matches") as exc:
        client.query(
            bbox="17.24,58.49,20.01,60.30",
            tags=["amenity=cafe"],
            auto_split=True, auto_split_skip_count=False,
        )
    assert exc.value.total == 59
    assert exc.value.tiles == 128


@rsps.activate
def test_query_auto_split_rejects_bbox_tiles_over_16(client):
    add_account_tier_response()
    with pytest.raises(OSMFeaturesTooManyTilesError, match="too large") as exc:
        client.query(
            bbox="0,0,1,1",
            tags=["building"],
            bbox_tiles=64,
            auto_split=True, auto_split_skip_count=False,
        )
    assert exc.value.tiles == 64


@rsps.activate
def test_query_auto_split_uses_paid_tier_max_limit(client):
    """3M matches at enterprise max_limit=1M is 4 tiles, not too dense."""
    bbox = "0,0,2,2"
    leaves = split_bbox_tiles(bbox, 4)
    add_account_tier_response(max_limit=1_000_000, tier_id="enterprise")
    _add_stats_total(3_000_000)
    for fid in ("way/0", "way/1", "way/2", "way/3"):
        _add_stats_total(1)
        add_features_response([make_test_feature(fid)], url=FEATURES_V3_URL)

    result = client.query(bbox=bbox, tags=["building"], auto_split=True, auto_split_skip_count=False)

    assert [f.id for f in result.features] == ["way/0", "way/1", "way/2", "way/3"]
    assert _bboxes("/v3/osm_features") == leaves
    assert urlsplit(rsps.calls[0].request.url).path == "/v1/account/tier"


@rsps.activate
def test_query_auto_split_caches_account_tier(client):
    add_account_tier_response()
    _add_stats_total(1)
    add_features_response([make_test_feature("way/1")], url=FEATURES_V3_URL)
    _add_stats_total(1)
    add_features_response([make_test_feature("way/2")], url=FEATURES_V3_URL)

    client.query(bbox="0,0,1,1", tags=["building"], auto_split=True, auto_split_skip_count=False)
    client.query(bbox="0,0,1,1", tags=["building"], auto_split=True, auto_split_skip_count=False)

    tier_calls = [
        c for c in rsps.calls if urlsplit(c.request.url).path == "/v1/account/tier"
    ]
    assert len(tier_calls) == 1


@rsps.activate
def test_account_tier_returns_max_limit(client):
    add_account_tier_response(max_limit=200_000, tier_id="pro")
    tier = client.account_tier()
    assert tier["id"] == "pro"
    assert tier["max_limit"] == 200_000
    assert client.account_tier()["max_limit"] == 200_000
    assert len(rsps.calls) == 1


@rsps.activate
def test_query_without_auto_split_does_not_fetch_account_tier(client):
    add_features_response([make_test_feature("way/1")], url=FEATURES_V3_URL)
    client.query(bbox="0,0,1,1", tags=["building"])
    assert all(
        urlsplit(c.request.url).path != "/v1/account/tier" for c in rsps.calls
    )


@rsps.activate
def test_query_v3_has_more_is_not_a_client_error(client):
    add_features_response([make_test_feature("way/1")], has_more=True, url=FEATURES_V3_URL)
    result = client.query(bbox="0,0,2,2", tags=["building"])
    assert [f.id for f in result.features] == ["way/1"]
    assert result.meta.has_more is True
    assert len(rsps.calls) == 1


@rsps.activate
def test_query_v3_overflow_is_the_api_error(client):
    _add_too_large()
    with pytest.raises(OSMFeaturesAPIError, match="result_too_large") as exc:
        client.query(bbox="0,0,2,2", tags=["building"])
    assert "auto_split" not in str(exc.value)
    assert len(rsps.calls) == 1


@rsps.activate
def test_query_v3_within_overflow_raises(client):
    _add_too_large()
    with pytest.raises(OSMFeaturesAPIError, match="result_too_large"):
        client.query(within="relation/155790", type="node", tags=["amenity"])
    assert len(rsps.calls) == 1


@rsps.activate
def test_query_auto_split_oversized_bbox_skips_count_and_fetch(client):
    """Tier area cap is known up front: no count or fetch on the big bbox."""
    add_account_tier_response(max_bbox_area_tagged=0.5)
    _add_stats_total(1)
    rsps.add(rsps.GET, FEATURES_V3_URL, json={"type": "FeatureCollection", "features": []})
    # 1 deg² over a 0.5 cap: two tiles, each counted then fetched.
    client.query(bbox="0,0,1,1", tags=["building"], auto_split=True, auto_split_skip_count=False)
    paths = [urlsplit(c.request.url).path for c in rsps.calls]
    assert paths[0] == "/v1/account/tier"
    assert paths[1:] == ["/v2/osm_features/count", "/v3/osm_features"] * 2
    assert "bbox=0%2C0%2C1%2C1" not in rsps.calls[1].request.url


@rsps.activate
def test_query_auto_split_fitting_bbox_still_counts(client):
    add_account_tier_response(max_bbox_area_tagged=0.5)
    _add_stats_total(1)
    rsps.add(rsps.GET, FEATURES_V3_URL, json={"type": "FeatureCollection", "features": []})
    client.query(bbox="0,0,0.5,0.5", tags=["building"], auto_split=True, auto_split_skip_count=False)
    paths = [urlsplit(c.request.url).path for c in rsps.calls]
    assert paths == ["/v1/account/tier", "/v2/osm_features/count", "/v3/osm_features"]


@rsps.activate
def test_query_auto_split_tag_free_uses_tag_free_cap(client):
    add_account_tier_response(max_bbox_area_tagged=10.0, max_bbox_area_tag_free=0.5)
    _add_stats_total(1)
    rsps.add(rsps.GET, FEATURES_V3_URL, json={"type": "FeatureCollection", "features": []})
    client.query(bbox="0,0,1,1", auto_split=True, auto_split_skip_count=False)
    paths = [urlsplit(c.request.url).path for c in rsps.calls]
    assert paths[1] == "/v2/osm_features/count"
    assert paths.count("/v3/osm_features") == 2


@rsps.activate
def test_query_auto_split_skip_count_never_counts_and_halves_on_too_large(client):
    add_account_tier_response()
    too_large = {
        "error": "bad_request",
        "detail": "result_too_large. The match set is larger than 75000.",
        "status_code": 400,
    }
    ok = {"type": "FeatureCollection", "features": []}
    rsps.add(rsps.GET, FEATURES_V3_URL, json=too_large, status=400)
    rsps.add(rsps.GET, FEATURES_V3_URL, json=ok)
    rsps.add(rsps.GET, FEATURES_V3_URL, json=ok)
    client.query(bbox="0,0,0.02,0.02", tags=["building"], auto_split=True, auto_split_skip_count=True)
    paths = [urlsplit(c.request.url).path for c in rsps.calls]
    assert paths == ["/v1/account/tier"] + ["/v3/osm_features"] * 3


@rsps.activate
def test_query_auto_split_skip_count_too_dense_after_five_halvings(client):
    add_account_tier_response()
    rsps.add(
        rsps.GET,
        FEATURES_V3_URL,
        json={"error": "bad_request", "detail": "result_too_large. The match set is larger than 75000.", "status_code": 400},
        status=400,
    )
    with pytest.raises(OSMFeaturesTooDenseError):
        client.query(bbox="0,0,0.02,0.02", tags=["building"], auto_split=True, auto_split_skip_count=True)
    paths = [urlsplit(c.request.url).path for c in rsps.calls]
    assert "/v2/osm_features/count" not in paths
    # Worst case: every tile fails. 1+2+4+8 halvings, then the first
    # depth-4 failure raises. Bounded at 16 billed fetches.
    assert paths.count("/v3/osm_features") == 16


@rsps.activate
def test_query_auto_split_skips_count_by_default(client):
    add_account_tier_response()
    rsps.add(rsps.GET, FEATURES_V3_URL, json={"type": "FeatureCollection", "features": []})
    client.query(bbox="0,0,0.02,0.02", tags=["building"], auto_split=True)
    paths = [urlsplit(c.request.url).path for c in rsps.calls]
    assert paths == ["/v1/account/tier", "/v3/osm_features"]
