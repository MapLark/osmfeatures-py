"""Worldwide key and tag counts from taginfo.

Not a MapLark request: the MCP ``taginfo`` tool calls taginfo directly and
does not spend credits. Counts are taginfo's weekly database, not a live
place or city count.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Iterable
from dataclasses import dataclass
from typing import Any, ClassVar, Literal
from urllib.parse import quote

import httpx

TAGINFO_ORIGIN = "https://taginfo.openstreetmap.org"
USER_AGENT = "osmfeatures (https://maplark.com)"
TIMEOUT_S = 15.0
DEFAULT_LIMIT = 10
MAX_LIMIT = 25

_QUERY_ERROR = "pass a key (amenity) or a key=value tag (amenity=cafe)"
_REJECTED = frozenset("*|,~!\"'()&?#/\\")
_COUNT_TYPES = ("all", "nodes", "ways", "relations")


@dataclass(frozen=True)
class KeyQuery:
    """A bare key (``amenity``). Fetches stats, common values, and combinations."""

    key: str
    kind: ClassVar[Literal["key"]] = "key"

    def calls(self, limit: int) -> tuple[tuple[str, dict[str, Any]], ...]:
        page = _page(limit)
        key = self.key
        return (
            ("/api/4/key/stats", {"key": key}),
            ("/api/4/key/values", {**page, "key": key, "sortname": "count_all"}),
            (
                "/api/4/key/combinations",
                {**page, "key": key, "sortname": "together_count"},
            ),
        )

    def to_dict(self, *bodies: dict[str, Any]) -> dict[str, Any]:
        stats, values, combinations = bodies
        return {
            "query": self.key,
            "kind": self.kind,
            "key": self.key,
            "data_until": _data_until(stats),
            "counts": _counts(stats),
            "common_values": _common_values(self.key, values),
            "common_values_total": _page_total(values),
            "used_with": _used_with(combinations),
            "used_with_total": _page_total(combinations),
            "taginfo_url": f"{TAGINFO_ORIGIN}/keys/{quote(self.key, safe='')}",
        }


@dataclass(frozen=True)
class TagQuery:
    """One ``key=value`` tag (``amenity=cafe``). No common-values list."""

    key: str
    value: str
    kind: ClassVar[Literal["tag"]] = "tag"

    def calls(self, limit: int) -> tuple[tuple[str, dict[str, Any]], ...]:
        page = _page(limit)
        identity = {"key": self.key, "value": self.value}
        return (
            ("/api/4/tag/stats", identity),
            (
                "/api/4/tag/combinations",
                {**page, **identity, "sortname": "together_count"},
            ),
        )

    def to_dict(self, *bodies: dict[str, Any]) -> dict[str, Any]:
        stats, combinations = bodies
        return {
            "query": f"{self.key}={self.value}",
            "kind": self.kind,
            "key": self.key,
            "value": self.value,
            "data_until": _data_until(stats),
            "counts": _counts(stats),
            "used_with": _used_with(combinations),
            "used_with_total": _page_total(combinations),
            "taginfo_url": (
                f"{TAGINFO_ORIGIN}/tags/{quote(self.key, safe='')}"
                f"={quote(self.value, safe='')}"
            ),
        }


TaginfoQuery = KeyQuery | TagQuery


def parse_taginfo_query(query: str) -> TaginfoQuery:
    """``amenity`` or ``amenity=cafe``. Spaces around ``=`` are trimmed.

    Raises:
        ValueError: The query is empty, a sentence, or an operator expression
        (``amenity=*``, ``|``, ``,``, regex).
    """
    text = (query or "").strip()
    if not text:
        raise ValueError(_QUERY_ERROR)
    if "=" in text:
        key, value = text.split("=", 1)
        return TagQuery(_token(key), _token(value))
    return KeyQuery(_token(text))


def taginfo_client() -> httpx.AsyncClient:
    """Short-lived client. Taginfo asks callers to identify themselves."""
    return httpx.AsyncClient(timeout=TIMEOUT_S, headers={"User-Agent": USER_AGENT})


async def taginfo_lookup(
    query: str,
    *,
    limit: int = DEFAULT_LIMIT,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Counts, common values, and tags used with one key or ``key=value``.

    A key fetches stats, values, and combinations. A tag fetches stats and
    combinations only. ``common_values`` and ``used_with`` are the first page;
    ``common_values_total`` and ``used_with_total`` are taginfo's ``total``.
    A ``used_with`` row with no ``value`` is a key. ``limit`` above 25 is
    capped. Pass ``client`` in tests.
    """
    parsed = parse_taginfo_query(query)
    page = _bounded_limit(limit)
    if client is None:
        async with taginfo_client() as owned:
            return await _lookup(owned, parsed, page)
    return await _lookup(client, parsed, page)


def _token(raw: str) -> str:
    token = raw.strip()
    if not token or any(ch.isspace() or ch in _REJECTED or ch == "=" for ch in token):
        raise ValueError(_QUERY_ERROR)
    return token


def _bounded_limit(limit: int) -> int:
    if limit < 1:
        raise ValueError("limit must be at least 1")
    return min(int(limit), MAX_LIMIT)


def _page(limit: int) -> dict[str, Any]:
    return {"page": 1, "rp": limit, "sortorder": "desc"}


async def _lookup(
    client: httpx.AsyncClient,
    query: TaginfoQuery,
    limit: int,
) -> dict[str, Any]:
    calls = (
        _get_json(client, path, params) for path, params in query.calls(limit)
    )
    return query.to_dict(*await _run_together(calls))


async def _run_together(
    calls: Iterable[Awaitable[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Run the taginfo calls together. One failure cancels the others."""
    tasks = [asyncio.ensure_future(call) for call in calls]
    try:
        return list(await asyncio.gather(*tasks))
    except Exception:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _get_json(
    client: httpx.AsyncClient,
    path: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    url = f"{TAGINFO_ORIGIN}{path}"
    try:
        resp = await client.get(url, params=params)
    except httpx.HTTPError as exc:
        detail = str(exc).strip() or type(exc).__name__
        raise RuntimeError(f"taginfo request failed for {path}: {detail}") from exc
    if resp.status_code != 200:
        raise RuntimeError(
            f"taginfo request failed for {path} (HTTP {resp.status_code})"
        )
    try:
        body = resp.json()
    except ValueError as exc:
        raise RuntimeError("taginfo response was not JSON") from exc
    if not isinstance(body, dict):
        raise RuntimeError("taginfo response was not a JSON object")
    return body


def _counts(stats: dict[str, Any]) -> dict[str, int]:
    counts = {kind: 0 for kind in _COUNT_TYPES}
    rows = stats.get("data")
    if not isinstance(rows, list):
        return counts
    for row in rows:
        if not isinstance(row, dict):
            continue
        kind = row.get("type")
        if kind in counts:
            counts[str(kind)] = _as_int(row.get("count"))
    return counts


def _common_values(key: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows = payload.get("data")
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        value = row.get("value")
        if not isinstance(value, str) or not value:
            continue
        out.append(
            {
                "value": value,
                "count": _as_int(row.get("count")),
                "fraction": _as_fraction(row.get("fraction")),
                "tag": f"{key}={value}",
            }
        )
    return out


def _used_with(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows = payload.get("data")
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        other = row.get("other_key")
        if not isinstance(other, str) or not other.strip():
            continue
        item: dict[str, Any] = {
            "key": other,
            "count": _as_int(row.get("together_count")),
            "fraction": _as_fraction(row.get("to_fraction")),
        }
        other_value = row.get("other_value")
        if isinstance(other_value, str) and other_value.strip():
            item["value"] = other_value
        out.append(item)
    return out


def _page_total(payload: dict[str, Any]) -> int | None:
    """Taginfo's paged ``total``: every match, not the length of this page.

    Stats ``total`` is the number of element-type rows, so callers pass the
    values or combinations body. Missing or non-int totals stay ``None``.
    """
    total = payload.get("total")
    if isinstance(total, bool) or not isinstance(total, int):
        return None
    return total


def _data_until(stats: dict[str, Any]) -> str:
    return str(stats.get("data_until") or "")


def _as_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return 0


def _as_fraction(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None
