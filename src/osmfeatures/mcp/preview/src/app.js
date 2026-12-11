import { App } from "@modelcontextprotocol/ext-apps";
import { HostPostMessageTransport } from "./host-transport.js";
import { mountMap } from "./map.js";

const GEOJSON_TOOL = "preview_geojson";
const APP_HEIGHT = 480;
const ids = { current: "map" };

document.getElementById("map").style.height = APP_HEIGHT + "px";

const app = new App(
  { name: "maplark-map", version: "1" },
  {},
  { autoResize: false },
);

const toolResult = new Promise((resolve) => {
  app.ontoolresult = resolve;
});
const connected = app.connect(new HostPostMessageTransport()).then(() => {
  app.sendSizeChanged({ width: document.body.scrollWidth, height: APP_HEIGHT });
});

function asFeatureCollection(value) {
  if (!value || value.type !== "FeatureCollection" || !Array.isArray(value.features)) return null;
  return value;
}

function featureCollectionFrom(result) {
  if (!result || typeof result !== "object") return null;
  const direct = asFeatureCollection(result);
  if (direct) return direct;
  const meta = result._meta || result.meta || {};
  const structured = result.structuredContent || {};
  const embedded = asFeatureCollection(meta["maplark/geojson"])
    || asFeatureCollection(result.geojson)
    || asFeatureCollection(structured.geojson)
    || asFeatureCollection(structured);
  if (embedded) return embedded;
  const blocks = result.content;
  if (!Array.isArray(blocks)) return null;
  for (const block of blocks) {
    if (!block || block.type !== "text" || typeof block.text !== "string") continue;
    try {
      const parsed = JSON.parse(block.text);
      const fc = asFeatureCollection(parsed) || asFeatureCollection(parsed && parsed.geojson);
      if (fc) return fc;
    } catch (err) {}
  }
  return null;
}

function collectionIdsOf(result) {
  const structured = (result && result.structuredContent) || result || {};
  const ids = structured.collection_ids;
  return ids && ids.length ? ids : null;
}

async function fetchPreview(preview) {
  if (typeof preview !== "string" || !/^https?:\/\//i.test(preview)) return null;
  try {
    const res = await fetch(preview.replace(/\/$/, "") + ".geojson");
    if (res.ok) return asFeatureCollection(await res.json());
  } catch (err) {}
  return null;
}

async function loadPages(collectionIds) {
  const features = [];
  let offset = 0;
  let merged = null;
  for (let guard = 0; guard < 10000; guard++) {
    const args = {};
    if (collectionIds && collectionIds.length) args.collection_ids = collectionIds;
    if (offset) args.offset = offset;
    let called = null;
    try {
      called = await app.callServerTool(
        { name: GEOJSON_TOOL, arguments: args },
        { timeout: 20000 },
      );
    } catch (err) {
      called = null;
    }
    const page = featureCollectionFrom(called);
    if (page && page.too_large) return fetchPreview(page.preview_url);
    if (!page) return fetchPreview((called && (called.structuredContent || called).preview_url));
    if (!merged) merged = page;
    features.push(...(page.features || []));
    if (page.next_offset == null || page.next_offset <= offset) break;
    offset = page.next_offset;
  }
  if (!merged) return null;
  const out = Object.assign({}, merged, { features });
  delete out.next_offset;
  return out;
}

mountMap({
  getCollectionId: () => ids.current,
  loadData: async () => {
    try {
      await connected;
    } catch (err) {
      return null;
    }
    const result = await toolResult;
    const structured = (result && result.structuredContent) || result || {};
    const collectionIds = collectionIdsOf(result);
    if (collectionIds && collectionIds.join) ids.current = collectionIds.join(",");
    const embedded = featureCollectionFrom(result);
    if (embedded && !embedded.too_large && embedded.next_offset == null) return embedded;
    const paged = await loadPages(collectionIds);
    if (paged) return paged;
    return fetchPreview(structured.preview_url);
  },
});
