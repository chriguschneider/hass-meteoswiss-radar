# ADR-0014: Map can follow the app user or a chosen entity

- **Status:** Accepted
- **Date:** 2026-12-09
- **Issue:** #272 (request #271)

## Context

The card always centres on `center` or the Home Assistant home. Households
asked for a dashboard that shows where *they* are when opened in the phone,
while a wall tablet keeps showing the house, without one dashboard per
person.

## Decision

Two optional card options, both off by default (no migration):

- `follow_user: true`: inside the Home Assistant companion app the map
  follows the person of the logged-in user (the `person.*` state whose
  `user_id` attribute equals `hass.user.id`). In a browser it does nothing.
  The app is detected like the HA frontend does (`src/data/external.ts`):
  `window.externalApp || window.externalAppV2 ||
  window.webkit?.messageHandlers?.getExternalAuth`.
- `center_entity: <entity>` (`person`, `device_tracker` or `zone`): the map
  follows that entity for everyone, also in a browser.

Followed entity: the app user's person with `follow_user`, otherwise
`center_entity`, otherwise none. Its position is its own finite
`latitude`/`longitude`; else the first zone in `in_zones` with coordinates;
else, with state `home`, the HA home; else none (never `[0, 0]`).

With a position it is the map centre (before `center`) and a second,
non-interactive marker sits there; the house marker stays at the HA home.
The card re-centres, keeping the zoom, only when the followed coordinates
change. The editor's Location panel gets a toggle and an entity selector.

## Consequences

- No new endpoint, dependency or build step (ADR-0002); the card only reads
  `hass.states`, which the dashboard user can already see.
- Privacy: `center_entity` shows that position to everyone who can see the
  dashboard; `follow_user` shows each user only their own.
- No age or accuracy check: a stale position is shown as is.
- The Python integration, nowcast sensors and the proxy are untouched.
