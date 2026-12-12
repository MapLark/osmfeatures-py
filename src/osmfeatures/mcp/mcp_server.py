"""MCP server. Thin wrapper over :class:`GeoAgentSession` / ``osmfeatures``.

Requires ``pip install 'osmfeatures[mcp]'``. Stdio auth is ``MAPLARK_API_KEY``.
HTTP auth is ``Authorization: Bearer <MAPLARK_API_KEY>`` per MCP session.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import re
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from importlib.resources import files
from typing import Annotated, Any

from pydantic import Field

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from ..nearest import MAX_COMPARISONS
from ._mcp_session import (
    SUMMARY_ITEM_CAP,
    GeoAgentSession,
    require_places_search_spatial,
)
from ._preview import (
    APP_GEOJSON_META,
    APP_MAX_GEOJSON_CHARS,
    APP_MIME_TYPE,
    APP_URI,
    PreviewServer,
    app_resource_meta,
    geojson_within_cap,
    mapped_geojson, page_feature_collection, parse_collection_ids, preview_html,
    validate_collection_id,
)
from ._taginfo import DEFAULT_LIMIT, MAX_LIMIT, taginfo_lookup

HTTP_HOST = "127.0.0.1"
HTTP_PORT = 8081
MCP_SESSION_ID_HEADER = "mcp-session-id"
_HTTP_SESSION_ID = re.compile(r"^[A-Za-z0-9._-]{8,128}$")
_PUBLIC_HOST = re.compile(r"^[A-Za-z0-9._\[\]:-]{1,253}$")
_PREVIEW_PREFIX = "/mcp/preview/"
_PREVIEW_HEADERS = {
    "Cache-Control": "no-store",
    "Access-Control-Allow-Origin": "*",
}
# Idle sessions are closed by an asyncio reaper on the ASGI lifespan.
# None disables expiry.
HTTP_SESSION_IDLE_TIMEOUT = 60 * 60


def places_search_point(
    lat: float | None,
    lng: float | None,
    radius: float | None,
) -> dict[str, float] | None:
    """Places ``{lat, lng}`` when using location+radius; ``None`` for bbox-only.

    ``lat``, ``lng``, and ``radius`` must all be set or all omitted. A lone
    coordinate was previously dropped, so the request went out without a point.
    """
    bits = (lat is not None, lng is not None, radius is not None)
    if not any(bits):
        return None
    if not all(bits):
        raise ValueError(
            "places_search location+radius requires lat, lng, and radius "
            "(or omit all three and pass bbox)"
        )
    return {"lat": float(lat), "lng": float(lng)}


def _load_instructions() -> str:
    # replace, not str.format: the markdown uses {lon, lat} as prose.
    raw = files(__package__).joinpath("AGENT_INSTRUCTIONS.md").read_text(encoding="utf-8")
    return (
        raw.replace("{SUMMARY_ITEM_CAP}", str(SUMMARY_ITEM_CAP))
        .replace("{MAX_COMPARISONS}", str(MAX_COMPARISONS))
    )


INSTRUCTIONS = _load_instructions()

TagsAnd = Annotated[
    list[str] | None,
    Field(
        description=(
            "Tag filters. Each string is one AND term. '|' inside a string is OR "
            "(amenity=cafe|amenity=bar). A leading '!' excludes (!bicycle=no). "
            "Key only (amenity) matches any value. Exact: amenity=cafe. "
            "Numeric: ele>500. Quote a value that contains | or &. "
            "Not Overpass: amenity=* and amenity~. are invalid. "
            "Unquoted & is not AND. Parentheses group one operator: a|(b,c) is a OR (b AND c)."
        ),
    ),
]


def _preview_getter(
    get_session: Callable[[], GeoAgentSession],
    preview: PreviewServer | Callable[[], Any] | None,
) -> Callable[[], Any]:
    if callable(preview) and not isinstance(preview, PreviewServer):
        return preview
    if preview is not None:
        return lambda: preview
    held = PreviewServer(_SessionView(get_session))
    return lambda: held


def _renders_apps(ctx: Context) -> bool:
    """The client advertised the MCP Apps extension at initialize."""
    try:
        caps = ctx.session.client_params.capabilities
    except (AttributeError, ValueError):  # no request or no initialize
        return False
    return "io.modelcontextprotocol/ui" in ((caps.model_extra or {}).get("extensions") or {})


def _connect_origin(mcp: FastMCP) -> str | None:
    """Origin the map view fetches ``preview_url`` from, for this request.

    ``OSMFEATURES_PUBLIC_ORIGIN`` when set, so Host and X-Forwarded-* are not
    trusted; else the request's public origin, which is what ``preview_url`` uses.
    """
    env = _env_public_origin()
    if env is not None:
        return env
    try:
        request = mcp.get_context().request_context.request
    except (AttributeError, LookupError, ValueError):
        return None
    if not isinstance(request, Request):
        return None
    origin = public_origin(request)
    if origin.startswith("http://") or origin.startswith("https://"):
        return origin
    return None


def _env_public_origin() -> str | None:
    origin = os.environ.get("OSMFEATURES_PUBLIC_ORIGIN", "").strip().rstrip("/")
    if origin.startswith("http://") or origin.startswith("https://"):
        return origin
    return None


class MapLarkMCP(FastMCP):
    """FastMCP that builds the in-chat map's CSP for each read.

    The registered resource keeps the static meta that ``resources/list``
    shows. Writing a request's origin onto it would show one client's
    origin to every other client.
    """

    async def read_resource(self, uri: Any) -> Any:
        contents = await super().read_resource(uri)
        if str(uri) != APP_URI:
            return contents
        origin = _connect_origin(self)
        meta = app_resource_meta([origin] if origin else None)
        return [replace(item, meta=meta) for item in contents]


class _SessionView:
    """Preview HTTP handler does not have the MCP session id; delegate live."""

    def __init__(self, get_session: Callable[[], GeoAgentSession]) -> None:
        self._get_session = get_session

    def get(self, collection_id: str) -> Any:
        return self._get_session().get(collection_id)

    def export_geojson(self, collection_id: str) -> Any:
        return self._get_session().export_geojson(collection_id)


def build_server(
    get_session: Callable[[], GeoAgentSession],
    preview: PreviewServer | Callable[[], Any] | None = None,
    *,
    mcp: FastMCP | None = None,
) -> FastMCP:
    mcp = mcp or MapLarkMCP("maplark", instructions=INSTRUCTIONS)
    get_preview = _preview_getter(get_session, preview)

    @mcp.tool()
    async def places_search(
        bbox: str | None = None,
        lat: float | None = None,
        lng: float | None = None,
        radius: float | None = None,
        tags: TagsAnd = None,
        limit: int | None = None,
        open_now: bool = False,
        as_of: str | None = None,
        auto_split: bool = False,
        auto_split_skip_count: bool = True,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        """Places in a bbox or location+radius (not both). Known-small windows go direct. City-scale bbox: auto_split (bbox only). auto_split does not apply to lat/lng/radius. A bbox area / result_too_large 400 is not retried; pass auto_split or shrink. auto_split stops at 16 tiles (area too large → smaller named place or ask the user; still too dense → ask, else add tags). auto_split_skip_count (default true, with auto_split) never counts and fetches tiles directly, halving on result_too_large: faster for sparse or rare-tag bboxes, but each failed fetch is billed as a full tile, so pass auto_split_skip_count=false (count first) in dense areas (Manhattan, Chicago, London, Berlin, Beijing). Polygon POIs come back as centroid points. as_of stamps openNow at that clock (closed places still return). open_now=true keeps only open places. Both require an opening_hours tag."""
        location = places_search_point(lat, lng, radius)
        require_places_search_spatial(bbox, location)
        return await get_session().places_search(
            bbox=bbox,
            location=location,
            radius=radius,
            tags=tags,
            limit=limit,
            open_now=open_now,
            as_of=as_of,
            auto_split=auto_split,
            auto_split_skip_count=auto_split_skip_count,
            save_as=save_as,
        )

    @mcp.tool()
    async def places_nearby(
        lat: float,
        lng: float,
        radius: float | None = None,
        tags: TagsAnd = None,
        limit: int | None = None,
        open_now: bool = False,
        as_of: str | None = None,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        """Places ranked from a point, nearest first (straight-line metres). as_of stamps openNow at that clock (closed places still return). open_now=true keeps only open places. Both require an opening_hours tag."""
        return await get_session().places_nearby(
            location={"lat": lat, "lng": lng},
            radius=radius,
            tags=tags,
            limit=limit,
            open_now=open_now,
            as_of=as_of,
            save_as=save_as,
        )

    @mcp.tool()
    async def places_details(
        osm_type: str,
        osm_id: int | str | None = None,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        """One place by node|way|relation id, or a search id like node/123 as osm_type."""
        return await get_session().places_details(osm_type, osm_id, save_as=save_as)

    @mcp.tool()
    async def geocode(q: str) -> dict[str, Any]:
        """Place name to lon/lat and bbox. Use bbox for places_search."""
        return await get_session().geocode(q)

    @mcp.tool()
    async def geocode_reverse(
        lat: float,
        lon: float,
        zoom: int | None = None,
    ) -> dict[str, Any]:
        """Point to lon/lat and bbox. Use bbox for places_search. zoom is Nominatim detail 0..18."""
        return await get_session().geocode_reverse(lat, lon, zoom=zoom)

    @mcp.tool()
    async def usage() -> dict[str, Any]:
        """Plan, credits used and left this cycle (credits_this_month of credits_per_month), average credits per request, when they reset (period_end), geocode allowance. Call tiers to compare plans. Per-call cost is X-Usage-Credits-Charged in a result's response_headers."""
        return await get_session().usage()

    @mcp.tool()
    async def tiers() -> dict[str, Any]:
        """Self-serve plans side by side: price (prices by currency), credits and geocode requests per month, overage rate, row limit, timeout, concurrency, requests per second (req_per_second sustained, req_per_second_burst bucket; one limit for features_query, features_count, features_density, places, routes) and the largest tagged search window (max_bbox_km2_equatorial, an equatorial figure that is smaller at high latitudes; max_radius_km). current is the user's plan. Use it when the user asks about plans, credits run low, or a call was throttled or refused for size, rate or quota (a free user past the monthly credits is slowed to 0.5 requests per second until the cycle resets); with usage (credits used so far, average per request, period_end) say which plan fits and why. In a plan table show est_requests_per_month (what credits mean in requests: the user's own average cost per request, see avg_basis) next to credits, and max_concurrent (parallel queries), not requests per second; give rates only when the user asks or a call hit a rate limit. You cannot buy a plan: give the user upgrade_url (the plan page). Enterprise is by contract and not listed."""
        return await get_session().tiers()

    @mcp.tool()
    async def routes_isochrone(
        lon: float,
        lat: float,
        max_distance_m: float | None = None,
        duration_s: float | None = None,
        search_buffer_m: float | None = None,
        travel_mode: str | None = None,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        """Walk/bike reach polygon. Provide exactly one of max_distance_m or duration_s. travel_mode is WALK or BICYCLE."""
        return await get_session().routes_isochrone(
            origin={"lon": lon, "lat": lat},
            max_distance_m=max_distance_m,
            duration_s=duration_s,
            search_buffer_m=search_buffer_m,
            travel_mode=travel_mode,
            save_as=save_as,
        )

    @mcp.tool()
    async def routes_path(
        stops: list[dict[str, float]],
        search_buffer_m: float | None = None,
        travel_mode: str | None = None,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        """Given-order walk/bike path. Each stop is {lon, lat}. travel_mode is WALK or BICYCLE. Does not reorder."""
        return await get_session().routes_path(
            stops=stops,
            search_buffer_m=search_buffer_m,
            travel_mode=travel_mode,
            save_as=save_as,
        )

    @mcp.tool()
    async def routes_optimized_path(
        start: dict[str, float],
        stops: list[dict[str, float]],
        loop: bool | None = None,
        search_buffer_m: float | None = None,
        travel_mode: str | None = None,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        """TSP from start (not in stops). loop=true returns to start. Start from a searched place. travel_mode is WALK or BICYCLE."""
        return await get_session().routes_optimized_path(
            start=start,
            stops=stops,
            search_buffer_m=search_buffer_m,
            loop=loop,
            travel_mode=travel_mode,
            save_as=save_as,
        )

    @mcp.tool()
    async def features_query(
        bbox: str | None = None,
        location: str | None = None,
        radius: float | None = None,
        type: str | None = None,
        way_shape: str | None = None,
        tags: TagsAnd = None,
        within: str | None = None,
        zoom: float | None = None,
        limit: int | None = None,
        auto_split: bool = False,
        auto_split_skip_count: bool = True,
        clip_geometry: bool | None = None,
        disable_budget_warning: bool = False,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        """
        One GET /v3/osm_features tile (omit limit for the key's max_limit, no cursor). Pass limit to cap the tile. 
        Known-small windows go direct. City-scale bbox: auto_split (bbox only; not location, radius or within).
        State/country: features_count, not features_query (auto_split max 16 tiles; too many tiles → smaller named
        place or ask; still too dense → ask, else add tags). A bbox area / result_too_large 400 is not retried; pass
        auto_split or shrink.
        auto_split_skip_count (default true, with auto_split) never counts and fetches tiles directly, halving on result_too_large:
        faster for sparse or rare-tag bboxes, but each failed fetch is billed as a full tile, so pass auto_split_skip_count=false
        (count first) in dense areas (Manhattan, Chicago, London, Berlin, Beijing).
        A response_too_large 400 (body over the size limit) is a question, not a failure; auto_split does not
        retry it. Retry from what the user asked: clip_geometry=true when they want only the part inside the
        window ("rivers in this park"; geometry is cut, length_m and area_m2 stay whole), disable_budget_warning=true
        when they want whole features ("map the whole train line"; billed for the full size), or narrow tags or bbox.
        If the intent is unclear, ask the user, quoting the size and credits from the error. When the error names a
        tile of the split bbox, those numbers are for that tile only: tell the user the whole download is larger.
        location is numeric lat,lng, not a place name. within is way/<id> or relation/<id>. 
        Non-points include centroids for local joins. Stores the result (preview_map, joins).
        Prefer this over overpass_query for tag + bbox/radius/within searches; use overpass_query only for what tags cannot express.
        """
        return await get_session().query(
            bbox=bbox,
            location=location,
            radius=radius,
            type=type,
            way_shape=way_shape,
            tags=tags,
            within=within,
            zoom=zoom,
            limit=limit,
            auto_split=auto_split,
            auto_split_skip_count=auto_split_skip_count,
            clip_geometry=clip_geometry,
            disable_budget_warning=disable_budget_warning,
            save_as=save_as,
        )

    @mcp.tool()
    async def overpass_query(
        query: Annotated[
            str,
            Field(
                description=(
                    "Overpass QL. Leading settings: [out:json] (text, paged) or [out:geojson] "
                    "(stored collection for preview_map). "
                    "Nodes: [out:json][timeout:25];node[\"amenity\"=\"cafe\"](59.32,18.05,59.34,18.10);out; "
                    "Ways and relations: out center for points, or [out:geojson] with out geom to draw lines. "
                    "save_as applies to [out:geojson] only."
                )
            ),
        ],
        offset: int = 0,
        max_chars: int = 30_000,
        geometry: bool = False,
        save_as: str | None = None,
    ) -> CallToolResult:
        """Run Overpass QL (POST /api/interpreter, a subset of Overpass 0.7.62, current data). Use it only for what features_query tags cannot say: set difference or union of different selections, recursion (> < >> <<, nodes of a way, ways of a relation, members), around a line or a result set, area["name"=...] / is_in, out count or out center. Leading settings must include [out:json] or [out:geojson] (the default output is XML). [out:geojson] is MapLark's, not Overpass's: the result is stored like features_query (collection_id at the top level, save_as, summary items with tags, length_m, area_m2) for preview_map, read_collection and export_geojson. With out or out geom it has full lines and polygons, relations included, and no lon/lat on ways; use out center for points, which the joins (nearest_within, pairs_within) need. out count is [out:json] only. With [out:json] the answer is text: a first line with the element count by type and the data timestamp, the ODbL notice, then one element per line as compact JSON, as the interpreter returned it (out count is one count element; out body ways have node ids and no coordinates, use out center or out geom). An answer is cut at max_chars (default 30000, up to 200000) between elements; the first line then gives the next offset. Call again with the same query and that offset: it reads the stored result of your last overpass_query, free. That body stays until the next [out:json] query, including across later searches. A call at offset 0 without geometry=true, or for another query, runs it and is billed, so narrow with out count or out center N. geometry=true re-reads the stored result at any offset, including 0, and is free. out geom vertex lists are left out (bounds, center, node lat/lon, and member refs stay); pass geometry=true with the same query to read vertex lists that fit in max_chars from the stored result, free. A list longer than max_chars is left out; use [out:geojson] and preview_map to draw it. [out:json] has no collection_id. save_as applies to [out:geojson] only. A result over the plan's max_limit is a 400 result_too_large, never cut: narrow the window. Unsupported constructs (foreach, make, convert, out meta, history) are a 400 naming the construct. """
        out = await get_session().overpass(
            query, offset=offset, max_chars=max_chars, geometry=geometry, save_as=save_as
        )
        if isinstance(out, str):
            return CallToolResult(
                content=[TextContent(type="text", text=out)],
                structuredContent={"result": out},
            )
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(out))],
            structuredContent=out,
        )

    @mcp.tool()
    async def features_count(
        group_by: str | None = None,
        bbox: str | None = None,
        location: str | None = None,
        radius: float | None = None,
        type: str | None = None,
        way_shape: str | None = None,
        tags: TagsAnd = None,
        within: str | None = None,
        limit: int | None = None,
        disable_budget_warning: bool = False,
    ) -> dict[str, Any]:
        """Count features. Omit group_by for a scalar total; set it for a histogram. Report total. Not a GeoJSON page. location is numeric lat,lng. tags AND together; '|' inside one string is OR; a leading '!' excludes. For every amenity use tags amenity, not amenity=*. Do not group_by name, ref or addr:housenumber. A bbox-area 400 is not split or lifted by disable_budget_warning: shrink the window. If the unit cap 400s, pass disable_budget_warning=true."""
        return await get_session().count(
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

    @mcp.tool()
    async def taginfo(
        query: Annotated[
            str,
            Field(
                description=(
                    "A key (amenity) or one key=value tag (amenity=cafe). "
                    "Not amenity=*, not a sentence, and not a place name."
                )
            ),
        ],
        limit: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_LIMIT,
                description=(
                    "How many common values and co-occurring keys or tags to "
                    "return. The full counts are common_values_total and "
                    "used_with_total."
                ),
            ),
        ] = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """Worldwide counts of one key or key=value tag from taginfo (updated weekly): how often it is used, a page of a key's common values (common_values_total is the full count), and a page of keys and tags used with it (used_with_total is the full count; a row with no value is a key). Free: does not call MapLark and does not spend credits. Not a place or city count; if the user named a place, use features_count."""
        return await taginfo_lookup(query, limit=limit)

    @mcp.tool()
    async def features_density(
        cell_deg: Annotated[
            float | None,
            Field(
                description=(
                    "Grid cell size in degrees. Pick from the geocode bbox span; "
                    "do not keep 0.1 on a city. Country or large region "
                    "(many degrees): omit (0.1). Large metro (~0.5–2°, Berlin, "
                    "London): 0.0012. Compact city or neighborhood (Stockholm): 0.0008."
                )
            ),
        ] = None,
        bbox: str | None = None,
        location: str | None = None,
        radius: float | None = None,
        type: str | None = None,
        way_shape: str | None = None,
        tags: TagsAnd = None,
        within: str | None = None,
        limit: int | None = None,
        disable_budget_warning: bool = False,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        """Where features are dense. Occupied degree-grid bins. A positive tags filter is required (tags=['place'] or tags=['a|b']). Amenity heatmap: tags=['amenity'], not amenity=* or a value list. The window must span under 80 degrees and fit the plan's area cap (free 100 deg², starter 200, pro 400, business 1000, enterprise unlimited; all of Europe needs enterprise); pass disable_budget_warning=true if the unit cap 400s. Then preview_map the collection_id; the preview draws a heatmap. Empty space is cold because those cells were not returned. Summary is lon/lat/count scalars, not coordinates."""
        return await get_session().density(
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
            save_as=save_as,
        )

    # Deprecated names, kept so existing clients keep working. Same function, same schema.
    # The description is one line: the model reads the full one on the features_* tool.
    # ponytail: drop these once clients have moved to the features_* names.
    for old, new in (
        ("query", features_query),
        ("count", features_count),
        ("density", features_density),
    ):
        mcp.add_tool(
            new,
            name=old,
            description=f"Deprecated alias of {new.__name__}. Call {new.__name__}.",
        )

    @mcp.tool()
    def nearest_within(
        primary_id: str,
        secondary_id: str,
        max_distance_m: float,
        limit: int | None = None,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        """Nearest secondary for each primary within max_distance_m. Omit limit for every pair in the store; count is complete, items lists at most 40. Refuses joins over 500000 comparisons."""
        return get_session().nearest_within(
            primary_id, secondary_id, max_distance_m, limit, save_as=save_as
        )

    @mcp.tool()
    def pairs_within(
        primary_id: str,
        secondary_id: str,
        max_distance_m: float,
        min_distance_m: float = 0,
        limit: int | None = None,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        """All pairs with min_distance_m <= d <= max_distance_m. Same collection_id on both sides emits each unordered pair once. Omit limit for every pair in the store; count is complete, items lists at most 40. Refuses joins over 500000 comparisons."""
        return get_session().pairs_within(
            primary_id, secondary_id, max_distance_m, min_distance_m, limit, save_as=save_as
        )

    @mcp.tool()
    def filter_open(
        collection_id: str | None = None,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        """Keep stored places with openNow true. Omit collection_id to use the latest places search (skips a later route or join). Search first with as_of."""
        return get_session().filter_open(collection_id, save_as=save_as)

    @mcp.tool()
    def point_in_polygon(
        lon: float,
        lat: float,
        collection_id: str | None = None,
    ) -> dict[str, Any]:
        """True if lon/lat is inside a stored isochrone or any polygon in a query collection. Omit collection_id to use the latest stored collection."""
        return get_session().point_in_polygon(collection_id, lon, lat)

    @mcp.tool()
    def points_in_polygon(
        points_id: str,
        polygon_id: str,
        save_as: str | None = None,
    ) -> dict[str, Any]:
        """Keep stored point features that fall inside a stored polygon (isochrone)."""
        return get_session().points_in_polygon(points_id, polygon_id, save_as=save_as)

    env_origin = _env_public_origin()
    # Static meta: MapLarkMCP.read_resource adds the request's origin per read.
    @mcp.resource(
        APP_URI,
        mime_type=APP_MIME_TYPE,
        meta=app_resource_meta([env_origin] if env_origin else None),
    )
    def map_view() -> str:
        """In-chat map for preview_map."""
        return preview_html("map", app=True)

    @mcp.tool(meta={"ui": {"resourceUri": APP_URI}})
    def preview_map(
        ctx: Context,
        collection_ids: list[str] | None = None,
        open_browser: bool = True,
    ) -> CallToolResult:
        """Draw collections on a map (MapLibre + OpenFreeMap), in the chat where the client supports MCP Apps, else in the browser. Omit collection_ids to draw the latest stored collection. Returns a URL, not geometry."""
        session = get_session()
        ids = [str(item).strip() for item in (collection_ids or []) if str(item).strip()]
        if not ids:
            ids = [session.latest_collection_id()]
        apps = _renders_apps(ctx)
        out = get_preview().open(ids, open_browser=open_browser and not apps)
        # ``content`` and ``structuredContent`` are what a host puts in the model
        # transcript. Geometry is attached in ``_meta`` only for an apps client,
        # and only when it fits. A larger map is paged by preview_geojson or fetched
        # from preview_url. A client without the UI extension gets the URL alone.
        meta = None
        if apps:
            try:
                fc = mapped_geojson(session, ids)
            except (KeyError, TypeError, ValueError):
                fc = None
            if fc is not None and geojson_within_cap(fc, APP_MAX_GEOJSON_CHARS):
                meta = {APP_GEOJSON_META: fc}
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(out))],
            structuredContent=out,
            _meta=meta,
        )

    @mcp.tool(meta={"ui": {"visibility": ["app"]}})
    def preview_geojson(
        collection_ids: list[str] | None = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        """One page of a FeatureCollection for the in-chat map. The map view calls this; the model does not. Pages stay within the embed cap. next_offset is set when more features remain. A single feature that does not fit returns too_large and preview_url, with no coordinates."""
        session = get_session()
        ids = [str(item).strip() for item in (collection_ids or []) if str(item).strip()]
        if not ids:
            ids = [session.latest_collection_id()]
        fc = mapped_geojson(session, ids)
        page = page_feature_collection(fc, offset, APP_MAX_GEOJSON_CHARS)
        if page.get("too_large"):
            preview = get_preview().open(ids, open_browser=False)
            return {
                "type": "FeatureCollection",
                "features": [],
                "too_large": True,
                "preview_url": preview["preview_url"],
                "collection_ids": ids,
            }
        return page

    @mcp.tool()
    def read_collection(
        collection_id: str | None = None,
        offset: int = 0,
        limit: int = 40,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Read a stored collection past the first items of its summary. Free: no API call. Returns count, items (id, name, tags, lon/lat, no geometry) from offset, up to limit (max 200), and next_offset when more remain. Pass tags (tag keys, e.g. ["cuisine"]) to keep only those on tags and nearest_tags, so pages stay small. Omit collection_id for the latest stored collection."""
        return get_session().read_collection(
            collection_id, offset=offset, limit=limit, tags=tags
        )

    @mcp.tool()
    def export_geojson(collection_id: str | None = None) -> dict[str, Any]:
        """Stdio writes a GeoJSON file (path). HTTP returns a download URL. Never geometry. Omit collection_id to export the latest stored collection."""
        cid = get_session().resolve_collection_id(collection_id)
        export_file = getattr(get_preview(), "export_file", None)
        if callable(export_file):
            return export_file(cid)
        return get_session().export_geojson_file(cid)

    return mcp


def _schema_type(schema: dict[str, Any]) -> str:
    if "anyOf" in schema:
        return " | ".join(_schema_type(s) for s in schema["anyOf"])
    kind = schema.get("type", "any")
    if kind == "array" and isinstance(schema.get("items"), dict):
        return f"list[{_schema_type(schema['items'])}]"
    return str(kind)


async def dump_prompt_async() -> str:
    """Everything the model reads from this server, as Markdown: the instructions,
    then every tool ``tools/list`` sends (deprecated aliases included) with its
    description and parameters. Only blank space around each text is trimmed."""
    mcp = build_server(lambda: GeoAgentSession(object()), preview=lambda: None)
    lines = ["# Instructions", "", (mcp.instructions or "").strip(), "", "# Tools", ""]
    for tool in await mcp.list_tools():
        lines += [f"## {tool.name}", "", (tool.description or "").strip(), ""]
        props = (tool.inputSchema or {}).get("properties", {})
        required = set((tool.inputSchema or {}).get("required", []))
        for name, schema in props.items():
            bits = [_schema_type(schema)]
            if name in required:
                bits.append("required")
            elif "default" in schema:
                bits.append(f"default {json.dumps(schema['default'])}")
            line = f"- `{name}` ({', '.join(bits)})"
            if schema.get("description"):
                line += f": {schema['description']}"
            lines.append(line)
        if props:
            lines.append("")
    return "\n".join(lines)


def dump_prompt() -> str:
    import anyio

    return anyio.run(dump_prompt_async)


def run_stdio(*, api_key: str, base_url: str | None = None) -> None:
    import anyio

    anyio.run(run_stdio_async, api_key, base_url)


async def run_stdio_async(api_key: str, base_url: str | None = None) -> None:
    from .._http import DEFAULT_BASE_URL
    from ..async_client import AsyncOSMFeaturesClient

    async with AsyncOSMFeaturesClient(api_key=api_key, base_url=base_url or DEFAULT_BASE_URL) as client:
        session = GeoAgentSession(client)
        preview = PreviewServer(session)
        try:
            await build_server(lambda: session, lambda: preview).run_stdio_async()
        finally:
            preview.close()


def public_origin(request: Request) -> str:
    """Public URL origin so preview links can be opened by anyone until expiry.

    Honors ``X-Forwarded-Proto`` / ``X-Forwarded-Host`` from any peer (typical
    reverse proxy). Host values still have to look like a hostname.
    """
    proto = request.url.scheme
    host = _safe_host(request.headers.get("host")) or request.url.netloc
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if forwarded_proto in ("http", "https"):
        proto = forwarded_proto
    host = _safe_host(request.headers.get("x-forwarded-host")) or host
    return f"{proto}://{host}"


def _safe_host(raw: str | None) -> str | None:
    if not raw:
        return None
    host = raw.split(",")[0].strip()
    if not host or "/" in host or "@" in host or not _PUBLIC_HOST.match(host):
        return None
    return host


def _is_public_preview(request: Request) -> bool:
    return request.method in ("GET", "HEAD") and request.url.path.startswith(_PREVIEW_PREFIX)


def _preview_response(store: HttpSessionStore, session_id: str, ids_raw: str) -> Response:
    if not _HTTP_SESSION_ID.match(session_id):
        return Response(b"not found\n", status_code=404, media_type="text/plain")
    bound = store.peek(session_id)
    if bound is None:
        return Response(b"not found\n", status_code=404, media_type="text/plain")
    as_geojson = ids_raw.endswith(".geojson")
    raw = ids_raw[: -len(".geojson")] if as_geojson else ids_raw
    try:
        ids = parse_collection_ids(raw)
        if as_geojson:
            body = json.dumps(mapped_geojson(bound.session, ids)).encode("utf-8")
            return Response(
                body,
                media_type="application/geo+json; charset=utf-8",
                headers=_PREVIEW_HEADERS,
            )
        for item in ids:
            bound.session.get(item)
        return Response(
            preview_html(ids).encode("utf-8"),
            media_type="text/html; charset=utf-8",
            headers=_PREVIEW_HEADERS,
        )
    except (KeyError, ValueError, TypeError):
        return Response(b"unknown collection\n", status_code=404, media_type="text/plain")


def _register_http_preview_routes(mcp: FastMCP, store: HttpSessionStore) -> None:
    @mcp.custom_route("/mcp/preview/{session_id}/{ids:path}", methods=["GET", "HEAD"])
    async def preview_get(request: Request) -> Response:
        return _preview_response(
            store,
            request.path_params["session_id"],
            request.path_params["ids"],
        )


@dataclass
class _BoundHttpSession:
    session_id: str
    api_key: str
    client: Any
    session: GeoAgentSession
    last_used: float = field(default_factory=time.monotonic)


def _close_awaitable(bound: _BoundHttpSession) -> Any:
    close = getattr(bound.client, "close", None)
    if not callable(close):
        return None
    result = close()
    return result if inspect.isawaitable(result) else None


class HttpPreview:
    """Preview/export URLs on the MCP HTTP app. No localhost sidecar ports."""

    def __init__(self, store: HttpSessionStore) -> None:
        self._store = store

    def open(
        self,
        collection_ids: str | list[str],
        *,
        open_browser: bool = True,
    ) -> dict[str, Any]:
        del open_browser
        bound = self._store._require_bound()
        ids = parse_collection_ids(collection_ids)
        for cid in ids:
            bound.session.get(cid)
        return {
            "collection_ids": ids,
            "preview_url": self._url(bound, ",".join(ids)),
            "opened": False,
        }

    def export_file(self, collection_id: str) -> dict[str, Any]:
        bound = self._store._require_bound()
        cid = validate_collection_id(collection_id)
        fc = bound.session.export_geojson(cid)
        return {
            "collection_id": cid,
            "url": self._url(bound, f"{cid}.geojson"),
            "feature_count": len(fc.get("features") or []),
        }

    def _url(self, bound: _BoundHttpSession, rest: str) -> str:
        request = self._store._mcp_http_request()
        if request is None:
            raise RuntimeError("MCP HTTP session is not bound")
        origin = _env_public_origin() or public_origin(request)
        return f"{origin}{_PREVIEW_PREFIX}{bound.session_id}/{rest}"


class HttpSessionStore:
    """One :class:`GeoAgentSession` per Streamable HTTP ``mcp-session-id``.

    An asyncio reaper on the ASGI lifespan closes idle clients even when no
    requests arrive. ``expire_idle`` also runs on peek / tools/call / DELETE.
    Preview GET calls ``peek`` and refreshes ``last_used`` so a map left open
    keeps the bound API client alive.
    """

    def __init__(
        self,
        *,
        base_url: str,
        client_factory: Callable[[str, str], Any],
        idle_timeout: float | None = HTTP_SESSION_IDLE_TIMEOUT,
    ) -> None:
        self._base_url = base_url
        self._client_factory = client_factory
        self._idle_timeout = idle_timeout
        self._bound: dict[str, _BoundHttpSession] = {}
        self._tombstones: dict[str, float] = {}
        self._closing: set[asyncio.Task[Any]] = set()
        self._mcp: FastMCP | None = None
        self._http_preview = HttpPreview(self)

    def _tombstone_ttl(self) -> float:
        if self._idle_timeout is not None and self._idle_timeout > 0:
            return self._idle_timeout
        return HTTP_SESSION_IDLE_TIMEOUT

    def _purge_tombstones(self, now: float) -> None:
        ttl = self._tombstone_ttl()
        expired = [sid for sid, t0 in self._tombstones.items() if now - t0 >= ttl]
        for sid in expired:
            del self._tombstones[sid]

    def _schedule_close(self, bound: _BoundHttpSession) -> None:
        pending = _close_awaitable(bound)
        if pending is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(pending)
            return
        task = loop.create_task(pending)
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    async def drain_closes(self) -> None:
        pending = list(self._closing)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def expire_idle(self, now: float | None = None) -> None:
        if self._idle_timeout is None:
            return
        now = time.monotonic() if now is None else now
        self._purge_tombstones(now)
        stale: list[_BoundHttpSession] = []
        for session_id, bound in list(self._bound.items()):
            if now - bound.last_used >= self._idle_timeout:
                stale.append(self._bound.pop(session_id))
                self._tombstones[session_id] = now
        for bound in stale:
            self._schedule_close(bound)

    async def expire_idle_async(self, now: float | None = None) -> None:
        self.expire_idle(now)
        await self.drain_closes()

    async def reap_forever(self) -> None:
        """Close idle HTTP sessions on a timer so a quiet process does not leak clients."""
        if self._idle_timeout is None or self._idle_timeout <= 0:
            return
        interval = min(60.0, max(0.05, self._idle_timeout / 2))
        while True:
            await asyncio.sleep(interval)
            await self.expire_idle_async()

    def peek(self, session_id: str) -> _BoundHttpSession | None:
        """Look up a live session. Refreshes idle expiry so a map in use stays alive."""
        self.expire_idle()
        bound = self._bound.get(session_id)
        if bound is not None:
            bound.last_used = time.monotonic()
        return bound

    def get_or_create(self, session_id: str, api_key: str) -> _BoundHttpSession:
        self.expire_idle()
        self._purge_tombstones(time.monotonic())
        # Tombstones last idle_timeout so a timed-out mcp-session-id cannot be
        # revived as an empty store. FastMCP uses the same idle timeout, so
        # clients mint a new session id after expiry.
        if session_id in self._tombstones:
            raise ValueError("MCP session expired")
        existing = self._bound.get(session_id)
        if existing is not None:
            if existing.api_key != api_key:
                raise ValueError("API key does not match this MCP session")
            existing.last_used = time.monotonic()
            return existing
        client = self._client_factory(api_key, self._base_url)
        bound = _BoundHttpSession(
            session_id=session_id,
            api_key=api_key,
            client=client,
            session=GeoAgentSession(client),
        )
        self._bound[session_id] = bound
        return bound

    def close(self, session_id: str) -> None:
        bound = self._bound.pop(session_id, None)
        if bound is None:
            return
        self._tombstones[session_id] = time.monotonic()
        self._schedule_close(bound)

    async def aclose(self, session_id: str) -> None:
        self.close(session_id)
        await self.drain_closes()

    def close_all(self) -> None:
        bound_list = list(self._bound.values())
        self._bound.clear()
        self._tombstones.clear()
        for bound in bound_list:
            self._schedule_close(bound)

    async def aclose_all(self) -> None:
        self.close_all()
        await self.drain_closes()

    def current_session(self) -> GeoAgentSession:
        return self._require_bound().session

    def current_preview(self) -> HttpPreview:
        return self._http_preview

    def _require_bound(self) -> _BoundHttpSession:
        # Streamable HTTP runs tools on the MCP session task, not the ASGI
        # POST task, so middleware ContextVars never reach get_session().
        request = self._mcp_http_request()
        if request is None:
            raise RuntimeError("MCP HTTP session is not bound")
        session_id = (request.headers.get(MCP_SESSION_ID_HEADER) or "").strip()
        api_key = _bearer_token(request.headers.get("authorization") or "")
        if not session_id or not api_key:
            raise RuntimeError("MCP HTTP session is not bound")
        return self.get_or_create(session_id, api_key)

    def _mcp_http_request(self) -> Request | None:
        mcp = self._mcp
        if mcp is None:
            return None
        try:
            raw = mcp.get_context().request_context.request
        except (LookupError, ValueError):
            return None
        return raw if isinstance(raw, Request) else None


def _bearer_token(authorization: str) -> str | None:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    stripped = token.strip()
    return stripped or None


class BearerAuthMiddleware:
    """Require ``Authorization: Bearer`` and bind the MCP session store."""

    def __init__(self, app: ASGIApp, store: HttpSessionStore) -> None:
        self.app = app
        self.store = store

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        if request.method == "OPTIONS" or _is_public_preview(request):
            await self.app(scope, receive, send)
            return
        api_key = _bearer_token(request.headers.get("authorization") or "")
        if api_key is None:
            response = JSONResponse({"error": "unauthorized"}, status_code=401)
            await response(scope, receive, send)
            return
        session_id = (request.headers.get(MCP_SESSION_ID_HEADER) or "").strip() or None
        if session_id:
            try:
                self.store.get_or_create(session_id, api_key)
            except ValueError:
                response = JSONResponse({"error": "unauthorized"}, status_code=401)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
        if request.method == "DELETE" and session_id:
            await self.store.aclose(session_id)


def _default_client(api_key: str, base_url: str) -> Any:
    from ..async_client import AsyncOSMFeaturesClient

    return AsyncOSMFeaturesClient(api_key=api_key, base_url=base_url)


def _attach_idle_reaper(app: Starlette, store: HttpSessionStore) -> None:
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app_: Starlette):
        task = asyncio.create_task(store.reap_forever(), name="mcp-http-reaper")
        try:
            if inner is not None:
                async with inner(app_):
                    yield
            else:
                yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await store.aclose_all()

    app.router.lifespan_context = lifespan


def build_http_app(
    *,
    base_url: str | None = None,
    host: str = HTTP_HOST,
    port: int = HTTP_PORT,
    json_response: bool = False,
    client_factory: Callable[[str, str], Any] | None = None,
    transport_security: TransportSecuritySettings | None = None,
) -> tuple[Starlette, HttpSessionStore]:
    from .._http import DEFAULT_BASE_URL

    store = HttpSessionStore(
        base_url=base_url or DEFAULT_BASE_URL,
        client_factory=client_factory or _default_client,
    )
    mcp_kwargs: dict[str, Any] = {
        "host": host,
        "port": port,
        "stateless_http": False,
        "json_response": json_response,
        "session_idle_timeout": HTTP_SESSION_IDLE_TIMEOUT,
        # Preview links are public URLs. FastMCP would otherwise reject a
        # public Host when bound to 127.0.0.1 behind a reverse proxy.
        "transport_security": transport_security
        or TransportSecuritySettings(enable_dns_rebinding_protection=False),
    }
    mcp = MapLarkMCP("maplark", instructions=INSTRUCTIONS, **mcp_kwargs)
    store._mcp = mcp
    build_server(store.current_session, store.current_preview, mcp=mcp)
    _register_http_preview_routes(mcp, store)
    app = mcp.streamable_http_app()
    app.add_middleware(BearerAuthMiddleware, store=store)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["Mcp-Session-Id", MCP_SESSION_ID_HEADER],
    )
    _attach_idle_reaper(app, store)
    return app, store


def run_http(
    *,
    host: str = HTTP_HOST,
    port: int = HTTP_PORT,
    base_url: str | None = None,
) -> None:
    import uvicorn

    app, store = build_http_app(host=host, port=port, base_url=base_url)
    try:
        uvicorn.run(app, host=host, port=port)
    finally:
        store.close_all()
