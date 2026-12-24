/* `timeline` card option and the resting-frame rule (issue #288, ADR-0015).
 *
 * Same vm shim as follow-position.test.mjs. The card is driven without a
 * real DOM or Leaflet: the manifest API and the frame/map methods are
 * stubbed on the instance, so no network is touched.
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
  setAttribute() {}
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

function load() {
  const src = readFileSync(cardPath, "utf8");
  const noop = () => {};
  const registry = { get: () => undefined, define: noop, whenDefined: () => Promise.resolve() };
  const ctx = {
    window: { customElements: registry, customCards: [], L: undefined },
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
    cancelAnimationFrame: noop,
    performance: { now: () => 0 },
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    Promise, Date, Math, Array, Object, Number, String, Map, Set, JSON, Intl,
    encodeURIComponent,
  };
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(
    `${src}\n;globalThis.__t = { MeteoSwissRadarCard, MeteoSwissRadarCardEditor };`,
    ctx,
    { filename: cardPath },
  );
  return ctx.__t;
}

const HASS = {
  config: { latitude: 47.3769, longitude: 8.5417 },
  locale: { language: "en" },
};

const T0 = 1_800_000_000;
const STEP = 300;
const MEAS = 24; // 2 h of 5-minute measurements
const FC = 12;

// Synthetic manifest: `shift` measurement steps later than the base one.
function pictures(shift) {
  const out = [];
  for (let i = 0; i < MEAS + FC; i++) {
    const ts = T0 + (i + shift) * STEP;
    out.push({
      radar_url: `/frame/${ts}`,
      data_type: i < MEAS ? "measurement" : "forecast",
      day: "Monday",
      timepoint: "12:00",
      timestamp: ts,
    });
  }
  return out;
}

function makeCard(config = {}) {
  const t = load();
  const card = new t.MeteoSwissRadarCard();
  card._hass = HASS;
  card.setConfig({ type: "t", ...config });
  const calls = { api: [], labels: 0, shown: [] };
  let shift = 0;
  card._api = async (path) => {
    calls.api.push(path);
    if (path.endsWith("versions.json")) return { "precipitation/animation": `v${shift}` };
    return { legend: [], map_images: [{ pictures: pictures(shift) }] };
  };
  card._renderLegend = () => {};
  card._buildTimelineLabels = () => {
    calls.labels += 1;
  };
  card._ensureFrame = () => Promise.resolve();
  card._showFrame = (i) => {
    card._frameIndex = i; // the real one records the shown frame
    calls.shown.push(i);
  };
  card._prefetch = () => {};
  card._moveMarkers = () => {};
  card._updatePlayBtn = () => {};
  card._updateLabel = () => {};
  card._applyHeight = () => {};
  card._applyViewInPlace = () => {};
  card._applyLayerConfigInPlace = () => {};
  card._timeline = new FakeEl();
  card._timeline.hidden = true;
  card._playBtn = new FakeEl();
  card._playBtn.hidden = true;
  card._tMeas = new FakeEl();
  card._tFc = new FakeEl();
  card._tNow = new FakeEl();
  card._modeHint = new FakeEl();
  card._initialized = true;
  return {
    card,
    calls,
    // Publish a manifest `n` measurement steps newer than the base one.
    refresh: async (n) => {
      shift = n;
      await card._refreshManifest(true);
      await Promise.resolve();
    },
    // First load: the manifest, then the first frame, like _loadData.
    load: async () => {
      await card._loadData();
    },
  };
}

const latest = (card) => card._lastMeasurementIndex();
const tsAt = (card, i) => card._frames[i].ts;

describe("timeline option: visibility (issue #288)", () => {
  it("is visible by default after the first load; the play button too", async () => {
    const h = makeCard();
    expect(h.card._timeline.hidden).toBe(true);
    await h.load();
    expect(h.card._timeline.hidden).toBe(false);
    expect(h.card._playBtn.hidden).toBe(false);
  });

  it("timeline: false hides it, the play button stays", async () => {
    const h = makeCard({ timeline: false });
    await h.load();
    expect(h.card._timeline.hidden).toBe(true);
    expect(h.card._playBtn.hidden).toBe(false);
  });

  it("only the literal false hides it", async () => {
    const h = makeCard({ timeline: 0 });
    await h.load();
    expect(h.card._timeline.hidden).toBe(false);
  });
});

describe("timeline option: resting frame on refresh (issue #288)", () => {
  it("slider visible, on the latest measurement: follows the new latest", async () => {
    const h = makeCard();
    await h.load();
    const oldTs = tsAt(h.card, h.card._frameIndex);
    await h.refresh(3);
    const idx = h.card._frameIndex;
    expect(idx).toBe(latest(h.card));
    expect(tsAt(h.card, idx)).toBe(oldTs + 3 * STEP);
  });

  it("slider visible, on an earlier measurement: keeps that moment", async () => {
    const h = makeCard();
    await h.load();
    h.card._frameIndex = 5;
    const ts = tsAt(h.card, 5);
    await h.refresh(3);
    expect(tsAt(h.card, h.card._frameIndex)).toBe(ts);
  });

  it("slider visible, on a forecast frame: keeps that moment", async () => {
    const h = makeCard();
    await h.load();
    h.card._frameIndex = MEAS + 4;
    const ts = tsAt(h.card, MEAS + 4);
    await h.refresh(3);
    expect(tsAt(h.card, h.card._frameIndex)).toBe(ts);
  });

  it("timeline: false, on any other frame: shows the latest measurement", async () => {
    for (const start of [5, MEAS + 4]) {
      const h = makeCard({ timeline: false });
      await h.load();
      h.card._frameIndex = start;
      await h.refresh(3);
      expect(h.card._frameIndex).toBe(latest(h.card));
    }
  });

  it("playing: the playhead keeps its moment, with or without the slider", async () => {
    for (const timeline of [true, false]) {
      const h = makeCard({ timeline });
      await h.load();
      h.card._playing = true;
      h.card._frameIndex = MEAS - 1; // latest, but playing
      h.card._frameIndex = 7;
      const ts = tsAt(h.card, 7);
      await h.refresh(3);
      expect(tsAt(h.card, h.card._frameIndex)).toBe(ts);
      h.card._playing = false;
    }
  });

  it("paused by an outage: re-anchored as before, even without the slider", async () => {
    const h = makeCard({ timeline: false });
    await h.load();
    h.card._frameIndex = 7;
    const ts = tsAt(h.card, 7);
    h.card._pausedByFailure = "full";
    h.card._maybeResumeAfterFailure = () => {};
    await h.refresh(3);
    expect(tsAt(h.card, h.card._frameIndex)).toBe(ts);
  });
});

describe("timeline option: play button (issue #288)", () => {
  async function pressThrice(timeline) {
    const h = makeCard({ timeline });
    await h.load();
    h.card._togglePlay(); // paused -> window
    h.card._togglePlay(); // window -> full
    h.card._frameIndex = 7;
    h.card._togglePlay(); // full -> paused
    return h.card;
  }

  it("timeline: false, ending playback jumps to the latest measurement", async () => {
    const card = await pressThrice(false);
    expect(card._playing).toBe(false);
    expect(card._frameIndex).toBe(latest(card));
  });

  it("slider visible, ending playback stays on the current frame", async () => {
    const card = await pressThrice(true);
    expect(card._playing).toBe(false);
    expect(card._frameIndex).toBe(7);
  });
});

describe("timeline option: live config change (issue #288)", () => {
  it("toggles visibility without a fetch; labels rebuilt on show", async () => {
    const h = makeCard();
    await h.load();
    const apiBefore = h.calls.api.length;
    const labelsBefore = h.calls.labels;
    h.card.setConfig({ type: "t", timeline: false });
    expect(h.card._timeline.hidden).toBe(true);
    expect(h.calls.labels).toBe(labelsBefore);
    h.card.setConfig({ type: "t" });
    expect(h.card._timeline.hidden).toBe(false);
    expect(h.calls.labels).toBe(labelsBefore + 1);
    expect(h.calls.api.length).toBe(apiBefore);
  });

  it("switching off while paused jumps to the latest measurement", async () => {
    const h = makeCard();
    await h.load();
    h.card._frameIndex = 5;
    h.card.setConfig({ type: "t", timeline: false });
    expect(h.card._frameIndex).toBe(latest(h.card));
  });

  it("switching off while playing leaves the playhead alone", async () => {
    const h = makeCard();
    await h.load();
    h.card._playing = true;
    h.card._frameIndex = 5;
    h.card.setConfig({ type: "t", timeline: false });
    expect(h.card._frameIndex).toBe(5);
    h.card._playing = false;
  });

  it("before data is loaded the timeline stays hidden either way", () => {
    const h = makeCard();
    h.card.setConfig({ type: "t", timeline: false });
    expect(h.card._timeline.hidden).toBe(true);
    h.card.setConfig({ type: "t", timeline: true });
    expect(h.card._timeline.hidden).toBe(true);
  });
});

describe("timeline option: editor (issue #288)", () => {
  function makeEditor(config) {
    const t = load();
    const editor = new t.MeteoSwissRadarCardEditor();
    editor.emitted = [];
    editor.dispatchEvent = (ev) => {
      editor.emitted.push(ev.detail.config);
      return true;
    };
    editor.hass = HASS;
    editor.setConfig(config);
    return editor;
  }

  it("the chip writes timeline: false and restores the default", () => {
    const editor = makeEditor({ type: "t" });
    expect(editor._chipEls.timeline.classList.contains("on")).toBe(true);
    editor._chipEls.timeline.fire("click");
    expect(editor.emitted.at(-1)).toEqual({ type: "t", timeline: false });
    const off = makeEditor({ type: "t", timeline: false });
    expect(off._chipEls.timeline.classList.contains("on")).toBe(false);
    off._chipEls.timeline.fire("click");
    expect(off.emitted.at(-1)).toEqual({ type: "t" });
  });

  it("the Display reset removes the key; the summary lists it", () => {
    const editor = makeEditor({ type: "t", timeline: false, legend: false });
    expect(editor._summaryEls.display.textContent).not.toContain("timeline");
    const display = editor.children[4];
    const reset = display.children[0].children.find((c) => c.tagName === "HA-ICON-BUTTON");
    reset.fire("click");
    expect(editor.emitted.at(-1)).toEqual({ type: "t" });
    expect(makeEditor({ type: "t" })._summaryEls.display.textContent).toContain("timeline");
  });
});
