"""Asynchronous MapLark OSM Features API client (httpx-based)."""

from __future__ import annotations

from typing import Any

import httpx

from ._geocode import (
    NOMINATIM_REVERSE_PATH,
    NOMINATIM_SEARCH_PATH,
    NOMINATIM_STATUS_PATH,
    geocode_result,
    geocode_reverse_result,
    geocode_status_result,
)
from ._geo_agent import (
    PLACES_NEARBY_PATH,
    PLACES_SEARCH_PATH,
    ROUTES_ISOCHRONE_PATH,
    ROUTES_OPTIMIZED_PATH_PATH,
    ROUTES_PATH_PATH,
    RouteTravelMode,
    places_details_path,
    places_nearby_body,
    routes_isochrone_body,
    routes_optimized_path_body,
    routes_path_body,
)
from ._places import execute_places_search
from ._http import (
    ACCOUNT_TIER_PATH,
    DEFAULT_BASE_URL,
    DEFAULT_TIMEOUT,
    GEOJSON_ACCEPT,
    ElementType,
    ShapeType,
    build_params,
    build_rate_limit_error,
    is_429_retryable,
    raise_for_response,
    response_headers_dict,
    server_timeout_params,
)
from .models import (
    BinaryQueryResult,
    DensityFeatureCollection,
    OSMFeatureCollection,
)
from ._overpass import require_json_output
from ._pagination import DEFAULT_QUERY_ALL_TIMEOUT_S
from ._query import (
    QUERY_DOC,
    _V3_PATH,
    execute_query,
)
from .retry import RetryConfig, retry_async


class AsyncOSMFeaturesClient:
    """Asynchronous client for the MapLark OSM Features API.

    Use as an async context manager::

        async with AsyncOSMFeaturesClient(api_key="...") as client:
            fc = await client.query_async(bbox="18.06,59.32,18.09,59.34", tags=["building"])

    Parameters
    ----------
    api_key:
        Your MapLark API key.
    base_url:
        API base URL.  Defaults to ``https://api.maplark.com``.
    retry_config:
        Retry / backoff settings.  Defaults to 3 retries with exponential
        backoff and jitter.
    timeout:
        HTTP request timeout in seconds.  Defaults to
        :data:`~osmfeatures.DEFAULT_TIMEOUT`.
    """

    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        retry_config: RetryConfig | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._retry = retry_config or RetryConfig()
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._client: httpx.AsyncClient | None = None
        self._account_tier: dict[str, Any] | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                headers=self._headers,
                timeout=self._timeout,
            )
        return self._client

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _request(
        self,
        params: dict[str, Any],
        *,
        accept: str | None = None,
        path: str = _V3_PATH,
    ) -> httpx.Response:
        param_list = build_params(params)
        client = await self._get_client()

        async def _do() -> httpx.Response:
            return await client.get(
                f"{self._base_url}{path}",
                params=param_list,
                headers={"Accept": accept or GEOJSON_ACCEPT},
            )

        resp = await retry_async(
            _do,
            self._retry,
            get_status=lambda r: r.status_code,
            get_headers=lambda r: dict(r.headers),
            is_rate_limit_error=is_429_retryable,
            build_rate_limit_error=build_rate_limit_error,
        )
        raise_for_response(resp)
        return resp

    async def _raw_query(
        self,
        params: dict[str, Any],
        *,
        accept: str | None = None,
        path: str = _V3_PATH,
    ) -> OSMFeatureCollection:
        resp = await self._request(params, accept=accept, path=path)
        return OSMFeatureCollection.from_http(resp.json(), resp.headers)

    async def _post_json(self, path: str, body: dict[str, Any], server_timeout: int | None = None) -> dict[str, Any]:
        """POST JSON; retries only transient 429 (places/routes may be billed on 5xx)."""
        client = await self._get_client()

        async def _do() -> httpx.Response:
            return await client.post(f"{self._base_url}{path}", json=body, params=server_timeout_params(server_timeout))

        resp = await retry_async(
            _do,
            self._retry.for_non_idempotent(),
            get_status=lambda r: r.status_code,
            get_headers=lambda r: dict(r.headers),
            is_rate_limit_error=is_429_retryable,
            build_rate_limit_error=build_rate_limit_error,
        )
        raise_for_response(resp)
        return resp.json()  # type: ignore[no-any-return]

    async def _get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        client = await self._get_client()
        param_list = build_params(params) if params else None

        async def _do() -> httpx.Response:
            return await client.get(
                f"{self._base_url}{path}", params=param_list or None
            )

        resp = await retry_async(
            _do,
            self._retry,
            get_status=lambda r: r.status_code,
            get_headers=lambda r: dict(r.headers),
            is_rate_limit_error=is_429_retryable,
            build_rate_limit_error=build_rate_limit_error,
        )
        raise_for_response(resp)
        return resp.json()  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def query_async(
        self,
        *,
        bbox: str | None = None,
        location: str | None = None,
        radius: float | None = None,
        type: ElementType | list[ElementType] | str | None = None,  # noqa: A002
        way_shape: ShapeType | None = None,
        shape: ShapeType | None = None,
        osm_ids: str | None = None,
        within: str | None = None,
        tags: list[str] | str | None = None,
        zoom: float | None = None,
        min_length_m: float | None = None,
        max_length_m: float | None = None,
        min_area_m2: float | None = None,
        max_area_m2: float | None = None,
        centroid: bool | None = None,
        node_ids: bool | None = None,
        members: bool | None = None,
        clip_geometry: bool | None = None,
        geometry: Any = None,
        accept: str | None = None,
        limit: int | None = None,
        disable_budget_warning: bool = False,
        bbox_tiles: int = 1,
        auto_split: bool = False,
        auto_split_skip_count: bool = True,
        timeout: float | None = DEFAULT_QUERY_ALL_TIMEOUT_S,
        server_timeout: int | None = None,
    ) -> OSMFeatureCollection | BinaryQueryResult:
        return await execute_query(
            raw_query=self._raw_query,
            request=self._request,
            count=self.count_async,
            account_tier=self.account_tier_async,
            bbox=bbox,
            location=location,
            radius=radius,
            type=type,
            way_shape=way_shape,
            shape=shape,
            osm_ids=osm_ids,
            within=within,
            tags=tags,
            zoom=zoom,
            min_length_m=min_length_m,
            max_length_m=max_length_m,
            min_area_m2=min_area_m2,
            max_area_m2=max_area_m2,
            centroid=centroid,
            node_ids=node_ids,
            members=members,
            clip_geometry=clip_geometry,
            geometry=geometry,
            accept=accept,
            limit=limit,
            disable_budget_warning=disable_budget_warning,
            bbox_tiles=bbox_tiles,
            auto_split=auto_split,
            auto_split_skip_count=auto_split_skip_count,
            timeout=timeout,
            server_timeout=server_timeout,
        )

    query_async.__doc__ = QUERY_DOC

    async def query_all_async(self, **kwargs: Any) -> OSMFeatureCollection | BinaryQueryResult:
        """Alias for :meth:`query_async`."""
        return await self.query_async(**kwargs)

    async def count_async(
        self,
        *,
        group_by: str | None = None,
        bbox: str | None = None,
        location: str | None = None,
        radius: float | None = None,
        type: ElementType | list[ElementType] | None = None,  # noqa: A002
        way_shape: ShapeType | None = None,
        within: str | None = None,
        tags: list[str] | str | None = None,
        limit: int | None = None,
        min_length_m: float | None = None,
        max_length_m: float | None = None,
        min_area_m2: float | None = None,
        max_area_m2: float | None = None,
        disable_budget_warning: bool = False,
        server_timeout: int | None = None,
    ) -> dict[str, Any]:
        """Count matching OSM features, optionally grouped by a tag.

        Without ``group_by`` the result is a scalar total. With ``group_by``
        it is a histogram of tag values. Same as :meth:`OSMFeaturesClient.count`.

        Parameters
        ----------
        group_by:
            Tag key to bucket results by, e.g. ``"amenity"``.
        bbox, location, radius, type, way_shape, within:
            Spatial filters, as in :meth:`query_async`.
        tags:
            Tag filter: a string, or a list ANDed together. Example:
            ``["amenity", "!amenity=bench"]``. See :meth:`query_async`.
        limit:
            Maximum histogram buckets (API default 100, max 10000).
        min_length_m, max_length_m, min_area_m2, max_area_m2:
            Geometry size filters.
        disable_budget_warning:
            Suppress the credit-budget warning for large requests.
        server_timeout:
            Seconds the API may spend before stopping the request. See :meth:`query_async`.

        Returns
        -------
        dict
            ``{"groups": [...], "total": int, "truncated": bool}``, plus
            ``response_headers``.

        Example
        -------
        ::

            await client.count_async(
                group_by="amenity",
                bbox="18.05,59.32,18.10,59.34",
                type="node",
                tags=["amenity"],
            )
        """
        params: dict[str, Any] = {}
        if group_by is not None:
            params["group_by"] = group_by
        if bbox is not None:
            params["bbox"] = bbox
        if location is not None:
            params["location"] = location
        if radius is not None:
            params["radius"] = radius
        if type is not None:
            params["type"] = type
        if way_shape is not None:
            params["way_shape"] = way_shape
        if within is not None:
            params["within"] = within
        if tags is not None:
            params["tags"] = tags
        if limit is not None:
            params["limit"] = limit
        if min_length_m is not None:
            params["min_length_m"] = min_length_m
        if max_length_m is not None:
            params["max_length_m"] = max_length_m
        if min_area_m2 is not None:
            params["min_area_m2"] = min_area_m2
        if max_area_m2 is not None:
            params["max_area_m2"] = max_area_m2
        if disable_budget_warning:
            params["disable_budget_warning"] = disable_budget_warning
        if server_timeout is not None:
            params["timeout"] = server_timeout

        param_list = build_params(params)
        client = await self._get_client()

        async def _do() -> httpx.Response:
            return await client.get(
                f"{self._base_url}/v2/osm_features/count",
                params=param_list,
            )

        resp = await retry_async(
            _do,
            self._retry,
            get_status=lambda r: r.status_code,
            get_headers=lambda r: dict(r.headers),
            is_rate_limit_error=is_429_retryable,
            build_rate_limit_error=build_rate_limit_error,
        )
        raise_for_response(resp)
        body = resp.json()
        if not isinstance(body, dict):
            raise ValueError("count response was not a JSON object")
        body["response_headers"] = response_headers_dict(resp.headers)
        return body  # type: ignore[no-any-return]

    async def density_async(
        self,
        *,
        cell_deg: float | None = None,
        bbox: str | None = None,
        location: str | None = None,
        radius: float | None = None,
        type: ElementType | list[ElementType] | None = None,  # noqa: A002
        way_shape: ShapeType | None = None,
        within: str | None = None,
        tags: list[str] | str | None = None,
        limit: int | None = None,
        min_length_m: float | None = None,
        max_length_m: float | None = None,
        min_area_m2: float | None = None,
        max_area_m2: float | None = None,
        disable_budget_warning: bool = False,
        server_timeout: int | None = None,
    ) -> DensityFeatureCollection:
        """Count features per grid cell, returned as occupied cells (points).

        Useful for heatmaps. ``tags`` is required and must be a positive
        filter. Same as :meth:`OSMFeaturesClient.density`.

        Parameters
        ----------
        cell_deg:
            Grid cell size in degrees (API default 0.1).
        bbox, location, radius, type, way_shape, within:
            Spatial filters, as in :meth:`query_async`. ``type`` defaults to nodes.
        tags:
            Required tag filter, as in :meth:`query_async`.
        limit:
            Maximum occupied cells returned (defaults to the key's ``max_limit``).
        min_length_m, max_length_m, min_area_m2, max_area_m2:
            Geometry size filters.
        disable_budget_warning:
            Set True for large areas, such as a continent, that would
            otherwise fail the per-request unit cap.
        server_timeout:
            Seconds the API may spend before stopping the request. See :meth:`query_async`.

        Returns
        -------
        DensityFeatureCollection
            One point per occupied cell, with ``properties.count``. Also
            exposes ``total`` and ``truncated``.
        """
        params: dict[str, Any] = {}
        if cell_deg is not None:
            params["cell_deg"] = cell_deg
        if bbox is not None:
            params["bbox"] = bbox
        if location is not None:
            params["location"] = location
        if radius is not None:
            params["radius"] = radius
        if type is not None:
            params["type"] = type
        if way_shape is not None:
            params["way_shape"] = way_shape
        if within is not None:
            params["within"] = within
        if tags is not None:
            params["tags"] = tags
        if limit is not None:
            params["limit"] = limit
        if min_length_m is not None:
            params["min_length_m"] = min_length_m
        if max_length_m is not None:
            params["max_length_m"] = max_length_m
        if min_area_m2 is not None:
            params["min_area_m2"] = min_area_m2
        if max_area_m2 is not None:
            params["max_area_m2"] = max_area_m2
        if disable_budget_warning:
            params["disable_budget_warning"] = disable_budget_warning
        if server_timeout is not None:
            params["timeout"] = server_timeout

        param_list = build_params(params)
        client = await self._get_client()

        async def _do() -> httpx.Response:
            return await client.get(
                f"{self._base_url}/v2/osm_features/density",
                params=param_list,
            )

        resp = await retry_async(
            _do,
            self._retry,
            get_status=lambda r: r.status_code,
            get_headers=lambda r: dict(r.headers),
            is_rate_limit_error=is_429_retryable,
            build_rate_limit_error=build_rate_limit_error,
        )
        raise_for_response(resp)
        body = resp.json()
        if not isinstance(body, dict):
            raise ValueError("density response was not a JSON object")
        return DensityFeatureCollection.from_http(body, resp.headers)

    async def account_tier_async(self) -> dict[str, Any]:
        """Return this API key's plan limits (``GET /v1/account/tier``).

        The result is cached on the client. Same payload as
        :meth:`OSMFeaturesClient.account_tier`.
        """
        if self._account_tier is None:
            self._account_tier = await self._get_json(ACCOUNT_TIER_PATH)
        return self._account_tier

    async def tiers_async(self) -> dict[str, Any]:
        """Public plan catalog (``GET /v1/tiers``): prices and limits per tier."""
        return await self._get_json("/v1/tiers")

    async def usage_async(self) -> dict[str, Any]:
        """Return this month's credit usage for the authenticated API key."""
        return await self._get_json("/v1/usage")

    async def places_search_async(
        self,
        *,
        bbox: str | None = None,
        location: dict[str, float] | None = None,
        radius: float | None = None,
        tags: list[str] | str | None = None,
        limit: int | None = None,
        open_now: bool = False,
        as_of: str | None = None,
        bbox_tiles: int = 1,
        auto_split: bool = False,
        auto_split_skip_count: bool = True,
        timeout: float | None = DEFAULT_QUERY_ALL_TIMEOUT_S,
        server_timeout: int | None = None,
    ) -> dict[str, Any]:
        """Search for places within a bbox or a circle.

        Calls ``POST /v1/places/search``. Pass either ``bbox`` or
        ``location`` + ``radius``, not both. Polygon places are returned
        as centroid points.

        Parameters
        ----------
        bbox:
            ``"min_lon,min_lat,max_lon,max_lat"``.
        location:
            Circle centre as ``{"lat": ..., "lng": ...}``. Use with ``radius``.
        radius:
            Circle radius in metres.
        tags:
            Tag filter, as in :meth:`query_async`.
        limit:
            Maximum places returned.
        open_now:
            Keep only places open now. Adds an ``opening_hours`` tag filter.
        as_of:
            ISO timestamp for the opening-hours check, used with ``open_now``.
        bbox_tiles:
            Split ``bbox`` into this many tiles (power of 2) and merge the results.
        auto_split:
            Split a bbox that is too large for your tier into smaller tiles
            and merge the results. Bbox only.
        auto_split_skip_count:
            With ``auto_split``, fetch tiles directly and halve any that are
            too large (default). Set False in dense cities, where each tile
            is counted first to avoid billed failures.
        timeout:
            Wall-clock seconds allowed for a tiled search. ``None`` for no cap.
            Raises ``OSMFeaturesTimeoutError`` when exceeded.
        server_timeout:
            Seconds the API may spend before stopping the request. See :meth:`query_async`.

        Returns
        -------
        dict
            A GeoJSON FeatureCollection.
        """
        return await execute_places_search(
            post=lambda body: self._post_json(PLACES_SEARCH_PATH, body, server_timeout),
            count=self.count_async,
            account_tier=self.account_tier_async,
            bbox=bbox,
            location=location,
            radius=radius,
            tags=tags,
            limit=limit,
            open_now=open_now,
            as_of=as_of,
            bbox_tiles=bbox_tiles,
            auto_split=auto_split,
            auto_split_skip_count=auto_split_skip_count,
            timeout=timeout,
            server_timeout=server_timeout,
        )

    async def places_nearby_async(
        self,
        *,
        location: dict[str, float],
        radius: float | None = None,
        tags: list[str] | str | None = None,
        limit: int | None = None,
        open_now: bool = False,
        as_of: str | None = None,
        server_timeout: int | None = None,
    ) -> dict[str, Any]:
        """Find the places nearest to a point, ranked by straight-line distance.

        Calls ``POST /v1/places/nearby``.

        Parameters
        ----------
        location:
            Centre point as ``{"lat": ..., "lng": ...}``.
        radius:
            Maximum distance in metres.
        tags:
            Tag filter, as in :meth:`query_async`.
        limit:
            Maximum places returned.
        open_now:
            Keep only places open now.
        as_of:
            ISO timestamp for the opening-hours check, used with ``open_now``.
        server_timeout:
            Seconds the API may spend before stopping the request. See :meth:`query_async`.

        Returns
        -------
        dict
            A GeoJSON FeatureCollection, nearest first.
        """
        return await self._post_json(
            PLACES_NEARBY_PATH,
            places_nearby_body(
                location=location,
                radius=radius,
                tags=tags,
                limit=limit,
                open_now=open_now,
                as_of=as_of,
            ),
            server_timeout,
        )

    async def places_details_async(
        self,
        osm_type: str,
        osm_id: int | str | None = None,
        *,
        server_timeout: int | None = None,
    ) -> dict[str, Any]:
        """Fetch one place by OSM type and id (``GET /v1/places/{osm_type}/{osm_id}``).

        Parameters
        ----------
        osm_type:
            ``"node"``, ``"way"`` or ``"relation"``. May also be a combined
            id such as ``"node/123"``, as returned by search, if ``osm_id``
            is omitted.
        osm_id:
            OSM element id. Omit when ``osm_type`` is a combined id.
        server_timeout:
            Seconds the API may spend before stopping the request. See :meth:`query_async`.
        """
        return await self._get_json(places_details_path(osm_type, osm_id), server_timeout_params(server_timeout))

    async def routes_isochrone_async(
        self,
        *,
        origin: dict[str, float],
        max_distance_m: float | None = None,
        duration_s: float | None = None,
        search_buffer_m: float | None = None,
        travel_mode: RouteTravelMode | None = None,
        server_timeout: int | None = None,
    ) -> dict[str, Any]:
        """Compute the area reachable from an origin on the walk/bike network.

        Calls ``POST /v1/routes/isochrone``. Set either ``max_distance_m`` or
        ``duration_s``.

        Parameters
        ----------
        origin:
            Starting point as ``{"lat": ..., "lng": ...}``.
        max_distance_m:
            Maximum travel distance in metres.
        duration_s:
            Maximum travel time in seconds.
        search_buffer_m:
            Search buffer in metres around the route, sent to the API as is.
        travel_mode:
            ``"WALK"`` or ``"BICYCLE"``.
        server_timeout:
            Seconds the API may spend before stopping the request. See :meth:`query_async`.
        """
        return await self._post_json(
            ROUTES_ISOCHRONE_PATH,
            routes_isochrone_body(
                origin=origin,
                max_distance_m=max_distance_m,
                duration_s=duration_s,
                search_buffer_m=search_buffer_m,
                travel_mode=travel_mode,
            ),
            server_timeout,
        )

    async def routes_path_async(
        self,
        *,
        stops: list[dict[str, float]],
        search_buffer_m: float | None = None,
        travel_mode: RouteTravelMode | None = None,
        server_timeout: int | None = None,
    ) -> dict[str, Any]:
        """Route through stops in the given order (``POST /v1/routes/path``).

        Parameters
        ----------
        stops:
            Ordered points, each as ``{"lat": ..., "lng": ...}``.
        search_buffer_m:
            Search buffer in metres around the route, sent to the API as is.
        travel_mode:
            ``"WALK"`` or ``"BICYCLE"``.
        server_timeout:
            Seconds the API may spend before stopping the request. See :meth:`query_async`.
        """
        return await self._post_json(
            ROUTES_PATH_PATH,
            routes_path_body(
                stops=stops,
                search_buffer_m=search_buffer_m,
                travel_mode=travel_mode,
            ),
            server_timeout,
        )

    async def routes_optimized_path_async(
        self,
        *,
        start: dict[str, float],
        stops: list[dict[str, float]],
        search_buffer_m: float | None = None,
        loop: bool | None = None,
        travel_mode: RouteTravelMode | None = None,
        server_timeout: int | None = None,
    ) -> dict[str, Any]:
        """Visit all stops in the shortest order, starting from ``start``.

        Calls ``POST /v1/routes/optimized_path``.

        Parameters
        ----------
        start:
            Starting point as ``{"lat": ..., "lng": ...}``.
        stops:
            Points to visit, each as ``{"lat": ..., "lng": ...}``.
        search_buffer_m:
            Search buffer in metres around the route, sent to the API as is.
        loop:
            If True, the route returns to ``start``.
        travel_mode:
            ``"WALK"`` or ``"BICYCLE"``.
        server_timeout:
            Seconds the API may spend before stopping the request. See :meth:`query_async`.
        """
        return await self._post_json(
            ROUTES_OPTIMIZED_PATH_PATH,
            routes_optimized_path_body(
                start=start,
                stops=stops,
                search_buffer_m=search_buffer_m,
                loop=loop,
                travel_mode=travel_mode,
            ),
            server_timeout,
        )

    async def overpass_async(self, data: str) -> dict[str, Any]:
        """Run an Overpass QL query (``POST /api/interpreter``) and return the JSON body.

        The leading settings must include ``[out:json]``, or ``[out:geojson]`` for a FeatureCollection with
        the geometry built (MapLark only, not Overpass). The default output is XML.
        ``response_headers`` carries the billed credits (``X-Usage-Credits-Charged``).
        """
        require_json_output(data)
        client = await self._get_client()

        async def _do() -> httpx.Response:
            return await client.post(f"{self._base_url}/api/interpreter", data={"data": data})

        resp = await retry_async(
            _do,
            self._retry.for_non_idempotent(),
            get_status=lambda r: r.status_code,
            get_headers=lambda r: dict(r.headers),
            is_rate_limit_error=is_429_retryable,
            build_rate_limit_error=build_rate_limit_error,
        )
        raise_for_response(resp)
        body = resp.json()
        if not isinstance(body, dict):
            raise ValueError("overpass response was not a JSON object")
        body["response_headers"] = response_headers_dict(resp.headers)
        return body  # type: ignore[no-any-return]

    async def geocode_async(self, q: str) -> dict[str, Any]:
        """Top hit for a place name (``GET /geocode/nominatim/search``).

        Same payload as :meth:`OSMFeaturesClient.geocode`.
        """
        text = (q or "").strip()
        if not text:
            return {"status": "no_results", "reason": "Empty query.", "place": None}
        payload: Any = await self._get_json(
            NOMINATIM_SEARCH_PATH,
            {"q": text, "format": "json", "limit": 1},
        )
        return geocode_result(payload, query=text)

    async def geocode_reverse_async(
        self,
        lat: float,
        lon: float,
        *,
        zoom: int | None = None,
    ) -> dict[str, Any]:
        """Place at a point (``GET /geocode/nominatim/reverse``).

        Same payload as :meth:`OSMFeaturesClient.geocode_reverse`.
        """
        params: dict[str, Any] = {"lat": lat, "lon": lon, "format": "json"}
        if zoom is not None:
            params["zoom"] = zoom
        payload: Any = await self._get_json(NOMINATIM_REVERSE_PATH, params)
        return geocode_reverse_result(payload, query=f"{lat},{lon}")

    async def geocode_status_async(self) -> dict[str, Any]:
        """Geocoder health (``GET /geocode/nominatim/status?format=json``).

        Same payload as :meth:`OSMFeaturesClient.geocode_status`.
        """
        payload: Any = await self._get_json(NOMINATIM_STATUS_PATH, {"format": "json"})
        return geocode_status_result(payload)

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> "AsyncOSMFeaturesClient":
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()
