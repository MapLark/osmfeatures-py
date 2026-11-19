"""MapLark Nominatim-compatible search, reverse, and status.

``GET /geocode/nominatim/search`` and ``/reverse`` return Nominatim JSON
(``lat``, ``lon``, ``display_name``, ``boundingbox`` as south, north, west, east).
``GET /geocode/nominatim/status`` with ``format=json`` is geocoder health.
"""

from __future__ import annotations

from typing import Any

NOMINATIM_SEARCH_PATH = "/geocode/nominatim/search"
NOMINATIM_REVERSE_PATH = "/geocode/nominatim/reverse"
NOMINATIM_STATUS_PATH = "/geocode/nominatim/status"

_NO_RESULTS = {
    "status": "no_results",
    "reason": "Geocoder returned no candidates.",
    "place": None,
}


def bbox_from_nominatim(boundingbox: Any) -> str | None:
    """Nominatim ``[south, north, west, east]`` → MapLark ``west,south,east,north``."""
    if not isinstance(boundingbox, (list, tuple)) or len(boundingbox) != 4:
        return None
    south, north, west, east = (str(x).strip() for x in boundingbox)
    if not all((south, north, west, east)):
        return None
    return f"{west},{south},{east},{north}"


def _place_from_hit(hit: Any, *, query: str) -> dict[str, Any]:
    """One Nominatim place as ``{status, place}``, or ``no_results``."""
    if not isinstance(hit, dict):
        return dict(_NO_RESULTS)
    try:
        lon = float(hit["lon"])
        lat = float(hit["lat"])
    except (KeyError, TypeError, ValueError):
        return {
            "status": "no_results",
            "reason": "Geocoder hit had no lon/lat.",
            "place": None,
        }

    label = hit.get("display_name") or hit.get("name") or query
    place: dict[str, Any] = {
        "label": str(label),
        "lon": lon,
        "lat": lat,
        "bbox": bbox_from_nominatim(hit.get("boundingbox")),
    }
    if hit.get("osm_type") is not None:
        place["osm_type"] = hit["osm_type"]
    if hit.get("osm_id") is not None:
        place["osm_id"] = hit["osm_id"]
    return {"status": "ok", "place": place}


def geocode_result(payload: Any, *, query: str) -> dict[str, Any]:
    """Top search hit as ``{status, place}``. ``place`` is lon/lat + bbox, no GeoJSON."""
    if not isinstance(payload, list) or not payload:
        return dict(_NO_RESULTS)
    return _place_from_hit(payload[0], query=query)


def geocode_reverse_result(payload: Any, *, query: str) -> dict[str, Any]:
    """Reverse hit as ``{status, place}``. Nominatim no-hit is ``{"error": ...}``."""
    if isinstance(payload, dict) and payload.get("error"):
        return {
            "status": "no_results",
            "reason": str(payload["error"]),
            "place": None,
        }
    return _place_from_hit(payload, query=query)


def geocode_status_result(payload: Any) -> dict[str, Any]:
    """Nominatim ``format=json`` status as ``{status, message, data_updated}``."""
    if not isinstance(payload, dict):
        return {
            "status": "unavailable",
            "message": "Geocoder status was not JSON.",
        }
    message = payload.get("message")
    if payload.get("status") == 0:
        out: dict[str, Any] = {
            "status": "ok",
            "message": str(message) if message is not None else "OK",
        }
        if payload.get("data_updated") is not None:
            out["data_updated"] = payload["data_updated"]
        return out
    return {
        "status": "unavailable",
        "message": str(message) if message is not None else "Geocoder unavailable.",
    }
