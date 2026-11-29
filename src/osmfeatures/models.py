"""Typed data models for the osmfeatures SDK."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

import geojson as _geojson


# ---------------------------------------------------------------------------
# GeoJSON types - built on the `geojson` package (RFC 7946)
# ---------------------------------------------------------------------------


class OSMFeature(_geojson.Feature):
    """A GeoJSON Feature from the OSM Features API with OSM-specific helpers.

    Subclasses :class:`geojson.Feature` (a ``dict``), so it serializes directly
    with ``json.dumps`` and is accepted anywhere a GeoJSON dict is expected.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self["type"] = "Feature"

    @property
    def osm_type(self) -> str:
        """The OSM element type prefix: ``node``, ``way``, or ``relation``."""
        return self["id"].split("/")[0]

    @property
    def osm_id(self) -> int:
        """The numeric OSM element id."""
        return int(self["id"].split("/")[1])

    @property
    def tags(self) -> dict[str, str]:
        """Shortcut to ``properties["tags"]``."""
        return self.get("properties", {}).get("tags", {})

    @property
    def centroid(self) -> dict[str, Any] | None:
        """GeoJSON Point centroid from properties when requested via ``centroid=true``."""
        return self.get("properties", {}).get("centroid")

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "OSMFeature":
        return cls(
            id=d["id"],
            geometry=d["geometry"],
            properties=d.get("properties", {}),
        )


@dataclass
class ResponseMeta:
    """Counts from ``X-Returned`` / ``X-Has-More``. ``has_more`` means a tile was truncated."""

    returned: int
    has_more: bool
    next_cursor: str | None = None

    @classmethod
    def from_headers(cls, headers: Mapping[str, str]) -> "ResponseMeta":
        # requests / httpx headers are case-insensitive; Mapping.get is fine.
        returned_raw = headers.get("X-Returned") or headers.get("x-returned") or "0"
        has_more_raw = (
            headers.get("X-Has-More") or headers.get("x-has-more") or "false"
        ).strip().lower()
        next_cursor = headers.get("X-Next-Cursor") or headers.get("x-next-cursor") or None
        if next_cursor == "":
            next_cursor = None
        try:
            returned = int(returned_raw)
        except (TypeError, ValueError):
            returned = 0
        return cls(
            returned=returned,
            has_more=has_more_raw == "true",
            next_cursor=next_cursor,
        )


@dataclass(frozen=True)
class BinaryQueryResult:
    """Non-GeoJSON ``query`` tile: raw body plus response headers.

    Returned when ``accept`` is ``text/csv``, ``text/tab-separated-values``,
    ``application/flatgeobuf``, or ``application/vnd.apache.parquet``.
    """

    content: bytes
    meta: ResponseMeta

    @classmethod
    def from_http(cls, content: bytes, headers: Mapping[str, str]) -> "BinaryQueryResult":
        return cls(content=content, meta=ResponseMeta.from_headers(headers))


class OSMFeatureCollection(_geojson.FeatureCollection):
    """A GeoJSON FeatureCollection as returned by ``/v3/osm_features``.

    Subclasses :class:`geojson.FeatureCollection` (a ``dict``). ``meta`` is
    from response headers after the HTTP call.
    """

    def __init__(
        self,
        features: list[OSMFeature] | None = None,
        meta: "ResponseMeta | None" = None,
        **extra: Any,
    ) -> None:
        super().__init__(features=features or [], **extra)
        self["type"] = "FeatureCollection"
        self._meta = meta if meta is not None else ResponseMeta(returned=0, has_more=False)

    @property
    def meta(self) -> ResponseMeta:
        return self._meta

    @classmethod
    def from_http(cls, body: dict[str, Any], headers: Mapping[str, str]) -> "OSMFeatureCollection":
        from ._http import response_headers_dict

        features = [OSMFeature.from_dict(f) for f in body.get("features", [])]
        fc = cls(features=features, meta=ResponseMeta.from_headers(headers))
        fc["response_headers"] = response_headers_dict(headers)
        return fc

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "FeatureCollection",
            "features": [dict(f) for f in self["features"]],
        }


class DensityFeatureCollection(_geojson.FeatureCollection):
    """Occupied grid bins from ``GET /v2/osm_features/density``.

    Not OSM features: points have ``properties.count`` and no ``id`` or tags.
    ``total`` is the window sum before ``limit``.
    """

    def __init__(
        self,
        features: list[Any] | None = None,
        *,
        total: int = 0,
        truncated: bool = False,
        hint: str | None = None,
    ) -> None:
        super().__init__(features=features or [])
        self["type"] = "FeatureCollection"
        self["total"] = int(total)
        self["truncated"] = bool(truncated)
        if hint:
            self["hint"] = hint

    @property
    def total(self) -> int:
        return int(self["total"])

    @property
    def truncated(self) -> bool:
        return bool(self["truncated"])

    @classmethod
    def from_api(cls, body: dict[str, Any]) -> "DensityFeatureCollection":
        features = []
        for raw in body.get("features") or []:
            if not isinstance(raw, dict):
                continue
            features.append(
                _geojson.Feature(
                    geometry=raw.get("geometry"),
                    properties=raw.get("properties") or {},
                )
            )
        hint = body.get("hint")
        return cls(
            features,
            total=int(body.get("total") or 0),
            truncated=bool(body.get("truncated")),
            hint=hint if isinstance(hint, str) else None,
        )

    @classmethod
    def from_http(cls, body: dict[str, Any], headers: Mapping[str, str]) -> "DensityFeatureCollection":
        from ._http import response_headers_dict

        fc = cls.from_api(body)
        fc["response_headers"] = response_headers_dict(headers)
        return fc


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class OSMFeaturesError(Exception):
    """Base exception for all osmfeatures SDK errors."""


class OSMFeaturesAuthError(OSMFeaturesError):
    """Raised on HTTP 401 - missing or invalid API key."""


class OSMFeaturesForbiddenError(OSMFeaturesError):
    """Raised on HTTP 403 - unknown tier, or free-tier monthly quota exhausted (``quota_exceeded``)."""


class OSMFeaturesRateLimitError(OSMFeaturesError):
    """Raised on HTTP 429 - per-second limit exceeded, or query too expensive."""

    def __init__(
        self,
        message: str,
        error_code: str = "",
        tier: str = "",
        credits: int | None = None,
        max_credits_per_request: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.tier = tier
        self.credits = credits
        self.max_credits_per_request = max_credits_per_request
        self.retry_after = retry_after


class OSMFeaturesAPIError(OSMFeaturesError):
    """Raised on other non-2xx HTTP responses."""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class OSMFeaturesTimeoutError(OSMFeaturesError):
    """Raised when a tiled query hits its wall-clock deadline mid-walk."""

    def __init__(self, message: str, *, timeout: float | None = None) -> None:
        super().__init__(message)
        self.timeout = timeout


class OSMFeaturesTooManyTilesError(OSMFeaturesError):
    """Raised when ``auto_split`` would need more than ``max_tiles`` to cover the bbox.

    This is an area problem (the window is too large), not a timeout and not
    a dense match set. Agents should geocode a smaller named place or ask
    the user; they must not bisect leftover rectangles.
    """

    def __init__(
        self,
        message: str,
        *,
        tiles: int,
        max_tiles: int,
        total: int | None = None,
    ) -> None:
        super().__init__(message)
        self.tiles = tiles
        self.max_tiles = max_tiles
        self.total = total


class OSMFeaturesTooDenseError(OSMFeaturesError):
    """Raised when a tile still overflows after ``auto_split`` hits ``max_tiles``.

    Count-first splitting was not enough. Agents should ask the user to
    shrink the area or add filters; if they do not answer, add tighter tags.
    """

    def __init__(
        self,
        message: str,
        *,
        max_tiles: int,
        tiles: int | None = None,
        total: int | None = None,
    ) -> None:
        super().__init__(message)
        self.max_tiles = max_tiles
        self.tiles = tiles
        self.total = total
