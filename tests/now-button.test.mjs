/* "Now" button, automatic return and the editor's timeline range
 * (issue #290, ADR-0015).
 *
 * Same vm shim as timeline-option.test.mjs, with fake timers. No DOM, no
 * Leaflet, no network: the manifest API and the frame methods are stubbed on
 * the instance.
 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";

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
    this.classList = { add() {}, toggle() {}, contains: () => false };
  }
  appendChild(child) {
    this.children.push(child);
    return child;
  }
  addEventListener(type, fn) {
    (this._listeners[type] ||= []).push(fn);
  }
  setAttribute() {}
  fire(type) {
    for (const fn of this._listeners[type] || []) fn({ type });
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
    // Read at call time so the fake timers installed by beforeEach apply.
    setTimeout: (...a) => setTimeout(...a),
    clearTimeout: (...a) => clearTimeout(...a),
    setInterval: (...a) => setInterval(...a),
    clearInterval: (...a) => clearInterval(...a),
    Promise, Date, Math, Array, Object, Number, String, Map, Set, JSON, Intl,
    encodeURIComponent,
  };
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(
    `${src}\n;globalThis.__t = { MeteoSwissRadarCard, MeteoSwissRadarCardEditor, EDITOR_SECTIONS, EDITOR_DEFAULTS, RETURN_TO_NOW_MS, tr };`,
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
const MEAS = 24;
const FC = 12;
const FIVE_MIN = 5 * 60 * 1000;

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
  let shift = 0;
  card._api = async (path) => {
    if (path.endsWith("versions.json")) return { "precipitation/animation": `v${shift}` };
    return { legend: [], map_images: [{ pictures: pictures(shift) }] };
  };
  card._renderLegend = () => {};
  card._buildTimelineLabels = () => {};
  card._ensureFrame = () => Promise.resolve();
  card._showFrame = (i) => {
    card._frameIndex = i;
    card._moveMarkers(i);
  };
  card._prefetch = () => {};
  card._updatePlayBtn = () => {};
  card._updateLabel = () => {};
  card._startRefreshTimer = () => {};
  card._timeline = new FakeEl();
  card._playBtn = new FakeEl();
  card._nowBtn = new FakeEl();
  card._nowBtn.hidden = true;
  card._nowText = new FakeEl();
  card._tMeas = new FakeEl();
  card._tFc = new FakeEl();
  card._tNow = new FakeEl();
  card._tElapsed = new FakeEl();
  card._knob = new FakeEl();
  card._modeHint = new FakeEl();
  card._initialized = true;
  return {
    t,
    card,
    load: () => card._loadData(),
    refresh: async (n) => {
      shift = n;
      await card._refreshManifest(true);
      await Promise.resolve();
    },
  };
}

async function loaded(config) {
  const h = makeCard(config);
  await h.load();
  return h;
}

const latest = (card) => card._lastMeasurementIndex();
const tick = (ms) => vi.advanceTimersByTime(ms);

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

describe("Now button visibility (issue #290)", () => {
  it("is hidden on the latest measurement", async () => {
    const { card } = await loaded();
    expect(card._frameIndex).toBe(latest(card));
    expect(card._nowBtn.hidden).toBe(true);
  });

  it("shows after scrubbing to an earlier measurement and to a forecast frame", async () => {
    const { card } = await loaded();
    card._onScrub(5);
    expect(card._nowBtn.hidden).toBe(false);
    card._onScrub(latest(card));
    expect(card._nowBtn.hidden).toBe(true);
    card._onScrub(MEAS + 4);
    expect(card._nowBtn.hidden).toBe(false);
  });

  it("is hidden while playing", async () => {
    const { card } = await loaded();
    card._onScrub(5);
    card._startPlay("full");
    expect(card._nowBtn.hidden).toBe(true);
  });

  it("is hidden while paused by an outage", async () => {
    const { card } = await loaded();
    card._onScrub(5);
    card._pausedByFailure = "full";
    card._updateAway();
    expect(card._nowBtn.hidden).toBe(true);
    expect(card._returnTimer).toBeNull();
  });

  it("is hidden before data is loaded", () => {
    const { card } = makeCard();
    card._frames = [{ ts: T0, type: "measurement" }, { ts: T0 + STEP, type: "measurement" }];
    card._frameIndex = 0;
    card._updateAway();
    expect(card._nowBtn.hidden).toBe(true);
    expect(card._returnTimer).toBeNull();
  });
});

describe("Now button press (issue #290)", () => {
  it("shows the latest measurement, hides the button and stays paused", async () => {
    const { card } = await loaded();
    card._onScrub(MEAS + 4);
    // The click listener is wired in _renderShell and calls _goToNow.
    card._goToNow();
    expect(card._frameIndex).toBe(latest(card));
    expect(card._nowBtn.hidden).toBe(true);
    expect(card._playing).toBe(false);
    expect(card._playMode).toBe("paused");
  });
});

describe("automatic return (issue #290)", () => {
  it("returns after 5 minutes untouched, not at 4:59", async () => {
    const { card, t } = await loaded();
    expect(t.RETURN_TO_NOW_MS).toBe(FIVE_MIN);
    card._onScrub(5);
    tick(FIVE_MIN - 1000);
    expect(card._frameIndex).toBe(5);
    tick(1000);
    expect(card._frameIndex).toBe(latest(card));
    expect(card._nowBtn.hidden).toBe(true);
    expect(card._playing).toBe(false);
  });

  it("a touch after 4 minutes restarts the 5 minutes", async () => {
    const { card } = await loaded();
    card._onScrub(5);
    tick(4 * 60 * 1000);
    card._restartReturnTimer();
    tick(FIVE_MIN - 1000);
    expect(card._frameIndex).toBe(5);
    tick(1000);
    expect(card._frameIndex).toBe(latest(card));
  });

  it("a manifest refresh does not restart it", async () => {
    const h = await loaded();
    const { card } = h;
    h.card._onScrub(5);
    tick(4 * 60 * 1000);
    await h.refresh(1);
    expect(card._frameIndex).not.toBe(latest(card));
    tick(60 * 1000);
    expect(card._frameIndex).toBe(latest(card));
  });

  it("does not move the card while the slider is being dragged", async () => {
    const { card } = await loaded();
    card._onScrub(5);
    card._trackScrubbing = true;
    tick(FIVE_MIN);
    expect(card._frameIndex).toBe(5);
    card._trackScrubbing = false;
    tick(FIVE_MIN);
    expect(card._frameIndex).toBe(latest(card));
  });

  it("a paused autoplay card goes to the latest measurement without playing", async () => {
    const { card } = await loaded({ autoplay_mode: "full" });
    expect(card._playing).toBe(true);
    card._togglePlay(); // full -> paused
    card._onScrub(5);
    tick(FIVE_MIN);
    expect(card._frameIndex).toBe(latest(card));
    expect(card._playing).toBe(false);
  });
});

describe("one return timer per card (issue #290)", () => {
  it("is cleared by starting playback", async () => {
    const { card } = await loaded();
    card._onScrub(5);
    expect(card._returnTimer).not.toBeNull();
    card._startPlay("full");
    expect(card._returnTimer).toBeNull();
  });

  it("is cleared by pressing the button", async () => {
    const { card } = await loaded();
    card._onScrub(5);
    card._goToNow();
    expect(card._returnTimer).toBeNull();
  });

  it("is cleared by disconnect, and a re-attach while away starts a fresh one", async () => {
    const { card } = await loaded();
    card._onScrub(5);
    tick(4 * 60 * 1000);
    card.disconnectedCallback();
    expect(card._returnTimer).toBeNull();
    card.connectedCallback();
    expect(card._returnTimer).not.toBeNull();
    tick(FIVE_MIN - 1000);
    expect(card._frameIndex).toBe(5);
    tick(1000);
    expect(card._frameIndex).toBe(latest(card));
  });

  it("is cleared by teardown", async () => {
    const { card } = await loaded();
    card._onScrub(5);
    card.disconnectedCallback();
    tick(2000); // teardown debounce
    expect(card._initialized).toBe(false);
    expect(card._returnTimer).toBeNull();
    tick(FIVE_MIN);
    expect(card._frameIndex).toBe(0);
  });

  it("scrubbing again keeps a single timer", async () => {
    const { card } = await loaded();
    card._onScrub(5);
    const first = card._returnTimer;
    card._onScrub(7);
    expect(card._returnTimer).toBe(first);
  });
});

describe("button text (issue #290)", () => {
  it("is translated for en, de, fr, it", () => {
    const { t } = makeCard();
    expect(t.tr("en", "now")).toBe("Now");
    expect(t.tr("de", "now")).toBe("Jetzt");
    expect(t.tr("fr", "now")).toBe("Maintenant");
    expect(t.tr("it", "now")).toBe("Adesso");
  });

  it("follows a language change", () => {
    const { card } = makeCard();
    card._updateOverlayLegend = () => {};
    card._hass = { ...HASS, locale: { language: "de" } };
    card._applyLanguage();
    expect(card._nowText.textContent).toBe("Jetzt");
  });
});

describe("editor: timeline range (issue #290)", () => {
  function makeEditor(config = { type: "t" }) {
    const { t } = makeCard();
    const editor = new t.MeteoSwissRadarCardEditor();
    editor._config = config;
    editor._forms = [];
    editor._summaryEls = {
      playback: new FakeEl(),
      display: new FakeEl(),
      range: new FakeEl(),
      layers: new FakeEl(),
    };
    editor.dispatchEvent = () => true;
    return { t, editor };
  }

  it("has a section between Playback and Display with both fields", () => {
    const { t } = makeEditor();
    const keys = t.EDITOR_SECTIONS.map((s) => s.key);
    const i = keys.indexOf("range");
    expect(keys[i - 1]).toBe("playback");
    expect(keys[i + 1]).toBe("display");
    const def = t.EDITOR_SECTIONS[i];
    expect(def.title).toBe("Timeline range");
    expect(def.icon).toBe("mdi:timeline-clock-outline");
    const fields = def.schema[0].schema;
    expect(fields.map((f) => f.name)).toEqual(["past_hours", "forecast_hours"]);
    expect(fields[0].selector.number).toMatchObject({ min: 0, max: 12, step: 0.5 });
    expect(fields[1].selector.number).toMatchObject({ min: 0, max: 33, step: 0.5 });
    expect("past_hours" in t.EDITOR_DEFAULTS).toBe(false);
    expect("forecast_hours" in t.EDITOR_DEFAULTS).toBe(false);
  });

  it("writes both keys and keeps 0", () => {
    const { t, editor } = makeEditor();
    editor._emit({ type: "t", ...t.EDITOR_DEFAULTS, past_hours: 0, forecast_hours: 1 });
    expect(editor._config).toEqual({ type: "t", past_hours: 0, forecast_hours: 1 });
  });

  it("clearing a field removes the key", () => {
    const { t, editor } = makeEditor({ type: "t", past_hours: 2, forecast_hours: 1 });
    editor._emit({ type: "t", ...t.EDITOR_DEFAULTS, past_hours: undefined, forecast_hours: 1 });
    expect(editor._config).toEqual({ type: "t", forecast_hours: 1 });
    editor._emit({ type: "t", ...t.EDITOR_DEFAULTS, past_hours: "", forecast_hours: null });
    expect(editor._config).toEqual({ type: "t" });
  });

  it("reset removes both keys and nothing else", () => {
    const { t, editor } = makeEditor({ type: "t", past_hours: 0, forecast_hours: 1, zoom: 10 });
    const def = t.EDITOR_SECTIONS.find((s) => s.key === "range");
    editor._resetSection(def);
    expect(editor._config).toEqual({ type: "t", zoom: 10 });
  });

  it("summarises unset, one side set and both set", () => {
    const { editor } = makeEditor();
    const summary = (config) => {
      editor._config = config;
      editor._updateForms();
      return editor._summaryEls.range.textContent;
    };
    expect(summary({ type: "t" })).toBe("Full range");
    expect(summary({ type: "t", forecast_hours: 1 })).toBe("−all → +1 h");
    expect(summary({ type: "t", past_hours: 3 })).toBe("−3 h → +all");
    expect(summary({ type: "t", past_hours: 0, forecast_hours: 1 })).toBe("−0 h → +1 h");
  });
});
