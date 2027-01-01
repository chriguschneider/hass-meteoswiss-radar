"""MeteoSwiss Radar: radar card, authenticated proxy, and local rain nowcast.

The integration provides:
- an authenticated HTTP proxy for the MeteoSwiss app API,
- the radar card bundle as a static frontend resource,
- local RZC/INCA rain-nowcast entities for the Home Assistant location.
"""

from __future__ import annotations

import asyncio
import collections
import gzip
import json
import logging
import re
import time
from collections.abc import Mapping
from pathlib import Path

from aiohttp import ClientError, ClientTimeout, web

from homeassistant.components.frontend import add_extra_js_url, remove_extra_js_url
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CARD_FILENAME,
    DATA_NOWCAST,
    DOMAIN,
    FRONTEND_URL_BASE,
    OPT_NOWCAST_ENABLED,
    OPT_PROTECTION_MIN_HOLD,
    OPT_RAIN_THRESHOLD,
    OPT_TRACKED_ENTITIES,
    OPT_WEATHER_ENTITY,
    PROXY_URL,
    UPSTREAM_BASE,
)

from .nowcast_core import (
    DEFAULT_PROTECTION_MIN_HOLD_MINUTES,
    DEFAULT_RAIN_THRESHOLD_MM_H,
)

_LOGGER = logging.getLogger(__name__)

# Only these upstream paths may be proxied.
_ALLOWED_PATHS = (
    re.compile(r"product/output/versions\.json"),
    re.compile(
        r"product/output/precipitation/animation/version__\d{8}_\d{4}/[a-z]{2}/animation\.json"
    ),
    re.compile(r"product/output/radar/rzc/radar_rzc\.\d{8}_\d{4}\.json"),
    re.compile(
        r"product/output/inca/precipitation/rate/version__\d{8}_\d{4}/rate_\d{8}_\d{4}\.json"
    ),
    # INCA precipitation type variants (issue #92). Three separate patterns keep
    # directory/filename coupled: freezing-rain (hyphen) in the dir but freezingrain
    # (no hyphen) in the filename is an upstream inconsistency – a single alternation
    # would incorrectly allow cross-mismatched combos like freezing-rain/.../snowrain.
    re.compile(
        r"product/output/inca/precipitation/type/snow/version__\d{8}_\d{4}/snow_\d{8}_\d{4}\.json"
    ),
    re.compile(
        r"product/output/inca/precipitation/type/snowrain/version__\d{8}_\d{4}/snowrain_\d{8}_\d{4}\.json"
    ),
    re.compile(
        r"product/output/inca/precipitation/type/freezing-rain/version__\d{8}_\d{4}/freezingrain_\d{8}_\d{4}\.json"
    ),
    re.compile(
        r"product/output/lightning/version__\d{8}_\d{4}/lightning\.json"
    ),
)

_UPSTREAM_TIMEOUT = ClientTimeout(total=20)
_MAX_BODY_BYTES = 2 * 1024 * 1024  # 2 MB hard ceiling per response
_VERSIONS_TTL = 60.0  # seconds between re-fetches of the versions manifest
_VERSIONS_JSON = "versions.json"


def _accepts_gzip(accept_encoding: str) -> bool:
    """Return True if gzip is accepted with q > 0 per RFC 9110 §12.5.3.

    A bare substring check (`"gzip" in header`) treats `gzip;q=0` — an
    explicit refusal — as acceptance.  This function parses each token and
    its q-weight so that q=0 correctly maps to "not accepted" (issue #137).
    """
    gzip_q: float | None = None
    wildcard_q: float | None = None
    for part in accept_encoding.split(","):
        token_parts = [s.strip() for s in part.split(";")]
        coding = token_parts[0].lower()
        q = 1.0
        for param in token_parts[1:]:
            name, _, val = param.partition("=")
            if name.strip().lower() == "q":
                try:
                    q = float(val.strip())
                except ValueError:
                    pass
        if coding == "gzip":
            gzip_q = q
        elif coding == "*":
            wildcard_q = q
    if gzip_q is not None:
        return gzip_q > 0.0
    if wildcard_q is not None:
        return wildcard_q > 0.0
    return False


# Byte-bounded LRU that accounts gzipped bytes only: the 20 MB budget now holds
# ~7× more entries than the previous raw+gz double-counting, keeping a full
# manifest (~291 frames) and any active overlay layers resident without thrash
# (issue #71). Essentially every HA frontend client sends Accept-Encoding: gzip,
# so the raw copy that was stored in the old tuple scheme was almost never served.
_LRU_MAX_BYTES = 20 * 1024 * 1024


class MeteoSwissRadarProxyView(HomeAssistantView):
    """Authenticated pass-through to the MeteoSwiss app API."""

    url = PROXY_URL
    name = "api:meteoswiss_radar:proxy"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        # TTL cache for versions.json: (monotonic_time, body) or None.
        self._versions_cache: tuple[float, bytes] | None = None
        # LRU for immutable frames (animation manifest + radar/inca frames).
        # Stores gzipped bytes only; raw body is recovered via gzip.decompress()
        # for the rare non-gzip client. Compress once at cache-put (#74).
        self._lru: collections.OrderedDict[str, bytes] = collections.OrderedDict()
        # Total gzipped bytes currently held in the LRU.
        self._lru_bytes = 0
        # In-flight tasks: tail → Task[(int, bytes|None)] deduplicates
        # concurrent requests for the same URL into one upstream fetch.
        # A Task (not a raw Future) lets the fetch survive leader cancellation
        # so joiners still receive the result when the leader client disconnects
        # (issue #69).
        self._inflight: dict[str, asyncio.Task] = {}

    async def get(self, request: web.Request, tail: str) -> web.Response:
        if not any(rx.fullmatch(tail) for rx in _ALLOWED_PATHS):
            return web.Response(status=404)

        # Join an existing in-flight fetch rather than opening a second upstream.
        if tail in self._inflight:
            status, body = await asyncio.shield(self._inflight[tail])
            return self._build_response(tail, status, body, request)

        # Cache hit: no upstream request needed.
        cached = self._cache_get(tail)
        if cached is not None:
            return self._build_response(tail, 200, cached, request)

        # Cache miss: run the fetch as a detached task so it survives leader
        # cancellation (issue #69). The leader and any joiners all shield the
        # same task; when the leader client disconnects, the task finishes and
        # caches the result, and the joiners still receive it.
        loop = asyncio.get_running_loop()
        task: asyncio.Task = loop.create_task(self._fetch_and_cache(tail))
        self._inflight[tail] = task
        task.add_done_callback(lambda _t: self._inflight.pop(tail, None))

        status, body = await asyncio.shield(task)
        return self._build_response(tail, status, body, request)

    async def async_get_json(self, tail: str) -> dict:
        """Return one allowlisted upstream JSON object through the shared cache.

        Backend nowcast entities use the same cache and in-flight request
        deduplication as the authenticated HTTP proxy used by the card.
        """
        if not any(rx.fullmatch(tail) for rx in _ALLOWED_PATHS):
            raise ValueError(f"MeteoSwiss Radar path is not allowlisted: {tail}")

        if tail in self._inflight:
            status, body = await asyncio.shield(self._inflight[tail])
        else:
            cached = self._cache_get(tail)
            if cached is not None:
                status, body = 200, cached
            else:
                loop = asyncio.get_running_loop()
                task: asyncio.Task = loop.create_task(self._fetch_and_cache(tail))
                self._inflight[tail] = task
                task.add_done_callback(
                    lambda _task: self._inflight.pop(tail, None)
                )
                status, body = await asyncio.shield(task)

        if status != 200 or body is None:
            raise RuntimeError(
                f"MeteoSwiss Radar upstream returned HTTP {status} for {tail}"
            )

        raw = body if tail.endswith(_VERSIONS_JSON) else gzip.decompress(body)
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as err:
            raise RuntimeError(f"Invalid MeteoSwiss Radar JSON for {tail}") from err
        if not isinstance(parsed, dict):
            raise RuntimeError(f"Unexpected MeteoSwiss Radar JSON type for {tail}")
        return parsed

    # ------------------------------------------------------------------
    # Cache
    # ------------------------------------------------------------------

    def _cache_get(self, tail: str) -> bytes | None:
        if tail.endswith(_VERSIONS_JSON):
            if self._versions_cache is not None:
                ts, body = self._versions_cache
                if time.monotonic() - ts < _VERSIONS_TTL:
                    return body
            return None
        if tail in self._lru:
            self._lru.move_to_end(tail)
            return self._lru[tail]
        return None

    def _cache_put(self, tail: str, data: bytes) -> None:
        if tail.endswith(_VERSIONS_JSON):
            # versions.json uses the TTL cache; store raw bytes only.
            self._versions_cache = (time.monotonic(), data)
        else:
            # LRU entries store gzipped bytes only (#136). Compression is done
            # off the event loop in _fetch_and_cache before this call (#135).
            if tail in self._lru:
                self._lru_bytes -= len(self._lru[tail])
                del self._lru[tail]
            self._lru[tail] = data
            self._lru_bytes += len(data)
            self._lru.move_to_end(tail)
            while self._lru_bytes > _LRU_MAX_BYTES:
                _, oldest_gz = self._lru.popitem(last=False)
                self._lru_bytes -= len(oldest_gz)

    # ------------------------------------------------------------------
    # Upstream fetch
    # ------------------------------------------------------------------

    async def _fetch(self, tail: str) -> tuple[int, bytes | None]:
        """Fetch *tail* from upstream. Always returns (status, body_or_None)."""
        session = async_get_clientsession(self._hass)
        try:
            async with session.get(
                f"{UPSTREAM_BASE}/{tail}",
                timeout=_UPSTREAM_TIMEOUT,
                allow_redirects=False,
            ) as resp:
                # 3xx: allowlisted product URLs never redirect; a redirect
                # means something unexpected upstream — block it.
                if 300 <= resp.status < 400:
                    _LOGGER.warning(
                        "Upstream %s redirected (%s)", tail, resp.status
                    )
                    return (502, None)
                # 404 passes through unchanged: the card's manifest-rollover
                # logic depends on detecting it via _is404().
                if resp.status == 404:
                    return (404, None)
                # Relay upstream 401/403/5xx as 502 so the HA frontend does
                # not mistake them for HA auth failures or trigger retries.
                if resp.status != 200:
                    _LOGGER.warning(
                        "Upstream %s returned HTTP %s", tail, resp.status
                    )
                    return (502, None)
                if "json" not in resp.headers.get("Content-Type", ""):
                    # A site relaunch serving HTML with 200 must not reach
                    # the card as a "valid" response.
                    _LOGGER.warning(
                        "Upstream %s returned non-JSON content type %s",
                        tail,
                        resp.headers.get("Content-Type"),
                    )
                    return (502, None)
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.content.iter_chunked(65536):
                    total += len(chunk)
                    if total > _MAX_BODY_BYTES:
                        _LOGGER.warning(
                            "Upstream %s body exceeds %d bytes", tail, _MAX_BODY_BYTES
                        )
                        return (502, None)
                    chunks.append(chunk)
                return (200, b"".join(chunks))
        except TimeoutError:
            _LOGGER.warning("Upstream request %s timed out", tail)
            return (504, None)
        except ClientError as err:
            _LOGGER.warning("Upstream request %s failed: %s", tail, err)
            return (502, None)

    async def _fetch_and_cache(
        self, tail: str
    ) -> tuple[int, bytes | None]:
        """Fetch *tail*, cache on 200, and return the result.

        Runs as a detached task so the result is available to joiners even
        when the leader's request handler is cancelled (issue #69).

        For LRU entries the returned value is the pre-compressed gzipped bytes
        so both the leader and any joiners serve the pre-compressed copy without
        triggering enable_compression() and without a double-compress on the
        miss/joiner paths (issues #135, #136).
        """
        status, body = await self._fetch(tail)
        if status == 200 and body is not None:
            if tail.endswith(_VERSIONS_JSON):
                # versions.json is TTL-cached as raw bytes; no gzip needed here.
                self._cache_put(tail, body)
                return (status, body)
            # Compress off the event loop: compresslevel 6 is ~3-5× faster than
            # the default 9 with ~2% larger output — acceptable for a proxy cache
            # that already saves round-trips (issue #135).
            gzipped = await self._hass.async_add_executor_job(
                gzip.compress, body, 6
            )
            self._cache_put(tail, gzipped)
            return (status, gzipped)
        return (status, body)

    # ------------------------------------------------------------------
    # Response builder
    # ------------------------------------------------------------------

    def _build_response(
        self,
        tail: str,
        status: int,
        body: bytes | None,
        request: web.Request,
    ) -> web.Response:
        if status != 200 or body is None:
            return web.Response(status=status)
        # versions.json must stay fresh; everything else is version- or
        # timestamp-pinned and therefore immutable. authenticated endpoint
        # requires Cache-Control: private to prevent shared-cache exposure.
        cache = (
            "no-store"
            if tail.endswith(_VERSIONS_JSON)
            else "private, max-age=86400, immutable"
        )
        headers: dict[str, str] = {"Cache-Control": cache}
        response_body: bytes
        if tail.endswith(_VERSIONS_JSON):
            # Raw bytes; let aiohttp negotiate compression via enable_compression().
            response_body = body
            serve_pregzipped = False
        else:
            # LRU body is always gzipped; serve it directly when the client
            # accepts gzip (issue #74), otherwise decompress for the rare client
            # that does not (issue #136).  Use a token-aware q-value check so
            # that `gzip;q=0` (explicit refusal, RFC 9110) is not treated as
            # acceptance (issue #137).
            serve_pregzipped = _accepts_gzip(
                request.headers.get("Accept-Encoding", "")
            )
            # Vary header so any intervening shared cache keys on the encoding.
            headers["Vary"] = "Accept-Encoding"
            if serve_pregzipped:
                response_body = body
                headers["Content-Encoding"] = "gzip"
            else:
                response_body = gzip.decompress(body)

        resp = web.Response(
            body=response_body,
            content_type="application/json",
            charset="utf-8",
            headers=headers,
        )
        if not serve_pregzipped:
            resp.enable_compression()
        return resp


class MeteoSwissRadarCardView(HomeAssistantView):
    """Serve the card bundle with forced revalidation.

    'no-cache' (revalidate, 304 when unchanged) instead of a static path:
    an absent Cache-Control header would let browsers cache heuristically
    and run a stale card for minutes after a deploy.
    """

    url = f"{FRONTEND_URL_BASE}/{CARD_FILENAME}"
    name = "meteoswiss_radar:card"
    requires_auth = False

    async def get(self, request: web.Request) -> web.FileResponse | web.Response:
        card_path = Path(__file__).parent / "frontend" / CARD_FILENAME
        if not card_path.is_file():
            _LOGGER.warning(
                "Card file not found at %s; ensure frontend/ directory exists",
                card_path,
            )
            return web.Response(status=404)
        return web.FileResponse(
            card_path,
            headers={"Cache-Control": "no-cache"},
        )


# Vendored assets live flat on disk (frontend/vendor/leaflet.js, .../images/*);
# the {tag} URL segment is purely an opaque cache-buster and is NEVER used to
# resolve a filesystem path. Only these relative paths may be served -- an
# allowlist, not the disk layout, is the security boundary (mirrors the proxy
# allowlist in ADR-0001). The extension also fixes the Content-Type.
_CT_PNG = "image/png"
_VENDOR_FILES = {
    "leaflet.js": "text/javascript",
    "leaflet.css": "text/css",
    "images/layers.png": _CT_PNG,
    "images/layers-2x.png": _CT_PNG,
    "images/marker-icon.png": _CT_PNG,
    "images/marker-icon-2x.png": _CT_PNG,
    "images/marker-shadow.png": _CT_PNG,
}


class MeteoSwissRadarVendorView(HomeAssistantView):
    """Serve vendored assets version-agnostically (issue #70).

    The card requests /vendor/<tag>/<file>, where <tag> is the card version
    used only as an opaque cache-buster. A static mount keyed on the current
    Python VERSION broke two cases: a card left open across an upgrade asks
    for the *old* tag (404 -> "Leaflet failed to load" until reload), and a
    new card running against a not-yet-restarted process (after a HACS file
    swap) asks for a tag the running mount does not know -- the same 404, and
    the exact wall that forces a restart for JS-only updates (issue #91).

    This view ignores <tag> for resolution and reads frontend/vendor/<file>
    from disk at request time, so every tag resolves as long as the file
    exists. <file> must be one of _VENDOR_FILES, and the resolved path is
    re-checked for containment so a traversal attempt in <file> cannot escape
    the vendor directory.
    """

    url = f"{FRONTEND_URL_BASE}/vendor/{{tag}}/{{filename:.+}}"
    name = "meteoswiss_radar:vendor"
    requires_auth = False

    async def get(
        self, request: web.Request, tag: str, filename: str
    ) -> web.FileResponse | web.Response:
        content_type = _VENDOR_FILES.get(filename)
        if content_type is None:
            return web.Response(status=404)
        vendor_dir = (Path(__file__).parent / "frontend" / "vendor").resolve()
        asset_path = (vendor_dir / filename).resolve()
        # Defence in depth: the allowlist already excludes traversal, but never
        # serve a path that resolves outside the vendor directory.
        if (
            not asset_path.is_relative_to(vendor_dir)
            or not asset_path.is_file()
        ):
            return web.Response(status=404)
        return web.FileResponse(
            asset_path,
            headers={
                "Content-Type": content_type,
                "Cache-Control": "private, max-age=86400, immutable",
            },
        )


# Routes (the two HTTP views and the static vendor mounts) can only be
# registered once per HA run: HA has no API to unregister a view or a static
# path, so a config-entry reload must not re-register them. This flag is
# deliberately NOT cleared on unload -- unlike the card resource below, the
# routes genuinely survive an unload (verified against HA 2024.7 core).
_ROUTES_KEY = f"{DOMAIN}_routes_registered"
_PROXY_KEY = f"{DOMAIN}_proxy_view"
_ENTRY_SETUP_KEY = f"{DOMAIN}_entries_setup"
_NOWCAST_PLATFORMS = ("sensor", "binary_sensor")


def _entry_has_nowcast_entities(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Return whether this entry already owns nowcast entities in the registry."""
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    return any(
        registry_entry.domain in _NOWCAST_PLATFORMS
        for registry_entry in er.async_entries_for_config_entry(
            registry, entry.entry_id
        )
    )


def nowcast_entities_enabled(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Return whether the local nowcast entities are enabled for this entry.

    The option defaults to off (#197), but an entry created before the option
    existed already has entities and possibly an automation depending on them.
    Rather than writing a migrated value during setup -- which would trip the
    update listener and reload us mid-setup -- the absence of an explicit choice
    is resolved from the registry every time. The first visit to the options
    dialog then persists a real boolean.
    """
    options = getattr(entry, "options", None)
    stored = options.get(OPT_NOWCAST_ENABLED) if isinstance(options, Mapping) else None
    if isinstance(stored, bool):
        return stored
    return _entry_has_nowcast_entities(hass, entry)


def protection_min_hold_minutes(entry: ConfigEntry) -> int:
    """Return the configured minimum hold for the protection signal, in minutes.

    A stored value that is not a usable int falls back to the default rather
    than propagating into the state machine: the hold guards an actuator, so a
    corrupted option must not silently disable it.
    """
    options = getattr(entry, "options", None)
    stored = (
        options.get(OPT_PROTECTION_MIN_HOLD)
        if isinstance(options, Mapping)
        else None
    )
    if isinstance(stored, bool) or not isinstance(stored, int) or stored < 0:
        return DEFAULT_PROTECTION_MIN_HOLD_MINUTES
    return stored


def rain_threshold_mm_h(entry: ConfigEntry) -> float:
    """Resolve the radar threshold; keep the released default on invalid input."""
    options = getattr(entry, "options", None)
    stored = options.get(OPT_RAIN_THRESHOLD) if isinstance(options, Mapping) else None
    if (
        isinstance(stored, bool)
        or not isinstance(stored, (int, float))
        or stored not in (0, 1)
    ):
        return DEFAULT_RAIN_THRESHOLD_MM_H
    return float(stored)


def forecast_weather_entity(entry: ConfigEntry) -> str | None:
    """Return the weather entity whose hourly forecast extends `next_rain`.

    None means radar only: the sensor then answers inside the nowcast horizon and
    stays empty beyond it, which is what it did before this option existed.
    """
    options = getattr(entry, "options", None)
    stored = options.get(OPT_WEATHER_ENTITY) if isinstance(options, Mapping) else None
    if not isinstance(stored, str) or not stored.strip():
        return None
    return stored.strip()


_TRACKED_DOMAINS = ("person.", "device_tracker.")


def tracked_location_entities(entry: ConfigEntry) -> list[str]:
    """Return the `person` / `device_tracker` ids that get their own sensors.

    Anything that is not such an entity id is dropped rather than failing the
    setup; duplicates collapse so one entity never gets two unique-id clashes.
    """
    options = getattr(entry, "options", None)
    stored = options.get(OPT_TRACKED_ENTITIES) if isinstance(options, Mapping) else None
    if isinstance(stored, str):
        stored = [stored]
    if not isinstance(stored, (list, tuple)):
        return []
    tracked: list[str] = []
    for value in stored:
        if not isinstance(value, str):
            continue
        entity_id = value.strip()
        if entity_id.startswith(_TRACKED_DOMAINS) and entity_id not in tracked:
            tracked.append(entity_id)
    return tracked


_TRACKED_KEYS = ("nowcast_status", "rain_in")


def _remove_stale_tracked_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop registry entries of tracked sensors whose entity left the option.

    Unique ids are `{DOMAIN}_{entry_id}_{tracked_entity_id}_{key}`; home
    entities have no entity id there, so they never match. Running on every
    setup also cleans up entries orphaned before this existed.
    """
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    prefix = f"{DOMAIN}_{entry.entry_id}_"
    current = set(tracked_location_entities(entry))
    for registry_entry in list(
        er.async_entries_for_config_entry(registry, entry.entry_id)
    ):
        unique_id = getattr(registry_entry, "unique_id", None)
        if not isinstance(unique_id, str) or not unique_id.startswith(prefix):
            continue
        rest = unique_id[len(prefix) :]
        if not rest.startswith(_TRACKED_DOMAINS):
            continue
        for key in _TRACKED_KEYS:
            suffix = f"_{key}"
            if rest.endswith(suffix):
                if rest[: -len(suffix)] not in current:
                    registry.async_remove(registry_entry.entity_id)
                break


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload so toggling the option creates or removes the entities at once."""
    await hass.config_entries.async_reload(entry.entry_id)


def _home_location(hass: HomeAssistant) -> tuple[float, float] | None:
    """Return a valid numeric Home Assistant location, if available."""
    latitude = getattr(hass.config, "latitude", None)
    longitude = getattr(hass.config, "longitude", None)
    if (
        isinstance(latitude, bool)
        or isinstance(longitude, bool)
        or not isinstance(latitude, (int, float))
        or not isinstance(longitude, (int, float))
        or not -90 <= latitude <= 90
        or not -180 <= longitude <= 180
    ):
        return None
    return float(latitude), float(longitude)


# Value of homeassistant.const.EVENT_CORE_CONFIG_UPDATE, spelled out so the
# module keeps importing against the minimal HA stubs used in tests.
_EVENT_CORE_CONFIG_UPDATE = "core_config_updated"


def _watch_home_location(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when the home location changes.

    The coordinators keep the coordinates they were built with, so without this
    rain protection would stay at the old place until a manual reload. The
    location at setup is compared with the current one, so any other core
    setting (time zone, units, name) leaves the entry alone. The listener is
    dropped on unload; the reload registers a fresh one.
    """
    at_setup = _home_location(hass)

    async def _core_config_updated(_event: object) -> None:
        if _home_location(hass) != at_setup:
            await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(
        hass.bus.async_listen(_EVENT_CORE_CONFIG_UPDATE, _core_config_updated)
    )


async def _async_setup_nowcast(
    hass: HomeAssistant,
    entry: ConfigEntry,
    proxy: MeteoSwissRadarProxyView,
    *,
    latitude: float | None,
    longitude: float | None,
) -> None:
    """Create the nowcast coordinators and forward entity platforms.

    One coordinator for the home location (skipped outside radar coverage),
    plus one radar-only coordinator per tracked person/device (ADR-0013),
    which is set up regardless of where home is.
    """
    from .nowcast import MeteoSwissRadarNowcastCoordinator

    entry_data: dict[str, object] = {}
    threshold = rain_threshold_mm_h(entry)

    if latitude is not None and longitude is not None:
        coordinator = MeteoSwissRadarNowcastCoordinator(
            hass,
            proxy,
            latitude=latitude,
            longitude=longitude,
            protection_min_hold_minutes=protection_min_hold_minutes(entry),
            weather_entity_id=forecast_weather_entity(entry),
            rain_threshold_mm_h=threshold,
        )
        await coordinator.async_refresh()
        if coordinator.location_in_radar_coverage is False:
            _LOGGER.info(
                "Home location is outside MeteoSwiss radar coverage; "
                "home nowcast entities skipped"
            )
        else:
            entry_data["nowcast_coordinator"] = coordinator

    tracked: dict[str, object] = {}
    for entity_id in tracked_location_entities(entry):
        # Radar only, and no protection hold: there is no per-person actuator,
        # and the weather entity forecasts home, not where the person is.
        tracked[entity_id] = MeteoSwissRadarNowcastCoordinator(
            hass,
            proxy,
            protection_min_hold_minutes=0,
            weather_entity_id=None,
            rain_threshold_mm_h=threshold,
            location_entity_id=entity_id,
        )
    if tracked:
        # Frames come through the proxy cache and in-flight dedup, so these
        # refreshes share one download of each frame with the home one.
        await asyncio.gather(
            *(coordinator.async_refresh() for coordinator in tracked.values())
        )
        entry_data["tracked_coordinators"] = tracked

    if not entry_data:
        return

    domain_data = hass.data.setdefault(DATA_NOWCAST, {})
    domain_data[entry.entry_id] = entry_data

    try:
        await hass.config_entries.async_forward_entry_setups(
            entry,
            _NOWCAST_PLATFORMS,
        )
    except Exception:
        domain_data.pop(entry.entry_id, None)
        if not domain_data:
            hass.data.pop(DATA_NOWCAST, None)
        raise


async def _async_unload_nowcast(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> bool:
    """Unload local nowcast entity platforms."""
    domain_data = hass.data.get(DATA_NOWCAST)
    if not isinstance(domain_data, dict) or entry.entry_id not in domain_data:
        return True

    unload_ok = await hass.config_entries.async_unload_platforms(
        entry,
        _NOWCAST_PLATFORMS,
    )
    if unload_ok:
        domain_data.pop(entry.entry_id, None)
        if not domain_data:
            hass.data.pop(DATA_NOWCAST, None)
    return unload_ok


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up proxy/card once and local nowcast entities per config entry."""
    proxy = hass.data.get(_PROXY_KEY)

    if not hass.data.get(_ROUTES_KEY):
        proxy = MeteoSwissRadarProxyView(hass)
        hass.http.register_view(proxy)
        hass.http.register_view(MeteoSwissRadarCardView())
        # A view (not a static mount): the {tag} in the vendor URL must map to the
        # same on-disk files regardless of which version stamped it, so old and new
        # cards both resolve across an upgrade or a restart-free JS update (#70).
        hass.http.register_view(MeteoSwissRadarVendorView())
        hass.data[_PROXY_KEY] = proxy
        hass.data[_ROUTES_KEY] = True
    elif proxy is None:
        # A backend-only instance is safe if code was hot-swapped after routes
        # were already registered. After the required HA restart the card and
        # entities share the same proxy instance again.
        proxy = MeteoSwissRadarProxyView(hass)
        hass.data[_PROXY_KEY] = proxy

    _register_card_resource(hass)

    entries = hass.data.setdefault(_ENTRY_SETUP_KEY, set())
    if entry.entry_id in entries:
        return True

    # Registered after the idempotency guard so a repeated setup without an
    # intervening unload does not stack listeners; async_on_unload drops it
    # again, so a real reload re-registers exactly one.
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    enabled = nowcast_entities_enabled(hass, entry)
    if enabled:
        # Before the platforms are forwarded, and decided above so that the
        # removal cannot flip the registry-based "enabled" fallback.
        _remove_stale_tracked_entities(hass, entry)

    if enabled:
        _watch_home_location(hass, entry)

    if not enabled:
        _LOGGER.debug("Local nowcast entities are disabled for this entry")
    elif (location := _home_location(hass)) is not None:
        await _async_setup_nowcast(
            hass,
            entry,
            proxy,
            latitude=location[0],
            longitude=location[1],
        )
    elif tracked_location_entities(entry):
        _LOGGER.debug("Home location unavailable; home nowcast entities skipped")
        await _async_setup_nowcast(
            hass, entry, proxy, latitude=None, longitude=None
        )
    else:
        _LOGGER.debug("Home location unavailable; local nowcast entities skipped")

    entries.add(entry.entry_id)
    return True


def _register_card_resource(hass: HomeAssistant) -> None:
    """Add the card's extra-JS URL to every dashboard, once per active entry.

    The card's extra-JS URL is removed on unload, so it must be re-added on
    every setup -- otherwise a reload (UI "Reload", disable/enable, or
    homeassistant.reload_config_entry) leaves every dashboard without the card
    until a full HA restart (issue #67).
    """
    if hass.data.get(DOMAIN):
        return
    add_extra_js_url(hass, f"{FRONTEND_URL_BASE}/{CARD_FILENAME}")
    hass.data[DOMAIN] = True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload entities and card resource; non-unregisterable routes stay put."""
    entries = hass.data.get(_ENTRY_SETUP_KEY, set())
    if entry.entry_id in entries:
        if not await _async_unload_nowcast(hass, entry):
            return False
        entries.discard(entry.entry_id)
        if not entries:
            hass.data.pop(_ENTRY_SETUP_KEY, None)

    remove_extra_js_url(hass, f"{FRONTEND_URL_BASE}/{CARD_FILENAME}")
    hass.data.pop(DOMAIN, None)
    return True
