# ADR-0015: Hideable timeline and a resting frame that follows the latest measurement

- **Status:** Accepted
- **Date:** 2026-12-24
- **Issue:** #288 (request #287)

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

## Consequences

- No new endpoint, dependency or build step (ADR-0002); frontend only.
- A paused card left on the latest measurement no longer falls behind.
- Out of scope: a "next forecast" resting mode, hiding the play button,
  changes to `time_axis`, `autoplay_mode` or the outage recovery.
