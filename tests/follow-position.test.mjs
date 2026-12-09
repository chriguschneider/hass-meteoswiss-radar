/* Map follows the app user or a chosen entity (issue #272, ADR-0014).
 *
 * Same vm shim as editor-location.test.mjs, plus a fake Leaflet that only
 * records map creation, markers and setView calls. No network.
 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import { describe, it, expect } from "vitest";

const cardPath = fileURLToPath(
  new URL(
    "../custom_components/meteoswiss_radar/frontend/meteoswiss-radar-card.js",
    import.meta.url,
  ),
);

class FakeEl {
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this._listeners = {};
    this._text = "";
    this.style = { setProperty() {} };
    this.hidden = false;
    this.isConnected = true;
    const classes = new Set();
    this.classList = {
      add: (c) => classes.add(c),
      toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)),
      contains: (c) => classes.has(c),
    };
  }
  appendChild(child) {
    this.children.push(child);
    return child;
  }
  addEventListener(type, fn) {
    (this._listeners[type] ||= []).push(fn);
  }
  fire(type, detail) {
    const ev = { type, detail, stopPropagation() {} };
    for (const fn of this._listeners[type] || []) fn(ev);
  }
  set textContent(v) {
    this.children = [];
    this._text = String(v);
  }
  get textContent() {
    return this._text + this.children.map((c) => c.textContent).join("");
  }
}

function load({ app = false } = {}) {
  const src = readFileSync(cardPath, "utf8");
  const noop = () => {};
  const registry = { get: () => undefined, define: noop, whenDefined: () => Promise.resolve() };
  const ctx = {
    window: {
      customElements: registry,
      customCards: [],
      L: undefined,
      ...(app ? { externalApp: {} } : {}),
    },
    document: {
      querySelector: () => null,
      readyState: "complete",
      addEventListener: noop,
      createElement: (tag) => new FakeEl(tag),
    },
    customElements: registry,
    HTMLElement: FakeEl,
    CustomEvent: class {
      constructor(type, init) {
        this.type = type;
        this.detail = init && init.detail;
      }
    },
    console: { info: noop, warn: noop, error: noop },
    fetch: () => Promise.reject(new Error("no fetch in tests")),
    requestAnimationFrame: noop,
    setTimeout,
    clearTimeout,
    Promise, Date, Math, Array, Object, Number, String, Map, Set, JSON, Intl,
    encodeURIComponent,
  };
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(`${src}\n;globalThis.__t = { MeteoSwissRadarCard, MeteoSwissRadarCardEditor };`, ctx, {
    filename: cardPath,
  });
  return ctx.__t;
}

const HOME = [47.3769, 8.5417];

function fakeLeaflet() {
  const rec = { mapOpts: null, markers: [], setView: [], zoom: 8 };
  const L = {
    Layer: { extend: () => class { addTo() { return this; } } },
    map: (_c, opts) => {
      rec.mapOpts = opts;
      rec.zoom = opts.zoom;
      return {
        setView: (c, z) => rec.setView.push([c, z]),
        getZoom: () => rec.zoom,
        removeLayer: (m) => { m.removed = true; },
        invalidateSize() {},
      };
    },
    tileLayer: () => ({ addTo() {} }),
    divIcon: (o) => o,
    marker: (latlng, opts) => {
      const m = {
        latlng,
        opts,
        removed: false,
        addTo() { return m; },
        setLatLng(p) { m.latlng = p; },
      };
      rec.markers.push(m);
      return m;
    },
  };
  return { L, rec };
}

const st = (state, attributes = {}) => ({ state, attributes });

function states(extra = {}) {
  return {
    "zone.home": st("zoning", { latitude: 47.0, longitude: 8.0 }),
    "person.anna": st("not_home", { latitude: 46.5, longitude: 7.5, user_id: "u1" }),
    "person.ben": st("not_home", { latitude: 46.9, longitude: 7.4, user_id: "u2" }),
    ...extra,
  };
}

function makeCard(config, { app = false, st: s = states(), user = { id: "u1" } } = {}) {
  const t = load({ app });
  const card = new t.MeteoSwissRadarCard();
  card._hass = { config: { latitude: HOME[0], longitude: HOME[1] }, user, states: s };
  card.setConfig({ type: "t", ...config });
  const { L, rec } = fakeLeaflet();
  card.shadowRoot = {
    getElementById: () => ({}),
    querySelector: () => new FakeEl("link"),
  };
  card._L = L;
  card._createMap(L);
  card._initialized = true;
  return { card, rec };
}

const houseAt = (rec) => rec.markers[0].latlng;

describe("follow position (issue #272)", () => {
  it("center_entity with coordinates centres there, adds a second marker, house stays", () => {
    const { rec } = makeCard({ center_entity: "person.ben" });
    expect(rec.mapOpts.center).toEqual([46.9, 7.4]);
    expect(rec.markers).toHaveLength(2);
    expect(houseAt(rec)).toEqual(HOME);
    expect(rec.markers[1].latlng).toEqual([46.9, 7.4]);
    expect(rec.markers[1].opts.interactive).toBe(false);
  });

  it("follow_user in the app centres on the matching person", () => {
    const { rec } = makeCard({ follow_user: true }, { app: true });
    expect(rec.mapOpts.center).toEqual([46.5, 7.5]);
    expect(rec.markers).toHaveLength(2);
  });

  it("follow_user in a browser keeps center or home, no second marker", () => {
    let r = makeCard({ follow_user: true }).rec;
    expect(r.mapOpts.center).toEqual(HOME);
    expect(r.markers).toHaveLength(1);
    r = makeCard({ follow_user: true, center: [46.0, 7.0] }).rec;
    expect(r.mapOpts.center).toEqual([46.0, 7.0]);
    expect(r.markers).toHaveLength(1);
  });

  it("both options: app user wins, browser uses center_entity, app without person uses center_entity", () => {
    const cfg = { follow_user: true, center_entity: "person.ben" };
    expect(makeCard(cfg, { app: true }).rec.mapOpts.center).toEqual([46.5, 7.5]);
    expect(makeCard(cfg).rec.mapOpts.center).toEqual([46.9, 7.4]);
    expect(makeCard(cfg, { app: true, user: { id: "nobody" } }).rec.mapOpts.center).toEqual([
      46.9, 7.4,
    ]);
  });

  it("a person at home without coordinates uses the first in_zones zone with coordinates", () => {
    const s = states({
      "person.carl": st("home", { in_zones: ["zone.nowhere", "zone.home"] }),
    });
    const { rec } = makeCard({ center_entity: "person.carl" }, { st: s });
    expect(rec.mapOpts.center).toEqual([47.0, 8.0]);
  });

  it("state home without in_zones uses the HA home", () => {
    const s = states({ "person.carl": st("home") });
    const { rec } = makeCard({ center_entity: "person.carl", center: [46.0, 7.0] }, { st: s });
    expect(rec.mapOpts.center).toEqual(HOME);
    expect(rec.markers).toHaveLength(2);
    expect(rec.markers[1].latlng).toEqual(HOME);
  });

  it("unavailable, attribute-less or non-numeric entities fall back, no second marker", () => {
    const s = states({
      "person.u": st("unavailable"),
      "person.bare": st("not_home"),
      "person.bad": st("not_home", { latitude: "x", longitude: NaN }),
      "person.zero": st("not_home", { latitude: null, longitude: undefined }),
    });
    for (const id of ["person.u", "person.bare", "person.bad", "person.zero", "person.missing"]) {
      const { rec } = makeCard({ center_entity: id, center: [46.0, 7.0] }, { st: s });
      expect(rec.mapOpts.center).toEqual([46.0, 7.0]);
      expect(rec.markers).toHaveLength(1);
    }
  });

  it("without the options behaves as before", () => {
    const { rec } = makeCard({});
    expect(rec.mapOpts.center).toEqual(HOME);
    expect(rec.markers).toHaveLength(1);
  });

  it("a hass update with the same coordinates does not call setView; a change calls it once", () => {
    const { card, rec } = makeCard({ center_entity: "person.ben" });
    const hass = (s) => ({ ...card._hass, states: s });
    card.hass = hass(states());
    expect(rec.setView).toEqual([]);
    rec.zoom = 11; // user zoomed manually
    card.hass = hass(states({ "person.ben": st("not_home", { latitude: 46.1, longitude: 7.2 }) }));
    expect(rec.setView).toEqual([[[46.1, 7.2], 11]]);
    expect(rec.markers[1].latlng).toEqual([46.1, 7.2]);
    card.hass = hass(states({ "person.ben": st("not_home", { latitude: 46.1, longitude: 7.2 }) }));
    expect(rec.setView).toHaveLength(1);
  });

  it("losing the position removes the second marker", () => {
    const { card, rec } = makeCard({ center_entity: "person.ben" });
    card.hass = { ...card._hass, states: states({ "person.ben": st("unavailable") }) };
    expect(rec.markers[1].removed).toBe(true);
    expect(rec.setView).toEqual([]);
  });
});

describe("editor follow controls (issue #272)", () => {
  function makeEditor(config) {
    const t = load();
    const editor = new t.MeteoSwissRadarCardEditor();
    editor.emitted = [];
    editor.dispatchEvent = (ev) => {
      editor.emitted.push(ev.detail.config);
      return true;
    };
    editor.hass = { config: { latitude: HOME[0], longitude: HOME[1] } };
    editor.setConfig(config);
    return editor;
  }

  it("the toggle writes follow_user: true and removes the key when off", () => {
    const editor = makeEditor({ type: "t" });
    editor._followUserForm.fire("value-changed", { value: { follow_user: true } });
    expect(editor.emitted.at(-1)).toEqual({ type: "t", follow_user: true });
    const on = makeEditor({ type: "t", follow_user: true });
    expect(on._followUserForm.data).toEqual({ follow_user: true });
    on._followUserForm.fire("value-changed", { value: { follow_user: false } });
    expect(on.emitted.at(-1)).toEqual({ type: "t" });
  });

  it("the selector writes center_entity and clearing deletes it", () => {
    const editor = makeEditor({ type: "t" });
    expect(editor._followEntityForm.schema[0].selector.entity.domain).toEqual([
      "person", "device_tracker", "zone",
    ]);
    editor._followEntityForm.fire("value-changed", { value: { center_entity: "person.anna" } });
    expect(editor.emitted.at(-1)).toEqual({ type: "t", center_entity: "person.anna" });
    const set = makeEditor({ type: "t", center_entity: "person.anna" });
    expect(set._followEntityForm.data).toEqual({ center_entity: "person.anna" });
    set._followEntityForm.fire("value-changed", { value: { center_entity: "" } });
    expect(set.emitted.at(-1)).toEqual({ type: "t" });
  });
});
