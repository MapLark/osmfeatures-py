import { bbox } from "@turf/bbox";
import "../map.css";

const STYLE = "https://tiles.openfreemap.org/styles/liberty";
const SKIP_PROP_KEYS = new Set(["tags", "centroid"]);

export function mountMap({ loadData, getCollectionId }) {
  const maplibregl = window.maplibregl;
  const map = new maplibregl.Map({
    container: "map",
    style: STYLE,
    center: [0, 20],
    zoom: 1,
  });
  map.addControl(new maplibregl.NavigationControl(), "top-right");
  new ResizeObserver(() => {
    const el = map.getContainer();
    if (el && el.clientWidth > 2 && el.clientHeight > 2) map.resize();
  }).observe(map.getContainer());

  function boundsOf(fc) {
    const features = (fc.features || []).filter((f) => f && f.geometry);
    const origin = fc.search_origin;
    if (origin && origin.lng != null && origin.lat != null) {
      features.push({
        type: "Feature",
        properties: {},
        geometry: { type: "Point", coordinates: [origin.lng, origin.lat] },
      });
    }
    if (!features.length) return null;
    const [minX, minY, maxX, maxY] = bbox({ type: "FeatureCollection", features });
    if (!Number.isFinite(minX)) return null;
    return [[minX, minY], [maxX, maxY]];
  }

  function fitTo(fc) {
    const b = boundsOf(fc);
    if (!b) return;
    const apply = () => {
      const el = map.getContainer();
      if (!el || el.clientWidth < 2 || el.clientHeight < 2) return false;
      map.resize();
      map.fitBounds(b, { padding: 48, maxZoom: 16 });
      return true;
    };
    if (apply()) return;
    const watch = new ResizeObserver(() => {
      if (apply()) watch.disconnect();
    });
    watch.observe(map.getContainer());
  }

  function intensityFromSlider(v) {
    return Math.pow(10, -4 + (Number(v) / 100) * 5);
  }
  function formatIntensity(x) {
    if (x >= 0.01) return x.toFixed(2);
    if (x >= 0.001) return x.toFixed(4);
    return x.toExponential(1);
  }
  function applyHeatPaint() {
    const intensity = intensityFromSlider(document.getElementById("heat-intensity").value);
    const radius = Number(document.getElementById("heat-radius").value);
    const opacity = Number(document.getElementById("heat-opacity").value) / 100;
    const scaleZoom = document.getElementById("heat-zoom").checked;
    document.getElementById("heat-intensity-val").textContent = formatIntensity(intensity);
    document.getElementById("heat-radius-val").textContent = String(radius);
    document.getElementById("heat-opacity-val").textContent = opacity.toFixed(2);
    if (!map.getLayer("overlay-heat")) return;
    if (scaleZoom) {
      map.setPaintProperty("overlay-heat", "heatmap-intensity", [
        "interpolate", ["linear"], ["zoom"],
        2, intensity * 0.06,
        5, intensity * 0.22,
        8, intensity * 0.7,
        11, intensity,
        14, intensity * 1.55,
      ]);
      map.setPaintProperty("overlay-heat", "heatmap-radius", [
        "interpolate", ["exponential", 2], ["zoom"],
        2, Math.max(6, radius * 0.3),
        6, Math.max(10, radius * 0.55),
        9, radius,
        12, Math.min(120, radius * 2.8),
        15, Math.min(120, radius * 5.5),
      ]);
    } else {
      map.setPaintProperty("overlay-heat", "heatmap-intensity", intensity);
      map.setPaintProperty("overlay-heat", "heatmap-radius", radius);
    }
    map.setPaintProperty("overlay-heat", "heatmap-opacity", opacity);
  }

  function parseTags(props) {
    let tags = props && props.tags;
    if (typeof tags === "string") {
      try { tags = JSON.parse(tags); } catch (err) { tags = null; }
    }
    if (!tags || typeof tags !== "object" || Array.isArray(tags)) return null;
    return tags;
  }
  function formatPropValue(v) {
    if (v === null || v === undefined) return "";
    if (typeof v === "object") return JSON.stringify(v);
    return String(v);
  }
  function isWebsiteKey(k) {
    const key = String(k);
    return key === "url" || key.endsWith(":url") || key === "website" || key.includes("website");
  }
  function safeHttpHref(raw, allowBareHost) {
    const s = String(raw).trim();
    if (!s) return null;
    let href = s;
    if (!/^[a-z][a-z0-9+.-]*:/i.test(href)) {
      if (!allowBareHost) return null;
      href = "https://" + href;
    }
    try {
      const u = new URL(href);
      if (u.protocol !== "http:" && u.protocol !== "https:") return null;
      return u.href;
    } catch (err) {
      return null;
    }
  }
  function osmOrgHref(raw) {
    const m = String(raw).trim().match(/^(node|way|relation)\/([1-9]\d*)$/i);
    if (!m) return null;
    return "https://www.openstreetmap.org/" + m[1].toLowerCase() + "/" + m[2];
  }
  function hrefFor(key, value) {
    if (key === "osm_id") return osmOrgHref(value);
    return safeHttpHref(value, isWebsiteKey(key));
  }
  function appendValue(td, key, value) {
    const text = formatPropValue(value);
    const href = hrefFor(key, text);
    if (!href) {
      td.textContent = text;
      return;
    }
    const a = document.createElement("a");
    a.href = href;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    a.textContent = text;
    td.append(a);
  }
  function popupTable(rows) {
    const wrap = document.createElement("div");
    wrap.className = "ml-popup";
    if (!rows.length) return wrap;
    const table = document.createElement("table");
    table.className = "ml-popup-tags";
    for (const [key, value] of rows) {
      const tr = document.createElement("tr");
      const th = document.createElement("th");
      th.textContent = key;
      const td = document.createElement("td");
      appendValue(td, key, value);
      tr.append(th, td);
      table.append(tr);
    }
    wrap.append(table);
    return wrap;
  }
  function propPriority(k) {
    if (k === "osm_id") return 0;
    if (k === "name") return 1;
    if (k === "openNow") return 2;
    if (k === "distance_m") return 3;
    if (k === "lon" || k === "lng") return 4;
    if (k === "lat") return 5;
    return 6;
  }
  function popupContent(hit) {
    const props = (hit && hit.properties) || {};
    const tags = parseTags(props);
    const rows = [];
    const seen = new Set();
    const flatKeys = Object.keys(props).filter((k) =>
      !SKIP_PROP_KEYS.has(k) && props[k] !== undefined && props[k] !== null
    );
    flatKeys.sort((a, b) => {
      const d = propPriority(a) - propPriority(b);
      return d !== 0 ? d : a.localeCompare(b);
    });
    for (const k of flatKeys) {
      rows.push([k, formatPropValue(props[k])]);
      seen.add(k);
    }
    if (tags) {
      const tagKeys = Object.keys(tags).filter((k) => !seen.has(k));
      tagKeys.sort((a, b) => {
        if (a === "name") return -1;
        if (b === "name") return 1;
        return a.localeCompare(b);
      });
      for (const k of tagKeys) rows.push([k, formatPropValue(tags[k])]);
    }
    if (rows.length) return popupTable(rows);
    const wrap = document.createElement("div");
    wrap.className = "ml-popup";
    wrap.textContent = String(props.id || hit.id || getCollectionId());
    return wrap;
  }

  const stalled = setTimeout(() => {
    document.getElementById("bar-title").textContent = "The map did not load here.";
  }, 20000);
  map.on("load", async () => {
    clearTimeout(stalled);
    const fc = await loadData();
    if (!fc) {
      document.getElementById("bar-title").textContent = "No geometry for " + getCollectionId();
      return;
    }
    const isDensity = fc.kind === "density";
    map.addSource("overlay", { type: "geojson", data: fc });
    if (isDensity) {
      const counts = (fc.features || []).map((f) => Number(f.properties && f.properties.count) || 0);
      const maxCount = Math.max(1, ...counts);
      const lnMax = Math.log(1 + maxCount);
      map.addLayer({
        id: "overlay-heat",
        type: "heatmap",
        source: "overlay",
        paint: {
          "heatmap-weight": [
            "interpolate", ["linear"],
            ["/", ["ln", ["+", ["coalesce", ["to-number", ["get", "count"]], 0], 1]], lnMax],
            0, 0, 1, 1,
          ],
          "heatmap-intensity": 0.8,
          "heatmap-radius": 28,
          "heatmap-opacity": 0.88,
          "heatmap-color": [
            "interpolate", ["linear"], ["heatmap-density"],
            0, "rgba(29,78,216,0)",
            0.08, "rgba(29,78,216,0.35)",
            0.25, "#38bdf8",
            0.45, "#fbbf24",
            0.7, "#ea580c",
            1, "#9f1239",
          ],
        },
      });
      map.addLayer({
        id: "overlay-point",
        type: "circle",
        source: "overlay",
        paint: {
          "circle-radius": 10,
          "circle-color": "#1d4ed8",
          "circle-opacity": 0,
          "circle-stroke-width": 0,
        },
      });
      document.getElementById("heat-controls").hidden = false;
      applyHeatPaint();
      ["heat-intensity", "heat-radius", "heat-opacity", "heat-zoom"].forEach((id) => {
        document.getElementById(id).addEventListener("input", applyHeatPaint);
      });
      const n = fc.total != null ? fc.total : (fc.features || []).length;
      document.getElementById("bar-title").textContent =
        "MapLark " + getCollectionId() + " · heatmap · " + n + " features";
    } else {
      map.addLayer({
        id: "overlay-fill",
        type: "fill",
        source: "overlay",
        filter: ["in", ["geometry-type"], ["literal", ["Polygon", "MultiPolygon"]]],
        paint: { "fill-color": "#1d4ed8", "fill-opacity": 0.22 },
      });
      map.addLayer({
        id: "overlay-line",
        type: "line",
        source: "overlay",
        filter: ["in", ["geometry-type"], ["literal", ["LineString", "MultiLineString", "Polygon", "MultiPolygon"]]],
        paint: { "line-color": "#1d4ed8", "line-width": 2.5 },
      });
      map.addLayer({
        id: "overlay-point",
        type: "circle",
        source: "overlay",
        filter: ["in", ["geometry-type"], ["literal", ["Point", "MultiPoint"]]],
        paint: {
          "circle-radius": 6,
          "circle-color": "#1d4ed8",
          "circle-stroke-width": 1.5,
          "circle-stroke-color": "#fff",
        },
      });
      const n = (fc.features || []).length;
      document.getElementById("bar-title").textContent =
        "MapLark " + getCollectionId() + " · " + n + (n === 1 ? " place" : " places");
    }
    if (fc.search_origin && fc.search_origin.lng != null && fc.search_origin.lat != null) {
      const el = document.createElement("div");
      el.className = "ml-origin-marker";
      el.title = "Search origin";
      new maplibregl.Marker({ element: el })
        .setLngLat([fc.search_origin.lng, fc.search_origin.lat])
        .setPopup(new maplibregl.Popup({ maxWidth: "240px" }).setDOMContent(popupTable([
          ["label", "Search origin"],
          ["lon", fc.search_origin.lng],
          ["lat", fc.search_origin.lat],
        ])))
        .addTo(map);
      if (!isDensity) {
        document.getElementById("bar-title").textContent = "MapLark " + getCollectionId() + " · origin marked";
      }
    }
    fitTo(fc);
    map.on("click", (e) => {
      const hitLayers = isDensity
        ? ["overlay-point"]
        : ["overlay-fill", "overlay-line", "overlay-point"];
      const hit = map.queryRenderedFeatures(e.point, {
        layers: hitLayers.filter((id) => map.getLayer(id)),
      })[0];
      if (!hit) return;
      new maplibregl.Popup({ maxWidth: "360px" })
        .setLngLat(e.lngLat)
        .setDOMContent(popupContent(hit))
        .addTo(map);
    });
  });
}
