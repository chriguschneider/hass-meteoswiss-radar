# ADR-0004: Tag-triggered release gate and Keep-a-Changelog

- **Status:** Accepted
- **Date:** 2026-08-24

## Context

Releases have been published manually and have produced drift: `0.7.6` and
`0.8.0` were tagged 19 minutes apart with identical titles; #62 and #64
were version/metadata drift caught after the fact rather than by CI. The
existing `test_versions_are_in_sync` test guards file-to-file consistency
but nothing checks the **git tag** against `manifest.json`, and nothing
requires release notes to exist before a tag is pushed.

The sibling repo `weather-station-card` already runs the target pattern:
Keep-a-Changelog `CHANGELOG.md`; on tag push, CI asserts tag == version,
extracts the matching `## [x.y.z]` section as release notes, and fails if
the section is missing.

## Decision

1. **CHANGELOG.md**: Add `CHANGELOG.md` in Keep a Changelog format
   (`https://keepachangelog.com/en/1.0.0/`), backfilling `0.7.6` and
   `0.8.0`. All future releases add a section before tagging.

2. **v-prefix tags**: Adopt the `v` prefix from `v0.9.0` onward (e.g.
   `v0.9.0`). The two existing tags (`0.7.6`, `0.8.0`) keep their original
   form. CI release logic strips the prefix with `${GITHUB_REF_NAME#v}` to
   obtain the bare version for comparison against `manifest.json`.

3. **Release workflow** (`.github/workflows/release.yml`): On
   `push: tags: ['v*']`, the workflow:
   - Asserts the bare tag version equals `manifest.json["version"]` (and
     the other version-synced files).
   - Extracts the `## [x.y.z]` section from `CHANGELOG.md`; fails if the
     section is absent or empty.
   - Creates the GitHub release with those notes via `gh release create`.
   - No release assets are needed: HACS downloads the repo zip for
     integrations.

4. **CHANGELOG test**: `tests/test_changelog.py` verifies that
   `CHANGELOG.md` exists and contains a section for the version currently
   declared in `manifest.json`, so the guard runs on every push — not just
   on tag push.

## Consequences

- A tag pushed without a matching CHANGELOG section or with a mismatched
  version string fails the release job before a GitHub release is created.
- The CHANGELOG section for the current version must be written before
  bumping version files and pushing the tag; the test on regular pushes
  enforces this after the bump but before the tag.
- Old tags (`0.7.6`, `0.8.0`) match no `v*` pattern and are not
  reprocessed; their GitHub releases remain as manually created.
- A new CI job is a quality-gate addition per `docs/adr/README.md` — hence
  this ADR.
- The release workflow itself lives in `.github/workflows/release.yml`,
  which is outside the scope of agent automation (agents may not modify
  `.github/workflows/`). It must be authored and merged by a human.

## Amendment 2026-10-19 (repo-standard adoption)

The release job now also refuses a tag whose commit has no successful
`ci.yml` run (`gh run list --workflow ci.yml --commit <sha> --status
success`). In one of the repos repo-standard was distilled from, CI sat
red on the default branch for 15 days and a release went out on top of it; the version and changelog
checks above cannot see that. CI also runs weekly, and `ci-watch.yml`
opens one issue while `master` is red. Practical effect: merge the
release commit, wait for CI on `master`, then tag. ci.yml's concurrency
group includes the event, so the weekly run never cancels a push run.

Since v0.14.0 (ADR-0008) the release does ship an asset,
`meteoswiss_radar.zip`; "no release assets are needed" in decision 3
above is superseded by that ADR.

Decided by: owner.

## Amendment 2026-12-20 (beta releases)

Betas use the version `X.Y.Z-beta.N` in all four version files
(`manifest.json`, `const.py`, `CARD_VERSION`, `package.json`), the tag
`vX.Y.Z-beta.N` and the CHANGELOG header `## [vX.Y.Z-beta.N] —
YYYY-MM-DD`. The gate is unchanged: the same version, changelog and
green-CI checks apply. `release.yml` publishes any tag that contains a
`-` as a GitHub pre-release, so HACS offers it only to users who
switched on beta versions; before this amendment a beta tag would have
gone out as a regular release to every install. The final `vX.Y.Z` after
one or more betas carries the whole release in its own CHANGELOG
section; the beta sections stay below it.

Decided by: owner.
