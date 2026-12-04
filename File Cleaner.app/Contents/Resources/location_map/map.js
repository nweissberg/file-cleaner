const map = L.map("map", { attributionControl: false });
const tiles = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 19,
  keepBuffer: 0
}).addTo(map);
const attribution = L.control.attribution({ prefix: false }).addTo(map);
attribution.addAttribution('© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap contributors</a>');
const notice = document.getElementById("notice");
tiles.on("loading", () => { notice.hidden = true; });
tiles.on("tileerror", () => { notice.hidden = false; });

// A successful document load does not imply Chromium has rendered a map tile.
tiles.on("load", () => {
  const visible = [...tiles.getContainer().querySelectorAll("img")].some(img => img.naturalWidth > 0);
  console.info(visible ? "FC_PIN_MAP_VISIBLE" : "FC_PIN_MAP_UNAVAILABLE");
});
new ResizeObserver(() => map.invalidateSize()).observe(map.getContainer());

let marker;
window.showPin = (lat, lng) => {
  const point = L.latLng(lat, lng);
  if (!marker) {
    map.setView(point, 16);
    marker = L.circleMarker(point, {
      radius: 8, color: "#fff", weight: 3, fillColor: "#007f67", fillOpacity: 1
    }).addTo(map);
  } else if (!marker.getLatLng().equals(point, 0)) {
    marker.setLatLng(point);
    map.panTo(point, { animate: false });
  }
};
