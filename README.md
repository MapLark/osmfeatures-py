# MapLark OSM Features API

Official Python client for the [MapLark OSM Features API](https://maplark.com) with GeoJSON, FlatGeobuf, GeoParquet, CSV formats. Hosted OSM APIs as a Service for using OSM in applications at scale.

## Contents

- [Python SDK](#python-sdk)
- [Quick start](#quick-start)
- [Basic API usage](#basic-api-usage)
  - [Create a client](#create-a-client)
  - [Query OSM features](#query-osm-features)
  - [Query a large bbox](#query-a-large-bbox)
  - [Count](#count)
  - [Density](#density)
  - [Async client](#async-client)
  - [Convenience helpers](#convenience-helpers)
  - [Usage](#usage)
- [AI](#ai)
  - [MCP Server](#mcp-server)
  - [Cursor / Claude Desktop](#cursor--claude-desktop)
  - [Typical AI questions](#typical-ai-questions)
- [Places and routes](#places-and-routes)
  - [Geocode](#geocode)
  - [Places search](#places-search)
  - [Nearby](#nearby-ranked-from-a-point)
  - [Place details](#place-details)
  - [Opening hours](#opening-hours)
  - [X near Y](#x-near-y-local-join)
  - [Walk and bike routes](#walk-and-bike-routes)
- [CLI](#cli)
- [Example apps](#example-apps)

Query OpenStreetMap features such as buildings, streets, and Points of Interest easily. Search for OSM features by bounding box, tags, and geometry shape and get GeoJSON back within less than 250ms (dependent on query size). No converting between formats manually. The API keeps OpenStreetMap semantics intact, like tags and ways, and returns GeoJSON Features you can feed straight into Leaflet, MapLibre, OpenLayers, or any geospatial toolchain. It is backed by postgis with tiered API keys and rate limiting to keep noisy neighbours out to give you predictable latency for real traffic.

The postgis translation layer is very simple:

- `node` - Point
- `way` - LineString or Polygon
- `relation` - MultiPolygon or grouped geometries

You filter with the same tags mappers already use (`amenity=cafe`, `building=yes`, and so on). Knowledge from OSM, Overpass, and tagging docs transfers immediately.

To narrow down between "open ways" and "closed ways", use the `way_shape` parameter:

- `way_shape=line` - open ways (roads, paths, rivers) or line-shaped relations (routes, boundaries)
- `way_shape=polygon` - closed ways (buildings, parks) or multipolygon relations.
- `way_shape=all` - both shapes (default when way_shape is omitted).

For example, to get all buildings in an area:

`type=way & tags=building`

This is the equivalent of the Overpass query `way[building]`.

Read the full API reference here [https://maplark.com/developer](https://maplark.com/developer).

## Python SDK

This client library comes with complete-tile queries, optional bbox tiling, retry/backoff, pandas/geopandas output, async support, convenience methods for common OSM layers (buildings, amenities, bike roads, and so on), an MCP server (stdio or Streamable HTTP) for Claude / Cursor / Custom agents, and places/routes methods for opening hours and walk/bike routing. 

```
pip install osmfeatures
pip install "osmfeatures[geo]"   # pandas / geopandas / shapely support
pip install "osmfeatures[mcp]"   # MCP server for Claude / Cursor (stdio or HTTP)
```

Official client for the MapLark OSM Features API (GeoJSON, FlatGeobuf, GeoParquet, CSV).
The SDK talks to `api.maplark.com` by default.

## Quick start

```python
from osmfeatures import OSMFeaturesClient

with OSMFeaturesClient(api_key="sk-...") as client:
    fc = client.query(bbox="18.06,59.32,18.09,59.34", tags=["building"])
    print(len(fc.features), "buildings found")
```



## Basic API usage



### Create a client

```python
from osmfeatures import OSMFeaturesClient

client = OSMFeaturesClient(api_key="sk-...")
```

You can use the client directly and close it when done, or use a context manager:

```python
from osmfeatures import OSMFeaturesClient

with OSMFeaturesClient(api_key="sk-...") as client:
    ...
```



### Query OSM features

`query()` calls `GET /v3/osm_features` and returns the whole tile. Omit `limit` for the API default. Paid keys may raise `limit` up to their `max_limit`. A larger match set is truncated (`X-Has-More: true`). Pass `auto_split=True` to read the key's `max_limit` from `GET /v1/account/tier`, count first with a scalar `GET /v2/osm_features/count` (no `group_by`), and jump to a power-of-2 tile grid when the match set exceeds that cap (one extra jump if a leftover leaf is still dense). That adds latency. Pass `bbox_tiles=2` (or 4, 8, ...) to split the bbox up front. `query()` does not take `cursor`.

```python
fc = client.query(
    bbox="18.063,59.322,18.082,59.332",
    type="way",
    way_shape="line",
    tags=["highway=cycleway"],
)
```

Common filters:

- `bbox="min_lon,min_lat,max_lon,max_lat"`
- `location="lat,lng"` with `radius` in metres
- `within="relation/155790"` or `within="way/123"` (ST_Covers, including the boundary; not with bbox / radius / osm_ids)
- `tags=["amenity=restaurant"]` or `tags=["ele>500"]` (list items AND together, sent as one `tags=a,b` value; `>` is URL-encoded by the client)
- `tags=["bicycle=yes|bicycle=designated"]` (OR inside one item)
- `tags=["amenity=cafe|amenity=bar", "wheelchair=yes"]` (AND of ORs)
- `tags=["a|(b,c)"]` (OR of ANDs: parentheses group one operator)
- `tags=["!access=private"]` (exclude)
- Quote a value that contains `|` or `&`: `tags=['name="Ben & Jerry\'s"']`. Unquoted `&` is not AND.
- `type="node" | "way" | "relation"`
- `way_shape="polygon" | "line" | "all"` (omit = both shapes; `all` also means both)
- `clip_geometry=True | False` (omit for the API default; set `False` to keep full geometry outside bbox)
- `node_ids=False` drops way `properties.node_ids`, the ordered OSM node IDs (on by default; a closed way repeats the first ID). Smaller responses cost fewer credits
- `members=False` drops relation `properties.members`, the ordered OSM members as `{type, ref, role}` (on by default, like Overpass `out body`)
- `server_timeout=20` to have the API stop each request after 20 s (HTTP 400 `query_timeout`, billed for its time). Omit it for your plan timeout; a higher value is HTTP 400 `timeout_exceeds_tier`. Also on `count`, `density`, places and routes (CLI: `--server-timeout`). It is separate from `timeout`, the client-side deadline for tiled walks
- `bbox_tiles=2` (power of 2) to split a bbox that exceeds your tier area cap
- `auto_split=True` to split and fetch directly (`auto_split_skip_count=False` to count first, then fetch; reads `max_limit` from `GET /v1/account/tier`, cached on the client; jumps to a power-of-2 grid when the match set exceeds that cap; one extra jump if a leftover leaf is still dense; a lower `limit` truncates; jumps when a 400 names a bbox-area cap). Caps at 16 tiles (`OSMFeaturesTooManyTilesError` if covering the bbox needs more, `OSMFeaturesTooDenseError` if a tile still overflows). `OSMFeaturesTimeoutError` is only a real wall-clock miss.
- `accept="text/csv"` / `"application/flatgeobuf"` / `"application/vnd.apache.parquet"` (returns `BinaryQueryResult`)


### Query a large bbox

Use this to query a larger bbox than what is allowed by splitting the bbox up into multiple tiles and requests.

```python
all_restaurants = client.query(
    bbox="18.063,59.322,18.082,59.332",
    tags="amenity=restaurant",
    auto_split=True,
)
```



#### Count
Analyze feature counts with a histogram over a very large area - city and country sized bounding boxes allowed. For example, you can find out how many cafes, bars, and restaurants are in different cities or countries.

`client.count` calls `GET /v2/osm_features/count`. Omit `group_by` for a scalar total. Example amenity histogram:

```python
client.count(
    group_by="amenity",
    bbox="18.05,59.32,18.10,59.34",
    type="node",
    tags=["amenity"],
)
# {"groups": [{"value": "restaurant", "count": 184}, {"value": "cafe", "count": 91},
#             {"value": "bar", "count": 47}], "total": 412, "truncated": False}
```


#### Density

`client.density` calls `GET /v2/osm_features/density`. Occupied grid bins come back as a GeoJSON FeatureCollection of points with `properties.count`, plus `total` and `truncated`. These are not OSM features (no `osm_id` or tags). Omit `cell_deg` for 0.1. `type` omitted is nodes. A positive `tags` filter is required (`tags=["place"]` or `tags=["a|b"]`). `limit` is the max occupied cells (the key's `max_limit` when omitted).

The density area cap is per plan: free 100 deg², starter 200, pro 400, business 1000, enterprise unlimited, with an 80° span. Southern Sweden (`11,55,19,60`, 40 deg²) fits every plan. A Europe box (`-26,33,52,72`, about 3042 deg²) needs enterprise. If the per-request unit cap 400s, pass `disable_budget_warning=True` to run anyway; a bbox-area 400 cannot be bypassed. Count with `tags` or `group_by` has the same area caps.

```python
client.density(
    bbox="11,55,19,60",
    tags=["place"],
    cell_deg=0.1,
)
```

CLI: `osmfeatures density --bbox 11,55,19,60 --tags place --cell-deg 0.1`.


### Async client

Async methods mirror the sync API (`query_async`, `query_all_async`):

```python
import asyncio
from osmfeatures import AsyncOSMFeaturesClient


async def main() -> None:
    async with AsyncOSMFeaturesClient(api_key="sk-...") as client:
        fc = await client.query_async(
            bbox="18.06,59.32,18.09,59.34",
            tags=["building"],
        )
        print(len(fc.features))


asyncio.run(main())
```



### Convenience helpers

For common datasets, use convenience methods. They call `query_all()` today:

```python
from osmfeatures import OSMFeaturesClient, get_buildings, get_restaurants

with OSMFeaturesClient(api_key="sk-...") as client:
    buildings = get_buildings(client, bbox="18.063,59.322,18.082,59.332")
    restaurants = get_restaurants(client, bbox="18.063,59.322,18.082,59.332")
    print(len(buildings.features), len(restaurants.features))
```



### Usage

```python
usage = client.usage()
print("Usage:", usage)
```

## AI
Add real geospatial intelligence to your Artificial Intelligence agents. Use Maplark in Claude Code or build new custom agentic apps.

### MCP Server

The [Maplark MCP Server](https://maplark.com/products/mcp-server) is the agent surface. Your LLM is the planner: it chooses OSM tags, a bbox or location+radius, a time, a travel mode, and the next tool. The tools compute metres, ranks, opening-hours status, and walk/bike paths. You do not compute haversine, parse `opening_hours` strings, or invent coordinates.

Results come back as summaries (ids, names, OSM tags, lon/lat scalars, `distance_m`, `openNow`) plus a `collection_id`. They never include GeoJSON coordinate arrays. Call `preview_map(collection_id)` to draw. Clients with MCP Apps support show the map in the chat; elsewhere a page loads [OpenFreeMap](https://openfreemap.org/) in MapLibre and fetches GeoJSON from the preview URL, so coordinates never enter the model. Call `read_collection(collection_id, offset, limit, tags)` to read items past the first 40 without a new request. Call `export_geojson` only when the user asked for a raw file: stdio writes a path, HTTP returns a download URL, never coordinates.

#### Tools

- Places: `places_search`, `places_nearby`, `places_details`
- Geocode: `geocode`, `geocode_reverse` (`GET /geocode/nominatim/{search,reverse}`)
- Account: `usage` (`GET /v1/usage`: credits used, reset time, `upgrade_url` for the user to pay; agents cannot buy a plan) and `tiers` (`GET /v1/tiers`: self-serve plans with price, credits, requests per second and the tagged search window, plus the current tier)
- Routes: `routes_isochrone`, `routes_path`, `routes_optimized_path`
- Generic OSM: `features_query` (tag filter in one window; stored, so `preview_map` and joins work), `features_count` (histogram / total), `features_density` (grid bins; `preview_map` the id). `query`, `count` and `density` remain as deprecated aliases
- Overpass: `overpass_query` (`POST /api/interpreter`, leading `[out:json]` or `[out:geojson]` required; for set difference, recursion, around a line or set, `out count`. Text answer: a count line, then one element per line as compact JSON, paged with `offset` and `max_chars` (30,000, up to 200,000); an `offset` call for the last query reads it from memory without a new request. Ways and relations need `out center` or `out geom` for coordinates. `out geom` vertex lists are left out unless `geometry=true` and the list fits in `max_chars`; a longer list stays omitted and `[out:geojson]` draws it. No `collection_id` for `[out:json]`. The last `[out:json]` body stays until the next `[out:json]` query. `[out:geojson]` (MapLark's, not Overpass's) is stored as a collection like `features_query` instead, so `preview_map` can draw it; joins need `out center`. Prefer `features_query` for plain tag searches)
- Taginfo: `taginfo` (worldwide counts of a key or `key=value`; a page of common values and of keys or tags used with it, with `common_values_total` and `used_with_total`; free, not a MapLark request)
- Local (no HTTP): `nearest_within`, `pairs_within`, `filter_open`, `point_in_polygon`, `points_in_polygon`
- Draw / export: `preview_map`, `export_geojson`

#### Run MCP server locally (stdio)
```bash
pip install "osmfeatures[mcp]"
export MAPLARK_API_KEY="sk-..."
osmfeatures mcp
```

#### Hosted HTTP (Cursor / Claude remote)

MapLark serves Streamable HTTP at `https://api.maplark.com/mcp`. Pass your API key per request. Do not put a process-level key on the server.

```json
{
  "mcpServers": {
    "maplark": {
      "url": "https://api.maplark.com/mcp",
      "headers": { "Authorization": "Bearer YOUR_KEY" }
    }
  }
}
```

Self-host the same transport:

```bash
osmfeatures mcp --http --host 127.0.0.1 --port 8081
```

`preview_map` returns a public URL (`/mcp/preview/...`). Anyone with the link can open the map until the MCP session goes idle (1 hour, refreshed while the map is used). No API key is required to view it.

#### Cursor / Claude Desktop (local stdio)
First install [uv](https://docs.astral.sh/uv/) for one-click server start.

```json
{
  "mcpServers": {
    "maplark": {
      "command": "uvx",
      "args": ["--from", "osmfeatures[mcp]", "osmfeatures", "mcp"],
      "env": { "MAPLARK_API_KEY": "sk-..." }
    }
  }
}
```

Planner rules: you pick tags, bbox or location+radius, budgets, `openNow`/`asOf`, and the next tool. Code computes metres, ranks, network paths, and opening-hours status.

### Typical AI questions

| Prompt | MCP tools |
|------|-----|
| "Top pubs in Stockholm open after 6pm" | `geocode`, `places_search` with `as_of`, `filter_open`, `preview_map` |
| "Laptop friendly cafes in Berlin open at 9am" | `places_nearby` or `places_search` with bbox and `openNow=true`|
| "Open restaurants within 150 m of T-Centralen in Stockholm" | two `places_search`, then `nearest_within` |
| "Vegan restaurants open after 6pm on a walk from T Centralen to Sodermalm in Stockholm" | `geocode`, `routes_path`, `places_search`, `filter_open`, `nearest_within`, `preview_map` |
| "Top clubs open late in Toronto, Canada" | `places_search` with `as_of`, then `filter_open` |
| "Open cafes within a 10-minute bike ride" | `routes_isochrone` + `places_search` in a covering radius + `points_in_polygon` |
| "Cafes on a tour of Gamla Stan" | `places_search`, `filter_open` + `routes_optimized_path` (`loop=true`) |
| "Suggest a walk to a bar, a restaurant, and a cafe, no particular order" | `routes_optimized_path` with `loop=false` |
| "Is the office a 20-minute walk from the apartment?" | `routes_isochrone` from A, `point_in_polygon` for B |
| "Amenity heatmap for Sweden" | `geocode` (bbox), `features_density` (`amenity`; `disable_budget_warning` if the unit cap 400s), `preview_map` |
| "Show this on a map" | `preview_map(collection_id)` after a search or route |

The same operations exist on `OSMFeaturesClient` when you are not going through an LLM (see [Places and routes](#places-and-routes)).


## Places and routes

`query()` is the generic OSM layer: buildings, roads, park polygons, any tag and geometry shape. Places and routes are the place and mobility layer on top of the same data. You pick OSM tags, an area, a time, and a travel mode. The API returns coordinates, opening-hours status, straight-line ranks, and walk/bike geometry. You do not compute metres or parse `opening_hours` strings yourself.

These are the same operations as the MCP tools; call them on `OSMFeaturesClient` when you are not going through an LLM.

Runnable Python chains live in `tests/example_apps/test_geo_agent.py`. Full HTTP reference: [https://maplark.com/developer](https://maplark.com/developer).

### Geocode

Nominatim search, reverse, and status. Nominatim's `boundingbox` (`[south, north, west, east]`) is remapped to MapLark `west,south,east,north` for `places_search` and `query`. MCP tools return the same objects.

`geocode()` is the top search hit (`GET /geocode/nominatim/search` with `format=json` and `limit=1`):

```python
found = client.geocode("Södermalm, Stockholm")
bbox = found["place"]["bbox"]
# {"status": "ok", "place": {label, lon, lat, bbox, osm_type, osm_id}}
# or {"status": "no_results", "reason": ..., "place": None}
```

`geocode_reverse(lat, lon)` is the place at a point (`GET /geocode/nominatim/reverse` with `format=json`). Optional `zoom` is Nominatim detail 0..18 (API default 18). Same `{status, place}` shape; no hit is `no_results`.

```python
at = client.geocode_reverse(59.325, 18.071)
print(at["place"]["label"], at["place"]["bbox"])
```

`geocode_status()` is geocoder health (`GET /geocode/nominatim/status?format=json`): `{"status": "ok", "message": "OK", "data_updated": ...}`. HTTP 503 raises `OSMFeaturesAPIError`.

Async: `geocode_async`, `geocode_reverse_async`, `geocode_status_async`.

### Places search

`places_search()` finds places in a bounding box **or** a `location` plus `radius` (not both). `tags` items are AND (JSON array). `|` inside one item is OR (`tags=["amenity=cafe|amenity=bar"]`). A leading `!` excludes. Quote a value that contains `|` or `&`. Unquoted `&` is not AND. Omit `limit` to use the API default (100). Paid keys may raise `limit` up to their `/v3` `max_limit`; `asOf` / `openNow` still cap hours parse at 10_000.

`bbox_tiles` and `auto_split` **only apply to bbox search** (same names as `query()`). Pass `bbox_tiles=2` (or 4, 8, ...) to split a bbox up front. Pass `auto_split=True` to split to the tier's area cap and fetch tiles directly (`auto_split_skip_count=True`, the default: a `result_too_large` tile is halved). Add `auto_split_skip_count=False` to count first via `GET /v2/osm_features/count` with `way_shape=polygon`, then fetch; use that in dense areas (Manhattan, Chicago, London, Berlin, Beijing), where a failed fetch is billed as a full tile. No hours: split on `total` vs the key's `max_limit`. With `asOf` / `openNow`: AND `opening_hours`. An `asOf` page `limit` (default 100) truncates; density-split vs the 10k parse cap only when `limit` is raised above 10k. `openNow` density-splits vs that 10k scan cap even with a small fill limit. A search that exceeds the tagged **fetch** area cap 400s; that 400 is split in one jump from the limit in the message, not by probing every quarter, up to 16 tiles. A `count bbox area` 400 is not split (the window is still too big to count). location+radius is a circle and cannot split. To tile a radius window, convert it first with `around_to_bbox` (a square that contains the circle; corner hits can fall outside the original radius):

```python
from osmfeatures import around_to_bbox

bbox = around_to_bbox(lon=18.075, lat=59.316, radius_m=800)
cafes = client.places_search(bbox=bbox, tags=["amenity=cafe"], auto_split=True)
```

```python
cafes = client.places_search(
    location={"lat": 59.316, "lng": 18.075},
    radius=800,
    tags=["amenity=cafe"],
    open_now=True,
    as_of="2026-08-10T18:00:00+02:00",
)
print(len(cafes["features"]), "open cafes")
print(cafes["metadata"]["evaluated_at"])
```

Response is a GeoJSON FeatureCollection plus `metadata.evaluated_at` (UTC instant used for hours) and `metadata.credits` (credits charged). After `bbox_tiles` / `auto_split`, `credits` is the sum of the search tiles.

### Nearby (ranked from a point)

`places_nearby()` answers "X near this point". It requires `tags`. Results are ranked by straight-line spheroid distance, nearest first. Omit `radius` / `limit` to use the API defaults (1000 m / 100).

```python
nearby = client.places_nearby(
    location={"lat": 59.316, "lng": 18.075},
    tags=["amenity=cafe"],
    limit=5,
    open_now=True,
    as_of="2026-08-10T18:00:00+02:00",
)
for item in nearby["items"]:
    print(item["distance_m"], item["feature"]["id"])
```

Response: `{status, items: [{feature, distance_m}], credits, evaluated_at}`.

### Place details

`places_details()` loads one place by the id that search or nearby returned (`node/123`). You can pass that string, or `osm_type` plus `osm_id`. Missing or non-place ids return HTTP 404.

```python
details = client.places_details(cafes["features"][0]["id"])
# same as: client.places_details("node", 123)
print(details["feature"]["properties"]["tags"])
print(details["timezone"], details["evaluated_at"])
```

Response: `{status, feature, credits, evaluated_at, timezone}`. Hours are annotated at request time in the place's IANA zone (from its coordinates).

### Opening hours

Every place feature includes `properties.openNow` (`true` / `false`) when hours are evaluable. The field is omitted when hours are missing or unparseable.

Hours use each place's IANA timezone from its coordinates. There is no request `timezone` field.

- `open_now=True` keeps only known-open places. Missing or unparseable OSM `opening_hours` are dropped (same idea as Google Places `openNow`).
- `as_of` is the evaluation instant (default: now). A value with an offset (`Z` or `+02:00`) is an absolute instant. A naive value (`2026-08-10T20:00:00`, no offset) is that local clock at the search location or bbox center.
- Passing `as_of` or `open_now` also requires an OSM `opening_hours` tag, so untagged POIs do not fill the page.
- Closed places that have hours still return unless `open_now` is set.

### "X near Y" (local join)

`nearby` ranks against one point. "Restaurants within 150 m of a station" is two searches plus a local join. `nearest_within` does no HTTP.

```python
from osmfeatures import nearest_within

bbox = "18.05,59.33,18.10,59.36"
restaurants = client.places_search(bbox=bbox, tags=["amenity=restaurant"])
stations = client.places_search(bbox=bbox, tags=["railway=station"])
pairs = nearest_within(restaurants, stations, max_distance_m=150, limit=20)

for pair in pairs:
    print(pair["distance_m"], pair["feature"]["id"], "near", pair["nearest"]["id"])
```

Each pair is `{"feature": <primary>, "distance_m": <float>, "nearest": <secondary>}`. The point comes from `geometry` when it is a Point, else `properties.centroid`. A feature with neither raises `ValueError`. Empty secondary returns `[]`. Distances are spherical haversine (mean Earth radius 6371000 m). Fine at search `limit` (default 100).

`pairs_within` is the same join with every pair in a distance band (`min_distance_m` to `max_distance_m`), not just the nearest neighbour. Pass the same collection on both sides to emit each unordered pair once.

### Walk and bike routes

Routing follows the OSM walk or bicycle network (query-time Dijkstra on tiled highways). Omit `travel_mode` to use the API default (`WALK`), or pass `"BICYCLE"`. Walk treats the graph as undirected (oneways ignored). Bicycle is directed and honors OSM oneway, `oneway:bicycle`, contraflow cycleways, and implied roundabout oneway. Car routing (`DRIVE`) is not available.

Duration budgets convert at about 5 km/h for walk (1.4 m/s) and 15 km/h for bicycle (4.2 m/s). Optional `search_buffer_m` widens the highway fetch corridor if a path cannot be formed in the default area.

Router endpoints return an OSRM-style `status` in a 200 body (not always HTTP 4xx):

- `ok`
- `area_too_large_for_tier` (no graph fetch)
- `tile_too_dense`
- `start_unreachable` / `end_unreachable`
- `no_path_within_area`

Always check `status` before reading `geometry`.

**Isochrone.** Reach polygon from `origin`. Provide exactly one of `max_distance_m` or `duration_s`. Geometry is a buffered union of reachable edges (city blocks stay holes).

```python
origin = {"lon": 18.075, "lat": 59.316}
iso = client.routes_isochrone(origin=origin, duration_s=600, travel_mode="WALK")
if iso["status"] == "ok":
    print(iso["geometry"]["type"], iso["distance_m"], iso["duration_s"])
```

**Path.** Given-order walk or bike through 2 to 250 stops. Does not reorder stops or close a loop. Two stops is A to B. Three or more stitches legs and returns `stop_distances_m`. To walk a known sequence home, repeat home as the last stop. Unordered search hits belong on `routes_optimized_path`.

```python
path = client.routes_path(
    stops=[origin, {"lon": 18.08, "lat": 59.318}],
    travel_mode="WALK",
)
```

**Optimized path.** Tour from `start` through unordered `stops` (nearest-neighbour + 2-opt). Do not put `start` in `stops`. `loop=True` (default) returns to start. `loop=False` is an open path that ends at the last ordered stop. Response includes `ordered_stops` (start first).

```python
opt = client.routes_optimized_path(
    start=origin,
    stops=[{"lon": 18.08, "lat": 59.318}, {"lon": 18.07, "lat": 59.320}],
    loop=True,
    travel_mode="WALK",
)
print(opt["status"], opt.get("ordered_stops"), opt.get("distance_m"))
```

Points accept `lon` or `lng`. Places methods send `{lat, lng}`. Route methods send `{lon, lat}`.

Local helpers (no HTTP): `nearest_within` / `pairs_within` for "X near Y", and `point_in_geometry(lon, lat, geom)` for isochrone containment.

## CLI

If the package is installed, the CLI is available as `osmfeatures`:

```bash
export MAPLARK_API_KEY="sk-..."
osmfeatures query --bbox "18.063,59.322,18.082,59.332" --tags building --type way
osmfeatures mcp
osmfeatures mcp --http --host 127.0.0.1 --port 8081
```



## Example apps

The repository includes runnable example-app tests in `tests/example_apps/` showing end-to-end usage patterns against real OSM data.

- `test_restaurant_guide.py`: restaurant discovery list with names/cuisines and map coordinates.
- `test_park_bench_finder.py`: bench finder for park maps (`amenity=bench`).
- `test_park_explorer.py`: park browser with polygon boundaries, centroids, and area estimates.
- `test_cycling_trails.py`: unpaved cycling trail layer for MTB/gravel planning.
- `test_city_cycling_infrastructure.py`: city cycling overlay combining cycleways and bike lanes.
- `test_lakeside_ice_cream_hunt.py`: nearest ice cream shops to waterfront edges.
- `test_pedestrian_shortest_path.py`: shortest walking route via graph + Dijkstra.
- `test_pedestrian_wavefront_bfs.py`: hop-based accessibility rings via BFS.
- `test_bike_path_dijkstra_liljeholmen_to_djurgarden.py`: tiled corridor bike routing from Liljeholmen to Djurgarden.
- `test_geometry_filters.py`: zoom + area/length filters for large buildings and long roads.
- `test_geo_agent.py`: Python places/routes chains (bar crawl, bike parks, isochrone filter/compare/coverage, client-side open-at-clock).
- `test_auto_split.py`: ``auto_split`` for a city-scale cafe bbox (area cap) and dense inner-Stockholm buildings (``max_limit``).

Run all example apps:

```bash
pytest tests/example_apps -v
```

Run one example app:

```bash
pytest tests/example_apps/test_restaurant_guide.py -v
```


Full HTTP reference: [https://maplark.com/developer](https://maplark.com/developer).