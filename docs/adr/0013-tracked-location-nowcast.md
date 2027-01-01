# ADR-0013: Rain nowcast for tracked people and devices

- **Status:** Accepted
- **Date:** 2026-12-09
- **Issue:** #273 (requested in #265; scope agreed there, owner decision
  2026-12-09 on the age limit and zones)

## Context

ADR-0009 evaluates the radar at one fixed point: the Home Assistant
location. Users asked for a rain warning *where they are*, to drive their
own notifications. Home Assistant already knows where people are, through
`person` and `device_tracker` entities, but that knowledge comes in
different qualities: a phone's GPS fix (possibly old or coarse), or only a
zone name from a router tracker, whose state can sit unchanged for hours
while the person really is at home.

## Decision

Add the flat config-entry option `tracked_location_entities`: a list of
`person` / `device_tracker` entity ids, picked in an optional multi-entity
selector in its own options section. Empty (the default) changes nothing.

- **One coordinator per tracked entity**, the same
  `MeteoSwissRadarNowcastCoordinator` with an optional
  `location_entity_id`. Frames still come only through the proxy's
  `async_get_json`, its cache and in-flight dedup (ADR-0009): no second
  client, no new upstream path, no broader allowlist.
- **Position on every refresh**, by one pure helper over the state
  machine (`resolve_tracked_position`):
  1. a missing, `unavailable` or `unknown` state gives no position;
  2. finite own `latitude`/`longitude` are used; if the reporting tracker
     (the entity, or a person's `source` tracker) has `source_type: gps`,
     only when `gps_accuracy` is at most 1000 m and its `last_reported` is
     at most 3 hours (`LOCATION_MAX_AGE`) old;
  3. otherwise the first zone in `in_zones` with coordinates (the zone
     centre), or `zone.home` for state `home` where `in_zones` does not
     exist yet (HA 2024.7); no age limit;
  4. otherwise no position.
- **No position, or a position outside radar coverage, reads `unknown`.**
  The entities stay available. The integration's home location is never a
  fallback: a warning for the wrong place is worse than none.
- **A move of 2 km or more** between two evaluations drops the event
  history (`previous=None`); an event at the old place does not carry over.
- **Radar only, no protection.** Tracked coordinators get no weather entity
  (the configured one forecasts home; ADR-0010) and no protection hold or
  binary sensor. The radar threshold (ADR-0011) applies to them too.
- **Two sensors per entity** on the existing device: status (enum) and
  *Rain in*, unique id `{DOMAIN}_{entry_id}_{tracked_entity_id}_{key}`,
  named through a `{name}` translation placeholder. They exist only while
  `nowcast_enabled` is on, and are created even when home is outside
  coverage (then only the home entities are skipped).
- **No coordinates leave the coordinator.** The status sensor says how the
  position was found (`location_source`: `gps`, `zone`, `none`;
  `location_age_minutes` for GPS), never where. Logs name the entity, not
  the position. Diagnostics list the tracked coordinators without entity
  ids or positions, and redact the option.

## Consequences

People get a radar rain countdown for where they are, ready for their own
automations, without the integration sending notifications itself. Each
tracked entity adds one 5-minute evaluation; the frames are shared through
the proxy cache, so upstream traffic grows only by the few frames one
location fetches that another does not (the active-event extension).
Positions older than three hours, coarse fixes and places without a known
zone read `unknown` rather than guessing, so `unknown` is common away from
GPS. Changing the list reloads the entry like every other option.

## Amendment 2027-01-01 (#300)

The status sensor reads `no_data` instead of `unknown` when there is no
position or the position is outside radar coverage. Home Assistant reserves
`unknown` for "no value" and shows its own label for it, so the translated
"No data" text never appeared. *Rain in* has no value then and still reads
`unknown`. Decided by: owner.
