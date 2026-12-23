"use strict";

/** What a fix does to the photos' locations: from where (grey) to where (coloured), with the tracks of that time. */
class MoveMap {
  /**
   * opts: { tiles, attribution, tracks, items, color, isSelected(id), toggle(id), popupHtml(item) }
   * items are fixes of Check & fix: { asset_id, file_name, before: {lat, lon}, after: {lat, lon} }
   */
  constructor(opts) {
    this.opts = opts;
    this.el = document.createElement("div");
    this.el.className = "map movemap";
    this.shapes = new Map();  // asset id → { before, line, after }
    this.highlighted = null;
  }

  /** Draw the map; the element must be in the page. */
  draw() {
    const { opts } = this;
    this.map = L.map(this.el, {
      preferCanvas: true,
      // The page is long: the wheel zooms only after a click on the map, and one finger scrolls the page.
      scrollWheelZoom: false, dragging: !L.Browser.mobile,
    });
    this.map.on("click popupopen", () => this.map.scrollWheelZoom.enable());
    this.el.addEventListener("mouseleave", () => this.map.scrollWheelZoom.disable());
    this.show("all");  // before anything is added: Leaflet cannot style shapes on a map without a view
    L.tileLayer(opts.tiles, { maxZoom: 19, attribution: opts.attribution }).addTo(this.map);
    for (const t of opts.tracks) {
      L.polyline(t.line, { color: "#7c3aed", weight: 3, opacity: 0.55 }).bindTooltip(esc(t.name), { sticky: true }).addTo(this.map);
    }
    const moves = opts.items.map(it => ({
      it, to: [it.after.lat, it.after.lon],
      from: it.before.lat === null || it.before.lat === undefined ? null : [it.before.lat, it.before.lon],
    }));
    // Lines below the old positions, and those below the new ones.
    for (const { it, from, to } of moves) {
      this.shapes.set(it.asset_id, { line: from && L.polyline([from, to], { interactive: false }).addTo(this.map) });
    }
    for (const { it, from } of moves) this.shapes.get(it.asset_id).before = from && this.dot(it, from);
    for (const { it, to } of moves) this.shapes.get(it.asset_id).after = this.dot(it, to);
    this.refresh();
  }

  dot(it, at) {
    return L.circleMarker(at).bindTooltip(esc(it.file_name)).bindPopup(() => this.popup(it), { minWidth: 160 }).addTo(this.map);
  }

  popup(it) {
    const div = L.DomUtil.create("div", "movemap-popup");
    div.innerHTML = `<img src="/thumb/${esc(it.asset_id)}" alt=""><strong>${esc(it.file_name)}</strong>${this.opts.popupHtml(it)}
      <button type="button"></button>`;
    const btn = div.querySelector("button");
    const label = () => { btn.textContent = this.opts.isSelected(it.asset_id) ? "Leave this photo out" : "Include this photo"; };
    label();
    btn.addEventListener("click", () => { this.opts.toggle(it.asset_id); label(); });
    return div;
  }

  /** Zoom to "all" positions and tracks, or only to the "new" positions. */
  show(what) {
    const points = this.opts.items.map(it => [it.after.lat, it.after.lon]);
    if (what === "all") {
      this.opts.items.forEach(it => { if (it.before.lat !== null && it.before.lat !== undefined) points.push([it.before.lat, it.before.lon]); });
    }
    this.map.fitBounds(L.latLngBounds(points), { padding: [30, 30], maxZoom: 16, animate: false });
  }

  /** Photos that are left out fade; the one the mouse is on stands out. */
  refresh() {
    if (!this.map) return;
    for (const [id, s] of this.shapes) {
      const on = this.opts.isSelected(id), strong = id === this.highlighted;
      const opacity = strong ? 1 : on ? 0.9 : 0.2;
      const ring = { color: "#fff", weight: strong ? 3 : 1.5, opacity, fillOpacity: opacity, radius: strong ? 10 : 6 };
      if (s.line) s.line.setStyle({ color: strong ? this.opts.color : "#666", weight: strong ? 4 : 1.5, opacity: strong ? 1 : on ? 0.55 : 0.12, dashArray: strong ? null : "4 5" });
      if (s.before) s.before.setStyle({ ...ring, radius: strong ? 8 : 4, fillColor: "#777" });
      s.after.setStyle({ ...ring, fillColor: this.opts.color });
      if (strong) [s.line, s.before, s.after].forEach(x => x && x.bringToFront());
    }
  }

  highlight(id) {
    if (id === this.highlighted) return;
    const last = this.shapes.get(this.highlighted);
    if (last?.before) { last.before.bringToBack(); last.line.bringToBack(); }  // off the new positions again
    this.highlighted = id;
    this.refresh();
  }

  remove() {
    if (this.map) this.map.remove();
    this.el.remove();
  }
}
