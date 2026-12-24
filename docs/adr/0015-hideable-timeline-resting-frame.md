# ADR-0015: Hideable timeline, a resting frame that follows the latest measurement, and a way back to now

- **Status:** Accepted
- **Date:** 2026-12-24
- **Issue:** #288, #290 (request #287)

## Context

A paused card was re-anchored to the moment it was showing on every manifest
refresh (`_reanchorIndex`), so a card nobody touches slowly drifted into the
past. On a wall tablet the slider was found hours behind. Hiding the slider
alone would leave no way back to the current image.

## Decision

One optional card option, default unchanged: `timeline: true`. Only the
literal `false` hides the whole `#timeline` element, including the
`time_axis` rows. The map, legend, label, attribution and play button stay.

Resting frame on a manifest refresh (compared against the old frame list,
before `this._frames` is replaced):

- **Paused, slider visible:** if the card showed the latest measurement it
  moves to the new latest measurement; if the user moved it elsewhere,
  `_reanchorIndex` behaves as before.
- **Paused, slider hidden:** every refresh goes to the latest measurement.
- **Playing, or paused by an outage (`_pausedByFailure`):** unchanged.
  `autoplay_mode` works as before.

With the slider hidden, the play button still cycles paused, window, full,
paused. The press that ends playback jumps to the latest measurement. This
lives in `_togglePlay`, not `_pause()`, which teardown, scrubbing and the
outage pause also use.

Changing `timeline` in the editor applies in place (no rebuild, no fetch).
Switching it off while paused jumps to the latest measurement; switching it
on builds the labels for the current width. Before the first data is loaded
the timeline stays hidden either way. The editor gets a "Timeline" chip in
the Display section, part of its reset and summary.

### Back to now (#290)

A card is **away** when data is loaded, it is not playing, not paused by an
outage (`_pausedByFailure`), and `_frameIndex` is not
`_lastMeasurementIndex()`. One method, `_updateAway()`, decides it and keeps
the button and the timer in step; it runs wherever the frame index, the play
state or `_dataReady` changes.

- A **Now** button (bottom left, above the label, in one `pointer-events:
  none` column with `#label`) is visible exactly while the card is away. A
  press jumps to the latest measurement and stays paused.
- A card that is away and untouched for `RETURN_TO_NOW_MS` (5 minutes) does
  the same. `pointerdown` and `wheel` on the map or the timeline restart the
  countdown; a manifest refresh does not; a running slider drag restarts it
  instead of jumping. There is one timer per card; it is cleared when the
  card stops being away and on disconnect, and a re-attach inside the
  teardown debounce while away starts a fresh one. A paused autoplay card
  goes to the latest measurement and does not resume playing.
- Both apply to every card; there is no option to turn them off.
- The editor gets a "Timeline range" section (Playback, then Timeline range,
  then Display) with number fields for the existing `past_hours` and
  `forecast_hours`. An empty field removes the key, `0` is kept, and the
  section reset removes both.

## Consequences

- No new endpoint, dependency or build step (ADR-0002); frontend only.
- A paused card left on the latest measurement no longer falls behind.
- Out of scope: a "next forecast" resting mode, hiding the play button,
  changes to `time_axis`, `autoplay_mode` or the outage recovery.
