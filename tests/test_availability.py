"""Nowcast entities follow the data, not the last poll (#280)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

import tests.stubs_ha  # noqa: F401  (side-effect: registers sys.modules stubs)

from custom_components.meteoswiss_radar import nowcast
from custom_components.meteoswiss_radar.binary_sensor import (
    MeteoSwissRadarRainProtectionBinarySensor,
)
from custom_components.meteoswiss_radar.nowcast import NOWCAST_STALE_AFTER
from custom_components.meteoswiss_radar.nowcast_core import RainNowcast, RainStatus
from custom_components.meteoswiss_radar.sensor import (
    SENSORS,
    TRACKED_SENSORS,
    MeteoSwissRadarNowcastSensor,
    MeteoSwissRadarTrackedNowcastSensor,
)

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nowcast, "_utcnow", lambda: NOW)


def _data() -> RainNowcast:
    return RainNowcast(
        status=RainStatus.ACTIVE,
        protection_active=True,
        currently_wet=True,
        event_start=None,
        event_end=None,
        event_end_open=False,
        lead_time_minutes=0,
        forecast_horizon_end=None,
        measurement_time=None,
        dry_window_minutes=30,
        warning_lead_minutes=30,
    )


def _coordinator(data, last_success) -> MagicMock:
    coordinator = MagicMock()
    coordinator.data = data
    coordinator.last_successful_update = last_success
    coordinator.last_update_success = True
    coordinator.manifest_generated_at = None
    coordinator.frame_failures = 0
    coordinator.location_entity_id = "person.alice"
    coordinator.location_source = "gps"
    coordinator.location_age_minutes = 1
    return coordinator


def _entities(coordinator: MagicMock) -> list:
    entry = MagicMock()
    entry.entry_id = "e1"
    return [
        MeteoSwissRadarNowcastSensor(coordinator, entry, SENSORS[0]),
        MeteoSwissRadarTrackedNowcastSensor(
            coordinator, entry, TRACKED_SENSORS[0], "Alice"
        ),
        MeteoSwissRadarRainProtectionBinarySensor(coordinator, entry),
    ]


def test_failed_refresh_keeps_all_entities_available_with_state() -> None:
    coordinator = _coordinator(_data(), NOW - timedelta(minutes=10))
    sensor, tracked, binary = _entities(coordinator)
    before = (sensor._attr_native_value, tracked._attr_native_value, binary.is_on)
    coordinator.last_update_success = False
    assert sensor.available and tracked.available and binary.available
    after = (sensor._attr_native_value, tracked._attr_native_value, binary.is_on)
    assert after == before
    assert binary.is_on is True


def test_stale_data_makes_all_entities_unavailable() -> None:
    coordinator = _coordinator(
        _data(), NOW - NOWCAST_STALE_AFTER - timedelta(seconds=1)
    )
    assert not any(entity.available for entity in _entities(coordinator))


def test_exactly_at_the_limit_is_still_available() -> None:
    coordinator = _coordinator(_data(), NOW - NOWCAST_STALE_AFTER)
    assert all(entity.available for entity in _entities(coordinator))


def test_no_data_yet_is_unavailable() -> None:
    coordinator = _coordinator(None, None)
    assert not any(entity.available for entity in _entities(coordinator))


def _failing_coordinator(last_success) -> nowcast.MeteoSwissRadarNowcastCoordinator:
    proxy = MagicMock()
    proxy.async_get_json = AsyncMock(side_effect=RuntimeError("timeout"))
    coordinator = nowcast.MeteoSwissRadarNowcastCoordinator(
        MagicMock(), proxy, 46.95, 7.44
    )
    coordinator.data = _data()
    coordinator.last_successful_update = last_success
    return coordinator


def test_failure_past_the_limit_pushes_unavailable_to_entities() -> None:
    # HA's coordinator skips listeners on repeated failures, so the coordinator
    # must announce the stale transition itself.
    coordinator = _failing_coordinator(
        NOW - NOWCAST_STALE_AFTER - timedelta(minutes=1)
    )
    with pytest.raises(Exception, match="Unable to fetch"):
        asyncio.run(coordinator._async_update_data())
    assert coordinator.listener_updates == 1


def test_failure_within_the_limit_does_not_push() -> None:
    coordinator = _failing_coordinator(NOW - timedelta(minutes=5))
    with pytest.raises(Exception, match="Unable to fetch"):
        asyncio.run(coordinator._async_update_data())
    assert coordinator.listener_updates == 0


def test_stale_after_is_three_refresh_intervals() -> None:
    assert NOWCAST_STALE_AFTER == 3 * nowcast.UPDATE_INTERVAL
