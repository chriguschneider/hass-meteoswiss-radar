# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).
This project uses a `v` prefix on release tags from v0.9.0 onward (e.g. `v0.9.0`);
the two existing tags (`0.7.6`, `0.8.0`) keep their original form.

## [Unreleased]

## [v0.20.0-beta.1] — 2027-01-02

![The rain status of a tracked person in Home Assistant reads "No data"](https://raw.githubusercontent.com/chriguschneider/hass-meteoswiss-radar/master/docs/images/rain-status-no-data.png)

**The rain status now says "No data" when the radar has none.** Until now Home Assistant showed "Unknown". Behind it the value changes from `unknown` to `no_data`, so **automations that check for it need a small change**. Rain protection also follows when you change your home location, and the card copes better with missing locations and interrupted loading.

**This is a beta** for anyone who wants to try it early: open MeteoSwiss Radar in HACS, choose *Redownload* and switch on *Show beta versions*.

**What you need to do:** restart Home Assistant after updating, then reload the browser. If an automation or template checks the rain status for `unknown`, change it to `no_data`.

### Details

#### Changed

- **Breaking: the rain status reports `no_data` instead of `unknown`.** This affects the rain status sensor for your home, the *Rain status* sensor of each person, and the `status` attribute of *Rain protection*. `has_value()` is now true for `no_data`, so a template that relied on it to skip missing data needs its own check. *Rain protection* itself and sensors without a value (such as *Rain in* or *Expected dry again from*) still report `unknown`. Requires restart.
- **New icon.** The integration has its own icon, raindrops on a radar screen, instead of the MeteoSwiss app icon. It shows under *Settings → Devices & services*. Requires restart; if the old icon stays, clear the browser cache.

#### Fixed

- **Rain protection follows a changed home location.** Changing the home location in Home Assistant now reloads the integration, so the rain sensors look at the new place instead of the old one until the next restart. Requires restart.
- **Rain forecast in inches.** If your weather entity reports precipitation in inches, light rain in `next_rain` is no longer missed. Requires restart.
- **Card without a home location.** If Home Assistant has no valid home location, the card now shows a fixed view of Switzerland (or your `center`) without a house marker instead of staying empty, and a failed map start no longer blocks the next try. Frontend only (browser reload).
- **Follow position ignores unavailable entities.** A person or tracker that is `unavailable` or `unknown` no longer moves the map to its leftover coordinates. Frontend only (browser reload).
- **`play_forecast_until` on clock-change days.** When the next day has a clock change, playback now ends at the wanted local time instead of an hour off. Frontend only (browser reload).
- **Card removed while it is still loading.** Data that arrives after the card is gone no longer brings back a warning, restarts playback, or keeps decoded pictures in memory. Frontend only (browser reload).

## [v0.19.0] — 2026-12-25

![The radar options in Home Assistant with the new "Rain where you are" section and one person picked](https://raw.githubusercontent.com/chriguschneider/hass-meteoswiss-radar/master/docs/images/rain-where-you-are.png)

**Rain warnings where you are, and a radar that finds its way back to now.** Pick people or phones and each gets a *Rain in* sensor that moves with them, say for "rain in 15 minutes" on the way home. Looked at another hour on the map? One tap on *Now* brings you back, or just leave it for five minutes.

**What you need to do:** restart Home Assistant after updating, then reload the browser (twice if the *Now* button does not show up yet).

### Details

#### Added

- **Rain warning where you are.** Pick people or phones in the nowcast options and each gets its own *Rain in* and *Rain status* sensor that follows them, ready for your own notification automation. Needs *Rain sensors for my home* switched on. Home sensors and rain protection are unchanged. Requires restart.
- **Map can follow you.** New optional `follow_user` card option: in the Home Assistant app the radar centres on where you are and shows a marker there, in a browser it keeps showing the house. `center_entity` follows a chosen person or device for everyone instead. The house marker stays at home. Frontend only (browser reload).
- **Back to now with one tap.** When the map shows another moment, a *Now* button appears above the time label. Leave the card alone for five minutes and it returns to the latest measurement by itself. Frontend only (browser reload).
- **Hide the timeline.** New optional `timeline` card option (also in the editor under Display): switch it off and the card has no slider and rests on the latest measurement whenever it is not playing, handy on a wall tablet. Frontend only (browser reload).
- The visual editor can limit the timeline: hours of history and hours of forecast. Frontend only (browser reload).

#### Fixed

- Rain sensors and rain protection no longer go *unavailable* for five minutes after a single failed radar update, so automations do not fire twice; after 15 minutes without data they still turn unavailable. Requires restart.
- A paused card left on the latest measurement now moves on with every new one instead of slowly falling behind. Frontend only (browser reload).
- The slider no longer gets stuck when you drag it with the mouse a second time. Frontend only (browser reload).

Thanks to marcohediger and N4th4 for the ideas.

#### Under the hood

- ADR-0013: one radar-only coordinator per tracked entity, sharing the proxy cache; positions never appear in attributes, logs or diagnostics.
- ADR-0014: the card follows a person or chosen entity without storing any positions.
- ADR-0015: when a paused card moves on with new data, and when it returns to the latest measurement.
- Downloaded diagnostics include a redacted `tracked_locations` block.

## [v0.19.0-beta.1] — 2026-12-20

![The radar options in Home Assistant with the new "Rain where you are" section and one person picked](https://raw.githubusercontent.com/chriguschneider/hass-meteoswiss-radar/master/docs/images/rain-where-you-are.png)

**Rain warnings where you are, not only at home.** Pick people or phones in the radar options and each gets its own *Rain in* sensor that moves with them. Build a notification on it, like "rain in 15 minutes" on the way home from work. In the app, the radar map can now follow you too.

**This is a beta** for anyone who wants to try it early: open MeteoSwiss Radar in HACS, choose *Redownload* and switch on *Show beta versions*.

**What you need to do:** restart Home Assistant after updating, then reload the browser.

### Details

#### Added

- **Map can follow you.** New optional `follow_user` card option: in the Home Assistant app the radar centres on where you are and shows a marker there, in a browser it keeps showing the house. `center_entity` follows a chosen person or device for everyone instead. The house marker stays at home. Frontend only (browser reload).
- **Rain warning where you are.** Pick people or phones in the nowcast options and each gets its own *Rain in* and *Rain status* sensor that follows them, ready for your own notification automation. Needs *Rain sensors for my home* switched on. Home sensors and rain protection are unchanged. Requires restart.

#### Fixed

- Rain sensors and rain protection no longer go *unavailable* for five minutes after a single failed radar update, so automations do not fire twice; after 15 minutes without data they still turn unavailable. Requires restart.

#### Under the hood

- ADR-0013: one radar-only coordinator per tracked entity, sharing the proxy cache; positions never appear in attributes, logs or diagnostics.
- ADR-0014: the card follows a person or chosen entity without storing any positions.
- Downloaded diagnostics include a redacted `tracked_locations` block.

## [v0.18.0] — 2026-11-18

![The card editor's new Location panel with Thun picked from the place search, and the preview map next to it centred on Thun](https://raw.githubusercontent.com/chriguschneider/hass-meteoswiss-radar/master/docs/images/editor-location.png)

**Centre the map on any place, right in the editor.** Want the radar around your holiday flat, your parents' village or the office instead of home? Open the card editor, switch on *Use another location*, then search for a town or drag the pin. The house marker stays at home.

**What you need to do:** restart Home Assistant after updating, then reload the browser (twice if the new panel does not show up yet).

### Details

#### Added

- **Location panel in the card editor**, first in the editor. It shows your Home Assistant home; *Use another location* opens a place search and a map with a draggable pin, and saves the point as the existing `center` option. The preview follows while you drag. Cards that already set `center` in YAML keep working. The search asks Open-Meteo only when you click *Search*. Frontend only (browser reload).

#### Fixed

- The rain sensors no longer make Home Assistant log missing-target warnings while your weather entity is still starting (after a restart or a reload). The forecast part waits until the entity is ready; the radar answer is unaffected. Thanks to @martins-netizen. Requires restart.

#### Under the hood

- ADR-0012: the editor may call Open-Meteo's geocoding on click; the card never calls it at runtime, and the proxy allowlist is unchanged.

## [v0.17.0] — 2026-10-27

### Added

- A choice of 0 or 1 mm/h under *Configure → Radar rain detection*.
  The default remains 1 mm/h; 0 includes the weakest precipitation band for
  sensitive awnings, with a higher risk of false alarms. Saving applies the
  choice by reloading the entry.

### Fixed

- The radar card no longer stays blank for good if it fails while starting up;
  it shows the error and tries again on the next update. Frontend only
  (browser reload).
- Handle unexpected radar-card initialization and element-registration failures
  without unhandled Promise rejections. Frontend only (browser reload).

## [v0.16.0] — 2026-10-21

### Added

- Optional local rain nowcast, evaluated from the same radar frames at your
  Home Assistant location and off by default (Settings → Devices & services →
  MeteoSwiss Radar → Configure → *Rain sensors for my home*; #190, #209):
  - `sensor.meteoswiss_radar_next_rain`: when rain is next expected, with the
    attributes `source` (`radar` or `forecast`) and `radar_event_start`
    (#203, #218)
  - `sensor.meteoswiss_radar_rain_nowcast_status`: `dry`, `approaching`,
    `active` or `unknown`, translated, with attributes such as
    `currently_wet`, `protection_active`, `event_start`, `event_end` and
    `event_end_open` (#190, #214)
  - `binary_sensor.meteoswiss_radar_rain_protection`: a conservative signal
    for awnings and the like, with `protection_hold_until` and a *Minimum
    on-time* option (default 30 minutes, 0 disables; #216)
  - `sensor.meteoswiss_radar_rain_in` and
    `sensor.meteoswiss_radar_expected_dry_from`

  Details in [LOCAL_NOWCAST.md](LOCAL_NOWCAST.md). Requires restart
- A weather-entity option lets *Next rain* continue beyond the radar's
  horizon with that entity's hourly forecast, for example MeteoSwiss Weather
  with its hourly forecast option on (#218). Requires restart
- The options dialog is grouped into two headed sections, *Rain protection:
  smooth out flapping* and *Next rain beyond 2 hours*, with clearer labels
  (*Rain sensors for my home*, *Minimum on-time*, *Weather entity for the
  hourly forecast*) and German, French and Italian translations (#238, #239).
  Requires restart
- Diagnostics download (Settings → Devices & services → MeteoSwiss Radar → ⋮
  → Download diagnostics): attach it to a bug report instead of pasting logs.
  It holds the integration version, the options, whether the local nowcast is
  enabled and the nowcast's last state. Your home location, zone and any URLs
  are redacted (#226). Requires restart

### Changed

- *Next rain* is now a short text ("Now", "12 min", "17:00", "Mo 14:00" or "No
  rain") instead of a timestamp, so it no longer reads `unknown` on a dry day;
  the timestamp moves to the `at` attribute, and `checked_until` says how far
  "No rain" reaches. On a dry day the radar now answers up to two hours ahead
  and the weather entity only beyond that (#238, #239). Requires restart
- `sensor.meteoswiss_radar_rain_in` and
  `sensor.meteoswiss_radar_expected_dry_from` are disabled by default for new
  installs, as they are `unknown` most of the time; enable them in the entity
  settings if you use them (#238, #239). Requires restart
- The project adopts the shared repo standard for contributor and release
  conventions (#220). No change to the card or the entities, so
  nothing to do on your side

### Fixed

- Rain is classified from the legend in the MeteoSwiss manifest, and the
  legend band is taken from the area's position rather than its colour (#212,
  #219). Requires restart
- The radar map is now dimmed with the rest of the dashboard when a pop-up
  opens (e.g. a Bubble Card pop-up) (#232). Frontend only (browser reload)

## [v0.15.0] — 2026-09-21

### Added

- The card speaks German, French and Italian: the timeline's weekday labels
  follow the HA profile language (any language, via `Intl`), and the map
  label, legend overlays, mode hint and error banners are translated for the
  four MeteoSwiss languages, falling back to English. Switching the profile
  language relabels an open card in place. The card editor stays English
- Config-flow translations for German, French and Italian

### Changed

- The config-flow dialog and the README now tell you to reload the browser
  tab after adding the integration: the card is injected at page load, so a
  tab left open reports "Custom element doesn't exist: meteoswiss-radar-card"

## [v0.14.0] — 2026-08-25

### Changed

- Releases now ship a `meteoswiss_radar.zip` asset and `hacs.json` sets
  `zip_release` (ADR-0008). HACS only increments a release's download counter
  when it fetches an *asset*, and for an integration it only does that with
  `zip_release` set — otherwise it walks the repo tree. That is why every
  release from `0.7.6` to `v0.13.0` reports **0 downloads** despite real
  installs, and why the README's downloads badge could never move. HACS also
  installs faster from one artifact than from a tree walk (#185)

### Fixed

- CI: `release.yml` now reads the annotated tag's message through the GitHub
  API instead of `git tag -l`. `actions/checkout` fetches the real tags and
  then force-overwrites the triggering one with the resolved commit
  (`+<sha>:refs/tags/<tag>`), so locally the tag reports as a `commit` and its
  message is unreachable — v0.13.0 shipped titled bare `v0.13.0` instead of
  carrying its subject. The lightweight-tag guard is preserved, so a bare tag
  still cannot title a release with a commit subject (#183)

## [v0.13.0] — 2026-08-25

### Added

- CI: `.github/workflows/codeql.yml` — the static analysis ADR-0005 decided
  and #134 never wrote. `security-extended` over `javascript-typescript` and
  `python`, on PRs, on `master`, and weekly (Saturday 02:15 UTC). Vendored
  Leaflet and the binary test fixtures are excluded, mirroring
  `sonar.exclusions` (#180)
- CI: `.github/workflows/smoke-test.yml` — the weekly upstream tripwire
  ADR-0006 decided and that was likewise never written. Monday 02:00 UTC, it
  decodes live measurement and forecast frames and, on failure, opens or
  updates an "Upstream API format drift detected" issue rather than failing
  PRs. Deliberately labelled `bug`/`area-integration` and **not** with a
  P-label, so the autopilot does not try to fix MeteoSwiss changing their API
  (#180)
- CI: `.github/workflows/release.yml`, the tag-triggered release gate ADR-0004
  specified but that was never written. On a `v*` tag it asserts the tag
  against `manifest.json`, refuses to overwrite an existing release, extracts
  the matching `CHANGELOG.md` section as release notes, and publishes. v0.12.0
  was the last release cut by hand (#170)

### Fixed

- `tests/tools/smoke_test.py` reported upstream drift that had not happened
  when stdout was not UTF-8: the U+2713 status marks fail to encode, the print
  raises, and the broad `except` records it as a failed check. The workflow
  pins `PYTHONIOENCODING=utf-8` and the docstring warns anyone running it by
  hand (#180)
- CI: the SonarCloud job now runs `npm run coverage` before the scan. #175
  taught vitest to attribute the vm-loaded card (0 % → 81 %) and pointed
  `sonar.javascript.lcov.reportPaths` at `coverage/lcov.info`, but nothing in
  the workflow ever wrote that file, so the scanner kept seeing the card's
  ~2200 lines as uncovered and the quality gate stayed red. A guard step now
  fails loudly if the report is missing, since Sonar only warns (#171)

### Documentation

- `docs/brands-icon.md`: correct two claims that were wrong. The icon does
  **not** appear in HACS — only Home Assistant's own UI reads the in-repo
  `brand/` folder, while the HACS store list fetches
  `brands.home-assistant.io/_/{domain}/icon.png` and gets a 200 response
  carrying an "icon not available" picture. And the `home-assistant/brands`
  route is not merely superseded, it is closed: that repo's PR template
  refuses new custom components and 15 such PRs were rejected in the five days
  to 2026-08-25. Records the live measurements and the HACS-side fix in
  flight (`hacs/integration#5388`) (#84)

## [v0.12.0] — 2026-08-25

### Added

- Integration: ship the official MeteoSwiss brand icon in
  `custom_components/meteoswiss_radar/brand/`, replacing the default
  puzzle-piece in the integrations page and in HACS. Uses the brands proxy
  API (HA 2026.3+), which prefers an integration's own `brand/` folder over
  the `home-assistant/brands` CDN, so no PR against that repository is
  needed. Installs on HA older than 2026.3 keep the puzzle piece (#84)

### Changed

- CI: drop `ignore: brands` from the HACS validation job. HACS default-store
  inclusion requires the action to pass without any ignores, and the check now
  passes on its own — its validator looks for
  `custom_components/meteoswiss_radar/brand/icon.png` in the repository tree
  and only falls back to the `home-assistant/brands` CDN when that is absent
  (#85)
- CI: add the SonarCloud quality gate workflow that ADR-0007 decided but
  #134 never wrote (#165)

### Documentation

- README: restructured to the `weather-station-card` layout, with the card
  screenshot (`docs/images/card.png`) no longer a commented-out placeholder,
  and the option reference split out into `docs/CONFIGURATION.md` (#161)
- `docs/brands-icon.md`: the open question of whether HACS still demands a
  `home-assistant/brands` entry is answered — it does not, the in-repo `brand/`
  folder satisfies it, so #84 unblocks #85. Records the validator source and
  the no-ignores rule behind the CI change (#85)
- `docs/brands-icon.md`: verified icon generator and a runnable `gh` block for
  the brands submission (#84)

## [v0.11.0] — 2026-08-24

### Changed

- Card: layers are now switched only in the card configuration and an enabled
  layer is always shown — the on-card toggle buttons (which collided with the
  +/- zoom controls and lost their state on every dashboard reload) are gone;
  the legacy `layer_<x>_on` keys are ignored (#131)
- Card: editor chip changes for `layer_*` now apply to a live card without a
  full re-init (#131)

### Fixed

- Card: refresh `lightning.json` on its own version, independent of the
  animation product — a stalled animation version no longer pins stale strike
  data on the newest frames (live-verified during the 2026-08-24 thunderstorm;
  #131)

## [v0.10.0] — 2026-08-24

### Added

- Card: lightning strike overlay (`layer_lightning: true`) — point data from
  the MeteoSwiss lightning product, fetched once per version and filtered
  per measurement frame client-side; empty on forecast frames by design (#93)

### Fixed

- Proxy: detach in-flight fetch task so leader cancellation cannot kill
  coalesced joiners (#69)
- Card: guard async-init continuations against mid-await teardown so a
  disconnected card cannot leak a map, interval, or RAF loop (#68)
- Integration: re-register the card JS resource on config-entry reload so
  it is not permanently de-registered until HA restart (#67)
- Card: stop the timeline day-label loop from hanging the browser on the
  DST fall-back day (#66)
- Integration: serve vendor assets version-agnostically so old cards do
  not 404 after an upgrade and so JS-only updates no longer require a
  Home Assistant restart (#70)

### Added

- Card: Leaflet load and the three-request data chain now run in parallel,
  cutting cold-start time on slow connections (#72)

## [v0.9.0] — 2026-08-24

### Added

- Proxy: allowlist four new upstream paths for INCA precipitation-type
  overlays (snow, sleet, freezing rain) and the lightning product (#92)
- Card: infrastructure for precipitation-type overlay layers — manifest
  parsing stores overlay URLs on forecast frames, `_ensureOverlayFrame`
  fetches them best-effort (no fail-streak impact), `_showFrame` renders
  active overlays, and `_prefetch` warms upcoming overlay frames (#92)
- Card: vertical layer-toggle stack on the map (app parity); per-layer
  `layer_snow`/`layer_snowrain`/`layer_freezing_rain`/`layer_lightning`
  config keys (default `false` = button hidden) with optional
  `layer_<x>_on: true` for wall tablets (#92)
- Card: overlay legend swatches shown per active layer (#92)
- Editor: new "Layers" section with chips for each overlay layer (#92)

## [0.8.0] — 2026-08-24

### Fixed

- `package.json` version had silently drifted behind `manifest.json`; it
  is now covered by the version-sync test and brought to 0.8.0 (#64)

## [0.7.6] — 2026-08-24

First HACS release. Contains the full batch of stability, performance,
and test improvements from the 2026-08-22 architecture review.

### Fixed

- Card: paused card was not redrawn on manifest rollover, showing stale
  radar until manual reload (#1)
- Card: playback froze permanently after transient network failures; now
  retries automatically (#2)
- Card: Leaflet map, interval, and RAF loop leaked on card disconnect;
  config edits now apply in place without a full teardown and recreate (#3)
- Card: editor wrote every config key — including defaults — into the card
  config on every save; now only changed values are emitted (#4)
- Card: a first-frame fetch failure at init left the timeline and controls
  absent until reload; the card now retries (#5)
- Card: a single failed Leaflet load bricked the card until browser
  reload; the card now retries the script tag (#6)
- Card: missing `pointercancel` / `lostpointercapture` handling could kill
  autoplay on touch devices (#7)
- Card: zoom and center config values are now validated on set (#8)
- Card: time-axis day separators rendered at inconsistent fractional
  thickness; they now snap to the device pixel grid (#48)
- Integration: proxy did not guard against upstream redirects, oversized
  responses, or unexpected HTTP status codes; all three are now handled (#10)
- Integration: four setup/unload lifecycle gaps fixed (setup flag,
  teardown order, file-existence check, cache-control header) (#13)
- Integration: `hacs.json` declared HA 2024.6.0 as the minimum but the
  code requires 2024.7.0 (#62)

### Added

- Card: autoplay resumes automatically when a cached card element
  reconnects to the DOM (#9)
- Card: typed-array geometry storage; Path2D cache capped at a fixed
  constant; decoded-frame cache bounded by bytes (not frame count);
  one `Float32Array` per area with an `Int32Array` ring-offset index
  (#14, #51, #52, #53)
- Card: label DOM reuse, cached `Intl.DateTimeFormat`, and
  window-aware frame prefetch (#15)
- Integration: proxy gains server-side caching, in-flight request
  deduplication, and response compression (#11)
- Integration: vendor asset URLs embed the card version as a cache-buster
  tag (#12)
- Tests: independent Python reference decoder and window/time-logic tests
  for the card decoder (#16); full proxy allowlist, cache-header, and
  lifecycle coverage (#17)

[Unreleased]: https://github.com/chriguschneider/hass-meteoswiss-radar/compare/v0.20.0-beta.1...HEAD
[v0.20.0-beta.1]: https://github.com/chriguschneider/hass-meteoswiss-radar/compare/v0.19.0...v0.20.0-beta.1
[v0.19.0]: https://github.com/chriguschneider/hass-meteoswiss-radar/compare/v0.18.0...v0.19.0
[v0.19.0-beta.1]: https://github.com/chriguschneider/hass-meteoswiss-radar/compare/v0.18.0...v0.19.0-beta.1
[v0.18.0]: https://github.com/chriguschneider/hass-meteoswiss-radar/compare/v0.17.0...v0.18.0
[v0.17.0]: https://github.com/chriguschneider/hass-meteoswiss-radar/compare/v0.16.0...v0.17.0
[v0.16.0]: https://github.com/chriguschneider/hass-meteoswiss-radar/compare/v0.15.0...v0.16.0
[v0.15.0]: https://github.com/chriguschneider/hass-meteoswiss-radar/compare/v0.14.0...v0.15.0
[v0.14.0]: https://github.com/chriguschneider/hass-meteoswiss-radar/compare/v0.13.0...v0.14.0
[v0.13.0]: https://github.com/chriguschneider/hass-meteoswiss-radar/compare/v0.12.0...v0.13.0
[v0.12.0]: https://github.com/chriguschneider/hass-meteoswiss-radar/compare/v0.11.0...v0.12.0
[v0.11.0]: https://github.com/chriguschneider/hass-meteoswiss-radar/compare/v0.10.0...v0.11.0
[v0.10.0]: https://github.com/chriguschneider/hass-meteoswiss-radar/compare/v0.9.0...v0.10.0
[v0.9.0]: https://github.com/chriguschneider/hass-meteoswiss-radar/compare/0.8.0...v0.9.0
[0.8.0]: https://github.com/chriguschneider/hass-meteoswiss-radar/compare/0.7.6...0.8.0
[0.7.6]: https://github.com/chriguschneider/hass-meteoswiss-radar/releases/tag/0.7.6
