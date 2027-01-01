/* MeteoSwiss Radar Card
 * Precipitation radar animation on a swisstopo basemap, data from the
 * MeteoSwiss app API through the meteoswiss_radar integration's
 * authenticated proxy. Frame format: see FORMAT.md in the repository root.
 */

const CARD_VERSION = "0.19.0";
const FRONTEND_BASE = "/meteoswiss_radar/frontend";
const PROXY_BASE = "meteoswiss_radar/proxy"; // hass.callApi() prepends /api/

const TILE_URL =
  "https://wmts.geo.admin.ch/1.0.0/ch.swisstopo.pixelkarte-grau/default/current/3857/{z}/{x}/{y}.jpeg";
const ATTRIBUTION = "Source: MeteoSwiss &middot; &copy; swisstopo";

// Per-product byte budget for the shared decode cache (issue #139). The heaviest
// single frame is ~518 KB decoded; a 291-frame rate manifest is ~26 MB, so
// 24 MB keeps ~270 frames resident with only the heaviest tail rotating.
// With the single-buffer layout (issue #53) frameBytes now accounts for the real
// footprint; the Int32 ring-index overhead is negligible (~300 KB for 74 k rings).
// The actual cap is _maxBytes() = DECODE_CACHE_BYTES * max(1, registeredProducts),
// so each enabled overlay product (snow/snowrain/freezingrain) adds another slot.
const DECODE_CACHE_BYTES = 24 * 1024 * 1024;
// Per-product entry-count cap. Zero-byte overlay frames (empty season) have no
// byte footprint so byte-only eviction never prunes their Map keys; versioned
// URLs mint ~216 new keys every 10-min rollover without this guard (issue #139).
const DECODE_CACHE_MAX_KEYS = 360;
// Two window-mode loops (~24 frames each): cheap to rebuild (0.73 ms/frame),
// and _reset() clears it on every pan/zoom anyway, so a large pool buys nothing.
const PATH_CACHE_SIZE = 48; // projected Path2D sets per view (LRU), fixed cap
const PREFETCH_AHEAD = 6; // frames fetched ahead of the playhead
const REFRESH_INTERVAL_MS = 5 * 60 * 1000; // manifest re-check cadence
const FAIL_STREAK_LIMIT = 8; // consecutive frame failures before degrading
const FRAME_RETRY_BACKOFF_MS = 8000; // don't refetch a failed frame every tick
const RECOVERY_INTERVAL_MS = 15000; // probe cadence while failure-paused
const TEARDOWN_DEBOUNCE_MS = 2000; // grace before a detached card frees its map
const RETURN_TO_NOW_MS = 5 * 60 * 1000; // untouched "away" card goes back to the latest measurement
const COLOR_FORECAST = "#ffb74d"; // forecast label chip
const RADAR_OPACITY = 0.75;

// Consolidated overlay descriptor array: one entry drives layer creation, legend swatches,
// prefetch, editor defaults/chips/reset/summary from loops. Lightning integrated as
// kind: "points" with special data path (versions-keyed fetch, not per-frame URL).
const OVERLAYS = [
  {
    key: "snow",
    label: "Snow",
    color: "#C1DDDC",
    cfgKey: "layer_snow",
    urlKey: "snow_url",
    kind: "contour",
  },
  {
    key: "snowrain",
    label: "Sleet",
    color: "#6BEAFF",
    cfgKey: "layer_snowrain",
    urlKey: "snowrain_url",
    kind: "contour",
  },
  {
    key: "freezingrain",
    label: "Freezing rain",
    color: "#87C8FF",
    cfgKey: "layer_freezing_rain",
    urlKey: "freezingrain_url",
    kind: "contour",
  },
  {
    key: "lightning",
    label: "Lightning",
    color: "#FFFF00",
    cfgKey: "layer_lightning",
    kind: "points",
    glyphPx: 7,
    outlineColor: "#333333",
  },
];

// Legacy: keep these derived for any code that may reference them directly.
const OVERLAY_COLORS = Object.fromEntries(OVERLAYS.map(o => [o.key, o.color]));
const OVERLAY_URL_KEY = Object.fromEntries(
  OVERLAYS.filter(o => o.urlKey).map(o => [o.key, o.urlKey])
);
const OVERLAY_ORDER = OVERLAYS.filter(o => o.kind === "contour").map(o => o.key);
const OVERLAY_CONFIG_KEY = Object.fromEntries(OVERLAYS.map(o => [o.key, o.cfgKey]));

// Find a descriptor by key from the OVERLAYS array.
function findOverlay(key) {
  return OVERLAYS.find(o => o.key === key);
}

/* Parse lightning.json → Map<ts(number), [[lat,lng], ...]>.
 * Coerces the flat-dict string keys and string coordinate pairs to numbers. */
function parseLightning(json) {
  const map = new Map();
  for (const [key, strikes] of Object.entries(json)) {
    const ts = Number(key);
    if (!Number.isFinite(ts)) continue;
    const coords = strikes.map(([lat, lng]) => [Number(lat), Number(lng)]);
    map.set(ts, coords);
  }
  return map;
}

/* Return the [lat,lng] pairs whose 5-min bucket falls within the frame window
 * [frameTs, frameTs + duration), where duration = |nextFrameTs - frameTs|
 * when the next frame is known, or 300 s as a fallback for the last frame. */
function strikesForFrame(lightningMap, frameTs, nextFrameTs) {
  const duration = nextFrameTs != null
    ? Math.abs(nextFrameTs - frameTs)
    : 300;
  const out = [];
  for (const [ts, coords] of lightningMap) {
    const offset = ts - frameTs;
    if (offset >= 0 && offset < duration) {
      for (const coord of coords) out.push(coord);
    }
  }
  return out;
}

let leafletLoader = null;
function loadLeaflet() {
  if (window.L) return Promise.resolve(window.L);
  if (!leafletLoader) {
    leafletLoader = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = `${FRONTEND_BASE}/vendor/${CARD_VERSION}/leaflet.js`;
      script.onload = () => resolve(window.L);
      script.onerror = () => { leafletLoader = null; reject(new Error("Leaflet failed to load")); };
      document.head.appendChild(script);
    });
  }
  return leafletLoader;
}

const SHARED_DECODE_CACHE = {
  _cache: new Map(),
  _cacheSizes: new Map(),
  _cacheBytes: 0,
  _cards: 0,    // attached card reference count (issue #139)
  _products: 0, // sum of active product counts across cards (issue #139)

  // Byte budget scales with the number of registered product streams so overlay
  // layers don't thrash the rate-frame working set (issue #139).
  _maxBytes() {
    return DECODE_CACHE_BYTES * Math.max(1, this._products);
  },

  // Key-count cap scales with product count; prevents zero-byte overlay URLs
  // from accumulating without eviction pressure (issue #139).
  _maxKeys() {
    return DECODE_CACHE_MAX_KEYS * Math.max(1, this._products);
  },

  get(url) {
    const v = this._cache.get(url);
    if (v) {
      this._cache.delete(url);
      this._cache.set(url, v);
    }
    return v;
  },

  put(url, areas) {
    if (this._cache.has(url)) {
      this._cacheBytes -= this._cacheSizes.get(url) || 0;
      this._cacheSizes.delete(url);
      this._cache.delete(url);
    }
    const bytes = frameBytes(areas);
    this._cache.set(url, areas);
    this._cacheSizes.set(url, bytes);
    this._cacheBytes += bytes;
    while (
      this._cache.size > 0 &&
      (this._cacheBytes > this._maxBytes() || this._cache.size > this._maxKeys())
    ) {
      const oldest = this._cache.keys().next().value;
      this._cacheBytes -= this._cacheSizes.get(oldest) || 0;
      this._cacheSizes.delete(oldest);
      this._cache.delete(oldest);
    }
  },

  // Register a card with its product count (1 rate + n enabled overlays).
  attach(products) {
    this._cards++;
    this._products += products;
  },

  // Deregister a card. When the last card detaches, release all decoded data
  // so Float32Arrays are eligible for GC (issue #139).
  detach(products) {
    this._cards = Math.max(0, this._cards - 1);
    this._products = Math.max(0, this._products - products);
    if (this._cards === 0) {
      this._cache.clear();
      this._cacheSizes.clear();
      this._cacheBytes = 0;
    }
  },
};

/* Radar grid km (CH1903 values) -> LV95 m -> WGS84 (swisstopo approximation). */
function gridKmToLatLng(xKm, yKm) {
  const yp = (xKm * 1000 - 600000) / 1000000;
  const xp = (yKm * 1000 - 200000) / 1000000;
  const lambda =
    2.6779094 +
    4.728982 * yp +
    0.791484 * yp * xp +
    0.1306 * yp * xp * xp -
    0.0436 * yp * yp * yp;
  const phi =
    16.9023892 +
    3.238272 * xp -
    0.270978 * yp * yp -
    0.002528 * xp * xp -
    0.0447 * yp * yp * xp -
    0.014 * xp * xp * xp;
  return [(phi * 100) / 36, (lambda * 100) / 36];
}

/* Chain-code contour decoder (see FORMAT.md).
 * Writes n vertices (lat/lng interleaved) into verts starting at offset and
 * returns the next free offset. Caller pre-allocates verts to the right size.
 * A vertex sits on a gridline crossing: i even = on a vertical gridline
 * (fractional offset applies to y), i odd = on a horizontal one. Deltas in d
 * apply BETWEEN vertices: o.length vertices, o.length - 1 char pairs in d. */
function decodeContourInto(contour, grid, verts, offset) {
  let i = contour.i;
  let j = contour.j;
  const d = contour.d;
  const o = contour.o;
  const n = o.length;
  for (let s = 0; s < n; s++) {
    const off = (o.charCodeAt(s) - 48) / 10 + 0.05;
    let x, y;
    if (i % 2 === 0) {
      x = grid.xMin + (grid.xSpan * (i / 2)) / grid.xCount;
      y = grid.yMin + (grid.ySpan * ((j - 1) / 2 + off)) / grid.yCount;
    } else {
      x = grid.xMin + (grid.xSpan * ((i - 1) / 2 + off)) / grid.xCount;
      y = grid.yMin + (grid.ySpan * (j / 2)) / grid.yCount;
    }
    const [lat, lng] = gridKmToLatLng(x, y);
    verts[offset + s * 2] = lat;
    verts[offset + s * 2 + 1] = lng;
    if (s < n - 1) {
      i += d.charCodeAt(2 * s) - 77;
      j += d.charCodeAt(2 * s + 1) - 77;
    }
  }
  return offset + n * 2;
}

/* Decode a frame into view-independent geometry: one entry per intensity band.
 * Each area carries a single Float32Array of lat/lng pairs (all rings, all
 * shapes concatenated) and an Int32Array of ring start indices with a sentinel
 * at the end — ring r spans verts[rings[r]..rings[r+1]).  Shapes within an
 * area are flattened: rendering uses evenodd fill, so the ring sequence (outer,
 * holes, next-shape outer, …) produces correct output regardless of grouping. */
function decodeFrame(frame) {
  const c = frame.coords;
  const grid = {
    xMin: c.x_min,
    xSpan: c.x_max - c.x_min,
    xCount: c.x_count,
    yMin: c.y_min,
    ySpan: c.y_max - c.y_min,
    yCount: c.y_count,
  };
  return frame.areas.map((area) => {
    // Count totals upfront so the Float32Array can be pre-allocated in one shot.
    let totalVerts = 0;
    let totalRings = 0;
    for (const shape of area.shapes)
      for (const ct of shape) {
        totalVerts += ct.o.length;
        totalRings++;
      }
    const verts = new Float32Array(totalVerts * 2);
    // rings[r] is the float index of the first vertex of ring r;
    // rings[totalRings] is the sentinel (= verts.length).
    const rings = new Int32Array(totalRings + 1);
    let ringIdx = 0;
    let vertOffset = 0;
    for (const shape of area.shapes)
      for (const ct of shape) {
        rings[ringIdx++] = vertOffset;
        vertOffset = decodeContourInto(ct, grid, verts, vertOffset);
      }
    rings[ringIdx] = vertOffset; // sentinel
    return { color: `#${area.color}`, verts, rings };
  });
}

/* Sum the real byte footprint of a decoded frame.
 * With single-buffer layout each area contributes its Float32 vertex data
 * and the Int32 ring-index array; both are measured here so the cache budget
 * tracks actual allocations, not just vertex bytes. */
function frameBytes(areas) {
  if (!Array.isArray(areas)) return 0;
  let b = 0;
  for (const area of areas)
    if (area) {
      if (area.verts) b += area.verts.byteLength;
      if (area.rings) b += area.rings.byteLength;
    }
  return b;
}

// Card UI strings in the four languages MeteoSwiss publishes; any other HA
// language falls back to English. Weekday names come from Intl instead, so
// they follow every HA language, not just these four.
const STRINGS = {
  en: {
    measurement: "Measurement",
    forecast: "Forecast",
    measurement_only: "measurement only",
    play_pause: "Play/Pause",
    now: "Now",
    data_unavailable: "Radar data is currently unavailable",
    frames_retrying: "Radar frames unavailable — retrying",
    snow: "Snow",
    snowrain: "Sleet",
    freezingrain: "Freezing rain",
    lightning: "Lightning",
  },
  de: {
    measurement: "Messung",
    forecast: "Prognose",
    measurement_only: "nur Messung",
    play_pause: "Abspielen/Pause",
    now: "Jetzt",
    data_unavailable: "Radardaten sind derzeit nicht verfügbar",
    frames_retrying: "Radarbilder nicht verfügbar — neuer Versuch",
    snow: "Schnee",
    snowrain: "Schneeregen",
    freezingrain: "Gefrierender Regen",
    lightning: "Blitze",
  },
  fr: {
    measurement: "Mesure",
    forecast: "Prévision",
    measurement_only: "mesures uniquement",
    play_pause: "Lecture/Pause",
    now: "Maintenant",
    data_unavailable: "Données radar actuellement indisponibles",
    frames_retrying: "Images radar indisponibles — nouvel essai",
    snow: "Neige",
    snowrain: "Pluie et neige mêlées",
    freezingrain: "Pluie verglaçante",
    lightning: "Éclairs",
  },
  it: {
    measurement: "Misurazione",
    forecast: "Previsione",
    measurement_only: "solo misurazioni",
    play_pause: "Riproduci/Pausa",
    now: "Adesso",
    data_unavailable: "Dati radar attualmente non disponibili",
    frames_retrying: "Immagini radar non disponibili — nuovo tentativo",
    snow: "Neve",
    snowrain: "Pioggia mista a neve",
    freezingrain: "Pioggia gelata",
    lightning: "Fulmini",
  },
};

// The user's profile language wins over the server language; HA exposes it
// as hass.locale.language (older cores: hass.language only).
function resolveLang(hass) {
  return String(hass?.locale?.language || hass?.language || "en");
}

function tr(lang, key) {
  const base = String(lang || "en").split("-")[0].toLowerCase();
  return (STRINGS[base] || STRINGS.en)[key] ?? STRINGS.en[key] ?? key;
}

// One formatter per language, reused across calls: avoids re-parsing the
// locale option bag and allocating a new Intl.DateTimeFormat every frame tick.
const _weekdayFmts = new Map();
function weekdayShort(ts, lang = "en") {
  let fmt = _weekdayFmts.get(lang);
  if (!fmt) {
    try {
      fmt = new Intl.DateTimeFormat(lang, { weekday: "short" });
    } catch {
      // HA language tags Intl rejects must not break the timeline.
      fmt = new Intl.DateTimeFormat("en", { weekday: "short" });
    }
    _weekdayFmts.set(lang, fmt);
  }
  return fmt.format(new Date(ts * 1000));
}

/* Canvas layer that caches projected Path2D sets per frame and view.
 * Replaying a cached frame is one clearRect plus ~11 native fills. */
function makeRadarLayerClass(L) {
  return L.Layer.extend({
    initialize() {
      this._pathCache = new Map(); // url -> [{color, path}]
      this._pathCacheMax = PATH_CACHE_SIZE;
    },

    onAdd(map) {
      this._map = map;
      this._canvas = L.DomUtil.create("canvas", "leaflet-zoom-hide");
      this._canvas.style.pointerEvents = "none";
      map.getPane("overlayPane").appendChild(this._canvas);
      map.on("moveend zoomend resize viewreset", this._reset, this);
      this._reset();
      return this;
    },

    onRemove(map) {
      map.off("moveend zoomend resize viewreset", this._reset, this);
      L.DomUtil.remove(this._canvas);
    },

    setFrame(url, areas) {
      this._url = url;
      this._areas = areas;
      this._redraw();
    },

    _viewKey() {
      const o = this._map.getPixelOrigin();
      return `${this._map.getZoom()}:${o.x}:${o.y}`;
    },

    _reset() {
      const key = this._viewKey();
      if (key !== this._key) {
        this._key = key;
        this._pathCache.clear(); // layer-point space changed
      }
      const size = this._map.getSize();
      if (this._canvas.width !== size.x) this._canvas.width = size.x;
      if (this._canvas.height !== size.y) this._canvas.height = size.y;
      this._origin = this._map.containerPointToLayerPoint([0, 0]);
      L.DomUtil.setPosition(this._canvas, this._origin);
      this._redraw();
    },

    _getPaths(url, areas) {
      let paths = this._pathCache.get(url);
      if (paths) {
        this._pathCache.delete(url);
        this._pathCache.set(url, paths);
        return paths;
      }
      const map = this._map;
      const zoom = map.getZoom();
      const scale = 256 * Math.pow(2, zoom);
      const pixelOrigin = map.getPixelOrigin();
      paths = areas.map((area) => {
        const path = new Path2D();
        const { verts, rings } = area;
        for (let r = 0; r < rings.length - 1; r++) {
          const start = rings[r];
          const end = rings[r + 1];
          for (let i = start; i < end; i += 2) {
            const lat = verts[i];
            const lng = verts[i + 1];
            const latRad = lat * Math.PI / 180;
            const x = (lng + 180) / 360 * scale - pixelOrigin.x;
            const y = (1 - Math.log(Math.tan(latRad) + 1 / Math.cos(latRad)) / Math.PI) / 2 * scale - pixelOrigin.y;
            if (i === start) path.moveTo(x, y);
            else path.lineTo(x, y);
          }
          path.closePath();
        }
        return { color: area.color, path };
      });
      this._pathCache.set(url, paths);
      while (this._pathCache.size > this._pathCacheMax) {
        this._pathCache.delete(this._pathCache.keys().next().value);
      }
      return paths;
    },

    _redraw() {
      if (!this._canvas || !this._map) return;
      const ctx = this._canvas.getContext("2d");
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.clearRect(0, 0, this._canvas.width, this._canvas.height);
      if (!this._areas || !this._url) return;
      ctx.setTransform(1, 0, 0, 1, -this._origin.x, -this._origin.y);
      ctx.globalAlpha = RADAR_OPACITY;
      for (const p of this._getPaths(this._url, this._areas)) {
        ctx.fillStyle = p.color;
        ctx.fill(p.path, "evenodd");
      }
    },
  });
}

/* Canvas layer for lightning strike points.
 * Draws one bolt glyph per strike using a single shared Path2D + setTransform;
 * no per-frame path cache needed (point data, not projected polygons). */
function makeLightningLayerClass(L) {
  return L.Layer.extend({
    initialize() {
      this._strikes = null;
      this._bolt = null; // shared Path2D, built once
    },

    onAdd(map) {
      this._map = map;
      this._canvas = L.DomUtil.create("canvas", "leaflet-zoom-hide");
      this._canvas.style.pointerEvents = "none";
      map.getPane("overlayPane").appendChild(this._canvas);
      map.on("moveend zoomend resize viewreset", this._reset, this);
      this._reset();
      return this;
    },

    onRemove(map) {
      map.off("moveend zoomend resize viewreset", this._reset, this);
      L.DomUtil.remove(this._canvas);
    },

    setStrikes(strikes) {
      this._strikes = strikes;
      this._redraw();
    },

    _reset() {
      const size = this._map.getSize();
      if (this._canvas.width !== size.x) this._canvas.width = size.x;
      if (this._canvas.height !== size.y) this._canvas.height = size.y;
      this._origin = this._map.containerPointToLayerPoint([0, 0]);
      L.DomUtil.setPosition(this._canvas, this._origin);
      this._redraw();
    },

    _getBolt() {
      if (!this._bolt) {
        const desc = findOverlay("lightning");
        const g = desc ? desc.glyphPx : 7;
        // Classic lightning bolt: top-right → mid-left → mid-right →
        // bottom-left → back up to mid-right → close to top-right.
        const p = new Path2D();
        p.moveTo(2, -g);
        p.lineTo(-2, 0);
        p.lineTo(1, 0);
        p.lineTo(-2, g);
        p.lineTo(2, 0);
        p.lineTo(-1, 0);
        p.closePath();
        this._bolt = p;
      }
      return this._bolt;
    },

    _redraw() {
      if (!this._canvas || !this._map) return;
      const ctx = this._canvas.getContext("2d");
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.clearRect(0, 0, this._canvas.width, this._canvas.height);
      if (!this._strikes || !this._strikes.length) return;
      const bolt = this._getBolt();
      const ox = this._origin.x;
      const oy = this._origin.y;
      const desc = findOverlay("lightning");
      const outlineColor = desc ? desc.outlineColor : "#333333";
      const fillColor = desc ? desc.color : "#FFFF00";
      ctx.lineJoin = "round";
      ctx.lineWidth = 2;
      for (const [lat, lng] of this._strikes) {
        const pt = this._map.latLngToLayerPoint([lat, lng]);
        ctx.setTransform(1, 0, 0, 1, pt.x - ox, pt.y - oy);
        ctx.strokeStyle = outlineColor;
        ctx.stroke(bolt);
        ctx.fillStyle = fillColor;
        ctx.fill(bolt);
      }
    },
  });
}

const HOUSE_ICON_SVG =
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="26" height="26">' +
  '<path d="M10 20v-6h4v6h5v-8h3L12 3 2 12h3v8z" fill="#1976d2" stroke="#fff" stroke-width="1.6"/></svg>';

const PLAY_SVG =
  '<svg viewBox="0 0 24 24" width="22" height="22"><path d="M8 5v14l11-7z" fill="currentColor"/></svg>';
const BACK_SVG =
  '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path d="M20 11H7.83l5.59-5.59L12 4l-8 8 8 8 1.41-1.41L7.83 13H20v-2z" fill="currentColor"/></svg>';
const PAUSE_SVG =
  '<svg viewBox="0 0 24 24" width="22" height="22"><path d="M6 19h4V5H6v14zm8-14v14h4V5h-4z" fill="currentColor"/></svg>';

// HA home location as [lat, lon], or null when HA has none. Missing values
// must not become [0, 0] (a marker in the Gulf of Guinea, weather-station-card#413).
function homeLatLng(hass) {
  const lat = hass?.config?.latitude;
  const lon = hass?.config?.longitude;
  if (typeof lat !== "number" || typeof lon !== "number") return null;
  if (!Number.isFinite(lat) || !Number.isFinite(lon)) return null;
  return [lat, lon];
}

// Same test as the Home Assistant frontend (src/data/external.ts).
function isCompanionApp() {
  return !!(
    window.externalApp ||
    window.externalAppV2 ||
    window.webkit?.messageHandlers?.getExternalAuth
  );
}

function finiteLatLng(lat, lon) {
  if (typeof lat !== "number" || typeof lon !== "number") return null;
  if (!Number.isFinite(lat) || !Number.isFinite(lon)) return null;
  return [lat, lon];
}

// Position of a person / device_tracker / zone as [lat, lon], or null:
// its own coordinates; else the first zone in `in_zones` that has some; else,
// with state `home`, the HA home (a person at home through a router tracker
// has no coordinates, only in_zones). Never [0, 0].
function entityLatLng(hass, entityId) {
  const st = typeof entityId === "string" ? hass?.states?.[entityId] : null;
  if (!st) return null;
  // Same states the nowcast rejects (_UNUSABLE_STATES in nowcast.py): leftover
  // coordinates of an unavailable tracker are not a position.
  if (st.state === "unavailable" || st.state === "unknown") return null;
  const own = finiteLatLng(st.attributes?.latitude, st.attributes?.longitude);
  if (own) return own;
  const zones = st.attributes?.in_zones;
  if (Array.isArray(zones)) {
    for (const zoneId of zones) {
      const z = hass.states[zoneId];
      const pos = finiteLatLng(z?.attributes?.latitude, z?.attributes?.longitude);
      if (pos) return pos;
    }
  }
  if (st.state === "home") return homeLatLng(hass);
  return null;
}

// Entity the map follows: the app user's person (follow_user, companion app
// only), else center_entity, else null.
function followedEntityId(hass, config) {
  if (config?.follow_user === true && isCompanionApp() && hass?.user?.id) {
    for (const [id, st] of Object.entries(hass.states || {})) {
      if (id.startsWith("person.") && st?.attributes?.user_id === hass.user.id) return id;
    }
  }
  return typeof config?.center_entity === "string" && config.center_entity
    ? config.center_entity
    : null;
}

function followedLatLng(hass, config) {
  const id = followedEntityId(hass, config);
  return id ? entityLatLng(hass, id) : null;
}

const FOLLOW_ICON_SVG =
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="22" height="22">' +
  '<circle cx="12" cy="12" r="7" fill="#e53935" stroke="#fff" stroke-width="2.4"/></svg>';

class MeteoSwissRadarCard extends HTMLElement {
  constructor() {
    super();
    this._pending = new Map(); // radar_url -> Promise
    this._retryAfter = new Map(); // radar_url -> earliest retry timestamp (ms)
    this._frames = [];
    this._frameIndex = 0;
    this._playing = false;
    this._playMode = "paused";
    this._failStreak = 0;
    this._dataReady = false;
    this._lastManifest404Refresh = 0;
    // Generation counter: incremented by _teardown so async continuations
    // (_maybeInit, _loadData, and in-flight frame, manifest and lightning
    // fetches) can detect stale state and return without touching a card
    // that has since been removed or attached again.
    this._epoch = 0;
    // Play mode remembered when a fail-streak paused playback, so recovery can
    // restart the same loop. null unless a network outage paused us.
    this._pausedByFailure = null;
    // Play mode active just before disconnectedCallback so connectedCallback
    // can resume it when the teardown debounce is cancelled (re-attach within
    // the grace window). null when the card was manually paused at disconnect.
    this._playModeBeforeDetach = null;
    // Pending automatic return to the latest measurement (issue #290).
    this._returnTimer = null;
    this._detached = false;
    // RadarLayer instances for precipitation-type overlay layers (snow, snowrain,
    // freezingrain). Created in _createMap for each layer enabled in config;
    // an enabled layer is always shown (config-only switching, issue #131).
    this._overlayLayers = {};
    // Lightning point-data overlay: fetched once per version, filtered per frame.
    this._lightningMap = null;      // Map<ts, [[lat,lng]]> parsed from lightning.json
    this._lightningVersion = null;  // version string of the last successful fetch
    this._lightningLayer = null;    // LightningLayer canvas layer (or null if not enabled)
    // Product count registered in SHARED_DECODE_CACHE (1 rate + n enabled overlays).
    // Tracks the value passed to attach() so _teardown can pass the same to detach().
    this._cacheProducts = 0;
  }

  setConfig(config) {
    const prev = this._config;
    this._config = {
      height: 400,
      zoom: 8,
      frame_duration: 300,
      frame_stride: 1,
      autoplay_mode: "off",
      play_past_hours: 1,
      play_forecast_hours: 8,
      legend: true,
      attribution: true,
      time_axis: true,
      large_label: true,
      ...config,
    };
    if (config?.autoplay === true && !config?.autoplay_mode) {
      this._config.autoplay_mode = "full"; // legacy autoplay: true
    }
    // Validate and coerce zoom to [6, 15], default 8
    const z = Number(this._config.zoom);
    this._config.zoom = Number.isFinite(z) && z >= 6 && z <= 15 ? z : 8;
    // Validate center: must be array of exactly 2 finite numbers; coerce to numbers
    const c = this._config.center;
    if (Array.isArray(c) && c.length === 2) {
      const lat = Number(c[0]);
      const lng = Number(c[1]);
      if (Number.isFinite(lat) && Number.isFinite(lng)) {
        this._config.center = [lat, lng];
      } else {
        delete this._config.center; // will fall back to home coords in _createMap
      }
    } else {
      delete this._config.center; // will fall back to home coords in _createMap
    }
    // Editor preview: HA re-runs setConfig on the live element for every
    // keystroke. Apply display-only changes in place so the preview updates
    // without recreating the element (which re-ran Leaflet + a full data load
    // and leaked the predecessor). Only a changed time span reloads data.
    if (this._initialized) this._applyConfigInPlace(prev || {});
  }

  // Apply the config deltas that do not need a full re-init: map height,
  // legend/attribution/time-axis visibility, label size, and — the one data
  // change — a different past/forecast span. Frame-independent DOM only.
  _applyConfigInPlace(prev) {
    const c = this._config;
    if (Number(c.height) !== Number(prev.height)) {
      this._applyHeight();
      if (this._map) this._map.invalidateSize();
    }
    if (this._legendEl) this._legendEl.hidden = c.legend === false;
    if (this._attrib) this._attrib.hidden = c.attribution === false;
    const timeAxis = c.time_axis !== false;
    if (this._hoursRow) this._hoursRow.hidden = !timeAxis;
    if (this._datesRow) this._datesRow.hidden = !timeAxis;
    // Labels are only built when time_axis is on; rebuild when it is switched
    // back on so the (previously skipped) rows are populated.
    if (timeAxis && prev.time_axis === false) this._buildTimelineLabels();
    if (c.large_label !== prev.large_label) this._updateLabel();
    // Before the first data the timeline stays hidden either way.
    if (this._timeline && this._dataReady && c.timeline !== prev.timeline) {
      const hideTimeline = c.timeline === false;
      this._timeline.hidden = hideTimeline;
      if (hideTimeline) {
        if (!this._playing && !this._pausedByFailure) {
          this._jumpTo(this._lastMeasurementIndex());
        }
      } else {
        // Labels measured while hidden have no width; build them now.
        this._buildTimelineLabels();
      }
    }
    this._applyViewInPlace(c, prev);
    this._applyLayerConfigInPlace(c);
    // Re-register the product count if overlay layers were toggled so the cache
    // byte/key budget stays accurate (issue #139).
    if (this._cacheProducts > 0) {
      const newProducts = this._countActiveProducts();
      if (newProducts !== this._cacheProducts) {
        SHARED_DECODE_CACHE.detach(this._cacheProducts);
        SHARED_DECODE_CACHE.attach(newProducts);
        this._cacheProducts = newProducts;
      }
    }
    // Only a changed time span needs new frames. Compare as strings so an
    // absent bound on both sides reads as unchanged (Number(undefined) is NaN,
    // and NaN !== NaN would spuriously trigger a reload on every keystroke).
    const span = (cfg) => `${cfg.past_hours}|${cfg.forecast_hours}`;
    if (this._dataReady && span(c) !== span(prev)) {
      this._refreshManifest(true).catch(() => {});
    }
  }

  // Re-centre the live map when the editor changes `center` or `zoom` (the
  // Location panel's marker drag fires this per move), without rebuilding the
  // map or reloading frames. A removed `center` goes back to the HA home.
  _applyViewInPlace(c, prev) {
    if (!this._map) return;
    const followChanged =
      c.follow_user !== prev.follow_user || c.center_entity !== prev.center_entity;
    const centerChanged = String(c.center) !== String(prev.center);
    if (!followChanged && !centerChanged && Number(c.zoom) === Number(prev.zoom)) return;
    const pos = this._syncFollowMarker();
    const center = pos || c.center || homeLatLng(this._hass);
    if (center) this._map.setView(center, c.zoom);
    else this._map.setZoom(c.zoom);
  }

  _followPos() {
    return followedLatLng(this._hass, this._config);
  }

  // Create, move or remove the second (followed) marker and remember the
  // followed coordinates. Returns the position, or null.
  _syncFollowMarker(leaflet) {
    const L = leaflet || this._L || window.L;
    const pos = this._followPos();
    this._followKey = pos ? pos.join(",") : null;
    if (!this._map || !L) return pos;
    if (!pos) {
      if (this._followMarker) this._map.removeLayer(this._followMarker);
      this._followMarker = null;
    } else if (this._followMarker) {
      this._followMarker.setLatLng(pos);
    } else {
      this._followMarker = L.marker(pos, {
        icon: L.divIcon({
          className: "",
          html: FOLLOW_ICON_SVG,
          iconSize: [22, 22],
          iconAnchor: [11, 11],
        }),
        interactive: false,
      }).addTo(this._map);
    }
    return pos;
  }

  // On a hass update: re-centre (keeping the zoom) only when the followed
  // coordinates changed, so a manually panned map does not snap back.
  _applyFollow() {
    if (!this._map) return;
    const before = this._followKey;
    const pos = this._syncFollowMarker();
    if (pos && this._followKey !== before) {
      this._map.setView(pos, this._map.getZoom());
    }
  }

  // Create/remove overlay and lightning layers on the live map so editor chip
  // toggles take effect without a full re-init (config-only switching, #131).
  _applyLayerConfigInPlace(c) {
    const L = window.L;
    if (!this._map || !L) return;
    let changed = false;
    for (const key of OVERLAY_ORDER) {
      const enabled = !!c[OVERLAY_CONFIG_KEY[key]];
      const layer = this._overlayLayers[key];
      if (enabled && !layer) {
        const RadarLayer = makeRadarLayerClass(L);
        this._overlayLayers[key] = new RadarLayer().addTo(this._map);
        changed = true;
      } else if (!enabled && layer) {
        this._map.removeLayer(layer);
        delete this._overlayLayers[key];
        changed = true;
      }
    }
    if (c.layer_lightning && !this._lightningLayer) {
      const LightningLayer = makeLightningLayerClass(L);
      this._lightningLayer = new LightningLayer().addTo(this._map);
      // Strike data was never fetched while the layer was off; the refresh picks
      // it up via the version check without reloading the animation manifest.
      this._lightningVersion = null;
      this._refreshManifest(false).catch(() => {});
      changed = true;
    } else if (!c.layer_lightning && this._lightningLayer) {
      this._map.removeLayer(this._lightningLayer);
      this._lightningLayer = null;
      this._lightningMap = null;
      this._lightningVersion = null;
      changed = true;
    } else if (changed && this._lightningLayer) {
      // Re-add so strikes stay above any newly created contour overlay.
      this._map.removeLayer(this._lightningLayer);
      this._lightningLayer.addTo(this._map);
    }
    if (changed) {
      this._showOverlaysForFrame(this._frameIndex);
      this._showLightningForFrame(this._frameIndex);
      this._updateOverlayLegend();
    }
  }

  _applyHeight() {
    const h = Number(this._config.height) || 400;
    this.style.setProperty("--msr-map-height", h + "px");
  }

  set hass(hass) {
    const prevLang = this._hass ? resolveLang(this._hass) : null;
    this._hass = hass;
    if (this._initialized && prevLang !== resolveLang(hass)) this._applyLanguage();
    this._applyFollow();
    this._maybeInit().catch((err) => {
      console.warn("meteoswiss-radar-card: initialization failed:", err);
    });
  }

  get _lang() {
    return resolveLang(this._hass);
  }

  // A profile language switch reaches an open card as a new hass object;
  // relabel in place rather than rebuilding the map.
  _applyLanguage() {
    const lang = this._lang;
    for (const f of this._frames) f.shortLabel = this._frameLabel(f, lang);
    if (this._modeHint) this._modeHint.textContent = tr(lang, "measurement_only");
    if (this._playBtn) this._playBtn.setAttribute("aria-label", tr(lang, "play_pause"));
    if (this._nowText) this._nowText.textContent = tr(lang, "now");
    this._buildTimelineLabels();
    this._updateOverlayLegend();
    this._updateLabel();
  }

  _frameLabel(f, lang = this._lang) {
    return `${weekdayShort(f.ts, lang)} ${f.day.slice(0, 3)} · ${f.timepoint}`;
  }

  connectedCallback() {
    this._detached = false;
    // Re-attached inside the debounce window: cancel the pending teardown and
    // keep the live map rather than rebuilding it.
    if (this._teardownTimer) {
      clearTimeout(this._teardownTimer);
      this._teardownTimer = null;
      // Restore the play mode that was running before the detach. Manual pause
      // leaves _playModeBeforeDetach null, so it stays paused.
      if (this._playModeBeforeDetach) {
        this._startPlay(this._playModeBeforeDetach);
        this._playModeBeforeDetach = null;
      }
      // A card kept alive across the detach starts a fresh countdown.
      this._updateAway(true);
    }
    // Rebuild from scratch if a teardown already fired. HA does not await
    // lifecycle callbacks, so unexpected initialization failures need a handler.
    this._maybeInit().catch((err) => {
      console.warn("meteoswiss-radar-card: initialization failed:", err);
    });
    if (this._map) requestAnimationFrame(() => this._map.invalidateSize());
    if (this._initialized && !this._refreshTimer) this._startRefreshTimer();
  }

  disconnectedCallback() {
    // Remember the running mode so connectedCallback can restart it if the
    // debounce fires quickly (tab switch / cached layout re-attach). Only set
    // when actively playing; a manual pause keeps the field null.
    this._playModeBeforeDetach = this._playing ? this._playMode : null;
    // Set first: _pause() re-evaluates "away" and must not arm a timer on a
    // detached card.
    this._detached = true;
    this._pause();
    this._clearReturnTimer();
    this._stopRecoveryTimer();
    if (this._refreshTimer) {
      clearInterval(this._refreshTimer);
      this._refreshTimer = null;
    }
    // HA detaches and immediately re-attaches cards during layout shuffles
    // (view switches, drag reorder). Tearing the map down on every detach
    // would rebuild Leaflet and refetch on each one; debounce so only a real
    // removal — still detached after the grace period — frees the map.
    if (this._teardownTimer) clearTimeout(this._teardownTimer);
    this._teardownTimer = setTimeout(() => this._teardown(), TEARDOWN_DEBOUNCE_MS);
  }

  // Free everything a detached card would otherwise pin. Leaflet's map keeps
  // a window-level resize listener (trackResize) that holds the whole element
  // and the layer's Path2D cache past GC; map.remove() detaches those listeners
  // and the tile layer. Deregistering from SHARED_DECODE_CACHE lets the last card
  // to leave release decoded Float32Arrays (issue #139). Reset init flags so
  // connectedCallback rebuilds cleanly on re-attach.
  _teardown() {
    this._teardownTimer = null;
    if (!this._initialized) return;
    // Advance the generation so any continuation that resumes after this
    // point sees stale state and returns without creating a map, refilling
    // the shared cache, changing the banner, or spinning a play loop.
    this._epoch++;
    this._pause();
    this._stopRecoveryTimer();
    if (this._timelineResizeObserver) {
      this._timelineResizeObserver.disconnect();
      this._timelineResizeObserver = null;
    }
    if (this._refreshTimer) {
      clearInterval(this._refreshTimer);
      this._refreshTimer = null;
    }
    if (this._map) {
      this._map.remove();
      this._map = null;
    }
    this._radar = null;
    this._overlayLayers = {};
    this._lightningLayer = null;
    this._lightningMap = null;
    this._lightningVersion = null;
    this._pending.clear();
    this._retryAfter.clear();
    this._frames = [];
    this._frameIndex = 0;
    this._initialized = false;
    this._dataReady = false;
    this._updateAway();
    this._autoplayStarted = false;
    this._playModeBeforeDetach = null;
    // Drop the outage-pause memory. A manifest that is still in flight would
    // otherwise restart playback through _maybeResumeAfterFailure on a card
    // that is already gone (and _teardown does not cancel that fetch).
    this._pausedByFailure = null;
    // Deregister from the shared decode cache; clears all entries when last card
    // tears down so decoded Float32Arrays are eligible for GC (issue #139).
    if (this._cacheProducts > 0) {
      SHARED_DECODE_CACHE.detach(this._cacheProducts);
      this._cacheProducts = 0;
    }
  }

  getCardSize() {
    return 7;
  }

  static getStubConfig() {
    return {};
  }

  static getConfigElement() {
    return document.createElement("meteoswiss-radar-card-editor");
  }

  _frameDurationMs() {
    const v = Number(this._config.frame_duration);
    return Number.isFinite(v) && v >= 50 ? v : 300;
  }

  _strideN() {
    const v = Math.floor(Number(this._config.frame_stride));
    return Number.isFinite(v) && v >= 1 ? v : 1;
  }

  // Count active decode-cache product streams: rate (always 1) plus one per
  // enabled overlay. Used to size SHARED_DECODE_CACHE budget (issue #139).
  _countActiveProducts() {
    let n = 1; // rate is always fetched
    for (const key of OVERLAY_ORDER) {
      if (this._config?.[OVERLAY_CONFIG_KEY[key]]) n++;
    }
    return n;
  }

  async _maybeInit() {
    if (this._initialized || !this._hass || !this.isConnected) return;
    this._initialized = true;
    // Register this card in the shared decode cache so the byte/key budgets
    // scale to the number of active product streams (issue #139).
    const epoch = this._epoch;
    try {
      const products = this._countActiveProducts();
      SHARED_DECODE_CACHE.attach(products);
      this._cacheProducts = products;
      this._renderShell();
    } catch (err) {
      // Same recovery as a failed Leaflet load: without it _initialized would
      // stay true and the card would stay blank with no retry.
      if (this._epoch !== epoch) return;
      this._initialized = false;
      if (this._cacheProducts) SHARED_DECODE_CACHE.detach(this._cacheProducts);
      this._cacheProducts = 0;
      this._showError(err.message || String(err));
      return;
    }
    // Start the manifest + first-frame fetch before awaiting Leaflet so both
    // network chains overlap. Only _showFrame needs _radar; everything before
    // it can run while the script is still loading.
    const earlyFetch = (async () => {
      await this._refreshManifest(true);
      if (this._epoch !== epoch) return;
      await this._ensureFrame(this._frames[this._lastMeasurementIndex()].url);
    })();
    // Prevent an unhandled rejection while Leaflet is still loading.
    earlyFetch.catch(() => {});
    try {
      this._L = await this._loadLeaflet();
      // Guard: _teardown may have fired while we awaited Leaflet.
      if (this._epoch !== epoch) return;
      this._createMap(this._L);
    } catch (err) {
      // Guard: if teardown already cleaned up, do not reset _initialized
      // because a new _maybeInit may have set it again.
      if (this._epoch !== epoch) return;
      // Script load failed (e.g. flaky network). Reset so the next hass/
      // connectedCallback call retries rather than staying permanently broken.
      this._initialized = false;
      // A half-built map would make the retry fail with "Map container is
      // already initialized".
      if (this._map) {
        try {
          this._map.remove();
        } catch (_) {
          /* already broken; dropping the reference is enough */
        }
        this._map = null;
      }
      SHARED_DECODE_CACHE.detach(this._cacheProducts);
      this._cacheProducts = 0;
      this._showError(err.message || String(err));
      return;
    }
    try {
      await this._loadData(earlyFetch);
    } catch (err) {
      if (this._epoch !== epoch) return;
      console.warn("meteoswiss-radar-card: initial data load failed:", err);
      this._showBanner(tr(this._lang, "data_unavailable"));
    }
    if (this._epoch !== epoch) return;
    this._startRefreshTimer();
  }

  // Thin wrapper so tests can stub Leaflet loading without touching the
  // module-level leafletLoader singleton.
  _loadLeaflet() {
    return loadLeaflet();
  }

  _renderShell() {
    // A torn-down card is rebuilt into its existing shadow root; attachShadow
    // twice throws, so reuse it and let innerHTML replace the previous tree.
    const root = this.shadowRoot || this.attachShadow({ mode: "open" });
    const c = this._config;
    const lang = this._lang;
    const height = Number(c.height) || 400;
    root.innerHTML = `
      <link rel="stylesheet" href="${FRONTEND_BASE}/vendor/${CARD_VERSION}/leaflet.css">
      <style>
        ha-card { overflow: hidden; isolation: isolate; }
        .wrap { position: relative; }
        #map {
          height: var(--msr-map-height, ${height}px); width: 100%;
          background: var(--card-background-color, #dddddd);
        }
        #bl {
          position: absolute; left: 8px; bottom: 8px; z-index: 1000;
          display: flex; flex-direction: column; align-items: flex-start;
          gap: 6px; pointer-events: none;
        }
        #now {
          pointer-events: auto; cursor: pointer;
          display: flex; align-items: center; gap: 6px;
          min-height: 44px; padding: 0 16px 0 12px;
          border: none; border-radius: 22px;
          background: var(--primary-color, #03a9f4); color: #fff;
          font-size: 14px; font-weight: 600;
          font-family: var(--primary-font-family, sans-serif);
          box-shadow: 0 2px 6px rgba(0, 0, 0, 0.4);
        }
        #label {
          background: #b5c2c9; color: #263238;
          padding: 4px 10px; border-radius: 6px;
          font-size: 12px;
          font-family: var(--primary-font-family, sans-serif);
          opacity: 0.95; pointer-events: none;
        }
        #label .l1 { font-size: 12px; font-weight: 600; }
        #label.large .l1 { font-size: 15px; font-weight: 700; }
        #label .l2 { font-size: 11px; opacity: 0.9; }
        #label[data-type="forecast"] {
          background: #c1eafc; color: #01579b;
        }
        #banner {
          position: absolute; top: 8px; left: 50%; transform: translateX(-50%);
          z-index: 1000; max-width: 90%;
          background: var(--warning-color, #ffa600); color: #fff;
          padding: 4px 12px; border-radius: 4px; font-size: 12px;
          font-family: var(--primary-font-family, sans-serif);
          box-shadow: 0 1px 4px rgba(0, 0, 0, 0.3); pointer-events: none;
        }
        #timeline {
          padding: 10px 12px 8px;
          /* A mouse drag would select the time labels; the next drag then starts
             a native text drag, which cancels the pointer and sticks the knob. */
          user-select: none; -webkit-user-select: none;
          font-family: var(--primary-font-family, sans-serif);
        }
        #trackwrap { padding: 6px 0; cursor: pointer; touch-action: none; }
        #track { position: relative; height: 6px; border-radius: 3px; }
        #track .zone { position: absolute; top: 0; bottom: 0; }
        #tmeas { left: 0; background: #78909c; opacity: 0.55; border-radius: 3px 0 0 3px; }
        #tfc { right: 0; background: #4fc3f7; opacity: 0.35; border-radius: 0 3px 3px 0; }
        #telapsed {
          position: absolute; left: 0; top: 0; bottom: 0; width: 0;
          background: var(--primary-color, #03a9f4); border-radius: 3px;
        }
        #tnow {
          position: absolute; top: -13px; width: 0; height: 0;
          transform: translateX(-50%);
          border: 9px solid transparent; border-bottom: none;
          border-top-color: #f44336;
          pointer-events: none; z-index: 2;
        }
        #knob {
          position: absolute; top: 50%; left: 0; width: 16px; height: 16px;
          border-radius: 50%; background: var(--primary-color, #03a9f4);
          border: 2px solid #fff; box-sizing: border-box;
          transform: translate(-50%, -50%);
          box-shadow: 0 1px 4px rgba(0, 0, 0, 0.4); pointer-events: none;
        }
        #hoursrow { position: relative; height: 15px; margin-top: 4px; }
        #hoursrow .hsep {
          position: absolute; top: 1px; height: 12px; width: 1px;
          background: var(--secondary-text-color, #999); opacity: 0.35;
        }
        #hoursrow b {
          position: absolute; top: 1px;
          font-size: 11px; font-weight: 400;
          color: var(--secondary-text-color, #666); white-space: nowrap;
        }
        #datesrow { position: relative; height: 15px; }
        #datesrow .daysep {
          position: absolute; top: -19px; bottom: 1px; width: 1px;
          background: var(--secondary-text-color, #999); opacity: 0.65;
        }
        #datesrow b {
          position: absolute; top: 1px;
          font-size: 10.5px; font-weight: 700;
          color: var(--primary-text-color, #333); white-space: nowrap;
        }
        #play {
          position: absolute; right: 8px; bottom: 8px; z-index: 1000;
          display: flex; align-items: center; justify-content: center;
          width: 44px; height: 44px;
          border: none; border-radius: 50%; cursor: pointer;
          background: var(--primary-color, #03a9f4); color: #fff;
          box-shadow: 0 2px 6px rgba(0, 0, 0, 0.4);
        }
        #play b.mode {
          position: absolute; right: -3px; bottom: -3px;
          font-size: 8px; font-weight: 700; line-height: 1;
          background: #fff; color: var(--primary-color, #03a9f4);
          padding: 2px 4px; border-radius: 6px;
          box-shadow: 0 1px 2px rgba(0, 0, 0, 0.35);
        }
        #legend {
          position: absolute; top: 8px; right: 8px; z-index: 1000;
          background: var(--card-background-color, #fff); opacity: 0.93;
          border-radius: 6px; padding: 5px 7px;
          font-family: var(--primary-font-family, sans-serif);
          box-shadow: 0 1px 4px rgba(0, 0, 0, 0.3);
          pointer-events: none;
        }
        #legend .title {
          font-size: 9px; text-align: right; margin-bottom: 2px;
          color: var(--secondary-text-color, #666);
        }
        #cells .cell { display: flex; align-items: center; gap: 5px; }
        #cells .cell i {
          display: block; width: 18px; height: 7px; border-radius: 1px;
          margin: 1px 0;
        }
        #cells .cell b {
          font-weight: normal; font-size: 9px;
          color: var(--secondary-text-color, #666);
        }
        #modehint {
          display: block; font-size: 9px; text-align: right; margin-top: 2px;
          color: var(--warning-color, #b26a00);
        }
        #attrib {
          position: absolute; left: 50%; bottom: 8px;
          transform: translateX(-50%); z-index: 1000;
          background: var(--card-background-color, #fff);
          color: var(--secondary-text-color, #888);
          opacity: 0.85; padding: 2px 8px; border-radius: 4px;
          font-size: 9px; white-space: nowrap; pointer-events: none;
          font-family: var(--primary-font-family, sans-serif);
        }
        #overlay-swatches { margin-top: 4px; border-top: 1px solid var(--divider-color, #e0e0e0); padding-top: 3px; }
        #overlay-swatches .cell { display: flex; align-items: center; gap: 5px; }
        #overlay-swatches .cell i {
          display: block; width: 18px; height: 7px; border-radius: 1px; margin: 1px 0;
        }
        #overlay-swatches .cell b {
          font-weight: normal; font-size: 9px;
          color: var(--secondary-text-color, #666);
        }
        #error { padding: 16px; color: var(--error-color, #b71c1c); }
        [hidden] { display: none !important; }
      </style>
      <ha-card>
        <div class="wrap">
          <div id="map"></div>
          <div id="bl">
            <button id="now" hidden>${BACK_SVG}<span id="now-text">${tr(lang, "now")}</span></button>
            <div id="label" hidden><div id="label-l1" class="l1"></div><div id="label-l2" class="l2" hidden></div></div>
          </div>
          <div id="banner" hidden></div>
          <button id="play" aria-label="${tr(lang, "play_pause")}" hidden>${PLAY_SVG}</button>
          <div id="legend" hidden>
            <div class="title">mm/h</div>
            <div id="cells"></div>
            <div id="overlay-swatches" hidden></div>
            <span id="modehint" hidden>${tr(lang, "measurement_only")}</span>
          </div>
          <div id="attrib" ${c.attribution === false ? "hidden" : ""}>${ATTRIBUTION}</div>
        </div>
        <div id="timeline" hidden>
          <div id="trackwrap">
            <div id="track">
              <div class="zone" id="tmeas"></div>
              <div class="zone" id="tfc"></div>
              <div id="telapsed"></div>
              <div id="tnow" hidden></div>
              <div id="knob"></div>
            </div>
          </div>
          <div id="hoursrow" ${c.time_axis ? "" : "hidden"}></div>
          <div id="datesrow" ${c.time_axis ? "" : "hidden"}></div>
        </div>
        <div id="error" hidden></div>
      </ha-card>
    `;
    this._label = root.getElementById("label");
    this._labelL1 = root.getElementById("label-l1");
    this._labelL2 = root.getElementById("label-l2");
    this._banner = root.getElementById("banner");
    this._overlaySwatch = root.getElementById("overlay-swatches");
    this._timeline = root.getElementById("timeline");
    this._trackWrap = root.getElementById("trackwrap");
    this._tMeas = root.getElementById("tmeas");
    this._tFc = root.getElementById("tfc");
    this._tNow = root.getElementById("tnow");
    this._tElapsed = root.getElementById("telapsed");
    this._knob = root.getElementById("knob");
    this._hoursRow = root.getElementById("hoursrow");
    this._datesRow = root.getElementById("datesrow");
    this._playBtn = root.getElementById("play");
    this._legendEl = root.getElementById("legend");
    this._cellsEl = root.getElementById("cells");
    this._modeHint = root.getElementById("modehint");
    this._attrib = root.getElementById("attrib");
    this._playBtn.addEventListener("click", () => this._togglePlay());
    this._nowBtn = root.getElementById("now");
    this._nowText = root.getElementById("now-text");
    this._nowBtn.addEventListener("click", () => this._goToNow());
    // Any touch of the map or the timeline restarts the return countdown. A
    // manifest refresh is not a touch and does not.
    const touched = () => this._restartReturnTimer();
    for (const el of [root.getElementById("map"), this._timeline]) {
      el.addEventListener("pointerdown", touched);
      el.addEventListener("wheel", touched);
    }
    const scrubFromEvent = (ev) => {
      const rect = this._trackWrap.getBoundingClientRect();
      const frac = Math.min(
        1,
        Math.max(0, (ev.clientX - rect.left) / rect.width)
      );
      if (!this._frames.length || !this._span) return;
      const idx = this._nearestIndexByTs(this._t0 + frac * this._span);
      this._onScrub(idx);
    };
    this._trackWrap.addEventListener("pointerdown", (ev) => {
      try {
        this._trackWrap.setPointerCapture(ev.pointerId);
      } catch (e) {
        // synthetic events carry no active pointer - scrubbing still works
      }
      this._trackScrubbing = true;
      scrubFromEvent(ev);
    });
    this._trackWrap.addEventListener("pointermove", (ev) => {
      if (this._trackScrubbing) scrubFromEvent(ev);
    });
    this._trackWrap.addEventListener("pointerup", () => {
      this._trackScrubbing = false;
    });
    // A cancelled touch (palm rejection, system gesture) fires pointercancel /
    // lostpointercapture instead of pointerup, leaving _trackScrubbing stuck.
    this._trackWrap.addEventListener("pointercancel", () => {
      this._trackScrubbing = false;
    });
    this._trackWrap.addEventListener("lostpointercapture", () => {
      this._trackScrubbing = false;
    });
    if (this._timelineResizeObserver) {
      this._timelineResizeObserver.disconnect();
    }
    if (typeof ResizeObserver !== "undefined") {
      this._timelineResizeObserver = new ResizeObserver(() => {
        this._buildTimelineLabels();
      });
      this._timelineResizeObserver.observe(this._hoursRow);
    }
  }

  _createMap(L) {
    const container = this.shadowRoot.getElementById("map");
    const followPos = this._followPos();
    this._followKey = followPos ? followPos.join(",") : null;
    const home = homeLatLng(this._hass);
    // Without a home, follow position or center, show a fixed view of Switzerland.
    const center = followPos || this._config.center || home || [46.8, 8.2];
    const zoom = !followPos && !this._config.center && !home ? 7 : this._config.zoom;
    this._map = L.map(container, {
      center,
      zoom,
      zoomSnap: 0.5,
      // Attribution lives in the card footer; the map corners stay free
      // for the label (bottom left) and the play button (bottom right).
      attributionControl: false,
    });
    L.tileLayer(TILE_URL, {
      minZoom: 6,
      maxZoom: 15,
    }).addTo(this._map);
    if (home) {
      L.marker(home, {
        icon: L.divIcon({
          className: "",
          html: HOUSE_ICON_SVG,
          iconSize: [26, 26],
          iconAnchor: [13, 13],
        }),
        interactive: false,
      }).addTo(this._map);
    }
    this._followMarker = null;
    this._syncFollowMarker(L);
    const RadarLayer = makeRadarLayerClass(L);
    // Rate layer first, then overlay layers in z-order (snow < snowrain < freezingrain).
    this._radar = new RadarLayer().addTo(this._map);
    this._overlayLayers = {};
    for (const key of OVERLAY_ORDER) {
      if (!this._config[OVERLAY_CONFIG_KEY[key]]) continue;
      this._overlayLayers[key] = new RadarLayer().addTo(this._map);
    }
    // Lightning layer sits above the contour overlays in z-order.
    this._lightningLayer = null;
    if (this._config.layer_lightning) {
      const LightningLayer = makeLightningLayerClass(L);
      this._lightningLayer = new LightningLayer().addTo(this._map);
    }

    // The shadow-DOM stylesheet may finish loading after map creation; without
    // a recalc the tiles render misaligned.
    const link = this.shadowRoot.querySelector("link");
    link.addEventListener("load", () => { if (this._map) this._map.invalidateSize(); });
    requestAnimationFrame(() => { if (this._map) this._map.invalidateSize(); });
  }

  /* ---------- data ---------- */

  async _loadData(earlyFetch) {
    const epoch = this._epoch;
    if (earlyFetch) {
      // Init path: manifest + first frame were already fetched in parallel with
      // Leaflet. Joining here avoids a redundant round-trip.
      await earlyFetch;
      if (this._epoch !== epoch) return;
      this._hideBanner();
    } else {
      // Refresh-timer path (or init retry after earlyFetch error): fetch fresh.
      await this._refreshManifest(true);
      // Guard: bail if _teardown fired while awaiting the manifest so we don't
      // show a stale frame, set _dataReady, or spin an autoplay loop on a card
      // that is no longer attached.
      if (this._epoch !== epoch) return;
      this._hideBanner();
      const idx = this._lastMeasurementIndex();
      await this._ensureFrame(this._frames[idx].url);
      if (this._epoch !== epoch) return;
    }
    const idx = this._lastMeasurementIndex();
    this._showFrame(idx);
    this._prefetch(idx);
    this._timeline.hidden = this._config.timeline === false;
    this._playBtn.hidden = false;
    // Set only after the first frame is confirmed shown so a failed frame
    // fetch keeps _dataReady false and the timer retries the full _loadData.
    this._dataReady = true;
    this._updateAway();
    const mode = this._config.autoplay_mode;
    if ((mode === "window" || mode === "full") && !this._autoplayStarted) {
      this._autoplayStarted = true;
      this._startPlay(mode);
    }
  }

  async _refreshManifest(force) {
    // Captured before the awaits: _teardown bumps _epoch, and a response that
    // lands afterwards must not rewrite frames or resume playback.
    const epoch = this._epoch;
    let versions;
    try {
      versions = await this._api("product/output/versions.json");
    } catch (err) {
      if (this._epoch !== epoch) {
        return;
      }
      throw err;
    }
    if (this._epoch !== epoch) {
      return;
    }
    const version = versions["precipitation/animation"];
    if (!version) throw new Error("versions.json has no precipitation/animation entry");
    // Fetch lightning.json once per lightning version — BEFORE the animation
    // early-return: the two products version independently, and strike buckets
    // keep filling for minutes after first publication (live-verified
    // 2026-08-24), so a stalled animation version must not pin stale strikes.
    // Only when the overlay is configured — otherwise the display path (gated on
    // _lightningLayer) never uses it, so fetching it for every card would waste a
    // proxy request (up to ~0.5 MB during a storm) each refresh cycle.
    const lightningVersion = versions["lightning"];
    if (this._config.layer_lightning && lightningVersion && lightningVersion !== this._lightningVersion) {
      this._lightningVersion = lightningVersion; // prevent duplicate concurrent fetches
      const lightningEpoch = this._epoch;
      this._api(
        `product/output/lightning/version__${lightningVersion}/lightning.json`
      )
        .then((json) => {
          if (this._epoch !== lightningEpoch) {
            return;
          }
          this._lightningMap = parseLightning(json);
          if (this._dataReady) this._showLightningForFrame(this._frameIndex);
        })
        .catch(() => {
          if (this._epoch !== lightningEpoch) {
            return;
          }
          // Allow retry on the next manifest refresh.
          this._lightningVersion = null;
        });
    }
    if (!force && version === this._animVersion) return;
    let animation;
    try {
      animation = await this._api(
        `product/output/precipitation/animation/version__${version}/de/animation.json`
      );
    } catch (err) {
      if (this._epoch !== epoch) {
        return;
      }
      throw err;
    }
    if (this._epoch !== epoch) {
      return;
    }
    const pictures = animation.map_images?.[0]?.pictures || [];
    let frames = pictures
      .filter(
        (p) =>
          p.radar_url &&
          (p.data_type === "measurement" || p.data_type === "forecast")
      )
      .map((p) => {
        const f = {
          url: p.radar_url.replace(/^\/+/, ""),
          type: p.data_type,
          day: p.day,
          timepoint: p.timepoint,
          ts: p.timestamp,
        };
        // All 216 forecast frames carry overlay URLs; measurement frames do not.
        // Store them (leading slash stripped) so _showFrame can fetch them.
        if (p.data_type === "forecast") {
          if (p.snow_url) f.snow_url = p.snow_url.replace(/^\/+/, "");
          if (p.snowrain_url) f.snowrain_url = p.snowrain_url.replace(/^\/+/, "");
          if (p.freezingrain_url) f.freezingrain_url = p.freezingrain_url.replace(/^\/+/, "");
        }
        return f;
      })
      .sort((a, b) => a.ts - b.ts);
    if (!frames.length) throw new Error("no frames in animation.json");

    frames = this._applyTimeSpan(frames);
    const lang = this._lang;
    for (const f of frames) f.shortLabel = this._frameLabel(f, lang);

    const prevTs = this._frames[this._frameIndex]
      ? this._frames[this._frameIndex].ts
      : null;
    // Decided against the OLD frame list: was the card showing the latest
    // measurement before this refresh replaced the frames?
    const wasOnLatest =
      this._frames.length > 0 && this._frameIndex === this._lastMeasurementIndex();
    this._animVersion = version;
    this._frames = frames;
    const measCount = frames.filter((f) => f.type === "measurement").length;
    // Positions map TIME, not frame index: the cadence is mixed (5-min
    // measurement, 5/10-min forecast), so index fractions drift off the axis.
    this._t0 = frames[0].ts;
    this._span = Math.max(1, frames.at(-1).ts - this._t0);
    const lastMeas = frames.findLast((f) => f.type === "measurement");
    const measFrac = lastMeas ? (lastMeas.ts - this._t0) / this._span : 0;
    const b = (measFrac * 100).toFixed(2);
    this._tMeas.style.width = b + "%";
    this._tFc.style.width = (100 - Number(b)).toFixed(2) + "%";
    this._tNow.style.left = b + "%";
    this._tNow.hidden = measCount === frames.length;
    this._modeHint.hidden = measCount !== frames.length;
    this._renderLegend(animation.legend);
    this._buildTimelineLabels();

    // Keep the playhead on the same moment across a manifest rollover, and
    // redraw so a paused card stops showing the previous version's imagery:
    // RadarLayer keeps rendering the last url it was handed, so re-anchoring
    // the label/knob alone leaves stale pixels under a moved marker.
    if (prevTs != null) {
      // A resting card (not playing, not paused by an outage) rests on the
      // latest measurement: always without the slider, and with the slider
      // when it was already there. Otherwise keep the user's moment.
      const follow =
        !this._playing &&
        !this._pausedByFailure &&
        (this._config.timeline === false || wasOnLatest);
      const idx = follow ? this._lastMeasurementIndex() : this._reanchorIndex(prevTs);
      if (this._playing) {
        // Playback redraws every tick in its advance loop; a jump here would
        // fight it, so only re-anchor the markers and let the loop continue.
        this._frameIndex = idx;
        this._moveMarkers(idx);
      } else {
        this._jumpTo(idx); // ensures + shows the frame and prefetches
      }
    }
    if (this._playMode === "window") this._computeWindow();
    // A successful manifest refresh means the network is back: resume the mode
    // an earlier outage paused (no-op otherwise).
    this._maybeResumeAfterFailure();
  }

  /* past_hours / forecast_hours config: trim the timeline around the most
   * recent measurement. forecast_hours: 0 gives a measurement-only card. */
  _applyTimeSpan(frames) {
    const past = Number(this._config.past_hours);
    const forecast = Number(this._config.forecast_hours);
    const hasPast = Number.isFinite(past) && past >= 0;
    const hasForecast = Number.isFinite(forecast) && forecast >= 0;
    if (!hasPast && !hasForecast) return frames;
    const lastMeas = frames.findLast((f) => f.type === "measurement");
    const anchor = lastMeas ? lastMeas.ts : frames.at(-1).ts;
    const kept = frames.filter((f) => {
      if (f.type === "measurement") {
        return !hasPast || f.ts >= anchor - past * 3600;
      }
      return !hasForecast || f.ts <= anchor + forecast * 3600;
    });
    if (kept.length) return kept;
    return lastMeas ? [lastMeas] : frames.slice(-1);
  }

  _renderLegend(legend) {
    if (
      this._config.legend === false ||
      !Array.isArray(legend) ||
      !legend.length
    ) {
      this._legendEl.hidden = true;
      return;
    }
    const bands = [...legend].sort((a, b) => (b.min || 0) - (a.min || 0));
    this._cellsEl.textContent = "";
    for (const band of bands) {
      const cell = document.createElement("div");
      cell.className = "cell";
      const chip = document.createElement("i");
      chip.style.background = String(band.color);
      const tick = document.createElement("b");
      tick.textContent = String(band.min || 0);
      cell.appendChild(chip);
      cell.appendChild(tick);
      this._cellsEl.appendChild(cell);
    }
    this._legendEl.hidden = false;
    this._updateOverlayLegend();
  }

  _updateOverlayLegend() {
    if (!this._overlaySwatch) return;
    // Respect an explicit legend:false — the swatches live inside the legend
    // panel, so forcing it visible below would override the user's config.
    const legendOff = this._config?.legend === false;
    // Collect the enabled overlays (an existing layer is always shown).
    const active = legendOff
      ? []
      : OVERLAY_ORDER.filter((key) => this._overlayLayers[key]);
    const lightningOn = !legendOff && !!this._lightningLayer;
    this._overlaySwatch.textContent = "";
    if (!active.length && !lightningOn) {
      this._overlaySwatch.hidden = true;
      return;
    }
    for (const key of active) {
      const cell = document.createElement("div");
      cell.className = "cell";
      const chip = document.createElement("i");
      chip.style.background = OVERLAY_COLORS[key];
      const label = document.createElement("b");
      label.textContent = tr(this._lang, key);
      cell.appendChild(chip);
      cell.appendChild(label);
      this._overlaySwatch.appendChild(cell);
    }
    if (lightningOn) {
      const desc = findOverlay("lightning");
      const cell = document.createElement("div");
      cell.className = "cell";
      const chip = document.createElement("i");
      chip.style.background = desc ? desc.color : "#FFFF00";
      chip.style.borderRadius = "50%";
      const label = document.createElement("b");
      label.textContent = tr(this._lang, "lightning");
      cell.appendChild(chip);
      cell.appendChild(label);
      this._overlaySwatch.appendChild(cell);
    }
    this._overlaySwatch.hidden = false;
    // Ensure the parent legend panel is visible (legend may be from a manifest
    // with no rate bands but the user still wants overlay swatches).
    if (this._legendEl) this._legendEl.hidden = false;
  }

  /* Hour labels sit right of a small separator at each 6-h mark; the date
   * label sits right of the day-change line, which runs continuously from
   * the bottom of the date row up through the hour row.
   *
   * Separators are positioned in pixels (not percentages) to snap to the
   * device pixel grid and render at consistent thickness. Positions are
   * recomputed on resize to stay aligned with labels when the card width
   * changes. */
  _buildTimelineLabels() {
    if (!this._config.time_axis || this._frames.length < 2) return;
    const frames = this._frames;
    const lang = this._lang;
    const t0 = frames[0].ts;
    const t1 = frames.at(-1).ts;
    const span = t1 - t0;
    const rowWidth = this._hoursRow.offsetWidth;
    this._hoursRow.textContent = "";
    this._datesRow.textContent = "";
    const firstHour = Math.ceil(t0 / 3600) * 3600;
    for (let t = firstHour; t <= t1; t += 3600) {
      const d = new Date(t * 1000);
      if (d.getHours() % 6 !== 0) continue;
      const percentX = ((t - t0) / span) * 100;
      if (percentX < 0.5 || percentX > 91) continue; // left-aligned labels need room
      if (d.getHours() !== 0) {
        // midnight gets the continuous day line instead of a short one
        const sep = document.createElement("div");
        sep.className = "hsep";
        sep.style.left = Math.round(percentX / 100 * rowWidth) + "px";
        this._hoursRow.appendChild(sep);
      }
      const b = document.createElement("b");
      b.style.left = (Math.round(percentX / 100 * rowWidth) + 4) + "px";
      b.textContent = String(d.getHours()).padStart(2, "0") + ":00";
      this._hoursRow.appendChild(b);
    }
    let t = t0;
    let first = true;
    while (t <= t1) {
      const ds = new Date(t * 1000);
      ds.setHours(0, 0, 0, 0);
      const dayStart = ds.getTime() / 1000;
      // Next local midnight by calendar arithmetic, not +86400s: on a DST
      // fall-back day midnight + 86400s is 23:00 of the same local day, so
      // the next iteration snaps back to the same midnight and the loop
      // spins forever (issue #66). setDate(+1) crosses the real day boundary
      // regardless of the day's length, and fixes the spring-forward day's
      // 01:00 separator offset for free.
      const nd = new Date(dayStart * 1000);
      nd.setDate(nd.getDate() + 1);
      nd.setHours(0, 0, 0, 0);
      const dayEnd = nd.getTime() / 1000;
      const visStart = Math.max(dayStart, t0);
      const visEnd = Math.min(dayEnd, t1);
      const width = ((visEnd - visStart) / span) * 100;
      const percentX = ((visStart - t0) / span) * 100;
      if (!first) {
        const sep = document.createElement("div");
        sep.className = "daysep";
        sep.style.left = Math.round(percentX / 100 * rowWidth) + "px";
        this._datesRow.appendChild(sep);
      }
      if (width >= 4) {
        const d = new Date(visStart * 1000);
        const b = document.createElement("b");
        const pixelOffset = Math.round(percentX / 100 * rowWidth);
        b.style.left = first ? "0" : (pixelOffset + 5) + "px";
        const wd = weekdayShort(visStart, lang);
        b.textContent =
          width < 8
            ? wd
            : wd +
              " " +
              String(d.getDate()).padStart(2, "0") +
              ".";
        this._datesRow.appendChild(b);
      }
      first = false;
      if (dayEnd <= t) break; // cheap insurance against any non-advancing step
      t = dayEnd;
    }
  }

  _lastMeasurementIndex() {
    for (let i = this._frames.length - 1; i >= 0; i--) {
      if (this._frames[i].type === "measurement") return i;
    }
    return this._frames.length - 1;
  }

  // Where the playhead lands after a manifest rollover. Usually the frame
  // nearest the moment we were showing. But a card paused for hours can sit
  // on a moment that has since scrolled off the (trimmed) timeline; the
  // nearest frame is then an unrelated edge frame, so a paused card snaps to
  // the latest measurement rather than showing a stale-but-wrong moment. A
  // playing card always tracks the nearest frame so its advance loop resumes
  // from the same position.
  _reanchorIndex(prevTs) {
    const nearest = this._nearestIndexByTs(prevTs);
    if (this._playing) return nearest;
    const first = this._frames[0];
    const last = this._frames.at(-1);
    if (!first || !last) return nearest;
    if (prevTs < first.ts || prevTs > last.ts) return this._lastMeasurementIndex();
    return nearest;
  }

  _nearestIndexByTs(ts) {
    let best = 0;
    let bestDiff = Infinity;
    for (let i = 0; i < this._frames.length; i++) {
      const diff = Math.abs(this._frames[i].ts - ts);
      if (diff < bestDiff) {
        bestDiff = diff;
        best = i;
      }
    }
    return best;
  }

  _startRefreshTimer() {
    if (this._refreshTimer) clearInterval(this._refreshTimer);
    this._refreshTimer = setInterval(async () => {
      try {
        if (this._dataReady) {
          await this._refreshManifest(false);
        } else {
          await this._loadData(); // initial load failed — keep retrying
        }
      } catch (err) {
        // Degraded state stays; next tick retries. Existing frames keep
        // playing from cache even when the manifest refresh fails.
        // Re-show the banner if the retry _loadData also fails mid-fetch
        // (e.g. frame 502 after manifest succeeded) so the user sees it.
        if (!this._dataReady) this._showBanner(tr(this._lang, "data_unavailable"));
      }
    }, REFRESH_INTERVAL_MS);
  }

  _cacheGet(url) {
    return SHARED_DECODE_CACHE.get(url);
  }

  _cachePut(url, areas) {
    SHARED_DECODE_CACHE.put(url, areas);
  }

  // When bestEffort is true (overlay frames): keep the retry backoff so a
  // persistently-failing URL doesn't get refetched on every tick/prefetch, but
  // skip fail-streak accounting, 404 manifest refresh, and failure-pause — only
  // radar_url drives degradation/recovery; overlay failures are swallowed by
  // callers so they never pause playback or trigger the banner.
  _ensureFrame(url, { bestEffort = false } = {}) {
    const cached = this._cacheGet(url);
    if (cached) return Promise.resolve(cached);
    const pending = this._pending.get(url);
    if (pending) return pending;
    // Back off a recently failed frame: the playback loop asks for the same
    // url every ~300 ms, so without this a router reboot would burn the whole
    // fail streak in ~2 s and hammer the network. Hold the current frame and
    // let the next real attempt wait out FRAME_RETRY_BACKOFF_MS.
    const until = this._retryAfter.get(url);
    if (until != null && Date.now() < until) {
      return Promise.reject(new Error("frame retry backoff"));
    }
    // Captured when the fetch starts. _teardown clears the shared cache and
    // may attach a new generation before this promise settles; applying the
    // result then would refill the cache or move the new card's banner.
    const epoch = this._epoch;
    const p = this._api(url)
      .then((frame) => {
        if (this._epoch !== epoch) {
          return;
        }
        const areas = decodeFrame(frame);
        this._pending.delete(url);
        this._retryAfter.delete(url);
        this._cachePut(url, areas);
        if (!bestEffort) {
          this._failStreak = 0;
          if (this._dataReady) this._hideBanner();
          // Network is back: resume the mode the outage paused, if any.
          this._maybeResumeAfterFailure();
        }
        return areas;
      })
      .catch((err) => {
        if (this._epoch !== epoch) {
          throw err;
        }
        this._pending.delete(url);
        this._retryAfter.set(url, Date.now() + FRAME_RETRY_BACKOFF_MS);
        this._pruneRetryAfter();
        if (!bestEffort) {
          this._failStreak += 1;
          // A vanished frame usually means the manifest rolled over upstream.
          if (this._is404(err)) this._refreshAfter404();
          if (this._failStreak >= FAIL_STREAK_LIMIT) this._beginFailurePause();
        }
        throw err;
      });
    this._pending.set(url, p);
    return p;
  }

  // Keep _retryAfter from growing without bound over a long-running card:
  // frames roll off the manifest, so drop entries whose backoff has expired.
  _pruneRetryAfter() {
    if (this._retryAfter.size <= 128) return;
    const now = Date.now();
    for (const [u, t] of this._retryAfter) {
      if (t <= now) this._retryAfter.delete(u);
    }
  }

  _is404(err) {
    return (
      (err && (err.status_code === 404 || err.code === 404)) ||
      /404/.test(String((err && (err.message || err.error)) || ""))
    );
  }

  _refreshAfter404() {
    const now = Date.now();
    if (now - this._lastManifest404Refresh < 60000) return;
    this._lastManifest404Refresh = now;
    this._refreshManifest(true).catch(() => {});
  }

  /* ---------- failure recovery ---------- */

  // Fail streak crossed the limit. Pause, but remember the active loop so a
  // later successful fetch or manifest refresh can restart it (defect: an
  // autoplay wall tablet used to stay frozen forever after a short outage).
  _beginFailurePause() {
    if (this._playing && (this._playMode === "window" || this._playMode === "full")) {
      this._pausedByFailure = this._playMode;
      this._pause();
      this._startRecoveryTimer();
    }
    this._showBanner(tr(this._lang, "frames_retrying"));
  }

  // Called from both recovery signals the issue names: a first successful
  // frame fetch (_ensureFrame) and a successful manifest refresh. No-op unless
  // an outage paused us and the user has not since taken manual control.
  _maybeResumeAfterFailure() {
    const mode = this._pausedByFailure;
    if (!mode || this._playing) return;
    this._pausedByFailure = null;
    this._stopRecoveryTimer();
    this._hideBanner();
    this._startPlay(mode);
  }

  // User took manual control (play button or scrub): never auto-resume a
  // stale mode on top of their choice.
  _clearFailureRecovery() {
    this._pausedByFailure = null;
    this._stopRecoveryTimer();
    this._updateAway();
  }

  // While failure-paused the RAF loop is gone and the manifest timer only
  // fires every 5 min, so probe on a shorter cadence. A live probe reaching
  // the network resumes via _maybeResumeAfterFailure and stops this timer.
  _startRecoveryTimer() {
    if (this._recoveryTimer) return;
    this._recoveryTimer = setInterval(() => {
      this._refreshManifest(true).catch(() => {});
      const f = this._frames[this._frameIndex];
      if (f) this._ensureFrame(f.url).catch(() => {});
    }, RECOVERY_INTERVAL_MS);
  }

  _stopRecoveryTimer() {
    if (this._recoveryTimer) {
      clearInterval(this._recoveryTimer);
      this._recoveryTimer = null;
    }
  }

  /* ---------- playback ---------- */

  /* The play button cycles: paused -> window (the configured relevant
   * range around now, looping) -> full timeline -> paused. */
  _togglePlay() {
    // Manual control overrides any pending failure auto-resume.
    this._clearFailureRecovery();
    if (this._playMode === "window") this._startPlay("full");
    else if (this._playMode === "full") {
      this._pause();
      // Without the slider there is no way back to the current image.
      if (this._config.timeline === false) this._jumpTo(this._lastMeasurementIndex());
    } else this._startPlay("window");
  }

  _computeWindow() {
    const lastMeas = this._frames[this._lastMeasurementIndex()];
    const now = lastMeas ? lastMeas.ts : this._t0;
    const past = Number(this._config.play_past_hours);
    const fc = Number(this._config.play_forecast_hours);
    let endTs = now + (Number.isFinite(fc) ? fc : 8) * 3600;
    // play_forecast_until ("HH:MM"): play at least until the next
    // occurrence of that clock time - the longer of the two bounds wins.
    const until = this._config.play_forecast_until;
    if (typeof until === "string" && /^\d{1,2}:\d{2}/.test(until)) {
      const parts = until.split(":");
      const d = new Date(now * 1000);
      d.setHours(Number(parts[0]), Number(parts[1]), 0, 0);
      let ts = d.getTime() / 1000;
      if (ts <= now) {
        // Calendar arithmetic, not +86400s: a clock change makes that day 23h/25h.
        d.setDate(d.getDate() + 1);
        d.setHours(Number(parts[0]), Number(parts[1]), 0, 0);
        ts = d.getTime() / 1000;
      }
      if (ts > endTs) endTs = ts;
    }
    this._winStart = this._nearestIndexByTs(
      now - (Number.isFinite(past) ? past : 1) * 3600
    );
    this._winEnd = this._nearestIndexByTs(endTs);
    if (this._winEnd <= this._winStart) {
      this._winStart = 0;
      this._winEnd = this._frames.length - 1;
    }
  }

  _startPlay(mode) {
    if (!this._frames.length) return;
    if (this._raf) cancelAnimationFrame(this._raf);
    this._playMode = mode;
    this._playing = true;
    if (mode === "window") {
      this._computeWindow();
      this._jumpTo(this._winStart);
    }
    this._updatePlayBtn();
    this._updateAway();
    this._lastStepTs = performance.now();
    const loop = (ts) => {
      if (!this._playing) return;
      this._raf = requestAnimationFrame(loop);
      if (ts - this._lastStepTs >= this._frameDurationMs()) {
        this._lastStepTs = ts;
        this._advance();
      }
    };
    this._raf = requestAnimationFrame(loop);
  }

  _pause() {
    this._playing = false;
    this._playMode = "paused";
    if (this._raf) cancelAnimationFrame(this._raf);
    this._raf = null;
    this._updatePlayBtn();
    this._updateAway();
  }

  /* ---------- "away" from the latest measurement (issue #290) ----------
   * Away: data loaded, not playing, not paused by an outage, and showing
   * something other than the latest measurement. This one function decides
   * it and keeps the Now button and the return timer in step; it runs
   * wherever the frame index, the play state or _dataReady changes. */

  _isAway() {
    return (
      this._dataReady &&
      this._frames.length > 0 &&
      !this._playing &&
      !this._pausedByFailure &&
      this._frameIndex !== this._lastMeasurementIndex()
    );
  }

  // `restart` re-arms an already running countdown (re-attach, touch).
  _updateAway(restart = false) {
    const away = this._isAway();
    if (this._nowBtn && this._nowBtn.hidden === away) this._nowBtn.hidden = !away;
    if (!away || this._detached) {
      this._clearReturnTimer();
      return;
    }
    if (restart || !this._returnTimer) this._armReturnTimer();
  }

  _armReturnTimer() {
    this._clearReturnTimer();
    this._returnTimer = setTimeout(() => this._onReturnTimer(), RETURN_TO_NOW_MS);
  }

  _clearReturnTimer() {
    if (this._returnTimer) {
      clearTimeout(this._returnTimer);
      this._returnTimer = null;
    }
  }

  _onReturnTimer() {
    this._returnTimer = null;
    if (!this._isAway() || this._detached) return;
    // A finger is still on the slider: wait another round instead of moving
    // the card under it.
    if (this._trackScrubbing) {
      this._armReturnTimer();
      return;
    }
    this._goToNow();
  }

  // A touch only matters while a countdown is running.
  _restartReturnTimer() {
    if (this._returnTimer) this._armReturnTimer();
  }

  // Jump to the latest measurement and stay paused (never starts playback).
  _goToNow() {
    this._clearFailureRecovery();
    this._pause();
    this._jumpTo(this._lastMeasurementIndex());
  }

  _updatePlayBtn() {
    if (!this._playBtn) return;
    if (!this._playing) {
      this._playBtn.innerHTML = PLAY_SVG;
      return;
    }
    const badge =
      this._playMode === "window"
        ? `${Number(this._config.play_forecast_hours) || 8}h`
        : "all";
    this._playBtn.innerHTML = `${PAUSE_SVG}<b class="mode">${badge}</b>`;
  }

  _jumpTo(idx) {
    const f = this._frames[idx];
    if (!f) return;
    this._frameIndex = idx;
    this._moveMarkers(idx);
    this._ensureFrame(f.url)
      .then(() => {
        if (this._frameIndex === idx) this._showFrame(idx);
      })
      .catch(() => {});
    this._prefetch(idx);
  }

  _advance() {
    if (!this._frames.length) return;
    let next = this._frameIndex + this._strideN();
    if (this._playMode === "window") {
      if (next > this._winEnd) next = this._winStart;
    } else {
      next = next % this._frames.length;
    }
    const f = this._frames[next];
    if (!f) return;
    const areas = this._cacheGet(f.url);
    if (!areas) {
      // Hold the current frame until the next one is decoded.
      this._ensureFrame(f.url).catch(() => {});
      return;
    }
    this._showFrame(next);
    this._prefetch(next);
  }

  _onScrub(idx) {
    // Scrubbing is a manual pause; never auto-resume over it.
    this._clearFailureRecovery();
    this._pause();
    this._scrubTarget = idx;
    const f = this._frames[idx];
    if (!f) return;
    if (this._cacheGet(f.url)) {
      this._showFrame(idx);
      this._prefetch(idx);
      return;
    }
    this._moveMarkers(idx); // markers track the finger even before decode
    this._ensureFrame(f.url)
      .then(() => {
        if (this._scrubTarget === idx) {
          this._showFrame(idx);
          this._prefetch(idx);
        }
      })
      .catch(() => {});
  }

  _prefetch(idx) {
    const s = this._strideN();
    const upcoming = [];
    if (this._playMode === "window" && this._winEnd !== undefined) {
      // In window mode wrap within [_winStart, _winEnd] so near the window end
      // we warm the loop-start frames instead of out-of-window frames.
      const len = this._winEnd - this._winStart + 1;
      if (len <= 0) return;
      for (let k = 1; k <= PREFETCH_AHEAD; k++) {
        const pos = ((idx - this._winStart + k * s) % len + len) % len;
        const f = this._frames[this._winStart + pos];
        if (f) { this._ensureFrame(f.url).catch(() => {}); upcoming.push(f); }
      }
    } else {
      for (let k = 1; k <= PREFETCH_AHEAD; k++) {
        const f = this._frames[(idx + k * s) % this._frames.length];
        if (f) { this._ensureFrame(f.url).catch(() => {}); upcoming.push(f); }
      }
    }
    // Prefetch overlay frames for upcoming positions, best-effort.
    for (const key of OVERLAY_ORDER) {
      if (!this._overlayLayers[key]) continue;
      for (const f of upcoming) {
        const url = f[OVERLAY_URL_KEY[key]];
        if (url) this._ensureFrame(url, { bestEffort: true }).catch(() => {});
      }
    }
  }

  _showFrame(idx) {
    const f = this._frames[idx];
    const areas = this._cacheGet(f.url);
    if (!areas || !this._radar) return;
    this._frameIndex = idx;
    this._radar.setFrame(f.url, areas);
    this._moveMarkers(idx);
    this._showOverlaysForFrame(idx);
    this._showLightningForFrame(idx);
  }

  _showLightningForFrame(idx) {
    const layer = this._lightningLayer;
    if (!layer) return;
    if (!this._lightningMap) {
      layer.setStrikes([]);
      return;
    }
    const f = this._frames[idx];
    if (!f || f.type !== "measurement") {
      // Lightning overlay is empty on forecast frames (strikes are only in past buckets).
      layer.setStrikes([]);
      return;
    }
    const next = this._frames[idx + 1];
    layer.setStrikes(strikesForFrame(this._lightningMap, f.ts, next?.ts));
  }

  _showOverlaysForFrame(idx) {
    const f = this._frames[idx];
    if (!f) return;
    for (const key of OVERLAY_ORDER) {
      const layer = this._overlayLayers[key];
      if (!layer) continue;
      const url = f[OVERLAY_URL_KEY[key]];
      if (!url) {
        // Measurement frame or frame without this overlay — clear the canvas.
        layer.setFrame(null, null);
        continue;
      }
      const areas = this._cacheGet(url);
      if (areas) {
        layer.setFrame(url, areas);
      } else {
        // Fetch best-effort; draw when ready if the playhead still matches.
        this._ensureFrame(url, { bestEffort: true })
          .then((a) => { if (this._frameIndex === idx) layer.setFrame(url, a); })
          .catch(() => {});
      }
    }
  }

  /* Track fill, knob and label for idx. */
  _moveMarkers(idx) {
    const f = this._frames[idx];
    if (!f) return;
    this._frameIndex = idx;
    this._updateLabel();
    const frac = this._span ? (f.ts - this._t0) / this._span : 0;
    const pct = (frac * 100).toFixed(2) + "%";
    this._tElapsed.style.width = pct;
    this._knob.style.left = pct;
    this._updateAway();
  }

  _updateLabel() {
    const f = this._frames[this._frameIndex];
    if (!f || !this._label) return;
    const type = tr(this._lang, f.type === "measurement" ? "measurement" : "forecast");
    // shortLabel is precomputed at manifest-parse time; fall back for safety.
    const mainText = f.shortLabel || this._frameLabel(f);
    const large = !!this._config.large_label;
    this._label.classList.toggle("large", large);
    // Only write textContent when the value actually changed to avoid layout thrash.
    if (this._labelL1 && this._labelL1.textContent !== mainText) this._labelL1.textContent = mainText;
    if (this._labelL2) {
      this._labelL2.hidden = !large;
      // Compact label: chip color already tells measurement vs forecast.
      if (large && this._labelL2.textContent !== type) this._labelL2.textContent = type;
    }
    this._label.dataset.type = f.type;
    this._label.hidden = false;
  }

  /* ---------- status UI ---------- */

  _showBanner(message) {
    if (!this._banner) return;
    this._banner.textContent = message;
    this._banner.hidden = false;
  }

  _hideBanner() {
    if (this._banner) this._banner.hidden = true;
  }

  _showError(message) {
    const el = this.shadowRoot?.getElementById("error");
    if (el) {
      el.textContent = `MeteoSwiss Radar: ${message}`;
      el.hidden = false;
    }
  }

  _api(path) {
    return this._hass.callApi("GET", `${PROXY_BASE}/${path}`);
  }
}


/* ---------- visual config editor ----------
 * Follows the weather-station-card editor pattern: basics always
 * visible on top, everything else in collapsible ha-expansion-panels
 * whose headers carry an icon, the section title, a one-line state
 * summary readable while collapsed, and a per-section reset button. */

const EDITOR_LABELS = {
  height: "Map height (px)",
  zoom: "Initial zoom",
  frame_duration: "Frame duration (ms)",
  frame_stride: "Frame stride",
  past_hours: "History (h)",
  forecast_hours: "Forecast (h)",
  autoplay_mode: "Autoplay on open",
  play_past_hours: "Window: history (h)",
  play_forecast_hours: "Window: forecast (h)",
  play_forecast_until: "Window: at least until (HH:MM, optional)",
  legend: "Legend",
  attribution: "Attribution",
  time_axis: "Time labels",
  timeline: "Timeline",
  large_label: "Large time label",
  ...Object.fromEntries(OVERLAYS.map(o => [o.cfgKey, `${o.label} overlay`])),
  use_other_location: "Use another location",
  follow_user: "Follow me in the Home Assistant app",
  center_entity: "Follow a person or device (optional)",
  query: "Place",
  location: "",
};

// Location panel (issue #261), same pattern as weather-station-card's.
// Editor-only: the card itself never calls the geocoder (ADR-0012).
const LOCATION_TEXT = {
  title: "Location",
  home: "Home, as set in Home Assistant",
  homeUnset: "not set",
  search: "Search",
  searching: "Searching…",
  noResult: "No place found. Try another spelling or set the point on the map.",
  error: "Place search failed. Try again, or set the point on the map.",
  attribution: "Place search: Open-Meteo (GeoNames data, CC BY 4.0).",
};

// https://open-meteo.com/en/docs/geocoding-api: GET, no key, CORS-enabled;
// `results` (absent when nothing matches) carries name, admin1, country,
// latitude, longitude.
const GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search";

// Generate editor defaults from OVERLAYS: all layers start disabled.
const EDITOR_DEFAULTS = {
  height: 400,
  zoom: 8,
  frame_duration: 300,
  frame_stride: 1,
  autoplay_mode: "off",
  play_past_hours: 1,
  play_forecast_hours: 8,
  legend: true,
  attribution: true,
  time_axis: true,
  timeline: true,
  large_label: true,
  // Layers: false = layer off; true = layer fetched and shown (config-only
  // switching, issue #131 — no on-card toggles; legacy layer_<x>_on keys are ignored).
  ...Object.fromEntries(OVERLAYS.map(o => [o.cfgKey, false])),
};

const BASICS_SCHEMA = [
  {
    type: "grid",
    name: "",
    schema: [
      { name: "height", selector: { number: { min: 200, max: 900, step: 10, mode: "box" } } },
      { name: "zoom", selector: { number: { min: 6, max: 14, step: 0.5, mode: "box" } } },
    ],
  },
];

const AUTOPLAY_FIELD = {
  name: "autoplay_mode",
  selector: {
    select: {
      mode: "dropdown",
      options: [
        { value: "off", label: "Off — start paused" },
        { value: "window", label: "Window — play the configured range on open" },
        { value: "full", label: "Full — play the whole timeline on open" },
      ],
    },
  },
};

const WINDOW_GRID = {
  type: "grid",
  name: "",
  schema: [
    { name: "play_past_hours", selector: { number: { min: 0, max: 12, step: 0.5, mode: "box" } } },
    { name: "play_forecast_hours", selector: { number: { min: 0, max: 33, step: 0.5, mode: "box" } } },
  ],
};

const WINDOW_UNTIL_FIELD = {
  name: "play_forecast_until",
  selector: { text: {} },
};

const SPEED_GRID = {
  type: "grid",
  name: "",
  schema: [
    { name: "frame_duration", selector: { number: { min: 100, max: 1500, step: 50, mode: "box" } } },
    { name: "frame_stride", selector: { number: { min: 1, max: 6, step: 1, mode: "box" } } },
  ],
};

// Empty means the full range, so these two have no EDITOR_DEFAULTS entry and
// the schema carries no default: clearing a field removes the key (_emit
// drops empty values), 0 is kept.
const RANGE_GRID = {
  type: "grid",
  name: "",
  schema: [
    { name: "past_hours", selector: { number: { min: 0, max: 12, step: 0.5, mode: "box" } } },
    { name: "forecast_hours", selector: { number: { min: 0, max: 33, step: 0.5, mode: "box" } } },
  ],
};

// Summary line of the "Timeline range" section; "all" marks an unset side.
function rangeSummary(data) {
  const set = (v) => v !== undefined && v !== null && v !== "";
  if (!set(data.past_hours) && !set(data.forecast_hours)) return "Full range";
  const past = set(data.past_hours) ? `${data.past_hours} h` : "all";
  const fc = set(data.forecast_hours) ? `${data.forecast_hours} h` : "all";
  return `−${past} → +${fc}`;
}

const EDITOR_SECTIONS = [
  {
    key: "playback",
    icon: "mdi:play-circle-outline",
    title: "Playback",
    reset: [
      "autoplay_mode",
      "play_past_hours",
      "play_forecast_hours",
      "play_forecast_until",
      "frame_duration",
      "frame_stride",
      "autoplay",
    ],
    // Window bounds only make sense in window mode - the schema is
    // rebuilt when the autoplay mode changes.
    buildSchema: (data) => [
      AUTOPLAY_FIELD,
      ...(data.autoplay_mode === "window" ? [WINDOW_GRID, WINDOW_UNTIL_FIELD] : []),
      SPEED_GRID,
    ],
  },
  {
    key: "range",
    icon: "mdi:timeline-clock-outline",
    title: "Timeline range",
    reset: ["past_hours", "forecast_hours"],
    schema: [RANGE_GRID],
  },
  {
    key: "display",
    icon: "mdi:eye-outline",
    title: "Display",
    reset: ["legend", "attribution", "time_axis", "timeline", "large_label"],
    chips: [
      { key: "legend", label: "Legend" },
      { key: "attribution", label: "Attribution" },
      { key: "time_axis", label: "Time labels" },
      { key: "timeline", label: "Timeline" },
      { key: "large_label", label: "Large label" },
    ],
  },
  {
    key: "layers",
    icon: "mdi:layers-outline",
    title: "Layers",
    reset: [
      ...OVERLAYS.map(o => o.cfgKey),
      // Legacy auto-on keys: no longer read, but reset still cleans them from old YAML.
      "layer_snow_on", "layer_snowrain_on", "layer_freezing_rain_on", "layer_lightning_on",
    ],
    // defaultOff: true → chip shows ON when value === true (default is false = hidden).
    chips: OVERLAYS.map(o => ({ key: o.cfgKey, label: o.label, defaultOff: true })),
  },
];

class MeteoSwissRadarCardEditor extends HTMLElement {
  setConfig(config) {
    this._config = config || {};
    this._render();
    this._updateForms();
  }

  set hass(hass) {
    this._hass = hass;
    if (this._forms) for (const f of this._forms) f.hass = hass;
    this._updateLocation();
  }

  connectedCallback() {
    this._render();
    this._updateForms();
  }

  _data() {
    return { ...EDITOR_DEFAULTS, ...this._config };
  }

  _emit(config) {
    for (const key of Object.keys(config)) {
      if (
        config[key] === undefined || config[key] === null || config[key] === "" ||
        // Drop keys left at their default so we do not bloat the user's YAML
        // and future default changes still reach them. Non-default values
        // (including booleans set to false) survive the strict equality check.
        (key in EDITOR_DEFAULTS && config[key] === EDITOR_DEFAULTS[key])
      ) {
        delete config[key];
      }
    }
    this._config = config;
    this._updateForms();
    this.dispatchEvent(
      new CustomEvent("config-changed", {
        detail: { config },
        bubbles: true,
        composed: true,
      })
    );
  }

  _makeForm(schema, def) {
    const form = document.createElement("ha-form");
    form.computeLabel = (item) => EDITOR_LABELS[item.name] || item.name;
    if (schema) form.schema = schema;
    if (def) form._sectionDef = def;
    form.addEventListener("value-changed", (ev) => {
      // Every form is fed the full data object, so the emitted value is
      // the full config with this form's change applied.
      this._emit({ type: this._config.type, ...ev.detail.value });
    });
    this._forms.push(form);
    return form;
  }

  _resetSection(def) {
    const config = { ...this._config };
    for (const key of def.reset) delete config[key];
    this._emit(config);
  }

  _render() {
    if (!this._config || !this.isConnected || this._built) return;
    this._built = true;
    this._forms = [];
    this._summaryEls = {};
    this.textContent = "";
    const style = document.createElement("style");
    style.textContent = `
      .msr-basics { display: block; margin-bottom: 14px; }
      ha-expansion-panel.msr-panel { display: block; margin-bottom: 8px; }
      .msr-head { display: flex; align-items: center; gap: 10px; width: 100%; padding: 2px 0; }
      .msr-head ha-icon { color: var(--secondary-text-color); }
      .msr-titles { flex: 1; min-width: 0; }
      .msr-title { font-size: 14px; font-weight: 500; }
      .msr-summary { font-size: 12px; color: var(--secondary-text-color); }
      .msr-body { padding: 12px 8px 8px; }
      .msr-chips { display: flex; flex-wrap: wrap; gap: 8px; }
      .msr-chip {
        border: 1px solid var(--divider-color, #c3ccd1); border-radius: 16px;
        padding: 7px 14px; font-size: 13px; cursor: pointer; user-select: none;
        color: var(--primary-text-color, #333); background: transparent;
        font-family: inherit; line-height: 1;
      }
      .msr-chip.on {
        background: var(--primary-color, #03a9f4); color: #fff;
        border-color: var(--primary-color, #03a9f4);
      }
      .msr-note { font-size: 12px; color: var(--secondary-text-color); }
      .msr-home { font-size: 13px; margin-bottom: 8px; }
      .msr-search { display: flex; align-items: flex-end; gap: 8px; }
      .msr-search ha-form { flex: 1; min-width: 0; }
      .msr-search .msr-chip { margin-bottom: 8px; }
      .msr-results { display: flex; flex-direction: column; gap: 4px; margin: 4px 0 8px; }
      .msr-results .msr-chip { text-align: left; border-radius: 8px; line-height: 1.3; }
      .msr-status { margin: 4px 0 8px; }
      .msr-status:empty { display: none; }
      .msr-attrib { margin-top: 10px; }
    `;
    this.appendChild(style);

    this.appendChild(this._makeLocationPanel());

    const basics = this._makeForm(BASICS_SCHEMA);
    basics.classList.add("msr-basics");
    this.appendChild(basics);

    for (const def of EDITOR_SECTIONS) {
      const { panel, body } = this._makePanel(def, () => this._resetSection(def));
      body.appendChild(
        def.chips ? this._makeChips(def) : this._makeForm(def.schema, def)
      );
      this.appendChild(panel);
    }
    this._updateLocation();
  }

  // An expansion panel whose header carries the icon, the title, the
  // one-line summary (stored in _summaryEls[def.key]) and a reset button.
  _makePanel(def, onReset) {
    const panel = document.createElement("ha-expansion-panel");
    panel.className = "msr-panel";
    panel.outlined = true;

    const head = document.createElement("div");
    head.slot = "header";
    head.className = "msr-head";
    const icon = document.createElement("ha-icon");
    icon.icon = def.icon;
    const titles = document.createElement("div");
    titles.className = "msr-titles";
    const title = document.createElement("div");
    title.className = "msr-title";
    title.textContent = def.title;
    const summary = document.createElement("div");
    summary.className = "msr-summary";
    titles.appendChild(title);
    titles.appendChild(summary);
    this._summaryEls[def.key] = summary;
    const reset = document.createElement("ha-icon-button");
    reset.title = "Reset section to defaults";
    const resetIcon = document.createElement("ha-icon");
    resetIcon.icon = "mdi:restore";
    reset.appendChild(resetIcon);
    reset.addEventListener("click", (ev) => {
      ev.stopPropagation(); // the header itself toggles the panel
      onReset();
    });
    head.appendChild(icon);
    head.appendChild(titles);
    head.appendChild(reset);
    panel.appendChild(head);

    const body = document.createElement("div");
    body.className = "msr-body";
    panel.appendChild(body);
    panel.expanded = true;
    return { panel, body };
  }

  /* ---------- Location panel (issue #261) ----------
   * The switch, not the map, decides whether `center` exists: off removes
   * it, on presets it to the HA home. _locOther keeps the fields open when
   * the switch is on but HA has no home to preset (nothing is written then).
   * The place search runs on the Search button only. */

  _makeLocationPanel() {
    const def = { key: "location", icon: "mdi:map-marker", title: LOCATION_TEXT.title };
    const { panel, body } = this._makePanel(def, () => this._setUseOther(false));
    this._locPanel = panel;

    this._locHomeEl = document.createElement("div");
    this._locHomeEl.className = "msr-home";
    body.appendChild(this._locHomeEl);

    this._locSwitchForm = this._makeLocalForm(
      [{ name: "use_other_location", selector: { boolean: {} } }],
      (value) => this._setUseOther(value.use_other_location === true),
    );
    body.appendChild(this._locSwitchForm);

    // Each control writes its own key; off / cleared removes it.
    this._followUserForm = this._makeLocalForm(
      [{ name: "follow_user", selector: { boolean: {} } }],
      (value) => this._setConfigKey("follow_user", value.follow_user === true ? true : undefined),
    );
    body.appendChild(this._followUserForm);
    this._followEntityForm = this._makeLocalForm(
      [{
        name: "center_entity",
        selector: { entity: { domain: ["person", "device_tracker", "zone"] } },
      }],
      (value) => this._setConfigKey(
        "center_entity",
        typeof value.center_entity === "string" && value.center_entity
          ? value.center_entity
          : undefined,
      ),
    );
    body.appendChild(this._followEntityForm);

    const fields = document.createElement("div");
    this._locFieldsEl = fields;

    const search = document.createElement("div");
    search.className = "msr-search";
    this._locQuery = "";
    // Typing only remembers the text; no request until Search is clicked.
    this._locQueryForm = this._makeLocalForm(
      [{ name: "query", selector: { text: {} } }],
      (value) => {
        this._locQuery = value.query == null ? "" : String(value.query);
        this._locQueryForm.data = { query: this._locQuery };
      },
    );
    this._locQueryForm.data = { query: "" };
    search.appendChild(this._locQueryForm);
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "msr-chip";
    btn.textContent = LOCATION_TEXT.search;
    btn.addEventListener("click", () => {
      this._searchPlace().catch(() => {});
    });
    this._locSearchBtn = btn;
    search.appendChild(btn);
    fields.appendChild(search);

    this._locStatusEl = document.createElement("div");
    this._locStatusEl.className = "msr-note msr-status";
    fields.appendChild(this._locStatusEl);
    this._locResultsEl = document.createElement("div");
    this._locResultsEl.className = "msr-results";
    fields.appendChild(this._locResultsEl);

    this._locMapForm = this._makeLocalForm(
      [{ name: "location", selector: { location: {} } }],
      (value) => {
        const loc = value.location;
        const lat = Number(loc?.latitude);
        const lon = Number(loc?.longitude);
        if (!Number.isFinite(lat) || !Number.isFinite(lon)) return;
        this._setCenter([lat, lon]);
      },
    );
    fields.appendChild(this._locMapForm);
    body.appendChild(fields);

    const attrib = document.createElement("div");
    attrib.className = "msr-note msr-attrib";
    attrib.textContent = LOCATION_TEXT.attribution;
    body.appendChild(attrib);
    return panel;
  }

  // An ha-form outside the shared config forms: its value is panel state,
  // not a config fragment, so it gets its own handler and data.
  _makeLocalForm(schema, onValue) {
    const form = document.createElement("ha-form");
    form.computeLabel = (item) => EDITOR_LABELS[item.name] ?? item.name;
    form.schema = schema;
    if (this._hass) form.hass = this._hass;
    form.addEventListener("value-changed", (ev) => {
      ev.stopPropagation();
      onValue(ev.detail?.value || {});
    });
    return form;
  }

  _useOther() {
    return Array.isArray(this._config?.center) || this._locOther === true;
  }

  _setUseOther(on) {
    const config = { ...this._config };
    this._locOther = on;
    this._clearSearch();
    if (!on) {
      delete config.center;
    } else if (!Array.isArray(config.center)) {
      const home = homeLatLng(this._hass);
      if (home) config.center = home;
    }
    this._emit(config);
  }

  _setConfigKey(key, value) {
    const config = { ...this._config };
    if (value === undefined) delete config[key];
    else config[key] = value;
    this._emit(config);
  }

  _setCenter(center) {
    this._locOther = true;
    this._emit({ ...this._config, center });
  }

  _clearSearch() {
    this._locSearchSeq = (this._locSearchSeq || 0) + 1; // drop in-flight answers
    this._locBusy = false;
    if (this._locStatusEl) this._locStatusEl.textContent = "";
    if (this._locResultsEl) this._locResultsEl.textContent = "";
  }

  async _searchPlace() {
    const q = String(this._locQuery || "").trim();
    if (!q || this._locBusy) return;
    const seq = (this._locSearchSeq || 0) + 1;
    this._locSearchSeq = seq;
    this._locBusy = true;
    this._locResultsEl.textContent = "";
    this._locStatusEl.textContent = "";
    this._updateLocation();
    const lang = this._hass?.locale?.language || this._hass?.language || "en";
    const url =
      `${GEOCODING_URL}?name=${encodeURIComponent(q)}&count=10` +
      `&language=${encodeURIComponent(lang)}&format=json`;
    let results;
    try {
      const res = await fetch(url);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      results = Array.isArray(data?.results) ? data.results : [];
    } catch {
      if (seq !== this._locSearchSeq) return;
      this._locBusy = false;
      this._locStatusEl.textContent = LOCATION_TEXT.error;
      this._updateLocation();
      return;
    }
    if (seq !== this._locSearchSeq) return;
    this._locBusy = false;
    const places = results.filter(
      (r) => Number.isFinite(Number(r?.latitude)) && Number.isFinite(Number(r?.longitude)),
    );
    this._locStatusEl.textContent = places.length ? "" : LOCATION_TEXT.noResult;
    for (const place of places) {
      const el = document.createElement("button");
      el.type = "button";
      el.className = "msr-chip";
      // Upstream text: textContent only, never innerHTML.
      el.textContent = [place.name, place.admin1, place.country].filter(Boolean).join(", ");
      el.addEventListener("click", () => {
        this._clearSearch();
        this._setCenter([Number(place.latitude), Number(place.longitude)]);
      });
      this._locResultsEl.appendChild(el);
    }
    this._updateLocation();
  }

  _locationSummary() {
    const c = this._config?.center;
    if (Array.isArray(c) && c.length === 2) {
      return `${Number(c[0]).toFixed(2)}, ${Number(c[1]).toFixed(2)}`;
    }
    const name = this._hass?.config?.location_name;
    return name ? `Home · ${name}` : "Home";
  }

  _updateLocation() {
    if (!this._locPanel) return;
    const home = homeLatLng(this._hass);
    const name = this._hass?.config?.location_name;
    const where = home ? `${home[0].toFixed(2)}, ${home[1].toFixed(2)}` : LOCATION_TEXT.homeUnset;
    this._locHomeEl.textContent =
      `${LOCATION_TEXT.home}: ${name ? `${name} · ` : ""}${where}`;
    const on = this._useOther();
    this._locSwitchForm.data = { use_other_location: on };
    this._followUserForm.data = { follow_user: this._config?.follow_user === true };
    this._followEntityForm.data = this._config?.center_entity
      ? { center_entity: this._config.center_entity }
      : {};
    this._locFieldsEl.hidden = !on;
    const c = this._config?.center;
    this._locMapForm.data = Array.isArray(c) && c.length === 2
      ? { location: { latitude: Number(c[0]), longitude: Number(c[1]) } }
      : {};
    this._locSearchBtn.disabled = this._locBusy === true;
    this._locSearchBtn.textContent = this._locBusy ? LOCATION_TEXT.searching : LOCATION_TEXT.search;
    if (this._hass) {
      for (const f of [
        this._locSwitchForm, this._followUserForm, this._followEntityForm,
        this._locQueryForm, this._locMapForm,
      ]) {
        f.hass = this._hass;
      }
    }
    if (this._summaryEls?.location) {
      this._summaryEls.location.textContent = this._locationSummary();
    }
  }

  _makeChips(def) {
    if (!this._chipEls) this._chipEls = {};
    const wrap = document.createElement("div");
    wrap.className = "msr-chips";
    for (const chip of def.chips) {
      const el = document.createElement("button");
      el.type = "button";
      el.className = "msr-chip";
      el.textContent = chip.label;
      el.addEventListener("click", () => {
        const config = { ...this._config };
        if (chip.defaultOff) {
          // Default is false/hidden: chip ON means value === true.
          const on = this._data()[chip.key] === true;
          if (on) delete config[chip.key]; // restore to default (false)
          else config[chip.key] = true;    // enable
        } else {
          // Default is true/shown: chip ON means value !== false.
          const on = this._data()[chip.key] !== false;
          if (on) config[chip.key] = false;
          else delete config[chip.key]; // restore to default (true)
        }
        this._emit(config);
      });
      this._chipEls[chip.key] = el;
      wrap.appendChild(el);
    }
    return wrap;
  }

  _updateForms() {
    this._updateLocation();
    if (!this._forms) return;
    const data = this._data();
    for (const form of this._forms) {
      if (this._hass) form.hass = this._hass;
      const def = form._sectionDef;
      if (def?.buildSchema && form._schemaMode !== data.autoplay_mode) {
        form.schema = def.buildSchema(data);
        form._schemaMode = data.autoplay_mode;
      }
      form.data = data;
    }
    if (!this._summaryEls) return;
    let playback;
    if (data.autoplay_mode === "window") {
      playback = `Window −${data.play_past_hours} h → +${data.play_forecast_hours} h`;
      if (data.play_forecast_until) {
        playback += ` or until ${String(data.play_forecast_until).slice(0, 5)}`;
      }
    } else if (data.autoplay_mode === "full") {
      playback = "Full timeline on open";
    } else {
      playback = "Autoplay off";
    }
    playback += ` · ${data.frame_duration} ms`;
    if (Number(data.frame_stride) > 1) playback += ` · every ${data.frame_stride}. frame`;
    const shown = [
      data.legend !== false && "legend",
      data.attribution !== false && "attribution",
      data.time_axis !== false && "time labels",
      data.timeline !== false && "timeline",
      data.large_label !== false && "large label",
    ].filter(Boolean);
    this._summaryEls.playback.textContent = playback;
    if (this._summaryEls.range) this._summaryEls.range.textContent = rangeSummary(data);
    this._summaryEls.display.textContent = shown.length ? shown.join(" · ") : "minimal";
    if (this._chipEls) {
      // Collect all chip definitions to determine each chip's defaultOff flag.
      const chipDefs = {};
      for (const def of EDITOR_SECTIONS) {
        if (def.chips) for (const chip of def.chips) chipDefs[chip.key] = chip;
      }
      for (const key of Object.keys(this._chipEls)) {
        const chip = chipDefs[key];
        const on = chip?.defaultOff ? data[key] === true : data[key] !== false;
        this._chipEls[key].classList.toggle("on", on);
      }
    }
    // Build the layers summary line.
    if (this._summaryEls?.layers) {
      const activeLayerLabels = OVERLAYS
        .filter(o => data[o.cfgKey] === true)
        .map(o => o.label);
      this._summaryEls.layers.textContent = activeLayerLabels.length
        ? activeLayerLabels.join(" · ")
        : "all off";
    }
  }
}

/* HA (2026.8+) swaps window.customElements for a scoped-registry polyfill
 * during app boot. This module loads early (add_extra_js_url), so a define
 * issued immediately can land in the native registry before the swap — the
 * polyfill's get()/whenDefined() never see it and Lovelace renders "Custom
 * element doesn't exist". Gate the define on the app's root element: once
 * <home-assistant> is defined, the final registry is in place. Standalone
 * pages (dev harness) have no <home-assistant> and define immediately. */
function defineCard() {
  if (!window.customElements.get("meteoswiss-radar-card")) {
    window.customElements.define("meteoswiss-radar-card", MeteoSwissRadarCard);
  }
  if (!window.customElements.get("meteoswiss-radar-card-editor")) {
    window.customElements.define(
      "meteoswiss-radar-card-editor",
      MeteoSwissRadarCardEditor
    );
  }
}

function defineWhenRegistryReady() {
  if (document.querySelector("home-assistant")) {
    Promise.race([
      customElements.whenDefined("home-assistant"),
      new Promise((resolve) => setTimeout(resolve, 8000)),
    ]).then(defineCard).catch((err) => {
      console.warn("meteoswiss-radar-card: registration failed:", err);
    });
  } else if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", defineWhenRegistryReady, {
      once: true,
    });
  } else {
    defineCard();
  }
}

defineWhenRegistryReady();
window.customCards = window.customCards || [];
if (!window.customCards.some((c) => c.type === "meteoswiss-radar-card")) {
  window.customCards.push({
    type: "meteoswiss-radar-card",
    name: "MeteoSwiss Radar Card",
    description: "MeteoSwiss precipitation radar animation on a swisstopo map",
    preview: true,
  });
}
console.info(
  `%c METEOSWISS-RADAR-CARD %c v${CARD_VERSION} `,
  "background:#d32f2f;color:#fff;padding:2px 4px;border-radius:2px 0 0 2px",
  "background:#555;color:#fff;padding:2px 4px;border-radius:0 2px 2px 0"
);
