"""Home Assistant coordinator for local MeteoSwiss radar / INCA nowcast."""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN
from .nowcast_core import (
    DEFAULT_DRY_WINDOW_MINUTES,
    DEFAULT_PROTECTION_MIN_HOLD_MINUTES,
    DEFAULT_RAIN_THRESHOLD_MM_H,
    ForecastHour,
    combine_next_rain,
    radar_lookahead,
    DEFAULT_WARNING_LEAD_MINUTES,
    RainNowcast,
    RainSample,
    RainStatus,
    evaluate_nowcast,
    frame_covers_grid_point,
    frame_is_wet_at_grid_point,
    wgs84_to_grid_km,
)

if TYPE_CHECKING:
    from . import MeteoSwissRadarProxyView

_LOGGER = logging.getLogger(__name__)

UPDATE_INTERVAL = timedelta(minutes=5)
# Entities keep their last state through failed refreshes for this long (three
# refresh intervals), then turn unavailable (#280).
NOWCAST_STALE_AFTER = timedelta(minutes=15)
FORECAST_HORIZON = timedelta(hours=2)
FORECAST_PADDING = timedelta(minutes=DEFAULT_DRY_WINDOW_MINUTES)
MEASUREMENT_MAX_AGE = timedelta(minutes=15)
MAX_CONCURRENT_FRAME_FETCHES = 6

# Tracked people (#273, ADR-0013). A GPS fix older than this, or less accurate
# than GPS_MAX_ACCURACY_M, says where someone was, not where they are; a rain
# warning for that place is worse than none. Zone positions have no age limit:
# a router tracker reports "home" without coordinates and can sit unchanged for
# a day while the person really is at home. Values decided by the owner in #265.
LOCATION_MAX_AGE = timedelta(hours=3)
GPS_MAX_ACCURACY_M = 1000.0
# A move this far between two evaluations starts a fresh event history: an
# ACTIVE event at the old place must not survive at the new one (#273).
POSITION_JUMP_KM = 2.0

LOCATION_SOURCE_GPS = "gps"
LOCATION_SOURCE_ZONE = "zone"
LOCATION_SOURCE_NONE = "none"

_UNUSABLE_STATES = ("unavailable", "unknown")


@dataclass(frozen=True, slots=True)
class TrackedPosition:
    """Where a tracked person/device is, and how that was decided."""

    latitude: float
    longitude: float
    source: str
    age: timedelta | None = None


def _finite_coordinate(value: Any, limit: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or not -limit <= value <= limit:
        return None
    return float(value)


def _state_coordinates(state: Any) -> tuple[float, float] | None:
    attributes = getattr(state, "attributes", None) or {}
    latitude = _finite_coordinate(attributes.get("latitude"), 90.0)
    longitude = _finite_coordinate(attributes.get("longitude"), 180.0)
    if latitude is None or longitude is None:
        return None
    return latitude, longitude


def _last_reported(state: Any) -> datetime | None:
    # `last_reported` exists from HA 2024.3 (the floor is 2024.7); keep
    # `last_updated` as the fallback for stub/older state objects.
    value = getattr(state, "last_reported", None) or getattr(
        state, "last_updated", None
    )
    return value if isinstance(value, datetime) else None


def resolve_tracked_position(
    states: Any, entity_id: str, now: datetime
) -> TrackedPosition | None:
    """Resolve the current position of a `person` / `device_tracker` entity.

    `states` is the state machine (anything with `.get(entity_id)`). Order, as
    decided in #273: an unusable state gives nothing; own coordinates win, but
    a GPS reporter must be accurate and recent; otherwise the centre of the
    first known zone the entity is in. Never the integration's home location.
    """

    state = states.get(entity_id)
    if state is None or state.state in _UNUSABLE_STATES:
        return None

    coordinates = _state_coordinates(state)
    if coordinates is not None:
        reporter = state
        source_id = state.attributes.get("source")
        if entity_id.startswith("person.") and isinstance(source_id, str):
            reporter = states.get(source_id) or state
        reported = _last_reported(reporter)
        age = max(now - reported, timedelta(0)) if reported is not None else None
        # Own coordinates from a non-GPS reporter are used without the GPS
        # limits (#273); they are still reported as "gps" -- the attribute
        # distinguishes the device's own fix from a zone centre.
        if reporter.attributes.get("source_type") != LOCATION_SOURCE_GPS:
            return TrackedPosition(*coordinates, source=LOCATION_SOURCE_GPS, age=age)
        accuracy = state.attributes.get("gps_accuracy")
        if (
            not isinstance(accuracy, bool)
            and isinstance(accuracy, (int, float))
            and accuracy > GPS_MAX_ACCURACY_M
        ):
            return None
        if age is None or age > LOCATION_MAX_AGE:
            return None
        return TrackedPosition(*coordinates, source=LOCATION_SOURCE_GPS, age=age)

    zones = state.attributes.get("in_zones")
    if zones is None:
        # `in_zones` is newer than the 2024.7 floor; there, "home" is the one
        # zone a coordinate-less tracker can name.
        zones = ["zone.home"] if state.state == "home" else []
    if not isinstance(zones, (list, tuple)):
        return None
    for zone_id in zones:
        if not isinstance(zone_id, str):
            continue
        zone_coordinates = _state_coordinates(states.get(zone_id))
        if zone_coordinates is not None:
            return TrackedPosition(*zone_coordinates, source=LOCATION_SOURCE_ZONE)
    return None


def _utcnow() -> datetime:
    return datetime.now(UTC)


def nowcast_available(
    coordinator: MeteoSwissRadarNowcastCoordinator, now: datetime | None = None
) -> bool:
    """Whether nowcast entities have data worth showing.

    Follows the data, not the last poll: one failed refresh keeps the previous
    state; only data older than NOWCAST_STALE_AFTER (or none yet) is unavailable.
    """

    last = coordinator.last_successful_update
    if coordinator.data is None or last is None:
        return False
    return (now or _utcnow()) - last <= NOWCAST_STALE_AFTER


class MeteoSwissRadarNowcastCoordinator(DataUpdateCoordinator[RainNowcast]):
    """Evaluate RZC/INCA frames at the Home Assistant or a tracked location."""

    def __init__(
        self,
        hass: HomeAssistant,
        proxy: MeteoSwissRadarProxyView,
        latitude: float | None = None,
        longitude: float | None = None,
        protection_min_hold_minutes: int = DEFAULT_PROTECTION_MIN_HOLD_MINUTES,
        weather_entity_id: str | None = None,
        rain_threshold_mm_h: float = DEFAULT_RAIN_THRESHOLD_MM_H,
        location_entity_id: str | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=(
                f"{DOMAIN}_nowcast_{location_entity_id}"
                if location_entity_id
                else f"{DOMAIN}_nowcast"
            ),
            update_interval=UPDATE_INTERVAL,
        )
        self._proxy = proxy
        self.location_entity_id = location_entity_id or None
        self._x_km: float | None = None
        self._y_km: float | None = None
        if latitude is not None and longitude is not None:
            self._x_km, self._y_km = wgs84_to_grid_km(latitude, longitude)
        self._protection_min_hold_minutes = protection_min_hold_minutes
        self._weather_entity_id = weather_entity_id or None
        self.rain_threshold_mm_h = rain_threshold_mm_h
        self.last_successful_update: datetime | None = None
        self.forecast_available: bool | None = None
        self.manifest_generated_at: datetime | None = None
        self.frame_failures = 0
        self.location_in_radar_coverage: bool | None = None
        # Tracked locations only: how the position was found, and the grid
        # point of the last evaluation (for the jump reset). Never exposed.
        self.location_source = LOCATION_SOURCE_NONE
        self.location_age_minutes: int | None = None
        self._evaluated_point: tuple[float, float] | None = None

    def _resolve_tracked_point(self, now: datetime) -> RainNowcast | None:
        """Move the grid point to the tracked entity; return a result to use as is.

        Returns an UNKNOWN nowcast when there is no position, None when the
        update should go on at the new point. Also decides whether the event
        history (`previous`) still applies there.
        """

        position = resolve_tracked_position(
            self.hass.states, self.location_entity_id, now
        )
        if position is None:
            _LOGGER.debug("No usable position for %s", self.location_entity_id)
            self.location_source = LOCATION_SOURCE_NONE
            self.location_age_minutes = None
            self._x_km = self._y_km = None
            self._evaluated_point = None
            return _unknown_nowcast(now)

        self.location_source = position.source
        self.location_age_minutes = (
            int(position.age.total_seconds() // 60)
            if position.age is not None
            else None
        )
        self._x_km, self._y_km = wgs84_to_grid_km(
            position.latitude, position.longitude
        )
        return None

    def _previous_for_point(self) -> RainNowcast | None:
        """The last result, unless it was computed somewhere else."""
        if self.location_entity_id is None:
            return self.data
        last = self._evaluated_point
        if last is None or math.hypot(
            self._x_km - last[0], self._y_km - last[1]
        ) >= POSITION_JUMP_KM:
            return None
        return self.data

    async def _async_update_data(self) -> RainNowcast:
        try:
            result = await self._async_evaluate()
        except Exception:
            # DataUpdateCoordinator notifies listeners only on the first of
            # consecutive failures; without this push, entities would never
            # write the stale -> unavailable transition during an outage.
            if not nowcast_available(self):
                self.async_update_listeners()
            raise
        self.last_successful_update = _utcnow()
        return result

    async def _async_evaluate(self) -> RainNowcast:
        self.location_in_radar_coverage = None
        now = datetime.now(UTC)
        if self.location_entity_id is not None:
            unresolved = self._resolve_tracked_point(now)
            if unresolved is not None:
                self.frame_failures = 0
                return unresolved
        previous = self._previous_for_point()
        try:
            versions = await self._proxy.async_get_json(
                "product/output/versions.json"
            )
            animation_version = versions.get("precipitation/animation")
            if not animation_version:
                raise UpdateFailed("MeteoSwiss animation version is missing")

            manifest_tail = (
                "product/output/precipitation/animation/"
                f"version__{animation_version}/de/animation.json"
            )
            manifest = await self._proxy.async_get_json(manifest_tail)
        except UpdateFailed:
            raise
        except Exception as err:
            raise UpdateFailed(
                f"Unable to fetch MeteoSwiss nowcast manifest: {err}"
            ) from err

        self.manifest_generated_at = _manifest_generated_at(manifest)
        legend = manifest.get("legend")
        if not isinstance(legend, list):
            legend = []
        pictures = _flatten_pictures(manifest)
        if not pictures:
            raise UpdateFailed("MeteoSwiss animation manifest contains no frames")

        measurement_meta = _latest_measurement(pictures, now)
        all_forecast_meta = _forecast_frames(
            pictures,
            now,
            now + FORECAST_HORIZON + FORECAST_PADDING,
        )
        lead_end = now + timedelta(minutes=DEFAULT_WARNING_LEAD_MINUTES)
        lead_meta = [
            meta
            for meta in all_forecast_meta
            if float(meta["timestamp"]) <= lead_end.timestamp()
        ]
        later_meta = [
            meta
            for meta in all_forecast_meta
            if float(meta["timestamp"]) > lead_end.timestamp()
        ]

        measurement, forecast_samples, failures = await self._fetch_local_samples(
            measurement_meta,
            lead_meta,
            legend,
        )

        if (
            measurement is not None
            and now - measurement.timestamp > MEASUREMENT_MAX_AGE
        ):
            measurement = RainSample(
                timestamp=measurement.timestamp,
                wet=None,
                source=measurement.source,
            )

        raw = evaluate_nowcast(
            now=now,
            measurement=measurement,
            forecast_samples=forecast_samples,
            previous=previous,
            protection_min_hold_minutes=self._protection_min_hold_minutes,
        )

        # The protection signal only ever uses the short lead window.  Once
        # rain is approaching/active, extend the fetch so the UI can also
        # estimate the event end and bridge short dry interruptions correctly.
        # On a dry day the same frames, up to two hours, only answer "next
        # rain" and are deliberately kept out of evaluate_nowcast.
        radar_ahead: datetime | None = None
        radar_until: datetime | None = None
        if raw.status is RainStatus.DRY:
            ahead_meta = [
                meta
                for meta in later_meta
                if float(meta["timestamp"]) <= (now + FORECAST_HORIZON).timestamp()
            ]
            ahead_samples: list[RainSample] = []
            if ahead_meta:
                _, ahead_samples, ahead_failures = await self._fetch_local_samples(
                    None,
                    ahead_meta,
                    legend,
                )
                failures += ahead_failures
            radar_ahead, radar_until = radar_lookahead(
                [*forecast_samples, *ahead_samples]
            )
        elif raw.status in (RainStatus.APPROACHING, RainStatus.ACTIVE) and later_meta:
            _, later_samples, later_failures = await self._fetch_local_samples(
                None,
                later_meta,
                legend,
            )
            failures += later_failures
            forecast_samples.extend(later_samples)
            raw = evaluate_nowcast(
                now=now,
                measurement=measurement,
                forecast_samples=forecast_samples,
                previous=previous,
                protection_min_hold_minutes=self._protection_min_hold_minutes,
            )

        self.frame_failures = failures
        if self.location_entity_id is not None:
            self._evaluated_point = (self._x_km, self._y_km)
            if self.location_in_radar_coverage is False:
                # An event carried over from inside coverage would otherwise
                # stay ACTIVE on frames that cannot see the place at all.
                return _unknown_nowcast(now)
        return combine_next_rain(
            raw,
            now,
            await self._async_forecast_hours(),
            radar_ahead=radar_ahead,
            radar_until=radar_until,
        )

    async def _async_forecast_hours(self) -> list[ForecastHour] | None:
        """Read the configured weather entity's hourly precipitation forecast.

        Deliberately a plain service call through the state machine, not an
        import of the sibling integration: the two stay separate installs with
        separate upstreams, and this is the coupling their ADR-0003 allows.
        Returning None means "no forecast available", which leaves next_rain to
        the radar alone rather than silently reporting no rain.
        """

        if not self._weather_entity_id:
            self.forecast_available = None
            return None

        # HA logs invalid service targets before raising an exception. A weather
        # integration may still be starting; retry on the next normal refresh.
        weather_state = self.hass.states.get(self._weather_entity_id)
        if (
            not self.hass.services.has_service("weather", "get_forecasts")
            or weather_state is None
            or weather_state.state == "unavailable"
            or weather_state.attributes.get("restored")
        ):
            _LOGGER.debug(
                "Hourly forecast from %s unavailable: weather source not ready",
                self._weather_entity_id,
            )
            self.forecast_available = False
            return None

        try:
            response = await self.hass.services.async_call(
                "weather",
                "get_forecasts",
                {"entity_id": self._weather_entity_id, "type": "hourly"},
                blocking=True,
                return_response=True,
            )
        except Exception as err:
            # A missing entity, an integration that is still starting, or one
            # without an hourly forecast must not fail the radar update.
            _LOGGER.debug(
                "Hourly forecast from %s unavailable: %s",
                self._weather_entity_id,
                err,
            )
            self.forecast_available = False
            return None

        entry = (response or {}).get(self._weather_entity_id) or {}
        # The forecast is in the unit of the weather entity, not always mm.
        to_mm = _precipitation_to_mm(
            weather_state.attributes.get("precipitation_unit")
        )
        hours = [
            parsed
            for item in entry.get("forecast") or []
            if (parsed := _parse_forecast_hour(item, to_mm)) is not None
        ]
        self.forecast_available = bool(hours)
        return hours or None

    async def _fetch_local_samples(
        self,
        measurement_meta: dict[str, Any] | None,
        forecast_meta: list[dict[str, Any]],
        legend: list[dict[str, Any]],
    ) -> tuple[RainSample | None, list[RainSample], int]:
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_FRAME_FETCHES)

        async def fetch_one(meta: dict[str, Any]) -> RainSample:
            timestamp = datetime.fromtimestamp(float(meta["timestamp"]), tz=UTC)
            source = str(meta.get("data_type") or "forecast")
            radar_url = str(meta.get("radar_url") or "").lstrip("/")
            if not radar_url:
                return RainSample(timestamp=timestamp, wet=None, source=source)
            try:
                async with semaphore:
                    frame = await self._proxy.async_get_json(radar_url)
                if not frame_covers_grid_point(frame, self._x_km, self._y_km):
                    if self.location_in_radar_coverage is None:
                        self.location_in_radar_coverage = False
                    return RainSample(timestamp=timestamp, wet=None, source=source)
                self.location_in_radar_coverage = True
                wet = await self.hass.async_add_executor_job(
                    frame_is_wet_at_grid_point,
                    frame,
                    self._x_km,
                    self._y_km,
                    legend,
                    self.rain_threshold_mm_h,
                )
                return RainSample(timestamp=timestamp, wet=wet, source=source)
            except Exception as err:
                _LOGGER.debug("Nowcast frame %s unavailable: %s", radar_url, err)
                return RainSample(timestamp=timestamp, wet=None, source=source)

        tasks: list[asyncio.Task[RainSample]] = []
        all_meta: list[dict[str, Any]] = []
        if measurement_meta is not None:
            all_meta.append(measurement_meta)
        all_meta.extend(forecast_meta)

        async with asyncio.TaskGroup() as group:
            for meta in all_meta:
                tasks.append(group.create_task(fetch_one(meta)))

        samples = [task.result() for task in tasks]
        failures = sum(sample.wet is None for sample in samples)

        measurement: RainSample | None = None
        offset = 0
        if measurement_meta is not None:
            measurement = samples[0]
            offset = 1
        return measurement, samples[offset:], failures


def _unknown_nowcast(now: datetime) -> RainNowcast:
    """The state machine's own answer to "no data at all": UNKNOWN, no hold."""
    return evaluate_nowcast(
        now=now,
        measurement=None,
        forecast_samples=[],
        previous=None,
        protection_min_hold_minutes=0,
    )


def _flatten_pictures(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    pictures: list[dict[str, Any]] = []
    for day_group in manifest.get("map_images") or []:
        pictures.extend(day_group.get("pictures") or [])
    return sorted(
        (picture for picture in pictures if picture.get("timestamp")),
        key=lambda picture: float(picture["timestamp"]),
    )


def _latest_measurement(
    pictures: list[dict[str, Any]], now: datetime
) -> dict[str, Any] | None:
    now_ts = now.timestamp() + 60.0
    candidates = [
        picture
        for picture in pictures
        if picture.get("data_type") == "measurement"
        and float(picture["timestamp"]) <= now_ts
        and picture.get("radar_url")
    ]
    return candidates[-1] if candidates else None


def _forecast_frames(
    pictures: list[dict[str, Any]],
    start: datetime,
    end: datetime,
) -> list[dict[str, Any]]:
    start_ts = start.timestamp() - 60.0
    end_ts = end.timestamp()
    return [
        picture
        for picture in pictures
        if picture.get("data_type") == "forecast"
        and start_ts <= float(picture["timestamp"]) <= end_ts
        and picture.get("radar_url")
    ]


# Home Assistant's precipitation depth units (UnitOfPrecipitationDepth) in mm.
_MM_PER_UNIT = {"mm": 1.0, "cm": 10.0, "in": 25.4}


def _precipitation_to_mm(unit: Any) -> float:
    """Factor from a weather entity's `precipitation_unit` to mm; unknown is mm."""
    if isinstance(unit, str):
        return _MM_PER_UNIT.get(unit.strip().lower(), 1.0)
    return 1.0


def _parse_forecast_hour(item: Any, to_mm: float = 1.0) -> ForecastHour | None:
    """Convert one `weather.get_forecasts` entry, or None if it is unusable."""
    if not isinstance(item, dict):
        return None
    try:
        start = datetime.fromisoformat(str(item["datetime"]))
    except (KeyError, TypeError, ValueError):
        return None
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)

    def _number(key: str) -> float | None:
        value = item.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    precipitation = _number("precipitation")
    return ForecastHour(
        start=start,
        precipitation_mm=None if precipitation is None else precipitation * to_mm,
        probability_percent=_number("precipitation_probability"),
    )


def _manifest_generated_at(manifest: dict[str, Any]) -> datetime | None:
    raw = (manifest.get("config") or {}).get("timestamp")
    try:
        return datetime.fromtimestamp(float(raw), tz=UTC)
    except (TypeError, ValueError, OSError):
        return None
