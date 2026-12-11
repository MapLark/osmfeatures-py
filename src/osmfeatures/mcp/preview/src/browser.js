import { mountMap } from "./map.js";

// The preview URL is /preview/<collection ids>. The last path segment is the id.
const COLLECTION_ID = decodeURIComponent(
  location.pathname.replace(/\/+$/, "").split("/").pop() || ""
);
document.title = "MapLark " + COLLECTION_ID;
document.getElementById("bar-title").textContent = "MapLark " + COLLECTION_ID;

mountMap({
  getCollectionId: () => COLLECTION_ID,
  loadData: async () => {
    const res = await fetch(COLLECTION_ID + ".geojson");
    return res.ok ? res.json() : null;
  },
});
