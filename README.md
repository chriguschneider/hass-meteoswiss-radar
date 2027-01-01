<p align="center">
  <img src="https://raw.githubusercontent.com/chriguschneider/hass-meteoswiss-radar/master/docs/images/icon.svg" alt="MeteoSwiss Radar icon: raindrops on a radar screen" width="120" />
</p>

<h1 align="center">MeteoSwiss Radar</h1>

<p align="center"><em>The app's radar, on your dashboard.</em></p>

<p align="center">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/License-MIT-yellow.svg" /></a>
  <a href="https://hacs.xyz/"><img alt="HACS Default" src="https://img.shields.io/badge/HACS-Default-41BDF5.svg" /></a>
  <a href="https://github.com/chriguschneider/hass-meteoswiss-radar/releases/latest"><img alt="Latest release" src="https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fchriguschneider%2Fhass-meteoswiss-radar%2Fbadges%2Frelease.json" /></a>
  <a href="https://github.com/chriguschneider/hass-meteoswiss-radar/actions/workflows/ci.yml"><img alt="CI status" src="https://img.shields.io/github/actions/workflow/status/chriguschneider/hass-meteoswiss-radar/ci.yml?branch=master&label=CI" /></a>
  <a href="https://sonarcloud.io/summary/overall?id=chriguschneider_hass-meteoswiss-radar&branch=master"><img alt="Quality Gate Status" src="https://sonarcloud.io/api/project_badges/measure?project=chriguschneider_hass-meteoswiss-radar&metric=alert_status" /></a>
  <a href="https://github.com/chriguschneider/hass-meteoswiss-radar/releases"><img alt="Downloads" src="https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fchriguschneider%2Fhass-meteoswiss-radar%2Fbadges%2Fdownloads.json" /></a>
  <a href="https://github.com/chriguschneider/hass-meteoswiss-radar/stargazers"><img alt="Stars" src="https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fchriguschneider%2Fhass-meteoswiss-radar%2Fbadges%2Fstars.json" /></a>
  <a href="https://github.com/chriguschneider/hass-meteoswiss-radar/commits/master"><img alt="Last commit" src="https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fchriguschneider%2Fhass-meteoswiss-radar%2Fbadges%2Flastcommit.json" /></a>
  <a href="https://buymeacoffee.com/chriguschneider"><img alt="Buy Me a Coffee" src="https://img.shields.io/badge/Buy%20Me%20a%20Coffee-support-FFDD00.svg" /></a>
  <a href="#ai-assisted-development"><img alt="AI Assisted" src="https://img.shields.io/badge/AI-assisted-2196F3.svg" /></a>
</p>

<p align="center">
  <a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=chriguschneider&repository=hass-meteoswiss-radar&category=integration"><img src="https://my.home-assistant.io/badges/hacs_repository.svg" alt="Open in HACS" /></a>
  &nbsp;·&nbsp;
  <a href="docs/CONFIGURATION.md">Configuration</a>
  &nbsp;·&nbsp;
  <a href="https://github.com/chriguschneider/hass-meteoswiss-radar/issues">Issues</a>
  &nbsp;·&nbsp;
  <a href="CHANGELOG.md">Changelog</a>
</p>

<p align="center">
  <img
    src="https://raw.githubusercontent.com/chriguschneider/hass-meteoswiss-radar/master/docs/images/card.png"
    alt="The card showing a forecast frame over western Switzerland, with the intensity legend, the overlay layers, and the scrubbing timeline"
    width="440"
  />
</p>

If you live in Switzerland, the MeteoSwiss app's radar loop is probably what you
check before hanging the laundry outside. This puts that same loop on your Home
Assistant dashboard.

- **The whole animation.** About 12 h of measured radar running straight into
  ~28 h of forecast, as one timeline. Play it, or drag to any moment.
- **Lightning, snow, sleet and freezing rain** as optional overlays, same as the
  app's own toggles.
- **Centred on your home**, any place you pick or, in the app, on you. Legend in
  mm/h.
- **No YAML needed.** There's a visual editor, and the defaults just work.
- **When MeteoSwiss changes something upstream**, you get a small banner
  instead of a broken map.
- **Optional rain-nowcast entities** for automations — "is it raining at my
  house, and is rain due in the next half hour" — off by default, from the same
  radar data. See [`LOCAL_NOWCAST.md`](LOCAL_NOWCAST.md).

## Install

Search HACS for **MeteoSwiss Radar** and click Install, or use the button:

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=chriguschneider&repository=hass-meteoswiss-radar&category=integration)

Then restart Home Assistant and add the integration under Settings → Devices & Services.

Finally, drop the card on a dashboard:

```yaml
type: custom:meteoswiss-radar-card
```

That's the whole config — it finds your home location by itself. Everything else
is optional and lives in [docs/CONFIGURATION.md](docs/CONFIGURATION.md).

Needs Home Assistant **2024.7.0 or newer**. Uninstalling needs a restart,
because the integration serves the card as a frontend resource.

### "Custom element doesn't exist: meteoswiss-radar-card"

The card ships inside the integration, so HACS alone doesn't make it appear.
Check, in order:

1. **Restarted** Home Assistant after the HACS download.
2. **Added the integration** under Settings → Devices & Services → Add
   integration → *MeteoSwiss Radar*. Downloading it in HACS is not enough; the
   card is only registered once the integration is set up.
3. **Reloaded the browser tab.** Home Assistant adds the card to the page when
   the page loads, so a tab that was open while you added the integration
   doesn't have it yet. In the Companion app, reset the frontend cache.

## Overlay layers

Four optional layers, switched on per card in the editor or in YAML:

```yaml
type: custom:meteoswiss-radar-card
layer_lightning: true
layer_snow: true
```

One thing surprises people: **lightning only exists on past frames, and snow,
sleet and freezing rain only on forecast frames.** That's how MeteoSwiss
publishes it — they don't predict lightning, and they don't record precipitation
type. So a snow overlay shows nothing while you scrub through recorded radar,
and lightning vanishes the moment you cross into the forecast. The app behaves
the same way.

The card speaks German, French and Italian: the timeline's weekday labels
follow your Home Assistant profile language, and the map label, legend and
banners are translated for the four MeteoSwiss languages (English fallback).
The card editor stays English.

## Rain nowcast (optional)

For automations the integration can also evaluate the radar at your Home
Assistant location. It is off by default: switch it on under Settings → Devices
& services → MeteoSwiss Radar → Configure. The options dialog has the toggle
*Rain sensors for my home* and two headed sections: *Rain protection: smooth
out flapping* with *Minimum on-time* (minutes, default 30, 0 disables) and
*Next rain beyond 2 hours* with *Weather entity for the hourly forecast*.

Beyond the radar's own horizon, *Next rain* can read the hourly forecast of a
`weather.*` entity. Pick one as the weather entity, and for
[MeteoSwiss Weather](https://github.com/chriguschneider/hass-meteoswiss-weather)
make sure its **hourly forecast option is on**: the nowcast calls
`weather.get_forecasts` with type `hourly`, so an entity without an hourly
forecast adds nothing.

| Entity | What it tells you |
| --- | --- |
| `binary_sensor.meteoswiss_radar_rain_protection` | A binary sensor (not a switch) that is `on` from 30 minutes before rain until a 30-minute dry window is confirmed, held on for at least the configured minimum. Attributes include `protection_hold_until`. Radar only, never layered with model data. |
| `sensor.meteoswiss_radar_rain_nowcast_status` | `dry`, `approaching`, `active` or `no_data`. Attributes you can automate on: `currently_wet`, `protection_active`, `event_start`, `event_end`, `event_end_open`, `warning_lead_minutes`, `dry_window_minutes`. |
| `sensor.meteoswiss_radar_next_rain` | When rain is next expected. Attribute `source` is `radar` or `forecast`; `radar_event_start` is the start of the radar's own event. |
| `sensor.meteoswiss_radar_rain_in` | Minutes until rain while it is approaching. |
| `sensor.meteoswiss_radar_expected_dry_from` | When it is expected to be dry again. |

Entity IDs follow the language active when they were first created. The long
form, with every attribute, is in [`LOCAL_NOWCAST.md`](LOCAL_NOWCAST.md).

### Rain where you are

With *Rain sensors for my home* on, under *Rain where you are* you can pick
`person` or `device_tracker` entities. Each gets its own *Rain status (Name)*
and *Rain in (Name)* sensor, read from the radar wherever that person or phone
is, every 5 minutes. They use a GPS position (accurate to 1 km, at most 3 hours
old) or the centre of the zone the person is in; without a usable position, or
outside radar coverage, *Rain status* reads `no_data` and *Rain in* reads
`unknown`. They are radar only and never fall back to your home location. The
home sensors and rain protection stay as they are.

Ready for your own notification, e.g. rain within 20 minutes while Alice is out
(Home Assistant 2024.10 or newer). *Rain in* has a value only while rain is
approaching (`unknown` while it rains or stays dry); the trigger fires when it
drops below 20. Entity ids come from the person's or device's name and the
language at creation; check them under Settings → Entities.

```yaml
automation:
  - alias: "Rain warning for Alice"
    triggers:
      - trigger: numeric_state
        entity_id: sensor.meteoswiss_radar_rain_in_alice
        below: 20
    conditions:
      - condition: not
        conditions:
          - condition: state
            entity_id: person.alice
            state: home
    actions:
      - action: notify.mobile_app_alice_phone
        data:
          message: >-
            Rain in {{ states('sensor.meteoswiss_radar_rain_in_alice') }} min
            where you are.
```

## Works together

This integration, [MeteoSwiss Weather](https://github.com/chriguschneider/hass-meteoswiss-weather)
and the [weather-station-card](https://github.com/chriguschneider/weather-station-card)
are three independent installs; none needs the others. Together they cover
more:

```
hass-meteoswiss-weather ──(hourly forecast, option on)──▶ this integration ──(next_rain sensor)──▶ weather-station-card
hass-meteoswiss-weather ──(weather entity · station sensors · zero-degree level + curve)──▶ weather-station-card
```

| What you want | Which piece | Setting |
| --- | --- | --- |
| The radar animation | This card | `type: custom:meteoswiss-radar-card` |
| When rain is next expected | This integration | Nowcast on; weather entity = MeteoSwiss Weather with its hourly forecast on; in weather-station-card `sensors.next_rain` |
| Forecast, measured values, snow line | MeteoSwiss Weather | Shown by weather-station-card |

Forum threads: [weather-station-card](https://community.home-assistant.io/t/1011385)
and [MeteoSwiss Weather](https://community.home-assistant.io/t/meteoswiss-weather-official-swiss-open-data-no-app-api-history-back-to-1980/1029728).

## How it works

The integration proxies the MeteoSwiss app API, because those endpoints send no
CORS headers and a browser simply can't call them. The proxy sits behind Home
Assistant's auth and only reaches an allowlist of MeteoSwiss paths, so it can't
be turned into an open relay.

The card then draws the radar contours onto a swisstopo basemap with Leaflet. If
you want the details — the reverse-engineered wire format, the architecture
decisions — see [FORMAT.md](FORMAT.md) and [docs/adr/](docs/adr/).

## Contributing

Issues and PRs welcome. [AGENTS.md](AGENTS.md) has the working agreement, and
`npm test` / `python -m pytest -q` run the two suites.

Corrections to [FORMAT.md](FORMAT.md) are especially welcome — the format is
reverse-engineered, so if something looks wrong there, it probably is.

## AI-assisted development

Built by Chrigu & Claude — a human and an LLM working together. The architecture
calls, the trade-offs and the reverse-engineering are mine; a good share of the
typing, refactors and test scaffolding was
[Claude Code](https://claude.com/claude-code).

AI-assisted commits carry a `Co-Authored-By:` trailer, so the history stays
honest. The badge is there because being upfront about how software gets made
beats pretending otherwise.

If the card earned a spot on your dashboard,
[a coffee](https://buymeacoffee.com/chriguschneider) is a nice way to say
thanks. (Claude doesn't drink coffee. More for me.)

## Attribution & licence

Radar data from [MeteoSwiss](https://www.meteoschweiz.admin.ch), basemap from
[swisstopo](https://www.swisstopo.admin.ch), rendering by
[Leaflet](https://leafletjs.com). An independent community project — not
affiliated with or endorsed by either agency.

The swisstopo licence requires the attribution chip on the map. There's an
option to hide it, but think twice before doing that publicly.

MIT — see [LICENSE](LICENSE).
