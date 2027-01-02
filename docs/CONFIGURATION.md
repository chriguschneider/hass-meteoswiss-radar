# Configuration reference

Every option is optional. The card has a **visual editor** in the dashboard
card options UI, and everything here can be set there instead of in YAML.

The play button cycles three states: paused → play the configured window
(looping) → play the whole timeline.

## Map

| Option | Default | Description |
| --- | --- | --- |
| `height` | `400` | Map height in px. |
| `zoom` | `8` | Initial zoom, in YAML clamped to 6–15 (the visual editor offers 6–14). Out-of-range values fall back to `8`. |
| `center` | home location | `[lat, lon]` map centre, also settable in the editor's **Location** panel (place search or map). The house marker always follows the Home Assistant home location regardless of this. Without a valid home location the card shows a fixed view of Switzerland and no house marker. |
| `follow_user` | `false` | In the Home Assistant companion app, centre the map on the `person` of the logged-in user (the person whose `user_id` matches) and show a second marker there. In a browser it does nothing, so a wall tablet keeps showing the house. |
| `center_entity` | none | A `person`, `device_tracker` or `zone` entity the map follows for everyone, also in a browser. |

**Following a position.** Which one wins: in the app, `follow_user` (the user's person) before `center_entity`; in a browser, `center_entity`; then `center`; then the Home Assistant home. A position is the entity's own `latitude`/`longitude`; else the first zone in its `in_zones` attribute that has coordinates; else, when its state is `home`, the Home Assistant home. With no position (unavailable entity, no coordinates) the card falls back to `center` or home and shows no second marker. If no `person` is linked to the app user, `follow_user` finds nothing and `center_entity` is used; a linked person without a position does not fall through to `center_entity`, the card uses `center` or home. The house marker always stays at home, and the map only re-centres when the followed coordinates change, so panning by hand sticks.

**Privacy.** `center_entity` shows that position to everyone who can see the dashboard; `follow_user` shows each user only their own.

## Timeline range

How much of the available data ends up on the timeline.

| Option | Default | Description |
| --- | --- | --- |
| `past_hours` | full range | Hours of measurement history to keep. |
| `forecast_hours` | full range | Hours of forecast to keep. `0` gives a measurement-only card. |

Both are also in the visual editor under *Timeline range*; leave a field empty for the full range.

## Playback

| Option | Default | Description |
| --- | --- | --- |
| `frame_duration` | `300` | Milliseconds per animation frame. |
| `frame_stride` | `1` | Play every Nth frame — raise this on slow devices. |
| `autoplay_mode` | `off` | `off`, `window` (play the configured window on open, looping), or `full` (play the whole timeline). |
| `play_past_hours` | `1` | Play window: hours of history before now. |
| `play_forecast_hours` | `8` | Play window: hours of forecast after now. |
| `play_forecast_until` | – | Play window: clock time (`"20:00"`) to play at least until. The longer of this and `play_forecast_hours` wins. |

The legacy `autoplay: true` still works and maps to `autoplay_mode: full`.

**Back to now.** While the map shows another moment than the latest
measurement (the card is not playing and not paused by an outage), a *Now*
button appears above the time label. One press jumps to the latest
measurement and stays paused. A card that is left alone for five minutes goes
back there by itself; touching the map or the timeline restarts the five
minutes, a data refresh does not, and a slider drag in progress is never
interrupted. A paused autoplay card goes to the latest measurement but does
not start playing again. This applies to every card and has no option.

## Overlays and chrome

| Option | Default | Description |
| --- | --- | --- |
| `legend` | `true` | Intensity legend (mm/h) on the map. |
| `attribution` | `true` | The "Source: MeteoSwiss · © swisstopo" chip at the bottom centre. **The swisstopo basemap licence requires attribution** — turning this off is for private use, at your own discretion. |
| `time_axis` | `true` | Hour and date label rows under the timeline track. |
| `timeline` | `true` | The slider with its hour and date rows. `false` hides all of it (whatever `time_axis` says) and the card rests on the latest measurement whenever it is not playing: every refresh goes there (except during an outage), and so does the press of the play button that ends playback. The map, legend, label, attribution and play button stay. |
| `large_label` | `true` | Big date/time label on the map with a Measurement/Forecast line. |

## Overlay layers

Enabling a layer makes it always visible and adds its own legend swatch. There
are no on-card toggle buttons — they collided with the zoom controls and lost
their state on every dashboard reload.

| Config key | Legend label | What it shows | Available on |
| --- | --- | --- | --- |
| `layer_lightning` | Lightning | Strike points from the MeteoSwiss lightning product | **Measurement frames only** |
| `layer_snow` | Snow | INCA snow-type contours | **Forecast frames only** |
| `layer_snowrain` | Sleet | INCA sleet-type contours | **Forecast frames only** |
| `layer_freezing_rain` | Freezing rain | INCA freezing-rain-type contours | **Forecast frames only** |

That asymmetry is upstream behaviour, not a bug here: MeteoSwiss predicts
precipitation *type* only for future frames, and only records lightning for the
past. Lightning is also empty during storm-free periods, which is most of the
time.

The `layer_<x>_on` keys from v0.10.0 are obsolete and silently ignored.

## Examples

A wall tablet that starts playing the next few hours on its own:

```yaml
type: custom:meteoswiss-radar-card
height: 500
autoplay_mode: window
play_past_hours: 1
play_forecast_hours: 6
large_label: true
```

A compact "what's happening right now" card, no forecast:

```yaml
type: custom:meteoswiss-radar-card
height: 300
forecast_hours: 0
past_hours: 3
legend: false
time_axis: false
```

The next hour only, no history:

```yaml
type: custom:meteoswiss-radar-card
past_hours: 0
forecast_hours: 1
```

A wall tablet that always shows the latest measurement, with no slider to
get lost in the past:

```yaml
type: custom:meteoswiss-radar-card
height: 500
timeline: false
```

Winter setup with the precipitation-type overlays:

```yaml
type: custom:meteoswiss-radar-card
layer_snow: true
layer_snowrain: true
layer_freezing_rain: true
```
