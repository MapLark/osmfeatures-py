"""In-process geo-agent tool session. No MCP dependency.

HTTP tools call the MapLark client (sync ``places_search`` or async
``places_search_async``). Local tools use ``nearest_within``,
``pairs_within``, ``point_in_geometry``, and an opening-hours status filter. Results
are stored by ``fc_N`` or a planner ``save_as`` label; planner-facing summaries
omit coordinate arrays.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import tempfile
from collections import Counter, OrderedDict
from pathlib import Path
from typing import Any

from .._geo_agent import normalize_travel_mode
from .._overpass import leading_out_format, require_json_output
from ..geometry import point_in_geometry
from ..models import DensityFeatureCollection, OSMFeatureCollection
from ..nearest import MAX_COMPARISONS, nearest_within, pairs_within
from ._preview import is_density_grid, normalize_save_as, validate_collection_id

# Planner summaries list at most this many items; ``count`` is still the full total.
SUMMARY_ITEM_CAP = 40
READ_ITEM_CAP = 200
_STORE_MAX_COLLECTIONS = 64
# ponytail: per session, by feature count (10k are about 16 MB as points, 160 MB as
# 100-vertex lines); nothing bounds all hosted sessions together. Upgrade path: disk.
_STORE_MAX_FEATURES = 50_000
OVERPASS_PAGE_CHARS = 30_000
OVERPASS_MAX_PAGE_CHARS = 200_000
_PLAN_KEYS = (
    "label", "prices", "credits_per_month", "geocode_per_month", "overage_usd_per_thousand",
    "overage_eur_per_thousand", "max_limit", "timeout_s", "max_concurrent",
)
_TYPICAL_CREDITS_PER_REQUEST = 1.67  # prod average; the dashboard plan page divides by the same figure
_KM_PER_DEG = 111.32  # equatorial; the plan page uses the same figure. Real area shrinks with latitude.
_CONTEXT_KEYS = ("evaluated_at", "timezone", "credits")
_HOURS_KEYS = ("evaluated_at", "timezone")
# Router 200-body diagnostics. Planner summaries used to drop these, so a
# no_path_within_area looked identical to a snap miss.
_ROUTE_HINT_KEYS = (
    "reason",
    "search_buffer_m",
    "snap_radius_m",
    "nearest_edge_distance_m",
    "credits",
)


def _forward_response_headers(payload: Any) -> dict[str, Any]:
    """Pass through upstream HTTP headers stored on the client payload."""
    if isinstance(payload, dict):
        headers = payload.get("response_headers")
        if isinstance(headers, dict):
            return {"response_headers": dict(headers)}
    return {}


def _context_fields(
    payload: Any,
    *,
    keys: tuple[str, ...] = _CONTEXT_KEYS,
) -> dict[str, Any]:
    """Copy hours/billing fields from a payload or its ``metadata`` object."""
    out: dict[str, Any] = {}
    if not isinstance(payload, dict):
        return out
    blobs: list[dict[str, Any]] = []
    meta = payload.get("metadata")
    if isinstance(meta, dict):
        blobs.append(meta)
    blobs.append(payload)
    for blob in blobs:
        for key in keys:
            if key in out:
                continue
            value = blob.get(key)
            if value is not None:
                out[key] = value
    return out


def normalize_search_origin(point: dict[str, float] | None) -> dict[str, float] | None:
    """``{lat, lng}`` from a places/routes point (accepts ``lon`` as ``lng``)."""
    if not isinstance(point, dict):
        return None
    lat = point.get("lat")
    lng = point.get("lng", point.get("lon"))
    if lat is None or lng is None:
        return None
    return {"lat": float(lat), "lng": float(lng)}


def with_search_origin(payload: Any, point: dict[str, float] | None) -> Any:
    """Attach ``search_origin`` for map preview without mutating the client payload."""
    origin = normalize_search_origin(point)
    if origin is None:
        return payload
    if isinstance(payload, OSMFeatureCollection):
        # Copy foreign members (evaluated_at, etc.); to_dict() would drop them.
        out = dict(payload)
        out["features"] = [dict(f) for f in (payload.get("features") or [])]
        out["search_origin"] = origin
        return out
    if isinstance(payload, dict):
        out = dict(payload)
        out["search_origin"] = origin
        return out
    return payload


def copy_search_origin(src: Any, dest: dict[str, Any]) -> None:
    """Propagate ``search_origin`` onto a derived collection payload."""
    if isinstance(src, dict) and isinstance(src.get("search_origin"), dict):
        origin = normalize_search_origin(src["search_origin"])
        if origin is not None:
            dest["search_origin"] = origin


def search_origin_of(payload: Any) -> dict[str, float] | None:
    if isinstance(payload, dict):
        return normalize_search_origin(payload.get("search_origin"))
    return None


def is_open_now(feat: dict[str, Any]) -> bool:
    return (feat.get("properties") or {}).get("openNow") is True


def feature_tags(feat: dict[str, Any]) -> dict[str, Any]:
    """Copy OSM ``properties.tags``. Planner summaries include this for ad-hoc questions."""
    tags = ((feat.get("properties") or {}).get("tags") or {})
    return dict(tags) if isinstance(tags, dict) else {}


def feature_name(feat: dict[str, Any]) -> str | None:
    name = feature_tags(feat).get("name")
    return str(name) if name else None


def _as_fc_dict(payload: Any) -> dict[str, Any]:
    if isinstance(payload, OSMFeatureCollection):
        return payload.to_dict()
    if isinstance(payload, DensityFeatureCollection) or (
        isinstance(payload, dict) and payload.get("type") == "FeatureCollection"
    ):
        return {
            "type": "FeatureCollection",
            "features": list(payload.get("features") or []),
        }
    raise TypeError("expected a GeoJSON FeatureCollection")


def _fc_with_origin(payload: Any, features: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a FeatureCollection, preserving ``search_origin`` when stored."""
    fc: dict[str, Any] = {"type": "FeatureCollection", "features": features}
    origin = search_origin_of(payload)
    if origin is not None:
        fc["search_origin"] = origin
    if is_density_grid(payload) or is_density_grid(fc):
        fc["kind"] = "density"
        if isinstance(payload, dict):
            if payload.get("total") is not None:
                fc["total"] = payload["total"]
            if "truncated" in payload:
                fc["truncated"] = bool(payload["truncated"])
    return fc


def _features_from_payload(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [p for p in payload if isinstance(p, dict) and p.get("type") == "Feature"]
    if isinstance(payload, (OSMFeatureCollection, DensityFeatureCollection)):
        return [dict(f) for f in payload.get("features") or []]
    if not isinstance(payload, dict):
        return []
    if payload.get("type") in ("FeatureCollection", "DensityFeatureCollection"):
        return list(payload.get("features") or [])
    if payload.get("type") == "Feature":
        return [payload]
    items = payload.get("items")
    if isinstance(items, list):
        out: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            feat = item.get("feature")
            if isinstance(feat, dict):
                out.append(feat)
        return out
    feat = payload.get("feature")
    if isinstance(feat, dict):
        return [feat]
    return []


_POLYGON_TYPES = frozenset({"Polygon", "MultiPolygon"})


def _geometry_from_payload(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    geom = payload.get("geometry")
    if isinstance(geom, dict) and geom.get("type"):
        return geom
    return None


def _is_polygon_geom(geom: Any) -> bool:
    return isinstance(geom, dict) and geom.get("type") in _POLYGON_TYPES


def _polygon_geoms(payload: Any) -> list[dict[str, Any]]:
    """Polygon/MultiPolygon geoms: top-level (isochrone) or per-feature (query)."""
    geom = _geometry_from_payload(payload)
    if _is_polygon_geom(geom):
        return [geom]
    out: list[dict[str, Any]] = []
    for feat in _features_from_payload(payload):
        feat_geom = feat.get("geometry")
        if _is_polygon_geom(feat_geom):
            out.append(feat_geom)
    return out


def _point_lon_lat(geom: Any) -> tuple[float, float] | None:
    if isinstance(geom, dict) and geom.get("type") == "Point":
        coords = geom.get("coordinates") or []
        if len(coords) >= 2:
            return float(coords[0]), float(coords[1])
    return None


def _lon_lat(feat: dict[str, Any]) -> tuple[float, float] | None:
    pt = _point_lon_lat(feat.get("geometry") or {})
    if pt is None:
        centroid = (feat.get("properties") or {}).get("centroid") or {}
        pt = _point_lon_lat(centroid)
    return pt


def _summarize_density(collection_id: str, payload: Any) -> dict[str, Any]:
    """Planner summary of occupied bins. lon/lat/count scalars, no coordinate arrays.

    ``count`` is the number of cells returned. ``total`` is the feature sum
    before ``limit``. Items are the densest cells (the API orders by count).
    """
    if not isinstance(payload, dict) or not (
        payload.get("type") in ("FeatureCollection", "DensityFeatureCollection")
        or is_density_grid(payload)
    ):
        raise TypeError("expected a density FeatureCollection")
    feats = _feature_seq(payload)
    items: list[dict[str, Any]] = []
    for feat in feats:
        if len(items) >= SUMMARY_ITEM_CAP:
            break
        if not isinstance(feat, dict):
            continue
        pt = _lon_lat(feat)
        if pt is None:
            continue
        props = feat.get("properties") or {}
        items.append({"lon": pt[0], "lat": pt[1], "count": props.get("count")})
    out = _summary_items(collection_id, len(feats), items)
    out["total"] = payload.get("total", 0)
    out["truncated"] = bool(payload.get("truncated"))
    out.update(_forward_response_headers(payload))
    return out


def _is_density_grid(payload: Any) -> bool:
    return is_density_grid(payload)


def _summarize_count(payload: Any) -> dict[str, Any]:
    """Planner-facing histogram. No collection_id (nothing to draw).

    Pass every API group through. ``SUMMARY_ITEM_CAP`` is for GeoJSON item
    lists; ``truncated`` is the server extra-groups flag.
    """
    if not isinstance(payload, dict):
        raise TypeError("expected a count histogram dict")
    groups = payload.get("groups") or []
    if not isinstance(groups, list):
        groups = []
    out = {
        "total": payload.get("total", 0),
        "truncated": bool(payload.get("truncated")),
        "groups": [
            {"value": g.get("value"), "count": g.get("count")}
            for g in groups
            if isinstance(g, dict)
        ],
    }
    out.update(_forward_response_headers(payload))
    return out


def _non_places_reason(payload: Any) -> str | None:
    """Join/route payloads have no place list; filtering them looked like count 0."""
    if _is_density_grid(payload):
        return "is a density grid"
    if isinstance(payload, dict) and payload.get("type") == "PairList":
        return "is a nearest_within/pairs_within result"
    if (
        isinstance(payload, dict)
        and _geometry_from_payload(payload) is not None
        and not isinstance(payload.get("items"), list)
        and not _features_from_payload(payload)
    ):
        return "is a route or isochrone"
    return None


def _reject_non_places(payload: Any, collection_id: str, action: str) -> None:
    reason = _non_places_reason(payload)
    if reason is None:
        return
    raise ValueError(
        f"{collection_id} {reason}; {action} a places search collection_id instead"
    )


def require_places_search_spatial(
    bbox: str | None,
    location: dict[str, float] | None,
) -> None:
    """Places search is bbox *or* location+radius, never both or neither."""
    if bbox and location is not None:
        raise ValueError("places_search accepts bbox or location+radius, not both")
    if not bbox and location is None:
        raise ValueError("places_search requires bbox or location+radius")


def _stop_item(stop: Any, index: int) -> dict[str, Any]:
    """Planner-facing stop: lon/lat scalars plus id/name when the API sent them."""
    if not isinstance(stop, dict):
        return {"index": index, "value": stop}
    item: dict[str, Any] = {}
    if stop.get("id") is not None:
        item["id"] = stop["id"]
    if stop.get("name") is not None:
        item["name"] = stop["name"]
    pt = _stop_lon_lat(stop)
    if pt is not None:
        item["lon"], item["lat"] = pt
    if not item:
        item["index"] = index
    return item


def _stop_lon_lat(stop: Any) -> tuple[float, float] | None:
    if not isinstance(stop, dict):
        return None
    lon = stop.get("lon", stop.get("lng"))
    lat = stop.get("lat")
    if lon is None or lat is None:
        return None
    try:
        return float(lon), float(lat)
    except (TypeError, ValueError):
        return None


def _coord_key(lon: float, lat: float) -> tuple[int, int]:
    """~0.1 m grid so route stops match the places they were taken from."""
    return (round(lon * 1_000_000), round(lat * 1_000_000))


def _copy_feature(feat: dict[str, Any]) -> dict[str, Any]:
    out = dict(feat)
    props = feat.get("properties")
    if isinstance(props, dict):
        out["properties"] = dict(props)
        tags = props.get("tags")
        if isinstance(tags, dict):
            out["properties"]["tags"] = dict(tags)
    return out


def _bare_stop_feature(stop: dict[str, Any], lon: float, lat: float) -> dict[str, Any]:
    """Point pin when no stored place matches this stop."""
    props: dict[str, Any] = {}
    name = stop.get("name")
    if name is not None:
        props["name"] = str(name)
        props["tags"] = {"name": str(name)}
    feat: dict[str, Any] = {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [lon, lat]},
        "properties": props,
    }
    if stop.get("id") is not None:
        feat["id"] = stop["id"]
    return feat


def _ordered_stop_point_features(
    payload: dict[str, Any],
    place_by_coord: dict[tuple[int, int], dict[str, Any]],
) -> list[dict[str, Any]]:
    """Map pins for ``ordered_stops``: stored places when coords match, else lon/lat."""
    ordered = payload.get("ordered_stops")
    if not isinstance(ordered, list):
        return []
    seen: set[tuple[int, int]] = set()
    out: list[dict[str, Any]] = []
    for stop in ordered:
        pt = _stop_lon_lat(stop)
        if pt is None:
            continue
        key = _coord_key(*pt)
        if key in seen:
            continue
        seen.add(key)
        place = place_by_coord.get(key)
        if place is not None:
            out.append(_copy_feature(place))
        elif isinstance(stop, dict):
            out.append(_bare_stop_feature(stop, pt[0], pt[1]))
        else:
            out.append(_bare_stop_feature({}, pt[0], pt[1]))
    return out


_COORDINATE_PROPERTY_KEYS = frozenset({"centroid", "coordinates"})


def _without_geometry(el: dict[str, Any]) -> dict[str, Any]:
    """Element minus ``out geom`` vertex lists, its own and its members'.

    ``bounds``, ``center`` and node ``lat``/``lon`` stay. A member that is not
    a dict is left as it is.
    """
    out = {k: v for k, v in el.items() if k != "geometry"}
    members = out.get("members")
    if isinstance(members, list):
        out["members"] = [
            {k: v for k, v in m.items() if k != "geometry"} if isinstance(m, dict) else m
            for m in members
        ]
    return out


def _has_vertex_list(el: dict[str, Any]) -> bool:
    """True when the element or a relation member carries an ``out geom`` vertex list."""
    if el.get("geometry"):
        return True
    members = el.get("members")
    if not isinstance(members, list):
        return False
    return any(isinstance(m, dict) and m.get("geometry") for m in members)


def _overpass_line(el: dict[str, Any], max_chars: int, *, geometry: bool) -> tuple[str, bool, bool]:
    """Compact JSON for one element, whether vertices were dropped, and whether the line is a stub.

    ``geometry=false`` always drops vertex lists. ``geometry=true`` prints them
    when the line fits in ``max_chars``; when it does not, the line is the
    element without vertices (tags, bounds, member refs) instead of a stub.
    A line that still exceeds ``max_chars`` is a stub, so the next offset moves on.
    The stub flag is separate from the vertex flag: a stub has lost tags as well.
    """
    vertices_too_big = False
    body: dict[str, Any] = el
    if not geometry:
        body = _without_geometry(el)
    line = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    if geometry and len(line) > max_chars and _has_vertex_list(el):
        body = _without_geometry(el)
        line = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        vertices_too_big = True
    stubbed = False
    if len(line) > max_chars:
        line = json.dumps(
            {"type": el.get("type"), "id": el.get("id"), "omitted_chars": len(line)},
            separators=(",", ":"),
        )
        stubbed = True
    return line, vertices_too_big, stubbed


def _overpass_page(
    payload: dict[str, Any], offset: int, max_chars: int,
    *, geometry: bool = False, stored: bool = False
) -> str:
    """Text page of an ``[out:json]`` body: header lines, then one element per line.

    ``offset`` counts elements, so a page never splits one.
    """
    elements = [el for el in payload.get("elements") or [] if isinstance(el, dict)]
    lines: list[str] = []
    used = 0
    omitted = False
    vertices_too_big = False
    stubbed = False
    for el in elements[offset:]:
        line, too_big, was_stub = _overpass_line(el, max_chars, geometry=geometry)
        if lines and used + len(line) + 1 > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
        omitted = omitted or (not geometry and _has_vertex_list(el))
        vertices_too_big = vertices_too_big or too_big
        stubbed = stubbed or was_stub
    types = Counter(str(el.get("type")) for el in elements)
    head = f"{len(elements)} elements"
    if types:
        head += " (" + ", ".join(f"{n} {kind}" for kind, n in types.items()) + ")"
    osm3s = payload.get("osm3s")
    if isinstance(osm3s, dict) and osm3s.get("timestamp_osm_base"):
        head += f", data as of {osm3s['timestamp_osm_base']}"
    end = offset + len(lines)
    if offset or end < len(elements):
        head += f". Showing {len(lines)} from offset {offset}"
        if end < len(elements):
            head += f"; next offset={end}"
    out = [head + ".", "Data (c) OpenStreetMap contributors, ODbL 1.0."]
    if payload.get("_maplark_geometry_dropped"):
        out.append(
            "vertex lists were not kept: the result exceeded the session store. "
            "Draw it with [out:geojson] and preview_map."
        )
    elif omitted:
        out.append(
            "geometry omitted: same query with geometry=true reads vertex lists that fit in "
            "max_chars from the stored result, free. A longer list stays omitted; draw it "
            "with [out:geojson] and preview_map."
        )
    if stubbed:
        out.append(
            "an element exceeded max_chars and was reduced to type, id, and omitted_chars. "
            "Raise max_chars (up to 200000) and pass geometry=true to re-read it from the stored result."
        )
    elif vertices_too_big:
        out.append(
            "vertex list exceeds max_chars and was left out. Use [out:geojson] and preview_map to draw it."
        )
    if payload.get("remark"):
        out.append(f"remark: {payload['remark']}")
    headers = payload.get("response_headers")
    if stored:
        out.append("Read from the stored result: no query run, no credits.")
    elif headers:
        out.append(" ".join(f"{key}: {value}" for key, value in headers.items()))
    return "\n".join(out + lines)


_WEBSITE_TAG_KEYS = ("website", "contact:website")


def _http_website(value: Any) -> str | None:
    """An ``http`` or ``https`` URL. A bare host becomes ``https://``. Other schemes are rejected."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or any(ch.isspace() for ch in text):
        return None
    lower = text.lower()
    if lower.startswith("https://") or lower.startswith("http://"):
        return text
    if ":" in text or text.startswith("//") or "." not in text:
        return None
    return "https://" + text


def _website_from_tags(tags: dict[str, Any]) -> str | None:
    """Official site: ``website``, else ``contact:website``. Only http(s) values."""
    for key in _WEBSITE_TAG_KEYS:
        found = _http_website(tags.get(key))
        if found:
            return found
    return None


def _slim_tags(
    tags: dict[str, Any],
    *,
    name: Any,
    drop_hours: bool,
    website: str | None = None,
) -> dict[str, Any]:
    """Tags minus a ``name`` that repeats item ``name`` and, with ``openNow``, ``opening_hours``.

    A promoted ``website`` drops ``website`` / ``contact:website`` tags that repeat it.
    A different ``contact:website`` stays in tags.
    """
    drop = {"opening_hours"} if drop_hours else set()
    if name and str(tags.get("name")) == str(name):
        drop.add("name")
    if website:
        for key in _WEBSITE_TAG_KEYS:
            value = tags.get(key)
            if isinstance(value, str) and (
                value.strip() == website or _http_website(value) == website
            ):
                drop.add(key)
    return {k: v for k, v in tags.items() if k not in drop}


def _place_item(feat: dict[str, Any], *, distance_m: float | None = None) -> dict[str, Any]:
    """Planner summary of one feature: API properties minus coordinate fields.

    Copies ``properties`` except ``centroid`` and ``coordinates`` (so
    ``area_m2``, ``length_m``, ``openNow``, ``tags``, … pass through).
    ``osm_id`` is dropped when it repeats ``id``; ``tags`` omits ``name``
    when it equals ``name`` and ``opening_hours`` when ``openNow`` is present.
    Adds ``id``, ``name`` (from tags when missing), ``website`` (from
    ``tags.website``, else ``tags.contact:website``; that copied key leaves
    ``tags``), ``lon``/``lat`` from geometry or centroid, and optional join
    ``distance_m``.
    """
    props = feat.get("properties")
    item: dict[str, Any] = {
        key: value
        for key, value in (props.items() if isinstance(props, dict) else [])
        if key not in _COORDINATE_PROPERTY_KEYS
    }
    item["id"] = feat.get("id")
    osm_id = item.get("osm_id")
    if osm_id is not None and str(item["id"]).rsplit("/", 1)[-1] == str(osm_id).rsplit("/", 1)[-1]:
        del item["osm_id"]
    tags = item.get("tags")
    tags = dict(tags) if isinstance(tags, dict) else feature_tags(feat)
    name = item.get("name")
    if name is None or name == "":
        name = str(tags["name"]) if tags.get("name") else None
    item["name"] = str(name) if name is not None else None
    website = _http_website(item.get("website")) or _website_from_tags(tags)
    if website:
        item["website"] = website
    else:
        item.pop("website", None)
        website = None
    item["tags"] = _slim_tags(
        tags, name=item["name"], drop_hours=item.get("openNow") is not None, website=website
    )
    pt = _lon_lat(feat)
    if pt is not None:
        item["lon"], item["lat"] = pt
    if distance_m is not None:
        item["distance_m"] = distance_m
    return item


def _place_items(feats: list[Any]) -> list[dict[str, Any]]:
    """Planner summaries for the first ``SUMMARY_ITEM_CAP`` features."""
    return [_place_item(f) for f in feats[:SUMMARY_ITEM_CAP]]


def _feature_seq(payload: Any) -> list[Any]:
    """Feature list without copying each feature to a new dict."""
    if isinstance(payload, dict) and payload.get("type") in (
        "FeatureCollection",
        "DensityFeatureCollection",
        "OSMFeatureCollection",
    ):
        feats = payload.get("features") or []
        return feats if isinstance(feats, list) else list(feats)
    return _features_from_payload(payload)


def _nearby_items(
    payload: dict[str, Any],
    *,
    cap: int = SUMMARY_ITEM_CAP,
) -> tuple[int, list[dict[str, Any]]]:
    count = 0
    out: list[dict[str, Any]] = []
    for item in payload.get("items") or []:
        if not isinstance(item, dict):
            continue
        feat = item.get("feature")
        if not isinstance(feat, dict):
            continue
        dist = item.get("distance_m")
        count += 1
        if len(out) < cap:
            out.append(_place_item(feat, distance_m=float(dist) if dist is not None else None))
    return count, out


def _summary_items(
    collection_id: str,
    count: int,
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    """Planner summary: full ``count``, ``items`` capped. Flag when the list is a prefix."""
    out: dict[str, Any] = {
        "collection_id": collection_id,
        "count": count,
        "items": items,
    }
    if count > len(items):
        out["items_truncated"] = True
    return out


def _pair_item(pair: dict[str, Any]) -> dict[str, Any]:
    feat = pair["feature"]
    near = pair["nearest"]
    item = _place_item(feat, distance_m=pair["distance_m"])
    item.update(
        {
            "nearest_id": near.get("id"),
            "nearest_name": feature_name(near),
            # No nearest_openNow is emitted, so keep opening_hours here.
            "nearest_tags": _slim_tags(
                feature_tags(near), name=feature_name(near), drop_hours=False
            ),
        }
    )
    npt = _lon_lat(near)
    if npt is not None:
        item["nearest_lon"], item["nearest_lat"] = npt
    return item


def _coord_vertices(coords: Any) -> int:
    """Positions in a GeoJSON coordinate array."""
    if not isinstance(coords, list) or not coords:
        return 0
    if isinstance(coords[0], (int, float)):
        return 1
    return sum(_coord_vertices(part) for part in coords)


def _geometry_vertices(geom: Any) -> int:
    if not isinstance(geom, dict):
        return 0
    return _coord_vertices(geom.get("coordinates"))


def _vertices_in(seq: list[Any]) -> int:
    total = 0
    for item in seq:
        if not isinstance(item, dict):
            continue
        total += _geometry_vertices(item.get("geometry"))
        for key in ("feature", "nearest"):
            nested = item.get(key)
            if isinstance(nested, dict):
                total += _geometry_vertices(nested.get("geometry"))
    return total


def _stored_size(payload: Any) -> int:
    """Vertices in the stored geometry, and at least one per feature, item, or pair.

    A route or isochrone has no feature list; its linestring or polygon counts.
    A point feature is one vertex, so a collection of points still counts features.
    """
    if not isinstance(payload, dict):
        return 1
    for key in ("features", "items", "pairs"):
        seq = payload.get(key)
        if isinstance(seq, list):
            return max(len(seq), _vertices_in(seq))
    return max(1, _geometry_vertices(payload.get("geometry")))


def _overpass_vertex_count(payload: dict[str, Any]) -> int:
    """``out geom`` positions on elements and relation members."""
    total = 0
    elements = payload.get("elements") or []
    if not isinstance(elements, list):
        return 0
    for el in elements:
        if not isinstance(el, dict):
            continue
        geom = el.get("geometry")
        if isinstance(geom, list):
            total += len(geom)
        members = el.get("members")
        if isinstance(members, list):
            for member in members:
                if isinstance(member, dict) and isinstance(member.get("geometry"), list):
                    total += len(member["geometry"])
    return total


def _retain_overpass_body(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep the body for free paging. Drop vertex lists when they exceed the store cap."""
    if _overpass_vertex_count(payload) <= _STORE_MAX_FEATURES:
        return payload
    elements = [
        _without_geometry(el) if isinstance(el, dict) else el
        for el in (payload.get("elements") or [])
    ]
    kept = dict(payload)
    kept["elements"] = elements
    kept["_maplark_geometry_dropped"] = True
    return kept


async def invoke_client(client: Any, name: str, *args: Any, **kwargs: Any) -> Any:
    """Call ``name_async`` on an async MapLark client, else the sync method."""
    fn = getattr(client, f"{name}_async", None) or getattr(client, name)
    result = fn(*args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


def assert_no_coordinate_arrays(obj: Any) -> None:
    """Raise if a planner-facing payload still has GeoJSON coordinate arrays."""
    if isinstance(obj, dict):
        if "coordinates" in obj:
            raise AssertionError("planner payload must not include coordinates")
        for value in obj.values():
            assert_no_coordinate_arrays(value)
    elif isinstance(obj, list):
        for value in obj:
            assert_no_coordinate_arrays(value)


class GeoAgentSession:
    """Per-connection collection store plus thin client/local tool methods.

    HTTP methods are async so they can use :class:`AsyncOSMFeaturesClient`.
    Sync test fakes still work (``invoke_client`` calls ``places_search``).
    """

    def __init__(
        self,
        client: Any,
        *,
        max_collections: int = _STORE_MAX_COLLECTIONS,
    ) -> None:
        self._client = client
        self._store: OrderedDict[str, Any] = OrderedDict()
        # Last [out:json] body. offset and geometry=true re-read it until the next
        # [out:json] query replaces it. One body per session, outside the collection
        # cap: dropping it on _put re-billed the next page.
        self._overpass_last: tuple[str, dict[str, Any]] | None = None
        self._next = 1
        self._last_put: str | None = None
        self._last_places_put: str | None = None
        self._max_collections = max_collections

    def _unique_save_as(self, label: str) -> str:
        """Keep an existing label. A reuse is stored as ``label_2``, ``label_3``, …"""
        base = normalize_save_as(label)
        if base not in self._store:
            return base
        n = 2
        while True:
            suffix = f"_{n}"
            if len(base) + len(suffix) <= 64:
                candidate = f"{base}{suffix}"
            else:
                digest = hashlib.sha1(base.encode("utf-8")).hexdigest()[:8]
                candidate = f"s_{digest}{suffix}"
            if candidate not in self._store:
                return validate_collection_id(candidate)
            n += 1

    def _put(self, payload: Any, save_as: str | None = None) -> str:
        label = (save_as or "").strip()
        if label:
            key = self._unique_save_as(label)
        else:
            key = f"fc_{self._next}"
            self._next += 1
            while key in self._store:
                key = f"fc_{self._next}"
                self._next += 1
        self._store[key] = payload
        self._store.move_to_end(key)
        self._last_put = key
        if _non_places_reason(payload) is None:
            self._last_places_put = key
        self._evict(key)
        return key

    def _evict(self, newest: str) -> None:
        """Trim the store after *newest* was stored; *newest* always stays.

        Over the collection count cap: least recently used first. Over the
        vertex cap: the largest older collection first, so one big roads or
        rivers result does not wipe the small POI sets it is about to be
        joined with. Older collections keep a reserve of a tenth of the cap
        even when *newest* alone is over it.
        """
        # _put moved *newest* to the end, so popping the front never drops it.
        while len(self._store) > max(self._max_collections, 1):
            self._store.popitem(last=False)
        sizes = {key: _stored_size(value) for key, value in self._store.items()}
        budget = max(_STORE_MAX_FEATURES - sizes.pop(newest), _STORE_MAX_FEATURES // 10)
        others = sum(sizes.values())
        # sorted is stable: equal sizes go oldest first.
        for key in sorted(sizes, key=sizes.__getitem__, reverse=True):
            if others <= budget:
                break
            del self._store[key]
            others -= sizes[key]

    def latest_collection_id(self) -> str:
        if self._last_put is None or self._last_put not in self._store:
            raise KeyError("no stored collection; search or query first")
        return self._last_put

    def latest_places_collection_id(self) -> str:
        """Last stored places/search collection, skipping a later route or join."""
        if self._last_places_put is not None and self._last_places_put in self._store:
            return self._last_places_put
        for key in reversed(self._store):
            if _non_places_reason(self._store[key]) is None:
                return key
        raise KeyError("no stored places collection; search first")

    def resolve_collection_id(
        self, collection_id: str | None, *, places: bool = False
    ) -> str:
        if collection_id is None or not str(collection_id).strip():
            if places:
                return self.latest_places_collection_id()
            return self.latest_collection_id()
        return str(collection_id).strip()

    def get(self, collection_id: str) -> Any:
        try:
            payload = self._store[collection_id]
        except KeyError as exc:
            raise KeyError(f"unknown collection_id {collection_id!r}") from exc
        self._store.move_to_end(collection_id)
        return payload

    def _summarize_places(self, collection_id: str, payload: Any) -> dict[str, Any]:
        if isinstance(payload, dict) and isinstance(payload.get("items"), list):
            count, items = _nearby_items(payload)
        else:
            feats = _feature_seq(payload)
            count = len(feats)
            items = _place_items(feats)
        summary = _summary_items(collection_id, count, items)
        summary.update(_context_fields(payload))
        return summary

    def _route_hint_fields(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {key: payload[key] for key in _ROUTE_HINT_KEYS if payload.get(key) is not None}

    def _enrich_stop(
        self,
        stop: Any,
        index: int,
        place_by_coord: dict[tuple[int, int], dict[str, Any]],
    ) -> dict[str, Any]:
        item = _stop_item(stop, index)
        if item.get("id") is not None and item.get("name") is not None:
            return item
        pt = _stop_lon_lat(stop)
        if pt is None:
            return item
        place = place_by_coord.get(_coord_key(*pt))
        if place is None:
            return item
        if item.get("id") is None and place.get("id") is not None:
            item["id"] = place["id"]
        if item.get("name") is None:
            name = feature_name(place)
            if name is not None:
                item["name"] = name
        return item

    def _summarize_route(self, collection_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ordered = payload.get("ordered_stops") or []
        stops: list[dict[str, Any]] = []
        if isinstance(ordered, list):
            place_by_coord = self._place_features_by_coord()
            stops = [self._enrich_stop(stop, i, place_by_coord) for i, stop in enumerate(ordered)]
        out = {
            "collection_id": collection_id,
            "status": payload.get("status"),
            "distance_m": payload.get("distance_m"),
            "duration_s": payload.get("duration_s"),
            "stop_distances_m": payload.get("stop_distances_m"),
            "ordered_stop_count": len(stops),
            "ordered_stops": stops,
        }
        out.update(self._route_hint_fields(payload))
        return out

    async def places_search(
        self,
        *,
        bbox: str | None = None,
        location: dict[str, float] | None = None,
        radius: float | None = None,
        tags: list[str] | None = None,
        limit: int | None = None,
        open_now: bool = False,
        as_of: str | None = None,
        auto_split: bool = False,
        auto_split_skip_count: bool = True,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        require_places_search_spatial(bbox, location)
        payload = with_search_origin(
            await invoke_client(
                self._client,
                "places_search",
                bbox=bbox,
                location=location,
                radius=radius,
                tags=tags,
                limit=limit,
                open_now=open_now,
                as_of=as_of,
                auto_split=auto_split,
                auto_split_skip_count=auto_split_skip_count,
            ),
            location,
        )
        cid = self._put(payload, save_as=save_as)
        return self._summarize_places(cid, payload)

    async def places_nearby(
        self,
        *,
        location: dict[str, float],
        radius: float | None = None,
        tags: list[str] | None = None,
        limit: int | None = None,
        open_now: bool = False,
        as_of: str | None = None,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        payload = with_search_origin(
            await invoke_client(
                self._client,
                "places_nearby",
                location=location,
                radius=radius,
                tags=tags,
                limit=limit,
                open_now=open_now,
                as_of=as_of,
            ),
            location,
        )
        cid = self._put(payload, save_as=save_as)
        return self._summarize_places(cid, payload)

    async def places_details(
        self,
        osm_type: str,
        osm_id: int | str | None = None,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        payload = await invoke_client(self._client, "places_details", osm_type, osm_id)
        cid = self._put(payload, save_as=save_as)
        feats = _features_from_payload(payload)
        item = _place_item(feats[0]) if feats else None
        out: dict[str, Any] = {"collection_id": cid, "item": item}
        out.update(_context_fields(payload))
        return out

    async def geocode(self, q: str) -> dict[str, Any]:
        """Place name to lon/lat and bbox (``GET /geocode/nominatim/search``)."""
        return await invoke_client(self._client, "geocode", q)

    async def geocode_reverse(
        self,
        lat: float,
        lon: float,
        zoom: int | None = None,
    ) -> dict[str, Any]:
        """Point to lon/lat and bbox (``GET /geocode/nominatim/reverse``)."""
        kwargs: dict[str, Any] = {}
        if zoom is not None:
            kwargs["zoom"] = zoom
        return await invoke_client(
            self._client, "geocode_reverse", lat, lon, **kwargs
        )

    async def usage(self) -> dict[str, Any]:
        """Credits used and left this cycle (``GET /v1/usage``). ``upgrade_url`` is the plan page."""
        return await invoke_client(self._client, "usage")

    async def tiers(self) -> dict[str, Any]:
        """Self-serve plans (``GET /v1/tiers``): price, credits, rates and limits, the tagged search
        window in km (bbox as an equatorial km², radius in km), ``est_requests_per_month`` (credits divided by the user's average cost per request, else a typical one), per-second request rate, and the caller's ``current`` tier."""
        me = await self.usage()
        catalog = (await invoke_client(self._client, "tiers"))["tiers"]
        mine = me.get("avg_credits_per_request")
        avg = mine or _TYPICAL_CREDITS_PER_REQUEST
        plans: dict[str, Any] = {}
        for t in catalog:
            if t["id"] == "enterprise":  # by contract: no price, no self-serve upgrade
                continue
            plan = {k: t.get(k) for k in _PLAN_KEYS}
            # One bucket covers query, count, density, places, routes and Overpass; tile is not served here.
            plan["req_per_second"] = (t.get("req_per_second") or {}).get("geojson")
            plan["req_per_second_burst"] = (t.get("req_per_second_burst") or {}).get("geojson")
            bbox, radius = t.get("max_bbox_area_tagged"), t.get("max_around_radius_m_tagged")
            n = t["credits_per_month"] / avg
            step = 100_000 if n >= 1_000_000 else 1000  # as the plan page rounds
            plan["est_requests_per_month"] = round(n / step) * step
            plan["max_bbox_km2_equatorial"] = None if bbox is None else round(bbox * _KM_PER_DEG**2)
            plan["max_radius_km"] = None if radius is None else round(radius / 1000, 1)
            plans[t["id"]] = plan
        return {
            "current": me.get("tier"),
            "upgrade_url": me.get("upgrade_url"),
            "avg_credits_per_request": round(avg, 2),
            "avg_basis": "your usage this cycle" if mine else "typical request (no billed requests yet)",
            "plans": plans,
        }

    async def routes_isochrone(
        self,
        *,
        origin: dict[str, float],
        max_distance_m: float | None = None,
        duration_s: float | None = None,
        search_buffer_m: float | None = None,
        travel_mode: str | None = None,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        payload = with_search_origin(
            await invoke_client(
                self._client,
                "routes_isochrone",
                origin=origin,
                max_distance_m=max_distance_m,
                duration_s=duration_s,
                search_buffer_m=search_buffer_m,
                travel_mode=normalize_travel_mode(travel_mode),
            ),
            origin,
        )
        cid = self._put(payload, save_as=save_as)
        out = {
            "collection_id": cid,
            "status": payload.get("status") if isinstance(payload, dict) else None,
            "distance_m": payload.get("distance_m") if isinstance(payload, dict) else None,
            "duration_s": payload.get("duration_s") if isinstance(payload, dict) else None,
            "geometry_type": (payload.get("geometry") or {}).get("type")
            if isinstance(payload, dict)
            else None,
        }
        if isinstance(payload, dict):
            out.update(self._route_hint_fields(payload))
        return out

    async def routes_path(
        self,
        *,
        stops: list[dict[str, float]],
        search_buffer_m: float | None = None,
        travel_mode: str | None = None,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        payload = await invoke_client(
            self._client,
            "routes_path",
            stops=stops,
            search_buffer_m=search_buffer_m,
            travel_mode=normalize_travel_mode(travel_mode),
        )
        cid = self._put(payload, save_as=save_as)
        return self._summarize_route(cid, payload if isinstance(payload, dict) else {})

    async def routes_optimized_path(
        self,
        *,
        start: dict[str, float],
        stops: list[dict[str, float]],
        search_buffer_m: float | None = None,
        loop: bool | None = None,
        travel_mode: str | None = None,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        payload = await invoke_client(
            self._client,
            "routes_optimized_path",
            start=start,
            stops=stops,
            search_buffer_m=search_buffer_m,
            loop=loop,
            travel_mode=normalize_travel_mode(travel_mode),
        )
        cid = self._put(payload, save_as=save_as)
        return self._summarize_route(cid, payload if isinstance(payload, dict) else {})

    async def query(
        self,
        *,
        bbox: str | None = None,
        location: str | None = None,
        radius: float | None = None,
        type: str | list[str] | None = None,  # noqa: A002
        way_shape: str | None = None,
        tags: list[str] | str | None = None,
        within: str | None = None,
        zoom: float | None = None,
        limit: int | None = None,
        auto_split: bool = False,
        auto_split_skip_count: bool = True,
        clip_geometry: bool | None = None,
        disable_budget_warning: bool = False,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        payload = await invoke_client(
            self._client,
            "query",
            bbox=bbox,
            location=location,
            radius=radius,
            type=type,
            way_shape=way_shape,
            tags=tags,
            within=within,
            zoom=zoom,
            centroid=True,
            node_ids=False,  # way node IDs bloat agent context
            members=False,  # so do relation member lists
            clip_geometry=clip_geometry,
            limit=limit,
            auto_split=auto_split,
            auto_split_skip_count=auto_split_skip_count,
            disable_budget_warning=disable_budget_warning,
        )
        cid = self._put(payload, save_as=save_as)
        return self._summarize_query(cid, payload)

    async def count(
        self,
        *,
        group_by: str | None = None,
        bbox: str | None = None,
        location: str | None = None,
        radius: float | None = None,
        type: str | list[str] | None = None,  # noqa: A002
        way_shape: str | None = None,
        tags: list[str] | str | None = None,
        within: str | None = None,
        limit: int | None = None,
        disable_budget_warning: bool = False,
    ) -> dict[str, Any]:
        """Scalar total, or histogram when ``group_by`` is set. Counts, not geometries. Report ``total``."""
        payload = await invoke_client(
            self._client,
            "count",
            group_by=group_by,
            bbox=bbox,
            location=location,
            radius=radius,
            type=type,
            way_shape=way_shape,
            tags=tags,
            within=within,
            limit=limit,
            disable_budget_warning=disable_budget_warning,
        )
        return _summarize_count(payload)

    async def density(
        self,
        *,
        cell_deg: float | None = None,
        bbox: str | None = None,
        location: str | None = None,
        radius: float | None = None,
        type: str | list[str] | None = None,  # noqa: A002
        way_shape: str | None = None,
        tags: list[str] | str | None = None,
        within: str | None = None,
        limit: int | None = None,
        disable_budget_warning: bool = False,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        """Occupied grid bins. Stores the FeatureCollection; summary is cells, not coordinates."""
        payload = await invoke_client(
            self._client,
            "density",
            cell_deg=cell_deg,
            bbox=bbox,
            location=location,
            radius=radius,
            type=type,
            way_shape=way_shape,
            tags=tags,
            within=within,
            limit=limit,
            disable_budget_warning=disable_budget_warning,
        )
        cid = self._put(payload, save_as=save_as)
        return _summarize_density(cid, payload)

    async def overpass(
        self,
        query: str,
        offset: int = 0,
        max_chars: int = OVERPASS_PAGE_CHARS,
        geometry: bool = False,
        save_as: str | None = None,
    ) -> str | dict[str, Any]:
        """Overpass QL via ``POST /api/interpreter``, one text page.

        The body is kept until the next ``[out:json]`` query, so an ``offset``
        or ``geometry=true`` call for the same query reads it instead of running
        (and billing) again, including ``geometry=true`` at offset 0. A later
        stored collection does not drop it. Vertex lists over the session cap
        are dropped before the body is kept.
        ``[out:geojson]`` is a FeatureCollection instead: stored as a collection
        and summarized like ``query``, so it can be drawn and joined.
        ``save_as`` names that collection; it is rejected for ``[out:json]``.
        """
        if leading_out_format(query) == "geojson":
            if offset or geometry:
                raise ValueError("offset and geometry are for [out:json]; read an [out:geojson] result with read_collection")
            payload = await invoke_client(self._client, "overpass", query)
            if not isinstance(payload, dict) or payload.get("type") != "FeatureCollection":
                raise ValueError("overpass [out:geojson] response was not a FeatureCollection")
            return self._summarize_query(self._put(payload, save_as=save_as), payload)
        if save_as:
            raise ValueError("save_as stores an [out:geojson] collection; [out:json] is text and is not stored")
        if offset < 0 or not 1 <= max_chars <= OVERPASS_MAX_PAGE_CHARS:
            raise ValueError(f"offset must be >= 0 and max_chars 1 to {OVERPASS_MAX_PAGE_CHARS}")
        if (offset or geometry) and self._overpass_last is not None and self._overpass_last[0] == query:
            return _overpass_page(
                self._overpass_last[1], offset, max_chars, geometry=geometry, stored=True
            )
        require_json_output(query)
        payload = await invoke_client(self._client, "overpass", query)
        if not isinstance(payload, dict):
            raise ValueError("overpass response was not a JSON object")
        if not isinstance(payload.get("elements") or [], list):
            raise ValueError("overpass response elements was not a list")
        kept = _retain_overpass_body(payload)
        self._overpass_last = (query, kept)
        return _overpass_page(kept, offset, max_chars, geometry=geometry)

    def _summarize_query(self, collection_id: str, payload: Any) -> dict[str, Any]:
        feats = _feature_seq(payload)
        out = _summary_items(
            collection_id,
            len(feats),
            _place_items(feats),
        )
        meta = getattr(payload, "meta", None)
        if meta is not None:
            out["has_more"] = bool(getattr(meta, "has_more", False))
        out.update(_forward_response_headers(payload))
        return out

    def nearest_within(
        self,
        primary_id: str,
        secondary_id: str,
        max_distance_m: float,
        limit: int | None = None,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        pairs = nearest_within(
            _features_from_payload(self.get(primary_id)),
            _features_from_payload(self.get(secondary_id)),
            max_distance_m=max_distance_m,
            limit=limit,
            max_comparisons=MAX_COMPARISONS,
        )
        return self._summarize_pairs(pairs, save_as=save_as)

    def pairs_within(
        self,
        primary_id: str,
        secondary_id: str,
        max_distance_m: float,
        min_distance_m: float = 0,
        limit: int | None = None,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        feats_a = _features_from_payload(self.get(primary_id))
        feats_b = feats_a if primary_id == secondary_id else _features_from_payload(
            self.get(secondary_id)
        )
        pairs = pairs_within(
            feats_a,
            feats_b,
            max_distance_m=max_distance_m,
            min_distance_m=min_distance_m,
            limit=limit,
            max_comparisons=MAX_COMPARISONS,
        )
        return self._summarize_pairs(pairs, save_as=save_as)

    def _summarize_pairs(
        self, pairs: list[dict[str, Any]], save_as: str | None = None
    ) -> dict[str, Any]:
        cid = self._put({"type": "PairList", "pairs": pairs}, save_as=save_as)
        items = [_pair_item(pair) for pair in pairs]
        return _summary_items(cid, len(items), items[:SUMMARY_ITEM_CAP])

    def filter_open(
        self,
        collection_id: str | None = None,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        cid_in = self.resolve_collection_id(collection_id, places=True)
        src = self.get(cid_in)
        _reject_non_places(src, cid_in, "filter_open")
        if isinstance(src, dict) and isinstance(src.get("items"), list):
            opened_items = []
            for item in src["items"]:
                if not isinstance(item, dict):
                    continue
                feat = item.get("feature")
                if isinstance(feat, dict) and is_open_now(feat):
                    opened_items.append(item)
            payload: dict[str, Any] = {"items": opened_items}
        else:
            opened = [f for f in _features_from_payload(src) if is_open_now(f)]
            payload = {"type": "FeatureCollection", "features": opened}
        hours = _context_fields(src, keys=_HOURS_KEYS)
        if hours:
            payload["metadata"] = hours
        copy_search_origin(src, payload)
        cid = self._put(payload, save_as=save_as)
        return self._summarize_places(cid, payload)

    def point_in_polygon(
        self, collection_id: str | None, lon: float, lat: float
    ) -> dict[str, Any]:
        cid = self.resolve_collection_id(collection_id)
        geoms = _polygon_geoms(self.get(cid))
        if not geoms:
            raise ValueError(f"{cid} has no Polygon/MultiPolygon geometry")
        inside = any(point_in_geometry(lon, lat, geom) for geom in geoms)
        return {"collection_id": cid, "inside": inside}

    def points_in_polygon(
        self,
        points_id: str,
        polygon_id: str,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        geoms = _polygon_geoms(self.get(polygon_id))
        if not geoms:
            raise ValueError(f"{polygon_id} has no Polygon/MultiPolygon geometry")
        src = self.get(points_id)
        _reject_non_places(src, points_id, "points_in_polygon")

        def _inside(feat: dict[str, Any]) -> bool:
            pt = _lon_lat(feat)
            if pt is None:
                return False
            lon, lat = pt
            return any(point_in_geometry(lon, lat, geom) for geom in geoms)

        if isinstance(src, dict) and isinstance(src.get("items"), list):
            kept_items = []
            for item in src["items"]:
                if not isinstance(item, dict):
                    continue
                feat = item.get("feature")
                if isinstance(feat, dict) and _inside(feat):
                    kept_items.append(item)
            payload: dict[str, Any] = {"items": kept_items}
        else:
            kept = [f for f in _features_from_payload(src) if _inside(f)]
            payload = {"type": "FeatureCollection", "features": kept}
        hours = _context_fields(src, keys=_HOURS_KEYS)
        if hours:
            payload["metadata"] = hours
        copy_search_origin(src, payload)
        cid = self._put(payload, save_as=save_as)
        return self._summarize_places(cid, payload)

    def _place_features_by_coord(self) -> dict[tuple[int, int], dict[str, Any]]:
        """Index stored Point places so a route preview can pin the same features."""
        index: dict[tuple[int, int], dict[str, Any]] = {}
        for stored in self._store.values():
            for feat in _features_from_payload(stored):
                if not isinstance(feat, dict):
                    continue
                geom = feat.get("geometry") or {}
                if not isinstance(geom, dict) or geom.get("type") != "Point":
                    continue
                pt = _lon_lat(feat)
                if pt is None:
                    continue
                index[_coord_key(*pt)] = feat
        return index

    def read_collection(
        self,
        collection_id: str | None = None,
        offset: int = 0,
        limit: int = SUMMARY_ITEM_CAP,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """One page of a stored collection as summary items. No HTTP, no credits."""
        if offset < 0 or not 1 <= limit <= READ_ITEM_CAP:
            raise ValueError(f"offset must be >= 0 and limit 1 to {READ_ITEM_CAP}")
        cid = self.resolve_collection_id(collection_id)
        payload = self.get(cid)
        if isinstance(payload, dict) and payload.get("type") == "PairList":
            rows, build = payload.get("pairs") or [], _pair_item
        else:
            rows, build = self.export_geojson(cid)["features"], _place_item
        items = [build(row) for row in rows[offset : offset + limit]]
        if tags is not None:
            keep = set(tags)
            for item in items:
                for key in ("tags", "nearest_tags"):
                    value = item.get(key)
                    if isinstance(value, dict):
                        item[key] = {k: v for k, v in value.items() if k in keep}
        out: dict[str, Any] = {"collection_id": cid, "count": len(rows), "items": items}
        if offset + len(items) < len(rows):
            out["next_offset"] = offset + len(items)
        return out

    def export_geojson(self, collection_id: str) -> dict[str, Any]:
        payload = self.get(collection_id)
        if isinstance(payload, dict) and payload.get("type") == "PairList":
            features = []
            for pair in payload.get("pairs") or []:
                feat = dict(pair["feature"])
                props = dict(feat.get("properties") or {})
                props["distance_m"] = pair["distance_m"]
                near = pair.get("nearest") or {}
                props["nearest_id"] = near.get("id")
                feat["properties"] = props
                features.append(feat)
                if isinstance(near, dict) and near.get("geometry") is not None:
                    nfeat = dict(near)
                    nprops = dict(nfeat.get("properties") or {})
                    nprops["distance_m"] = pair["distance_m"]
                    nprops["pair_primary_id"] = feat.get("id")
                    nfeat["properties"] = nprops
                    features.append(nfeat)
            return _fc_with_origin(payload, features)
        if isinstance(payload, dict) and isinstance(payload.get("items"), list):
            features = []
            for item in payload["items"]:
                if not isinstance(item, dict) or not isinstance(item.get("feature"), dict):
                    continue
                feat = dict(item["feature"])
                props = dict(feat.get("properties") or {})
                if item.get("distance_m") is not None:
                    props["distance_m"] = item["distance_m"]
                feat["properties"] = props
                features.append(feat)
            return _fc_with_origin(payload, features)
        geom = _geometry_from_payload(payload)
        if geom is not None and not _features_from_payload(payload):
            props = {
                k: v
                for k, v in (payload.items() if isinstance(payload, dict) else [])
                if k not in ("geometry", "search_origin", "ordered_stops")
            }
            features = [{"type": "Feature", "geometry": geom, "properties": props}]
            if isinstance(payload, dict):
                features.extend(
                    _ordered_stop_point_features(payload, self._place_features_by_coord())
                )
            return _fc_with_origin(payload, features)
        if isinstance(payload, dict) and payload.get("type") == "Feature":
            return _fc_with_origin(payload, [payload])
        if isinstance(payload, (OSMFeatureCollection, DensityFeatureCollection)) or (
            isinstance(payload, dict)
            and payload.get("type") in ("FeatureCollection", "DensityFeatureCollection")
        ):
            return _fc_with_origin(payload, _as_fc_dict(payload)["features"])
        feats = _features_from_payload(payload)
        if feats:
            return _fc_with_origin(payload, feats)
        return _fc_with_origin(payload, _as_fc_dict(payload)["features"])

    def export_geojson_file(
        self,
        collection_id: str | None = None,
        *,
        directory: str | Path | None = None,
    ) -> dict[str, Any]:
        """Write GeoJSON to disk. Planner result is a path, not geometry."""
        cid = validate_collection_id(self.resolve_collection_id(collection_id))
        fc = self.export_geojson(cid)
        dest_dir = Path(directory) if directory is not None else Path(tempfile.gettempdir())
        dest_dir.mkdir(parents=True, exist_ok=True)
        path = dest_dir / f"maplark-{cid}.geojson"
        path.write_text(json.dumps(fc), encoding="utf-8")
        return {
            "collection_id": cid,
            "path": str(path.resolve()),
            "feature_count": len(fc.get("features") or []),
        }
