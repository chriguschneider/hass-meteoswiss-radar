# Architecture Decision Records

Short, dated records of decisions that shape this repo: why the proxy has
an allowlist, why the card ships without a bundler, and so on. They exist
so a later change (human or AI) does not silently undo a deliberate call.

## When to write one

Write an ADR when a change:

- alters the **proxy allowlist** or the security boundary of the proxy,
- changes **how the card is built or shipped** (a bundler, a module
  split, a new asset pipeline),
- adds a **new upstream endpoint, dataset, host or runtime dependency**,
- changes a **budget** (request cadence, traffic, cache size, ...),
- adds a **platform**, a **public config/option key** or a public API,
- adds or moves a **quality gate** (a CI job, a lint rule, a coverage
  floor),
- introduces a **new architectural pattern** or breaks a module boundary,
- **deviates from an existing accepted ADR**.

Skip it for bug fixes that keep the contract, refactors inside a module,
added test coverage, and prose/style tweaks.

## How

1. Copy [`template.md`](template.md) to `NNNN-short-slug.md` (next free
   number).
2. Fill in Context, Decision, Consequences. Keep it to a screen.
3. Land it in the same PR as the code it describes, and add it to the
   index below.

## Changing an accepted ADR

Do not rewrite it. Append a section and keep the original text:

```
## Amendment YYYY-MM-DD (#issue)

What changed and why. Decided by: <owner | ADR-NNNN>.
```

A decision that reverses the ADR gets a new ADR, and the old one's status
becomes `Superseded by ADR-NNNN`. (Older ADRs here use `## Update
YYYY-MM-DD` headings for the same thing; they stay as they are.)

## Index

- [0001 — Proxy path allowlist as the security boundary](0001-proxy-path-allowlist.md)
- [0002 — Card ships as raw JS, no build step](0002-no-build-step-raw-card.md)
- [0003 — Vendor assets served version-agnostically by an allowlist view](0003-version-agnostic-vendor-serving.md)
- [0004 — Tag-triggered release gate and Keep-a-Changelog](0004-tag-triggered-release-gate.md)
- [0005 — CodeQL static analysis as a quality gate](0005-codeql-static-analysis.md)
- [0006 — Scheduled live smoke test against MeteoSwiss API](0006-scheduled-live-smoke-test.md)
- [0007 — SonarCloud quality gate via CI-based analysis](0007-sonarcloud-quality-gate.md)
- [0008 — Ship a zip release asset so installs are countable](0008-zip-release-asset.md)
- [0009 — Local rain nowcast entities](0009-local-rain-nowcast-entities.md)
- [0010 — "Next rain" is layered, and reads the weather entity through HA](0010-layered-next-rain.md)
- [0011 — Configurable radar rain threshold](0011-configurable-radar-rain-threshold.md)
- [0012 — Editor place search via Open-Meteo geocoding](0012-editor-place-search.md)
- [0013 — Rain nowcast for tracked people and devices](0013-tracked-location-nowcast.md)
- [0014 — Map can follow the app user or a chosen entity](0014-map-follows-user-or-entity.md)
- [0015 — Hideable timeline, a resting frame that follows the latest measurement, and a way back to now](0015-hideable-timeline-resting-frame.md)
