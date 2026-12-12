"""Shared bbox ``auto_split``: fetch each tile, splitting on 400s.

``query()`` and ``places_search()`` use the same walk. By default
(``auto_split_skip_count=True``) each tile is fetched directly: a
``result_too_large`` 400 bisects the tile, and a hours-parse 400 jumps to a
power-of-2 grid sized from the tier cap. A ``response_too_large`` 400 (body
over the size limit) is not split: it asks the caller whether to download that
much, and splitting would fetch the same bytes, or more when long features
cross every tile, without that answer. It is raised with the tile's place in
the walk added (see :func:`response_too_large_in_walk`), since its size and
credits are for that tile only.

With ``auto_split_skip_count=False`` each tile is counted before fetching.
Count skips empty tiles and jumps to a power-of-2 grid when the match set
cannot fit one fetch, and may jump one leftover dense leaf the same way.
Count uses the large count window; a ``count bbox area`` 400 is not split
(still too big to count).

In both modes a fetch ``bbox area`` 400 is parsed for the search/query tile
size; later tiles jump to that size instead of thrashing. The walk stops at
:data:`MAX_SPLIT_TILES` (16). More tiles to cover the bbox is
:class:`OSMFeaturesTooManyTilesError`; a tile still overflowing after that
jump is :class:`OSMFeaturesTooDenseError`. A wall-clock miss is still
:class:`OSMFeaturesTimeoutError`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import math
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, TypeVar

from .chunking import (
    bbox_area_deg2,
    split_bbox_tiles,
    tile_count_for_max_area,
    _next_power_of_two,
)
from ._pagination import query_all_deadline
from .models import (
    OSMFeaturesAPIError,
    OSMFeaturesTimeoutError,
    OSMFeaturesTooDenseError,
    OSMFeaturesTooManyTilesError,
)

T = TypeVar("T")
R = TypeVar("R")

# Hours-parse cap when places_search sends asOf/openNow (OPEN_NOW_SCAN_MAX).
# No-hours auto_split uses GET /v1/account/tier max_limit instead.
PLACES_MAX_LIMIT = 10_000
# Max tiles ``auto_split`` will walk. 16 is four longest-side bisections
# (2^4). Density jumps the parent window to a power-of-2 grid, then at
# most one leftover dense leaf. No deeper tree.
MAX_SPLIT_TILES = 16
# Jumps allowed at depth 0 (parent) and 1 (dense leaf). Depth 2+ errors.
MAX_DENSITY_JUMP_DEPTH = 1
# ``auto_split_skip_count`` has no count to size a jump, so a ``result_too_large``
# tile is halved. Four halvings reach the 16-tile cap.
MAX_BISECT_DEPTH = MAX_SPLIT_TILES.bit_length() - 1
_COUNT_FILTER_KEYS = (
    "location",
    "radius",
    "type",
    "within",
    "tags",
    "min_length_m",
    "max_length_m",
    "min_area_m2",
    "max_area_m2",
)
# Search/query fetch 400s. Do not match "count bbox area" (count window
# is ~400 deg²; jumping to that size does not produce fetchable tiles).
_AREA_LIMIT_RE = re.compile(
    r"(?<!count )bbox area [0-9.]+\s+exceeds the (?:tagged |tag-free )?tier limit ([0-9.]+)",
    re.IGNORECASE,
)


def tiles_for_match_count(total: int, tile_cap: int) -> int:
    """Power-of-2 tiles so each holds at most *tile_cap* matches if uniform."""
    if tile_cap <= 0 or total <= tile_cap:
        return 1
    return _next_power_of_two(math.ceil(total / tile_cap))


def max_limit_from_tier(tier: Any) -> int:
    """``max_limit`` from ``GET /v1/account/tier`` (``/v3/osm_features`` row cap)."""
    if not isinstance(tier, dict) or tier.get("max_limit") is None:
        raise ValueError("GET /v1/account/tier must include max_limit")
    try:
        value = int(tier["max_limit"])
    except (TypeError, ValueError) as exc:
        raise ValueError("tier max_limit must be an integer") from exc
    if value < 1:
        raise ValueError("tier max_limit must be >= 1")
    return value


def max_bbox_area_from_tier(tier: Any, *, tags: Any = None) -> float | None:
    """Fetch bbox area cap (deg²) from ``GET /v1/account/tier``, or None.

    Tag-free fetches use ``max_bbox_area_tag_free``; any tag filter uses
    ``max_bbox_area_tagged``. A tags value that is only negations can still
    be tag-free on the server and have a smaller cap, so the tagged cap is
    an upper bound here and a fetch 400 still teaches the real one.
    None (missing key or unlimited tier) means no pre-split.
    """
    if not isinstance(tier, dict):
        return None
    items = [tags] if isinstance(tags, str) else list(tags or [])
    key = (
        "max_bbox_area_tagged"
        if any(isinstance(t, str) and t.strip() for t in items)
        else "max_bbox_area_tag_free"
    )
    try:
        value = float(tier[key])
    except (KeyError, TypeError, ValueError):
        return None
    return value if value > 0 else None


def match_split_cap(limit: int | None, omitted: int) -> int:
    """Per-tile match cap that triggers a density split.

    A caller ``limit`` below the API ``max_limit`` is a page size (truncate).
    Count-split only when the match set would 400 ``result_too_large``.
    A ``limit`` at or above *omitted* is a paid raise of ``max_limit``.
    """
    if limit is None:
        return omitted
    return max(limit, omitted)


# Count never density-splits when the fetch cannot 400. Area 400s still split.
_NO_DENSITY_CAP = 2**31 - 1


def hours_parse_split_cap(limit: int | None, *, open_now: bool = False) -> int:
    """Per-tile cap for asOf/openNow auto_split.

    ``openNow`` drains up to :data:`PLACES_MAX_LIMIT` hours-tagged rows
    and returns 200 (no ``hours_parse_limit``). Split on that scan cap so
    each tile gets its own budget, even with a small fill ``limit``.

    ``asOf`` 400s ``hours_parse_limit`` only when the fetch can return more
    than 10k hours-tagged rows. That needs a paid ``limit`` raise above
    10k. Omit or a page ``limit`` truncates; do not split.
    Do not let :func:`match_split_cap` lift that 10k ceiling.
    """
    if open_now:
        return PLACES_MAX_LIMIT
    if limit is not None and limit > PLACES_MAX_LIMIT:
        return PLACES_MAX_LIMIT
    return _NO_DENSITY_CAP


def too_many_tiles_message(needed: int, *, total: int | None = None) -> str:
    extra = f" for {total} matches" if total is not None else ""
    return (
        f"auto_split needs {needed} bbox tiles{extra} "
        f"(max {MAX_SPLIT_TILES}). The area is too large to query. "
        "Geocode a smaller named place (city or neighborhood), or ask "
        "the user which area to use. Do not split the leftover bbox."
    )


def too_dense_message(*, total: int | None = None) -> str:
    extra = f" ({total} matches)" if total is not None else ""
    return (
        f"auto_split cannot fetch this area: it is still too dense after a "
        f"power-of-2 jump{extra} (max {MAX_SPLIT_TILES} tiles). Ask the user "
        "to shrink the area or add filters (more specific tags). If they do "
        "not answer, add tighter tags and retry a smaller named place."
    )


def is_result_too_large(exc: BaseException) -> bool:
    return (
        isinstance(exc, OSMFeaturesAPIError)
        and exc.status_code == 400
        and "result_too_large" in str(exc)
    )


def is_response_too_large(exc: BaseException) -> bool:
    return (
        isinstance(exc, OSMFeaturesAPIError)
        and exc.status_code == 400
        and "response_too_large" in str(exc)
    )


def response_too_large_in_walk(
    exc: OSMFeaturesAPIError, *, tile: int, tiles: int, fetched: int
) -> OSMFeaturesAPIError:
    """*exc* with the failing tile's place in a multi-tile walk added.

    The API sees one tile, so the size and credits in its message are for that
    tile only. Tiles fetched before it were billed and are not returned.
    """
    note = (
        f"This was tile {tile} of {tiles} in the split bbox: the size and credits "
        "above are for this tile only, and the whole query is larger."
    )
    if fetched:
        earlier = "tile was" if fetched == 1 else "tiles were"
        note += (
            f" {fetched} earlier {earlier} fetched and billed but not returned;"
            " a retry fetches and bills them again."
        )
    return OSMFeaturesAPIError(f"{exc} {note}", exc.status_code)


def is_hours_parse_limit(exc: BaseException) -> bool:
    return (
        isinstance(exc, OSMFeaturesAPIError)
        and exc.status_code == 400
        and "hours_parse_limit" in str(exc)
    )


def parse_bbox_area_limit(exc: BaseException) -> float | None:
    """Search/query fetch area cap from a 400, or None.

    Ignores ``count bbox area`` 400s from ``/v2/osm_features/count``
    (those name the count window, not a fetchable tile size).
    """
    if not isinstance(exc, OSMFeaturesAPIError) or exc.status_code != 400:
        return None
    match = _AREA_LIMIT_RE.search(str(exc))
    if match is None:
        return None
    limit = float(match.group(1))
    return limit if limit > 0 else None


def is_split_error(exc: BaseException) -> bool:
    """True when a 400 can be recovered by splitting the bbox."""
    return (
        is_result_too_large(exc)
        or is_hours_parse_limit(exc)
        or parse_bbox_area_limit(exc) is not None
    )


async def await_maybe(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def count_tile_total(
    count: Callable[..., Any],
    tile: str,
    params: dict[str, Any],
    *,
    disable_budget_warning: bool = False,
) -> int | None:
    """``GET /v2/osm_features/count`` scalar total for *tile*."""
    stat: dict[str, Any] = {"bbox": tile}
    for name in _COUNT_FILTER_KEYS:
        if params.get(name) is not None:
            stat[name] = params[name]
    way_shape = params.get("way_shape", params.get("shape"))
    if way_shape is not None:
        stat["way_shape"] = way_shape
    if disable_budget_warning:
        stat["disable_budget_warning"] = True
    if params.get("timeout") is not None:
        stat["server_timeout"] = params["timeout"]
    body = await await_maybe(count(**stat))
    return int(body["total"])


def run_sync(coro_fn: Callable[..., Awaitable[R]], **kwargs: Any) -> R:
    """Run an async entrypoint on a private loop (or a worker if nested)."""

    async def _call() -> R:
        return await coro_fn(**kwargs)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_call())

    def _in_thread() -> R:
        return asyncio.run(_call())

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(_in_thread).result()


async def iter_split_tiles(
    bbox: str,
    *,
    bbox_tiles: int = 1,
    auto_split: bool = False,
    timeout: float | None = None,
    tile_cap: int,
    area_limit: float | None = None,
    auto_split_skip_count: bool = True,
    match_count: Callable[[str], Awaitable[int | None]] | None = None,
    fetch_tile: Callable[[str], Awaitable[T]],
    should_stop: Callable[[], bool] | None = None,
    overflow_name: str = "query",
) -> AsyncIterator[T]:
    """Fetch *bbox* as tiles, splitting any tile the API cannot return whole.

    Yields the result of ``fetch_tile`` for each tile, in walk order. Empty
    tiles are skipped.

    Parameters
    ----------
    bbox:
        ``"min_lon,min_lat,max_lon,max_lat"`` to cover.
    bbox_tiles:
        Split *bbox* into this many tiles up front (power of 2).
    auto_split:
        Split tiles as needed. When False, a single fetch per tile is made
        and any error is raised.
    timeout:
        Wall-clock seconds for the whole walk. ``None`` for no cap.
    tile_cap:
        The tier's per-request feature cap (``max_limit``). A tile whose
        match count exceeds it is re-tiled into a power-of-2 grid.
    area_limit:
        The tier's bbox area cap in square degrees, if already known. Tiles
        larger than it are split without a request.
    auto_split_skip_count:
        If True (default), no counts are made: each tile is fetched directly
        and a ``result_too_large`` tile is bisected, up to
        :data:`MAX_BISECT_DEPTH` levels. If False, each tile is counted with
        *match_count* before fetching. This is more expensive, but avoids
        billed failed fetches in dense areas.
    match_count:
        Returns the match count for a tile, or None if unknown. Used only
        when *auto_split_skip_count* is False.
    fetch_tile:
        Fetches one tile and returns its result.
    should_stop:
        Checked before each tile. Returning True ends the walk early.
    overflow_name:
        Operation name used in the timeout message.

    Raises
    ------
    OSMFeaturesTooManyTilesError:
        More than :data:`MAX_SPLIT_TILES` tiles are needed to cover *bbox*.
    OSMFeaturesTooDenseError:
        A tile still overflows at the maximum split depth.
    OSMFeaturesTimeoutError:
        *timeout* elapsed before the walk finished.
    """
    deadline = query_all_deadline(timeout)
    count_first = auto_split and not auto_split_skip_count
    tiles: deque[tuple[str, int]] = deque(
        (t, 0)
        for t in ([bbox] if bbox_tiles == 1 else split_bbox_tiles(bbox, bbox_tiles))
    )
    if auto_split and len(tiles) > MAX_SPLIT_TILES:
        raise OSMFeaturesTooManyTilesError(
            too_many_tiles_message(len(tiles)),
            tiles=len(tiles),
            max_tiles=MAX_SPLIT_TILES,
        )
    last_total: int | None = None
    started = False
    fetched = 0

    def _deadline() -> None:
        if deadline is not None and time.monotonic() >= deadline:
            raise OSMFeaturesTimeoutError(
                f"{overflow_name} exceeded {timeout}s timeout",
                timeout=timeout,
            )

    def _raise_too_dense(*, tiles_needed: int | None = None) -> None:
        raise OSMFeaturesTooDenseError(
            too_dense_message(total=last_total),
            max_tiles=MAX_SPLIT_TILES,
            tiles=tiles_needed,
            total=last_total,
        )

    def _raise_too_many(*, tiles_needed: int) -> None:
        raise OSMFeaturesTooManyTilesError(
            too_many_tiles_message(tiles_needed, total=last_total),
            tiles=tiles_needed,
            max_tiles=MAX_SPLIT_TILES,
            total=last_total,
        )

    def _enqueue(
        children: list[str],
        depth: int,
        *,
        overflow: Callable[..., None],
    ) -> None:
        needed = len(tiles) + len(children)
        if needed > MAX_SPLIT_TILES:
            overflow(tiles_needed=needed)
        child_depth = depth + 1
        for child in children:
            tiles.append((child, child_depth))

    def _jump_density(tile: str, depth: int, total: int) -> None:
        if depth > MAX_DENSITY_JUMP_DEPTH:
            _raise_too_dense()
        n = tiles_for_match_count(total, tile_cap)
        if n > MAX_SPLIT_TILES:
            _raise_too_dense(tiles_needed=n)
        _enqueue(split_bbox_tiles(tile, n), depth, overflow=_raise_too_dense)

    def _bisect(tile: str, depth: int) -> None:
        if depth >= MAX_BISECT_DEPTH:
            _raise_too_dense()
        _enqueue(split_bbox_tiles(tile, 2), depth, overflow=_raise_too_dense)

    def _enqueue_area(tile: str, depth: int, limit: float) -> bool:
        n = tile_count_for_max_area(tile, limit)
        if n <= 1:
            return False
        if n > MAX_SPLIT_TILES:
            _raise_too_many(tiles_needed=n)
        _enqueue(split_bbox_tiles(tile, n), depth, overflow=_raise_too_many)
        return True

    def _on_split_error(tile: str, depth: int, exc: OSMFeaturesAPIError) -> bool:
        nonlocal area_limit
        limit = parse_bbox_area_limit(exc)
        if limit is not None:
            area_limit = limit
            # Unsplittable (tile already under the named limit): re-raise the
            # original 400 so the caller sees the API message.
            return _enqueue_area(tile, depth, limit)
        if is_hours_parse_limit(exc):
            _jump_density(tile, depth, max(last_total or 0, tile_cap) + 1)
            return True
        if is_result_too_large(exc):
            if auto_split_skip_count:
                _bisect(tile, depth)
                return True
            _raise_too_dense()
        return False

    while tiles:
        if started:
            _deadline()
        started = True
        if should_stop is not None and should_stop():
            break
        tile, depth = tiles.popleft()
        last_total = None
        if auto_split and area_limit is not None:
            if bbox_area_deg2(tile) > area_limit:
                if not _enqueue_area(tile, depth, area_limit):
                    _raise_too_dense()
                continue
        if count_first and match_count is not None:
            try:
                total = await match_count(tile)
            except OSMFeaturesAPIError as exc:
                if _on_split_error(tile, depth, exc):
                    continue
                raise
            last_total = total
            if total == 0:
                continue
            if total is not None and total > tile_cap:
                _jump_density(tile, depth, total)
                continue
        try:
            page = await fetch_tile(tile)
        except OSMFeaturesAPIError as exc:
            if auto_split and _on_split_error(tile, depth, exc):
                continue
            if is_response_too_large(exc) and (fetched or tiles):
                raise response_too_large_in_walk(
                    exc, tile=fetched + 1, tiles=fetched + 1 + len(tiles), fetched=fetched,
                ) from exc
            raise
        fetched += 1
        yield page
