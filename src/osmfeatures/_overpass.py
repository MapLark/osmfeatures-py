"""Leading Overpass output setting.

``output_formats.html``: a JSON body starts with ``[out:json]``. The interpreter
reads only header blocks before the first statement, and the default format is
XML. A later ``[out:json]`` inside a string or comment is not the output format.
"""

from __future__ import annotations

import re

_OUT_KEY = re.compile(r"\[\s*out\s*:\s*([A-Za-z]+)")

_JSON_REQUIRED = (
    "overpass requires [out:json] or [out:geojson] in the leading settings, e.g. [out:json][timeout:25];"
)


def leading_out_format(query: str) -> str | None:
    """Last leading ``[out:...]`` value (``json``, ``geojson``, ``xml``, ``csv``), or None."""
    text = query or ""
    i = 0
    n = len(text)
    found: str | None = None
    while i < n:
        if text[i].isspace():
            i += 1
            continue
        if text.startswith("//", i):
            nl = text.find("\n", i)
            i = n if nl < 0 else nl + 1
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        if text[i] != "[":
            break
        j = _end_of_setting(text, i)
        match = _OUT_KEY.match(text[i:j])
        if match:
            found = match.group(1)
        i = j
    return found


def require_json_output(query: str) -> None:
    """Raise unless the leading settings select JSON: ``json``, or MapLark's ``geojson`` (a FeatureCollection)."""
    if leading_out_format(query) not in ("json", "geojson"):
        raise ValueError(_JSON_REQUIRED)


def _end_of_setting(text: str, start: int) -> int:
    """Index just after the ``]`` that closes the setting at ``start``."""
    j = start + 1
    n = len(text)
    while j < n:
        if text[j] == '"':
            j += 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == '"':
                    j += 1
                    break
                j += 1
            continue
        if text[j] == "]":
            return j + 1
        j += 1
    return n
