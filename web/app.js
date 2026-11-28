"use strict";

// Basemap. Any MapLibre style URL works here (MapTiler, a self-hosted PMTiles style, ...).
const STYLE_URL = "https://tiles.openfreemap.org/styles/liberty";
const GLYPH_FONT = ["Noto Sans Bold"];          // must exist in the style's glyph set
const DEFAULT_VIEW = { center: [-2.5, 54.3], zoom: 5.4 };
const PAGE = 50;
const LEVEL_NAMES = ["Postcode area", "Postcode district", "Postcode sector", "Postcode"];
const FACETS = [
  { key: "size", param: "size", short: "s", title: "Company size" },
  { key: "type", param: "type", short: "t", title: "Legal type" },
  { key: "sic", param: "sic", short: "ind", title: "Industry (first SIC code)", collapsed: true, tree: true },
];
const EMPTY = { type: "FeatureCollection", features: [] };
const BLANK_STYLE = { version: 8, sources: {}, layers: [{ id: "bg", type: "background", paint: { "background-color": "#e8edf3" } }] };

const $ = (sel, el = document) => el.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const num = (n) => Number(n).toLocaleString("en-GB");
const compact = (n) => n < 1000 ? String(n) : n < 10000 ? (n / 1000).toFixed(1) + "k"
  : n < 1e6 ? Math.round(n / 1000) + "k" : (n / 1e6).toFixed(1) + "M";
const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };

const state = {
  colourBy: "size",
  sel: { size: new Set(), type: new Set(), sic: new Set() },
  active: false,
  hideCrowded: false,
};
let legend = null;      // { size: [...], type: [...], sic: [...] }; sic is the sections, used to colour pins
let industry = null;    // the section > division > code tree for the Industry layer (see indexIndustry)
const nodeIds = new Map();   // tree checkbox "s:J" / "d:62" / "c:62012" / "n:0" -> the SIC codes under it
let levelStarts = [7, 10, 13.5];
let map = null;
let pointsAbort = null;
let place = null;       // { code, offset, total, loading } for the open postcode
let popup = null;
let styleReady = false;
let basemapDown = false;
let handlersBound = false;

async function getJSON(url, opts) {
  const r = await fetch(url, opts);
  if (!r.ok) {
    let detail = r.statusText;
    try { detail = (await r.json()).detail || detail; } catch { /* not JSON */ }
    throw new Error(detail);
  }
  return r.json();
}

// ------------------------------------------------------------------ URL hash state
function readHash() {
  const p = new URLSearchParams(location.hash.slice(1));
  const out = { raw: {} };   // raw[facet] is the facet's value as written in the hash ("none", "0,2", "J,62,62012")
  const ll = (p.get("ll") || "").split(",").map(Number);
  if (ll.length === 2 && ll.every(Number.isFinite)) out.center = [ll[1], ll[0]];
  if (p.has("z") && Number.isFinite(Number(p.get("z")))) out.zoom = Number(p.get("z"));
  if (["size", "type", "sic"].includes(p.get("by"))) out.by = p.get("by");
  for (const f of FACETS) if (p.has(f.short)) out.raw[f.key] = p.get(f.short);
  out.active = p.get("a") === "1";
  out.hide = p.get("h") === "1";
  return out;
}

function writeHash() {
  if (!map) return;
  const c = map.getCenter();
  const p = new URLSearchParams({ ll: `${c.lat.toFixed(4)},${c.lng.toFixed(4)}`, z: map.getZoom().toFixed(2), by: state.colourBy });
  for (const f of FACETS) {
    const v = facetValue(f);
    if (v !== null) p.set(f.short, v);
  }
  if (state.active) p.set("a", "1");
  if (state.hideCrowded) p.set("h", "1");
  history.replaceState(null, "", "#" + p.toString());
}

// ----------------------------------------------------------------- industry selection
// The Industry layer is a tree: section (J) > division (62) > code (62012). state.sel.sic holds the codes
// that are switched on (0 stands for "no usable industry"), so every node's state is just "how many of my
// codes are selected". On the wire and in the URL a selection is the fewest tokens that say the same thing:
// a section letter, a two-digit division, a five-digit code, or "_" for no industry.
const code5 = (id) => String(id).padStart(5, "0");

function indexIndustry(tree) {
  nodeIds.clear();
  for (const s of tree.sections) {
    for (const d of s.divisions) {
      d.ids = d.codes.map((c) => c.id);
      nodeIds.set("d:" + d.code, d.ids);
      for (const c of d.codes) nodeIds.set("c:" + c.id, [c.id]);
    }
    s.ids = s.divisions.flatMap((d) => d.ids);
    nodeIds.set("s:" + s.key, s.ids);
  }
  nodeIds.set("n:0", [0]);
  tree.all = [0, ...tree.sections.flatMap((s) => s.ids)];
  return tree;
}

function sicTokens(sel) {
  const out = [];
  for (const s of industry.sections) {
    const picked = s.ids.filter((id) => sel.has(id)).length;
    if (picked === s.ids.length) { out.push(s.key); continue; }
    if (!picked) continue;
    for (const d of s.divisions) {
      const n = d.ids.filter((id) => sel.has(id)).length;
      if (n === d.ids.length) out.push(d.code);
      else for (const id of d.ids) if (sel.has(id)) out.push(code5(id));
    }
  }
  if (sel.has(0)) out.push("_");
  return out.join(",");
}

function sicFromTokens(raw) {
  const sel = new Set();
  const known = new Set(industry.all);
  for (const t of raw.split(",")) {
    if (t === "_") sel.add(0);
    else if (/^[A-Z]$/.test(t)) nodeIds.get("s:" + t)?.forEach((id) => sel.add(id));
    else if (/^\d\d$/.test(t)) nodeIds.get("d:" + t)?.forEach((id) => sel.add(id));
    else if (/^\d{5}$/.test(t) && known.has(Number(t))) sel.add(Number(t));
  }
  return sel;
}

const facetTotal = (f) => f.tree ? industry.all.length : legend[f.key].length;
const facetIds = (f) => f.tree ? industry.all : legend[f.key].map((x) => x.id);

// A facet's value for the URL hash and the API, or null when every option is on (no restriction).
function facetValue(f) {
  const s = state.sel[f.key];
  if (s.size >= facetTotal(f)) return null;
  if (!s.size) return "none";
  return f.tree ? sicTokens(s) : [...s].sort((a, b) => a - b).join(",");
}

// What the URL hash says a facet's selection is; a missing value means everything is on.
function decodeSel(f, raw) {
  if (raw === undefined) return new Set(facetIds(f));
  if (raw === "none") return new Set();
  if (f.tree) return sicFromTokens(raw);
  const all = facetIds(f);
  return new Set(raw.split(",").map(Number).filter((i) => all.includes(i)));
}

function industryHtml() {
  const cnt = (n) => `<span class="cnt">${compact(n)}</span>`;
  const leaf = (c) => `<label class="opt leaf" title="${code5(c.id)} · ${esc(c.label)} (${num(c.n)} on the map)">
      <input type="checkbox" data-node="c:${c.id}"><span class="lbl"><span class="code">${code5(c.id)}</span> ${esc(c.label)}</span>${cnt(c.n)}</label>`;
  const division = (d) => `<details class="node">
      <summary><label class="opt" title="Division ${d.code} · ${esc(d.label)} (${num(d.n)} on the map)">
        <input type="checkbox" data-node="d:${d.code}"><span class="lbl"><span class="code">${d.code}</span> ${esc(d.label)}</span>${cnt(d.n)}</label></summary>
      <div class="kids">${d.codes.map(leaf).join("")}</div></details>`;
  const section = (s) => `<details class="node top">
      <summary><label class="opt" title="Section ${s.key} · ${esc(s.label)} (${num(s.n)} on the map)">
        <input type="checkbox" data-node="s:${s.key}"><span class="sw" style="--c:${s.colour}"></span>
        <span class="lbl">${s.key} · ${esc(s.label)}</span>${cnt(s.n)}</label></summary>
      <div class="kids">${s.divisions.map(division).join("")}</div></details>`;
  const none = industry.none;
  return `<div class="tree">${industry.sections.map(section).join("")}
    <label class="opt none" title="Dormant (99999), 'None Supplied' or an old 4-digit SIC 2003 code">
      <input type="checkbox" data-node="n:0"><span class="sw" style="--c:${none.colour}"></span><span class="lbl">${esc(none.label)}</span></label></div>`;
}

// Tick, untick or half-tick (indeterminate) every tree checkbox to match state.sel.sic.
function syncIndustry(wrap) {
  const sel = state.sel.sic;
  wrap.querySelectorAll("input[data-node]").forEach((cb) => {
    const ids = nodeIds.get(cb.dataset.node);
    const n = ids.reduce((k, id) => k + (sel.has(id) ? 1 : 0), 0);
    cb.checked = n === ids.length;
    cb.indeterminate = n > 0 && n < ids.length;
  });
}

// ---------------------------------------------------------------------- filters UI
function buildFilters() {
  const host = $("#facet-groups");
  host.innerHTML = "";
  for (const f of FACETS) {
    const items = f.tree ? [] : legend[f.key];
    const wrap = document.createElement(f.collapsed ? "details" : "div");
    wrap.className = "group";
    wrap.dataset.facet = f.key;
    if (f.collapsed && state.sel[f.key].size < facetTotal(f)) wrap.open = true;
    const head = `<div class="head"><h2>${esc(f.title)}</h2>
        <span class="links"><button type="button" data-all="1">All</button><button type="button" data-all="0">None</button></span></div>`;
    if (f.tree) {
      wrap.innerHTML = `<summary>${head}</summary>` + industryHtml();
      syncIndustry(wrap);
      // Open the branches that hold a partial selection, so a shared link shows where the filter sits.
      wrap.querySelectorAll("details.node").forEach((d) => { d.open = d.querySelector("input[data-node]").indeterminate; });
      wrap.addEventListener("change", (e) => {
        const cb = e.target.closest("input[data-node]");
        if (!cb) return;
        for (const id of nodeIds.get(cb.dataset.node)) cb.checked ? state.sel.sic.add(id) : state.sel.sic.delete(id);
        syncIndustry(wrap);
        filtersChanged();
      });
      wrap.addEventListener("click", (e) => {
        const b = e.target.closest("button[data-all]");
        if (!b) return;
        e.preventDefault();
        state.sel.sic = new Set(b.dataset.all === "1" ? industry.all : []);
        syncIndustry(wrap);
        filtersChanged();
      });
      host.append(wrap);
      continue;
    }
    wrap.innerHTML = (f.collapsed ? `<summary>${head}</summary>` : head) + items.map((it) => `
      <label class="opt" title="${esc(it.hint)}">
        <input type="checkbox" value="${it.id}" ${state.sel[f.key].has(it.id) ? "checked" : ""}>
        <span class="sw" style="--c:${it.colour}"></span><span class="lbl">${esc(it.label)}</span>
      </label>`).join("");
    wrap.addEventListener("change", (e) => {
      if (e.target.type !== "checkbox") return;
      const id = Number(e.target.value);
      e.target.checked ? state.sel[f.key].add(id) : state.sel[f.key].delete(id);
      filtersChanged();
    });
    wrap.addEventListener("click", (e) => {
      const b = e.target.closest("button[data-all]");
      if (!b) return;
      e.preventDefault();
      state.sel[f.key] = new Set(b.dataset.all === "1" ? items.map((i) => i.id) : []);
      wrap.querySelectorAll("input[type=checkbox]").forEach((cb) => { cb.checked = state.sel[f.key].has(Number(cb.value)); });
      filtersChanged();
    });
    host.append(wrap);
  }
  markColourBy();
}

function markColourBy() {
  document.querySelectorAll(".group[data-facet]").forEach((g) => g.classList.toggle("by", g.dataset.facet === state.colourBy));
  document.querySelector(`input[name=by][value=${state.colourBy}]`).checked = true;
}

function facetParams(p, { includeStatus = true } = {}) {
  for (const f of FACETS) {
    const v = facetValue(f);
    if (v !== null) p.set(f.param, v);
  }
  if (includeStatus && state.active) p.set("active", "true");
  return p;
}

function filtersChanged() {
  writeHash();
  refresh();
  if (place) loadPlace(place.code, 0);   // re-list the open postcode under the new layers
}

// -------------------------------------------------------------------------- map
function createMap(hash) {
  map = new maplibregl.Map({
    container: "map",
    style: STYLE_URL,
    center: hash.center || DEFAULT_VIEW.center,
    zoom: hash.zoom ?? DEFAULT_VIEW.zoom,
    minZoom: 4, maxZoom: 19,
    attributionControl: { compact: true },
  });
  map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
  popup = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 12 });

  // "style.load" rather than "load": add our layers as soon as the style is parsed, not after every
  // basemap tile has downloaded, so pins appear even while the basemap is slow.
  map.on("style.load", () => {
    styleReady = true;
    if (map.getSource("places")) return;
    map.addSource("places", { type: "geojson", data: EMPTY });
    map.addSource("hl", { type: "geojson", data: EMPTY });
    map.addLayer({
      id: "places", type: "circle", source: "places",
      layout: { "circle-sort-key": ["-", ["get", "n"]] },   // small bubbles on top
      paint: {
        "circle-color": ["get", "colour"],
        "circle-opacity": 0.82,
        "circle-stroke-color": "#ffffff",
        "circle-stroke-width": 1.5,
        // radius grows with ln(count): 1 -> 5px, 100 -> 13px, 10k -> 27px, 1M -> 46px
        "circle-radius": ["interpolate", ["linear"], ["ln", ["+", ["get", "n"], 1]],
          0.69, 5, 2.4, 8, 4.6, 13, 6.9, 19, 9.2, 27, 11.5, 36, 14, 46],
      },
    });
    if (map.getStyle().glyphs) {   // count labels need the style's font server
      map.addLayer({
        id: "places-n", type: "symbol", source: "places",
        filter: ["any", ["<", ["get", "level"], 3], [">=", ["get", "n"], 2]],
        layout: { "text-field": ["get", "label"], "text-font": GLYPH_FONT, "text-size": 11,
                  "text-allow-overlap": true, "text-ignore-placement": true },
        paint: { "text-color": "#ffffff", "text-halo-color": "rgba(15,23,42,.55)", "text-halo-width": 1 },
      });
    }
    map.addLayer({
      id: "hl", type: "circle", source: "hl",
      paint: { "circle-radius": 18, "circle-color": "rgba(0,0,0,0)", "circle-stroke-color": "#0f172a", "circle-stroke-width": 3 },
    });

    if (!handlersBound) {   // layer handlers survive a style swap, so bind them once
      handlersBound = true;
      map.on("mousemove", "places", onHover);
      map.on("mouseleave", "places", () => { map.getCanvas().style.cursor = ""; popup.remove(); });
      map.on("click", "places", onPlaceClick);
    }
    refresh();
  });
  map.on("moveend", debounce(() => { writeHash(); refresh(); }, 150));
  map.on("error", (e) => console.warn("map error:", e.error?.message || e));

  // If the basemap style never arrives (offline, blocked), fall back to a plain background so the data still works.
  setTimeout(() => {
    if (styleReady) return;
    console.warn("basemap style did not load; showing a plain background");
    basemapDown = true;
    map.setStyle(BLANK_STYLE);
  }, 15000);
}

function onHover(e) {
  const f = e.features?.[0];
  if (!f) return;
  map.getCanvas().style.cursor = "pointer";
  const p = f.properties;
  popup.setLngLat(f.geometry.coordinates)
    .setHTML(`<b>${esc(p.code)}</b><br>${num(p.n)} ${p.n === 1 ? "company" : "companies"}<br>
              <span class="sub">${LEVEL_NAMES[p.level]}${p.level < 3 ? " · click to zoom in" : ""}</span>`)
    .addTo(map);
}

function onPlaceClick(e) {
  const f = e.features?.[0];
  if (!f) return;
  const p = f.properties, c = f.geometry.coordinates;
  popup.remove();
  if (p.level < 3) {
    map.easeTo({ center: c, zoom: levelStarts[p.level] + 0.3, duration: 600 });
  } else {
    setHighlight(c);
    map.easeTo({ center: c, padding: panelPadding(), duration: 500 });
    openPlace(p.code, c);
  }
}

// Keep the map centre in the part of the map the details panel does not cover.
const NO_PADDING = { top: 0, right: 0, bottom: 0, left: 0 };
function panelPadding() {
  const el = $("#map");
  return matchMedia("(max-width: 800px)").matches
    ? { ...NO_PADDING, bottom: Math.round(el.clientHeight * 0.58) }
    : { ...NO_PADDING, right: Math.min(390, Math.max(0, el.clientWidth - 40)) };
}

function setHighlight(lngLat) {
  map?.getSource("hl")?.setData(lngLat
    ? { type: "FeatureCollection", features: [{ type: "Feature", geometry: { type: "Point", coordinates: lngLat }, properties: {} }] }
    : EMPTY);
}

function setStatus(text, warn = false) {
  const el = $("#status");
  el.textContent = text;
  el.classList.toggle("warn", warn);
}

async function refresh() {
  if (!map || !legend || !map.getSource("places")) return;
  if (FACETS.some((f) => state.sel[f.key].size === 0)) {
    map.getSource("places").setData(EMPTY);
    setStatus("Nothing selected: switch a layer on to see companies");
    return;
  }
  const b = map.getBounds();
  const p = facetParams(new URLSearchParams({
    bbox: [b.getWest(), b.getSouth(), b.getEast(), b.getNorth()].map((v) => v.toFixed(4)).join(","),
    zoom: map.getZoom().toFixed(2),
    colour: state.colourBy,
  }));
  if (state.hideCrowded) p.set("hide_crowded", "true");

  pointsAbort?.abort();
  pointsAbort = new AbortController();
  setStatus("Loading…");
  try {
    const gj = await getJSON("/api/map/points?" + p, { signal: pointsAbort.signal });
    const colours = legend[state.colourBy].map((x) => x.colour);
    for (const f of gj.features) {
      f.properties.colour = colours[f.properties.dom] || "#64748b";
      f.properties.label = compact(f.properties.n);
    }
    map.getSource("places").setData(gj);
    if (gj.truncated) {
      setStatus(`Zoom in: showing only the busiest ${num(gj.features.length)} places in view`, true);
    } else {
      setStatus(`${num(gj.features.length)} ${LEVEL_NAMES[gj.level].toLowerCase()}s · ${num(gj.total)} companies in view`
        + (basemapDown ? " · basemap unavailable" : ""), basemapDown);
    }
  } catch (err) {
    if (err.name === "AbortError") return;
    setStatus("Could not load companies: " + err.message, true);
  }
}

// ------------------------------------------------------------------- detail panel
// Google searches for a company. The name goes in quotes with the legal suffix dropped, since
// sites say "Acme Ltd" or just "Acme".
const DIVE_DEFAULT = "careers";
const DIVE_KEY = "chmap.dive";
const searchUrl = (q) => "https://www.google.com/search?q=" + encodeURIComponent(q);
const shortName = (name) => String(name || "").replace(/\s+(LIMITED|LTD\.?)\s*$/i, "").trim() || String(name || "");

// Website check: name plus postcode, which Google treats as a soft hint.
const googleUrl = (name, postcode) => searchUrl(`"${shortName(name)}"${postcode ? " " + postcode : ""}`);

// Companies House record, and Google Maps links built with the keyless Maps URLs scheme. The maps
// search shows the business listing (website, photos, Street View) when Google has one for the
// name and postcode. Street View opens at the postcode centroid, which is near the address, not on it.
const chUrl = (number) => "https://find-and-update.company-information.service.gov.uk/company/" + encodeURIComponent(number);
const mapsUrl = (name, postcode) =>
  "https://www.google.com/maps/search/?api=1&query=" + encodeURIComponent(`${shortName(name)}${postcode ? ", " + postcode : ""}`);
const streetViewUrl = (lat, lng) =>
  lat == null || lng == null ? "" : `https://www.google.com/maps/@?api=1&map_action=pano&viewpoint=${lat},${lng}`;
const extLink = (href, label, title, cls = "") => href
  ? `<a ${cls ? `class="${cls}" ` : ""}href="${esc(href)}" target="_blank" rel="noopener noreferrer" title="${esc(title)}">${label}&nbsp;&nearr;</a>` : "";

// Deep dive: name plus a term the user can change (default "careers"). No postcode: the registered
// office is often an accountant's, and the term is what narrows the results.
const diveTerm = () => ($("#dive-term")?.value || "").trim() || DIVE_DEFAULT;
const diveUrl = (name) => searchUrl(`"${shortName(name)}" ${diveTerm()}`);

function refreshDiveLinks() {
  const term = diveTerm();
  document.querySelectorAll("#detail a[data-dive]").forEach((a) => {
    a.href = diveUrl(a.dataset.name);
    a.setAttribute("aria-label", `Search Google for ${a.dataset.name} ${term}`);
    a.querySelector(".dive-label").textContent = term;
  });
}

function initDive() {
  const input = $("#dive-term");
  try { input.value = localStorage.getItem(DIVE_KEY) || DIVE_DEFAULT; } catch { /* storage blocked */ }
  input.addEventListener("focus", () => input.select());
  input.addEventListener("input", () => {
    try { localStorage.setItem(DIVE_KEY, input.value.trim()); } catch { /* storage blocked */ }
    refreshDiveLinks();
  });
}

// Markup for a deep-dive link; `body` is the link text (it must contain a .dive-label span).
const diveLink = (name, cls, body) => `<a class="${cls}" data-dive data-name="${esc(name)}" href="${esc(diveUrl(name))}"
  target="_blank" rel="noopener noreferrer" title="Search Google for this company plus your deep-dive term (opens a new tab)"
  aria-label="Search Google for ${esc(name)} ${esc(diveTerm())}">${body}</a>`;

// Websites, best-effort and loaded after the list so they never delay it. The server matches company
// names against open data in tiers (webfind.py): the local OpenStreetMap and Overture databases answer
// at once, then the live OpenStreetMap service is asked about the companies still unmatched.
// "likely" means the names only partly agree, so the link carries a "?".
const SITE_SOURCE = { osm: "OpenStreetMap", overture: "Overture Maps", overpass: "OpenStreetMap (live)" };
let websiteSources = {};   // which website sources the server has, from /api/map/legend
const siteHost = (url) => { try { return new URL(url).hostname.replace(/^www\./, ""); } catch { return url; } };
const siteLink = (w) => `<a class="site${w.match === "likely" ? " maybe" : ""}" href="${esc(w.url)}" target="_blank" rel="noopener noreferrer"
  title="${w.match === "exact" ? "Website" : "Possible website, check it is the right business"} from ${esc(SITE_SOURCE[w.source] || "open data")} (matched &ldquo;${esc(w.matched)}&rdquo;)">${
    esc(siteHost(w.url))}${w.match === "likely" ? "?" : ""}&nbsp;&nearr;</a>`;

async function fetchWebsites(code, numbers, tier) {
  try {
    return await getJSON(`/api/map/place/${encodeURIComponent(code)}/websites?tier=${tier}&numbers=${numbers.map(encodeURIComponent).join(",")}`);
  } catch (err) { return { status: "unavailable", tier, reason: err.message, results: {}, sources: [] }; }
}

// Local tier first, then live for whatever is still unmatched. onResults(results) gets each batch of
// hits; onStatus({ local, live }) says how it went, with live null (not needed) or "pending".
async function lookupWebsites(code, numbers, { isCurrent, onResults, onStatus }) {
  const local = await fetchWebsites(code, numbers, "local");
  if (!isCurrent()) return;
  onResults(local.results);
  const missing = numbers.filter((n) => !local.results[n]);
  if (!missing.length || !websiteSources.live || local.status === "no_location") return onStatus({ local, live: null });
  onStatus({ local, live: "pending" });
  const live = await fetchWebsites(code, missing, "live");
  if (!isCurrent()) return;
  onResults(live.results);
  onStatus({ local, live });
}

function addWebsites(code, numbers) {
  const rows = () => document.querySelectorAll("#place-list .co-row").length;
  return lookupWebsites(code, numbers, {
    isCurrent: () => place && place.code === code,   // false once the user moves on
    onResults: (results) => {
      for (const [number, hit] of Object.entries(results)) {
        const links = document.querySelector(`#place-list .co-row[data-number="${CSS.escape(number)}"] .co-links`);
        if (links && !links.querySelector(".site")) links.insertAdjacentHTML("afterbegin", siteLink(hit));
      }
    },
    onStatus: ({ local, live }) => {
      const note = $("#web-note");
      if (!note) return;
      const found = document.querySelectorAll("#place-list .site").length;
      let text = local.status === "no_location" ? "" : `Websites found: ${found} of ${rows()} listed.`;
      if (local.status === "unavailable") text += ` Local website data unavailable (${local.reason}).`;
      else if (local.status === "ok" && !local.sources.length) text += " No local website data is built yet (see the README).";
      if (live === "pending") text += " Checking OpenStreetMap live for the rest…";
      else if (live?.status === "unavailable") text += ` Live OpenStreetMap lookup unavailable (${live.reason || "no reason given"}).`;
      note.textContent = text ? `${text} A missing link does not mean the company has no website.` : "";
    },
  });
}

function showPanel(view) {
  $("#detail").hidden = false;
  $("#place-view").hidden = view !== "place";
  $("#company-view").hidden = view !== "company";
}

function closePanel() {
  $("#detail").hidden = true;
  setHighlight(null);
  map.easeTo({ padding: NO_PADDING, duration: 300 });
  place = null;
}

async function openPlace(code, lngLat) {
  place = { code, lngLat, offset: 0, total: 0 };
  showPanel("place");
  $("#place-view").innerHTML = `<h3>${esc(code)}</h3><p class="sub">Loading…</p>`;
  await loadPlace(code, 0);
}

async function loadPlace(code, offset) {
  const p = facetParams(new URLSearchParams({ limit: PAGE, offset }));
  let r;
  try {
    r = await getJSON(`/api/map/place/${encodeURIComponent(code)}/companies?` + p);
  } catch (err) {
    $("#place-view").innerHTML = `<h3>${esc(code)}</h3><p class="sub">${esc(err.message)}</p>`;
    return;
  }
  if (!place || place.code !== code) return;   // user moved on
  place.offset = offset + r.companies.length;
  place.total = r.total;
  const view = $("#place-view");
  if (offset === 0) {
    const filtered = r.place_total != null && r.total !== r.place_total;
    view.innerHTML = `<h3>${esc(r.postcode)}</h3>
      <p class="sub">${num(r.total)} ${r.total === 1 ? "company matches" : "companies match"} your layers${
        filtered ? ` (${num(r.place_total)} registered here)` : ""}</p>
      <p class="sub" id="web-note">Looking for websites…</p><div id="place-list"></div><div id="place-more"></div>`;
  }
  const colours = legend.size.map((x) => x.colour);
  const sv = streetViewUrl(r.lat, r.lng);   // one location for the whole postcode
  $("#place-list").insertAdjacentHTML("beforeend", r.companies.map((c) => `
    <div class="co-row" data-number="${esc(c.number)}">
      <div class="co-main">
        <button type="button" class="co" data-number="${esc(c.number)}">
          <div class="name">${esc(c.name)}</div>
          <div class="sub"><span class="chip" style="--c:${colours[c.size_id]}">${esc(c.size)}</span>
            ${esc(c.status)} · ${esc(c.number)}${c.industry && c.industry !== "None Supplied" ? "<br>" + esc(c.industry) : ""}</div>
        </button>
        <div class="co-links">
          ${extLink(chUrl(c.number), "Companies House", "Companies House record (opens a new tab)")}
          ${extLink(mapsUrl(c.name, r.postcode), "Maps", "Google Maps listing for this name and postcode (opens a new tab)")}
          ${extLink(sv, "Street View", "Street View near this postcode (opens a new tab)")}
        </div>
      </div>
      <div class="web-col">
        <a class="web" href="${esc(googleUrl(c.name, r.postcode))}" target="_blank" rel="noopener noreferrer"
           title="Search Google for this company (opens a new tab)" aria-label="Search Google for ${esc(c.name)}">Google&nbsp;&nearr;</a>
        ${diveLink(c.name, "web dive", `<span class="dive-label">${esc(diveTerm())}</span>&nbsp;&nearr;`)}
      </div>
    </div>`).join(""));
  $("#place-more").innerHTML = place.offset < r.total
    ? `<button type="button" class="icon-btn more">Show more (${num(r.total - place.offset)} left)</button>` : "";
  if (r.companies.length) addWebsites(code, r.companies.map((c) => c.number));
}

async function openCompany(number, { backTo = null, fly = false } = {}) {
  showPanel("company");
  const view = $("#company-view");
  view.innerHTML = `<p class="sub">Loading…</p>`;
  let c;
  try {
    c = await getJSON(`/api/company/${encodeURIComponent(number)}`);
  } catch (err) {
    view.innerHTML = `<p class="sub">${esc(err.message)}</p>`;
    return;
  }
  const loc = c.location ? [c.location[1], c.location[0]] : null;
  if (loc) setHighlight(loc);
  if (loc && fly) map.flyTo({ center: loc, zoom: Math.max(map.getZoom(), 16), padding: panelPadding(), duration: 900 });

  const status = c.status || "";
  const cls = status.startsWith("Active") ? "ok" : /dissol|liquid|strike|receiv|administr/i.test(status) ? "bad" : "";
  const addr = [c.address1, c.address2, c.post_town, c.county, c.postcode].filter(Boolean).map(esc).join("<br>");
  const row = (k, v) => v ? `<dt>${k}</dt><dd>${v}</dd>` : "";
  view.innerHTML = `
    ${backTo ? `<button type="button" class="back" data-back="${esc(backTo)}">&larr; ${esc(backTo)}</button>` : ""}
    <h3>${esc(c.name)}</h3>
    <div class="sub">Company ${esc(c.number)} · <span class="badge ${cls}">${esc(status)}</span></div>
    <dl>
      ${row("Type", esc(c.category))}
      ${row("Size", `${esc(c.size)}<div class="sub">Accounts: ${esc(c.accounts_category || "none")}</div>`)}
      ${row("Incorporated", esc(c.incorporated))}
      ${row("Dissolved", esc(c.dissolved))}
      ${row("Origin", c.country_of_origin && c.country_of_origin !== "United Kingdom" ? esc(c.country_of_origin) : "")}
      ${row("Industry", c.sic?.length ? `<ul>${c.sic.map((s) => `<li>${esc(s.code)}${s.description ? " &ndash; " + esc(s.description) : ""}</li>`).join("")}</ul>` : "")}
      ${row("Registered office", addr)}
      ${loc ? `<dt>Website</dt><dd id="osm-web"><span class="sub">Looking…</span></dd>` : ""}
      ${row("Previous names", c.previous_names?.length ? `<ul>${c.previous_names.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>` : "")}
    </dl>
    <div class="actions">
      <a href="${esc(googleUrl(c.name, c.postcode))}" target="_blank" rel="noopener noreferrer">Search Google &nearr;</a>
      ${diveLink(c.name, "secondary", `Search &ldquo;<span class="dive-label">${esc(diveTerm())}</span>&rdquo; &nearr;`)}
      ${extLink(chUrl(c.number), "Companies House", "Companies House record (opens a new tab)", "secondary")}
      ${extLink(mapsUrl(c.name, c.postcode), "Google Maps", "Google Maps listing for this name and postcode (opens a new tab)", "secondary")}
      ${extLink(streetViewUrl(c.location?.[0], c.location?.[1]), "Street View", "Street View near this postcode (opens a new tab)", "secondary")}
      ${loc ? `<button type="button" class="secondary" data-fly="${loc[0]},${loc[1]}">Zoom to location</button>` : ""}
    </div>`;

  const slot = $("#osm-web");
  if (slot) {
    let hit = null;
    await lookupWebsites(c.postcode, [c.number], {
      isCurrent: () => slot.isConnected,   // false once another company or postcode is opened
      onResults: (results) => { hit = results[c.number] || hit; },
      onStatus: ({ live }) => {
        const miss = live === "pending" ? "Not in the local data. Checking OpenStreetMap live…"
          : live?.status === "unavailable" ? `Not found locally, and the live OpenStreetMap lookup is unavailable (${live.reason || "no reason given"}).`
          : "Not found in OpenStreetMap or Overture. That does not mean there is no website.";
        slot.innerHTML = hit
          ? `${siteLink(hit)}<div class="sub">From ${esc(SITE_SOURCE[hit.source] || "open data")}${hit.match === "likely" ? ", name only partly matches" : ""}</div>`
          : `<span class="sub">${esc(miss)}</span>`;
      },
    });
  }
}

// ---------------------------------------------------------------------------- search
function initSearch() {
  const input = $("#search"), list = $("#search-results");
  let abort = null, results = [], active = -1;

  const close = () => { list.hidden = true; active = -1; };
  const choose = (i) => {
    const r = results[i];
    if (!r) return;
    close();
    if (r.kind === "postcode") return goToPostcode(r);
    input.value = r.name;
    if (r.lat != null) map.flyTo({ center: [r.lng, r.lat], zoom: 16, padding: panelPadding(), duration: 900 });
    openCompany(r.number);
  };
  const paint = () => {
    list.innerHTML = results.length ? results.map((r, i) => `
      <li role="option" data-i="${i}" aria-selected="${i === active}">${r.kind === "postcode" ? `
        <div><b>${esc(r.code)}</b></div>
        <div class="sub">${esc(r.level_name)} · ${num(r.n)} ${r.n === 1 ? "company" : "companies"}${r.note ? " · " + esc(r.note) : ""}</div>` : `
        <div>${esc(r.name)}</div>
        <div class="sub">${esc(r.number)} · ${esc(r.status)}${r.postcode ? " · " + esc(r.postcode) : ""}${r.lat == null ? " · not on map" : ""}</div>`}
      </li>`).join("") : `<li class="empty">No matches</li>`;
    list.hidden = false;
  };

  // A postcode result moves the map there. A whole postcode also opens its company list, as clicking its
  // pin does; an area, district or sector zooms to the level where its own bubbles start.
  function goToPostcode(r) {
    input.value = r.code;
    const c = [r.lng, r.lat];
    if (r.level === 3) {
      setHighlight(c);
      map.flyTo({ center: c, zoom: 16, padding: panelPadding(), duration: 900 });
      openPlace(r.code, c);
    } else {
      map.flyTo({ center: c, zoom: levelStarts[r.level] + 0.3, duration: 900 });
    }
  }

  const run = debounce(async () => {
    const q = input.value.trim();
    if (q.length < 2) return close();
    abort?.abort();
    abort = new AbortController();
    try {
      results = await getJSON("/api/search?q=" + encodeURIComponent(q), { signal: abort.signal });
      active = results.length ? 0 : -1;
      paint();
    } catch (err) {
      if (err.name !== "AbortError") { results = []; list.innerHTML = `<li class="empty">${esc(err.message)}</li>`; list.hidden = false; }
    }
  }, 250);

  input.addEventListener("input", run);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Escape") close();
    else if (e.key === "Enter") { e.preventDefault(); choose(Math.max(active, 0)); }
    else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      if (!results.length) return;
      e.preventDefault();
      active = (active + (e.key === "ArrowDown" ? 1 : -1) + results.length) % results.length;
      paint();
    }
  });
  list.addEventListener("mousedown", (e) => {            // mousedown: fires before the input blurs
    const li = e.target.closest("li[data-i]");
    if (li) { e.preventDefault(); choose(Number(li.dataset.i)); }
  });
  input.addEventListener("blur", () => setTimeout(close, 120));
}

// ----------------------------------------------------------------------------- init
function renderFooter(meta, sites = {}) {
  const from = [];
  if (sites.osm) from.push(`OpenStreetMap data &copy; OpenStreetMap contributors, ODbL (extract dated ${esc(sites.osm.data_date || sites.osm.built || "unknown")})`);
  if (sites.overture) from.push(`${esc(sites.overture.sources || "Overture Maps places")} &copy; Overture Maps Foundation (mostly CDLA-Permissive-2.0, some Apache-2.0 and CC0)`);
  if (sites.live) from.push("live OpenStreetMap queries through the Overpass API");
  const siteText = from.length ? `Website links come from ${from.join("; ")}.`
    : "No website database is built yet, so website links are unavailable (see the README).";
  const mapped = Number(meta.companies_mapped), total = Number(meta.companies_total);
  const lost = Number(meta.companies_no_postcode) + Number(meta.companies_no_coordinates);
  $("#foot").innerHTML = `<details>
    <summary>${num(mapped)} of ${num(total)} companies are on the map · data sources and licences</summary>
    <p>${num(lost)} companies have no usable or recognised postcode, so they cannot be placed.
    Company data: Companies House, Open Government Licence v3.0 (source file ${esc(meta.source_companies || "")}).
    Postcode locations: ONS Postcode Directory (${esc(meta.source_onspd || "")}); contains OS data &copy; Crown copyright
    and database right, Royal Mail data &copy; Royal Mail copyright and database right, source: Office for National
    Statistics, OGL v3.0. Map &copy; OpenStreetMap contributors, OpenFreeMap. ${siteText}</p></details>`;
}

function showFatal(msg) {
  const el = $("#fatal");
  el.hidden = false;
  el.innerHTML = `<div><h3>The map data isn't ready</h3><p>${esc(msg)}</p>
    <p class="sub">Build it once with <code>python build_geo.py path\\to\\ONSPD.zip</code>, then reload.</p></div>`;
}

async function init() {
  const hash = readHash();
  let res;
  try {
    res = await getJSON("/api/map/legend");
  } catch (err) {
    showFatal(err.message);
    return;
  }
  legend = res.legend;
  industry = indexIndustry(res.industry);
  levelStarts = res.levels;
  websiteSources = res.websites || {};
  renderFooter(res.meta, websiteSources);

  state.colourBy = hash.by || "size";
  state.active = hash.active;
  state.hideCrowded = hash.hide;
  for (const f of FACETS) state.sel[f.key] = decodeSel(f, hash.raw[f.key]);
  buildFilters();
  $("#f-active").checked = state.active;
  $("#f-crowded").checked = state.hideCrowded;

  document.querySelectorAll("input[name=by]").forEach((r) => r.addEventListener("change", () => {
    state.colourBy = r.value;
    markColourBy();
    filtersChanged();
  }));
  $("#f-active").addEventListener("change", (e) => { state.active = e.target.checked; filtersChanged(); });
  $("#f-crowded").addEventListener("change", (e) => { state.hideCrowded = e.target.checked; filtersChanged(); });

  $("#detail-close").addEventListener("click", closePanel);
  initDive();
  $("#place-view").addEventListener("click", (e) => {
    const co = e.target.closest(".co");
    if (co) return openCompany(co.dataset.number, { backTo: place?.code });
    if (e.target.closest(".more") && place) loadPlace(place.code, place.offset);
  });
  $("#company-view").addEventListener("click", (e) => {
    const back = e.target.closest("[data-back]");
    if (back) {
      showPanel("place");
      if (place?.lngLat) setHighlight(place.lngLat);
      return;
    }
    const fly = e.target.closest("[data-fly]");
    if (fly) {
      const [lng, lat] = fly.dataset.fly.split(",").map(Number);
      map.flyTo({ center: [lng, lat], zoom: Math.max(map.getZoom(), 16), padding: panelPadding(), duration: 800 });
    }
  });
  $("#layers-toggle").addEventListener("click", () => {
    const open = document.body.classList.toggle("filters-open");
    $("#layers-toggle").setAttribute("aria-expanded", String(open));
  });
  $("#map").addEventListener("pointerdown", () => {
    document.body.classList.remove("filters-open");
    $("#layers-toggle").setAttribute("aria-expanded", "false");
  });

  initSearch();
  createMap(hash);
}

init();
