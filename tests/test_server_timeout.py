"""``server_timeout`` becomes the API's ``timeout`` query parameter on GET and POST routes."""
from urllib.parse import parse_qs, urlsplit

import responses

from osmfeatures import OSMFeaturesClient

BASE = "https://api.test"
EMPTY = {"type": "FeatureCollection", "features": []}


@responses.activate
def test_server_timeout_is_sent_as_timeout():
    responses.get(f"{BASE}/v3/osm_features", json=EMPTY)
    responses.get(f"{BASE}/v2/osm_features/count", json={"groups": [], "total": 0, "truncated": False})
    responses.post(f"{BASE}/v1/places/search", json=EMPTY)
    client = OSMFeaturesClient("key", base_url=BASE)
    bbox = "0,0,0.1,0.1"

    client.query(bbox=bbox, server_timeout=7)
    client.count(bbox=bbox, server_timeout=7)
    client.places_search(bbox=bbox, bbox_tiles=2, server_timeout=7)
    client.query(bbox=bbox)

    sent = [parse_qs(urlsplit(c.request.url).query).get("timeout") for c in responses.calls]
    assert sent == [["7"]] * 4 + [None]
