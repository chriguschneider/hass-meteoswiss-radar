/* In-flight requests must not touch a card after _teardown (issue #298).
 *
 * Same vm shim as tests/decoder.test.mjs: the card is a classic script with
 * no exports, so the test loads the shipped file and drives the real
 * _ensureFrame, _refreshManifest and _teardown methods.
 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import { describe, it, expect, beforeEach } from "vitest";

const cardPath = fileURLToPath(
  new URL(
    "../custom_components/meteoswiss_radar/frontend/meteoswiss-radar-card.js",
    import.meta.url,
  ),
);

function loadDecoder() {
  const src = readFileSync(cardPath, "utf8");
  const noop = () => {};
  const registry = {
    get: () => undefined,
    define: noop,
    whenDefined: () => Promise.resolve(),
  };
  // Minimal Path2D stub for tests that mock Leaflet layer rendering.
  class StubPath2D {
    constructor() {
      this._commands = [];
    }
    moveTo(x, y) {
      this._commands.push(['moveTo', x, y]);
    }
    lineTo(x, y) {
      this._commands.push(['lineTo', x, y]);
    }
    closePath() {
      this._commands.push(['closePath']);
    }
  }

  const ctx = {
    window: { customElements: registry, customCards: [], L: undefined },
    document: {
      querySelector: () => null,
      readyState: "complete",
      addEventListener: noop,
      // Minimal stub so methods that create DOM nodes don't throw in unit tests
      // that don't rely on real DOM structure (e.g. _updateOverlayLegend).
      createElement: () => ({
        className: "", style: {}, textContent: "", hidden: false,
        setAttribute: noop, rel: "", href: "",
        appendChild() {},
      }),
    },
    customElements: registry,
    HTMLElement: class {},
    CustomEvent: class {
      constructor(type, init) {
        this.type = type;
        this.detail = init && init.detail;
      }
    },
    console: { info: noop, warn: noop, error: noop },
    // Capture rAF callbacks so tests can fire them deterministically instead of
    // relying on a real animation frame (the card schedules invalidateSize here).
    requestAnimationFrame: (cb) => {
      (ctx.window.__rafCbs || (ctx.window.__rafCbs = [])).push(cb);
      return ctx.window.__rafCbs.length;
    },
    setTimeout,
    clearTimeout,
    Promise,
    Date,
    Math,
    Array,
    Object,
    Number,
    String,
    Map,
    Set,
    JSON,
    Intl,
    Path2D: StubPath2D,
  };
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  // Pass the absolute cardPath as the vm filename: V8 keys coverage for a vm
  // script by this name, so an absolute path lets v8-to-istanbul attribute
  // execution back to the real source file (a bare name reports 0 %). The
  // appended __decoder epilogue sits on a line past the file's end, so it maps
  // out of range and is clipped — real-code offsets are unshifted (issue #171).
  vm.runInContext(
    `${src}\n;globalThis.__decoder = { gridKmToLatLng, decodeContourInto, decodeFrame, frameBytes, DECODE_CACHE_BYTES, DECODE_CACHE_MAX_KEYS, SHARED_DECODE_CACHE, MeteoSwissRadarCard, MeteoSwissRadarCardEditor, EDITOR_DEFAULTS, parseLightning, strikesForFrame, makeRadarLayerClass, PATH_CACHE_SIZE, STRINGS, tr, weekdayShort, windowRef: window };`,
    ctx,
    { filename: cardPath },
  );
  return { ...ctx.__decoder, context: ctx };
}

const { SHARED_DECODE_CACHE, MeteoSwissRadarCard } = loadDecoder();

function resetSharedCache() {
  SHARED_DECODE_CACHE._cache.clear();
  SHARED_DECODE_CACHE._cacheSizes.clear();
  SHARED_DECODE_CACHE._cacheBytes = 0;
  SHARED_DECODE_CACHE._cards = 0;
  SHARED_DECODE_CACHE._products = 0;
}

// Real Swiss radar composite grid (from FORMAT.md). Empty areas still decode,
// so a late success would put a real entry back into the shared cache.
const GRID = {
  system: "LV95",
  x_min: 255.5,
  x_max: 964.5,
  x_count: 710,
  y_min: -159.5,
  y_max: 479.5,
  y_count: 640,
};

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe("requests still running when the card is removed (issue #298)", () => {
  beforeEach(() => {
    resetSharedCache();
  });

  it("a frame that arrives after the teardown is not put into the shared cache", async () => {
    const card = new MeteoSwissRadarCard();
    card._initialized = true;
    card._cacheProducts = 1;
    SHARED_DECODE_CACHE.attach(1);
    SHARED_DECODE_CACHE.put("already-there", []);
    expect(SHARED_DECODE_CACHE._cache.size).toBe(1);

    const frame = deferred();
    card._api = () => frame.promise;
    const pending = card._ensureFrame("product/frame-late");

    card._teardown();
    expect(SHARED_DECODE_CACHE._cards).toBe(0);
    expect(SHARED_DECODE_CACHE._cache.size).toBe(0);

    frame.resolve({ coords: GRID, areas: [] });
    await pending.catch(() => {});

    expect(SHARED_DECODE_CACHE.get("product/frame-late")).toBeUndefined();
    expect(SHARED_DECODE_CACHE._cache.size).toBe(0);
    expect(SHARED_DECODE_CACHE._cards).toBe(0);
  });

  it("a card paused by an outage and then removed does not start playing when a manifest arrives", async () => {
    const card = new MeteoSwissRadarCard();
    card._config = {};
    card._initialized = true;
    card._dataReady = true;
    card._playing = false;
    card._playMode = "paused";
    card._pausedByFailure = "full";
    // Stubs so a handler that ignored the generation would still reach resume
    // instead of throwing on a missing DOM node.
    card._tMeas = { style: {} };
    card._tFc = { style: {} };
    card._tNow = { style: {}, hidden: false };
    card._modeHint = { hidden: false };
    card._legendEl = { hidden: false };
    card._renderLegend = () => {};
    card._buildTimelineLabels = () => {};
    card._jumpTo = () => {};
    card._moveMarkers = () => {};
    const started = [];
    card._startPlay = (mode) => {
      started.push(mode);
      card._playing = true;
      card._playMode = mode;
    };

    const versions = deferred();
    card._api = (path) => {
      if (String(path).includes("versions.json")) {
        return versions.promise.then(() => ({ "precipitation/animation": "v9" }));
      }
      return Promise.resolve({
        map_images: [{
          pictures: [{
            radar_url: "/frame/1",
            data_type: "measurement",
            day: "Thu",
            timepoint: "12:00",
            timestamp: 1_700_000_000,
          }],
        }],
        legend: [],
      });
    };

    const pending = card._refreshManifest(true);
    card._teardown();
    expect(card._pausedByFailure).toBe(null);
    expect(card._epoch).toBe(1);

    versions.resolve();
    await pending;

    expect(started).toEqual([]);
    expect(card._playing).toBe(false);
    expect(card._frames).toEqual([]);
  });

  it("a late failure of an old request does not change the banner or fail streak of the re-attached card", async () => {
    const card = new MeteoSwissRadarCard();
    card._initialized = true;
    card._dataReady = true;
    // One below FAIL_STREAK_LIMIT (8): the next failure is the one that
    // opens the retry banner. That failure belongs to the removed card.
    card._failStreak = 7;
    card._banner = { hidden: true, textContent: "" };

    const frame = deferred();
    card._api = () => frame.promise;
    const pending = card._ensureFrame("product/frame-old");

    card._teardown();
    // Same element, attached again: its own streak and a clear banner.
    card._initialized = true;
    card._failStreak = 7;
    card._dataReady = true;
    card._banner = { hidden: true, textContent: "" };

    frame.reject(new Error("upstream 502"));
    await pending.catch(() => {});

    expect(card._failStreak).toBe(7);
    expect(card._banner.hidden).toBe(true);
    expect(card._banner.textContent).toBe("");
  });

  it("a manifest request that fails after the teardown is dropped, on a live card it still throws", async () => {
    for (const failing of ["versions.json", "animation.json"]) {
      const load = async (removed) => {
        const card = new MeteoSwissRadarCard();
        card._config = {};
        card._initialized = true;
        const answer = deferred();
        card._api = (path) =>
          String(path).endsWith(failing)
            ? answer.promise
            : Promise.resolve({ "precipitation/animation": "v9" });
        const pending = card._refreshManifest(true);
        await new Promise((done) => setTimeout(done, 0));
        if (removed) card._teardown();
        answer.reject(new Error("upstream 502"));
        return pending;
      };
      await expect(load(true)).resolves.toBeUndefined();
      await expect(load(false)).rejects.toThrow("upstream 502");
    }
  });

  it("lightning data of an old request does not reach the re-attached card", async () => {
    for (const fails of [false, true]) {
      const card = new MeteoSwissRadarCard();
      card._config = { layer_lightning: true };
      card._initialized = true;
      card._animVersion = "v9";
      const lightning = deferred();
      card._api = (path) =>
        String(path).endsWith("versions.json")
          ? Promise.resolve({ "precipitation/animation": "v9", lightning: "l1" })
          : lightning.promise;
      await card._refreshManifest(false);
      expect(card._lightningVersion).toBe("l1");

      card._teardown();
      // Attached again, with lightning data of its own.
      const own = new Map();
      card._initialized = true;
      card._lightningMap = own;
      card._lightningVersion = "l2";

      if (fails) lightning.reject(new Error("upstream 502"));
      else lightning.resolve({});
      await new Promise((done) => setTimeout(done, 0));

      expect(card._lightningMap).toBe(own);
      expect(card._lightningVersion).toBe("l2");
    }
  });

  it("lightning data still reaches a card that stays, and a failed request is tried again", async () => {
    for (const fails of [false, true]) {
      const card = new MeteoSwissRadarCard();
      card._config = { layer_lightning: true };
      card._initialized = true;
      card._animVersion = "v9";
      card._dataReady = true;
      const shown = [];
      card._showLightningForFrame = (index) => shown.push(index);
      card._api = (path) => {
        if (String(path).endsWith("versions.json")) {
          return Promise.resolve({ "precipitation/animation": "v9", lightning: "l1" });
        }
        return fails ? Promise.reject(new Error("upstream 502")) : Promise.resolve({});
      };
      await card._refreshManifest(false);
      await new Promise((done) => setTimeout(done, 0));

      expect(card._lightningVersion).toBe(fails ? null : "l1");
      expect(shown.length).toBe(fails ? 0 : 1);
    }
  });
});
