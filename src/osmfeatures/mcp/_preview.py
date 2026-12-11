"""Local MapLibre preview. The browser fetches GeoJSON; the planner only gets a URL.

The page is the Vite build in ``preview/dist``. Packaging runs that build.
``make setup`` and ``make test`` do too.
"""

from __future__ import annotations

import json
import re
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import Any
from urllib.parse import urlparse

# Planner save_as labels (pubs) or server-minted fc_N. No slashes/commas (URL path).
_COLLECTION_ID = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_SAVE_AS_SEP = re.compile(r"[\s-]+")
_OSM_REF = re.compile(r"^(node|way|relation)/[1-9]\d*$", re.IGNORECASE)


def is_density_grid(payload: Any) -> bool:
    """Occupied density bins: Point features with ``properties.count`` and no OSM id."""
    if not isinstance(payload, dict):
        return False
    feats = payload.get("features") or []
    if not isinstance(feats, list) or not feats or not isinstance(feats[0], dict):
        return False
    first = feats[0]
    if first.get("id"):
        return False
    props = first.get("properties") or {}
    return isinstance(props, dict) and "count" in props


def feature_popup_name(feat: dict[str, Any]) -> str | None:
    """OSM ``tags.name``, else ``properties.name``. MapLibre keeps top-level strings."""
    props = feat.get("properties")
    if not isinstance(props, dict):
        return None
    tags = props.get("tags")
    if isinstance(tags, dict) and tags.get("name"):
        return str(tags["name"])
    if props.get("name"):
        return str(props["name"])
    return None


def feature_osm_id(feat: dict[str, Any]) -> str | None:
    """GeoJSON ``id`` when it is ``node|way|relation/<positive id>``.

    MapLibre drops string feature ids on click, so the preview copies this into
    ``properties.osm_id`` for the popup.
    """
    fid = feat.get("id")
    if not isinstance(fid, str):
        return None
    raw = fid.strip()
    if not _OSM_REF.match(raw):
        return None
    kind, n = raw.split("/", 1)
    return f"{kind.lower()}/{n}"


def geojson_for_map(fc: dict[str, Any]) -> dict[str, Any]:
    """Copy a FeatureCollection with ``properties.name`` as a string MapLibre can show."""
    features: list[dict[str, Any]] = []
    for feat in fc.get("features") or []:
        if not isinstance(feat, dict):
            continue
        out = dict(feat)
        props = dict(out.get("properties") or {})
        name = feature_popup_name(out)
        if name is not None:
            props["name"] = name
        osm_id = feature_osm_id(out)
        if osm_id is not None:
            props["osm_id"] = osm_id
        out["properties"] = props
        features.append(out)
    mapped: dict[str, Any] = {"type": "FeatureCollection", "features": features}
    if is_density_grid(fc):
        mapped["kind"] = "density"
        if fc.get("total") is not None:
            mapped["total"] = fc["total"]
        if "truncated" in fc:
            mapped["truncated"] = bool(fc["truncated"])
    origin = fc.get("search_origin")
    if isinstance(origin, dict) and origin.get("lat") is not None:
        lng = origin.get("lng", origin.get("lon"))
        if lng is not None:
            mapped["search_origin"] = {"lat": float(origin["lat"]), "lng": float(lng)}
    return mapped


def geojson_for_map_many(fcs: list[dict[str, Any]]) -> dict[str, Any]:
    """Concatenate collections so one MapLibre overlay can show places and a route."""
    if len(fcs) == 1:
        return geojson_for_map(fcs[0])
    features: list[dict[str, Any]] = []
    origin: dict[str, float] | None = None
    for fc in fcs:
        mapped = geojson_for_map(fc)
        features.extend(mapped["features"])
        if origin is None and mapped.get("search_origin") is not None:
            origin = mapped["search_origin"]
    out: dict[str, Any] = {"type": "FeatureCollection", "features": features}
    if origin is not None:
        out["search_origin"] = origin
    if any(is_density_grid(fc) for fc in fcs):
        out["kind"] = "density"
        totals = [fc.get("total") for fc in fcs if isinstance(fc, dict) and fc.get("total") is not None]
        if totals:
            out["total"] = sum(int(t) for t in totals)
    return out


def validate_collection_id(collection_id: str) -> str:
    cid = (collection_id or "").strip()
    if not _COLLECTION_ID.match(cid):
        raise ValueError(f"invalid collection_id {collection_id!r}")
    return cid


def normalize_save_as(label: str) -> str:
    """Hyphens and whitespace become ``_``. Other invalid labels still raise."""
    compact = _SAVE_AS_SEP.sub("_", (label or "").strip()).strip("_")
    return validate_collection_id(compact)


def parse_collection_ids(raw: str | list[str]) -> list[str]:
    """One or more collection ids. URLs use a comma-separated path segment."""
    parts = raw.split(",") if isinstance(raw, str) else list(raw)
    ids = [validate_collection_id(str(p)) for p in parts if str(p).strip()]
    if not ids:
        raise ValueError("expected at least one collection_id")
    seen: set[str] = set()
    unique: list[str] = []
    for cid in ids:
        if cid not in seen:
            seen.add(cid)
            unique.append(cid)
    return unique


def collection_ids_path(collection_ids: str | list[str]) -> str:
    return ",".join(parse_collection_ids(collection_ids))


# MCP Apps (spec 2026-01-26): hosts that support it draw ``preview_map`` in the chat.
APP_URI = "ui://maplark/map.html"
APP_MIME_TYPE = "text/html;profile=mcp-app"
APP_GEOJSON_META = "maplark/geojson"
# App-only tool. preview_map's model-visible result is a URL. Hosts that drop
# CallToolResult._meta have the view call this for geometry, one page at a time.
APP_GEOJSON_TOOL = "preview_geojson"
APP_MAX_GEOJSON_CHARS = 4_000_000
_CONNECT_DOMAINS = (
    "https://tiles.openfreemap.org",
    "http://127.0.0.1:*",
    "http://localhost:*",
)


def app_resource_meta(extra_connect: list[str] | None = None) -> dict[str, Any]:
    """CSP for the in-chat map. ``extra_connect`` adds the HTTP preview origin."""
    connect = list(_CONNECT_DOMAINS)
    for origin in extra_connect or []:
        if origin and origin not in connect:
            connect.append(origin)
    return {
        "ui": {
            "csp": {
                # blob: is MapLibre's worker. Without it the chat webview draws a blank canvas.
                "resourceDomains": ["https://unpkg.com", "https://tiles.openfreemap.org", "blob:"],
                "connectDomains": connect,
            },
            "prefersBorder": True,
        }
    }


APP_RESOURCE_META = app_resource_meta()


def geojson_within_cap(fc: dict[str, Any], max_chars: int) -> bool:
    """True when ``fc`` serializes to at most ``max_chars``.

    Walks features and stops once the running total passes the cap, so a large
    collection is not turned into one string just to discover it does not fit.
    A collection that might fit is measured once at the end.
    """
    try:
        features = fc.get("features") or []
        head = {key: value for key, value in fc.items() if key != "features"}
        head["features"] = []
        used = len(json.dumps(head))
        if used > max_chars:
            return False
        for index, feat in enumerate(features):
            # Comma-space between features, matching json.dumps' default separators.
            used += len(json.dumps(feat)) + (2 if index else 0)
            if used > max_chars:
                return False
        return len(json.dumps(fc)) <= max_chars
    except (TypeError, ValueError):
        return False


def page_feature_collection(
    fc: dict[str, Any], offset: int, max_chars: int
) -> dict[str, Any]:
    """One slice of ``fc`` whose JSON fits in ``max_chars``.

    ``next_offset`` is set when more features remain. A single feature that
    does not fit is ``too_large`` with no coordinates, so the caller can hand
    the view a preview URL instead.
    """
    if offset < 0:
        raise ValueError("offset must be >= 0")
    features = [feat for feat in (fc.get("features") or []) if isinstance(feat, dict)]
    if offset > len(features):
        offset = len(features)
    head = {key: value for key, value in fc.items() if key != "features"}
    head["type"] = "FeatureCollection"
    head["features"] = []
    try:
        used = len(json.dumps(head))
    except (TypeError, ValueError):
        return {"type": "FeatureCollection", "features": [], "too_large": True}
    chosen: list[dict[str, Any]] = []
    index = offset
    while index < len(features):
        try:
            piece = len(json.dumps(features[index])) + (2 if chosen else 0)
        except (TypeError, ValueError):
            return {"type": "FeatureCollection", "features": [], "too_large": True}
        if chosen and used + piece > max_chars:
            break
        if not chosen and used + piece > max_chars:
            return {"type": "FeatureCollection", "features": [], "too_large": True}
        chosen.append(features[index])
        used += piece
        index += 1
    out = dict(head)
    out["features"] = chosen
    try:
        encoded = json.dumps(out)
    except (TypeError, ValueError):
        return {"type": "FeatureCollection", "features": [], "too_large": True}
    while chosen and len(encoded) > max_chars:
        chosen.pop()
        index -= 1
        out["features"] = chosen
        encoded = json.dumps(out)
    if not chosen and offset < len(features):
        return {"type": "FeatureCollection", "features": [], "too_large": True}
    if index < len(features):
        out["next_offset"] = index
    return out


def _built_html(name: str) -> str:
    package = __package__
    if not package:
        raise RuntimeError("preview assets require a package context")
    path = files(package).joinpath("preview", "dist", name)
    if not path.is_file():
        raise RuntimeError(
            f"missing preview/dist/{name}; run make preview"
        )
    return path.read_text(encoding="utf-8")


def preview_html(collection_ids: str | list[str], *, app: bool = False) -> str:
    """MapLibre page that loads a relative ``{ids}.geojson`` next to this HTML.

    ``app=True`` is the MCP Apps view: the GeoJSON arrives with the tool result.

    Both documents are the Vite single-file build. The browser page reads the
    collection id from its URL. The files are inlined because MCP Apps hosts
    render one HTML resource and do not fetch sibling styles or scripts.
    """
    collection_ids_path(collection_ids)
    return _built_html("app.html" if app else "browser.html")


class PreviewServer:
    """127.0.0.1 HTTP server: preview HTML + GeoJSON for one :class:`GeoAgentSession`."""

    def __init__(self, session: Any, *, host: str = "127.0.0.1") -> None:
        self._session = session
        handler = _handler_for(session)
        self._httpd = ThreadingHTTPServer((host, 0), handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}"

    def preview_url(self, collection_ids: str | list[str]) -> str:
        ids = parse_collection_ids(collection_ids)
        for cid in ids:
            self._session.get(cid)
        return f"{self.base_url}/preview/{','.join(ids)}"

    def geojson_url(self, collection_ids: str | list[str]) -> str:
        ids = parse_collection_ids(collection_ids)
        for cid in ids:
            self._session.get(cid)
        return f"{self.base_url}/collections/{','.join(ids)}.geojson"

    def open(
        self,
        collection_ids: str | list[str],
        *,
        open_browser: bool = True,
    ) -> dict[str, Any]:
        """Return preview URLs. Does not include geometry."""
        ids = parse_collection_ids(collection_ids)
        for cid in ids:
            self._session.get(cid)
        preview_url = f"{self.base_url}/preview/{','.join(ids)}"
        opened = False
        if open_browser:
            opened = bool(webbrowser.open(preview_url))
        return {
            "collection_ids": ids,
            "preview_url": preview_url,
            "opened": opened,
        }

    def export_file(self, collection_id: str) -> dict[str, Any]:
        return self._session.export_geojson_file(collection_id)

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


def mapped_geojson(session: Any, collection_ids: str | list[str]) -> dict[str, Any]:
    ids = parse_collection_ids(collection_ids)
    return geojson_for_map_many([session.export_geojson(item) for item in ids])


def _handler_for(session: Any) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
            return

        def do_GET(self) -> None:
            path = urlparse(self.path).path.rstrip("/")
            if path.startswith("/preview/"):
                rest = path[len("/preview/") :]
                if rest.endswith(".geojson"):
                    self._send_geojson(rest[: -len(".geojson")])
                    return
                try:
                    ids = parse_collection_ids(rest)
                    for item in ids:
                        session.get(item)
                except (KeyError, ValueError):
                    self._send(404, b"unknown collection\n", "text/plain; charset=utf-8")
                    return
                body = preview_html(ids).encode("utf-8")
                self._send(200, body, "text/html; charset=utf-8")
                return
            if path.startswith("/collections/") and path.endswith(".geojson"):
                self._send_geojson(path[len("/collections/") : -len(".geojson")])
                return
            self._send(404, b"not found\n", "text/plain; charset=utf-8")

        def _send_geojson(self, raw_ids: str) -> None:
            try:
                payload = mapped_geojson(session, raw_ids)
            except (KeyError, ValueError, TypeError):
                self._send(404, b"unknown collection\n", "text/plain; charset=utf-8")
                return
            body = json.dumps(payload).encode("utf-8")
            self._send(200, body, "application/geo+json; charset=utf-8")

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            # The in-chat map fetches this from the host's webview origin.
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

    return Handler
