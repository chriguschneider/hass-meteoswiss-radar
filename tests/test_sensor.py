"""Tests for the MeteoSwiss Radar nowcast sensor entities (sensor.py).

These tests run with stdlib + pytest only (no aiohttp, no HA installed):
sys.modules is patched by importing stubs_ha before importing the component.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import tests.stubs_ha  # noqa: F401  (side-effect: registers sys.modules stubs)

from custom_components.meteoswiss_radar.const import DATA_NOWCAST
from custom_components.meteoswiss_radar.nowcast_core import (
    RainNowcast,
    RainStatus,
)
from custom_components.meteoswiss_radar.sensor import (
    SENSORS,
    TRACKED_SENSORS,
    MeteoSwissRadarNowcastSensor,
    MeteoSwissRadarNowcastSensorDescription,
    MeteoSwissRadarTrackedNowcastSensor,
    _tracked_name,
    async_setup_entry,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_coordinator(data: RainNowcast | None = None) -> MagicMock:
    coordinator = MagicMock()
    coordinator.data = data
    coordinator.manifest_generated_at = None
    coordinator.frame_failures = 0
    return coordinator


def _make_entry(entry_id: str = "test-entry") -> MagicMock:
    entry = MagicMock()
    entry.entry_id = entry_id
    return entry


def _make_nowcast(**overrides: object) -> RainNowcast:
    defaults: dict = dict(
        status=RainStatus.DRY,
        protection_active=False,
        currently_wet=False,
        event_start=None,
        event_end=None,
        event_end_open=False,
        lead_time_minutes=None,
        forecast_horizon_end=None,
        measurement_time=None,
        dry_window_minutes=30,
        warning_lead_minutes=30,
    )
    defaults.update(overrides)
    return RainNowcast(**defaults)


def _make_sensor(
    description: MeteoSwissRadarNowcastSensorDescription,
    coordinator: MagicMock | None = None,
    entry: MagicMock | None = None,
) -> MeteoSwissRadarNowcastSensor:
    if coordinator is None:
        coordinator = _make_coordinator()
    if entry is None:
        entry = _make_entry()
    return MeteoSwissRadarNowcastSensor(coordinator, entry, description)


def _desc(key: str) -> MeteoSwissRadarNowcastSensorDescription:
    return next(d for d in SENSORS if d.key == key)


# ---------------------------------------------------------------------------
# Tests: SENSORS tuple
# ---------------------------------------------------------------------------


def test_four_sensor_descriptions_defined() -> None:
    assert len(SENSORS) == 4


def test_sensor_description_keys() -> None:
    assert {d.key for d in SENSORS} == {
        "nowcast_status",
        "rain_in",
        "next_rain",
        "expected_dry_from",
    }


def test_sensor_descriptions_are_correct_type() -> None:
    for desc in SENSORS:
        assert isinstance(desc, MeteoSwissRadarNowcastSensorDescription)
        assert desc.value  # each description has a non-empty value field


# ---------------------------------------------------------------------------
# Tests: _update_value with None data
# ---------------------------------------------------------------------------


def test_update_value_none_data_sets_native_value_to_none() -> None:
    sensor = _make_sensor(_desc("nowcast_status"), _make_coordinator(data=None))
    assert sensor._attr_native_value is None


def test_update_value_none_data_sets_extra_state_attributes_to_none() -> None:
    sensor = _make_sensor(_desc("nowcast_status"), _make_coordinator(data=None))
    assert sensor._attr_extra_state_attributes is None


# ---------------------------------------------------------------------------
# Tests: _update_value for each sensor field
# ---------------------------------------------------------------------------


def test_update_value_status_converts_enum_to_string() -> None:
    data = _make_nowcast(status=RainStatus.DRY)
    sensor = _make_sensor(_desc("nowcast_status"), _make_coordinator(data=data))
    assert sensor._attr_native_value == "dry"


def test_update_value_status_approaching() -> None:
    data = _make_nowcast(status=RainStatus.APPROACHING)
    sensor = _make_sensor(_desc("nowcast_status"), _make_coordinator(data=data))
    assert sensor._attr_native_value == "approaching"


def test_update_value_status_active() -> None:
    data = _make_nowcast(status=RainStatus.ACTIVE)
    sensor = _make_sensor(_desc("nowcast_status"), _make_coordinator(data=data))
    assert sensor._attr_native_value == "active"


def test_update_value_status_no_data() -> None:
    data = _make_nowcast(status=RainStatus.UNKNOWN)
    sensor = _make_sensor(_desc("nowcast_status"), _make_coordinator(data=data))
    assert sensor._attr_native_value == "no_data"


def test_sensors_without_value_stay_none_for_ha_unknown() -> None:
    """Value-less sensors stay None so Home Assistant reports `unknown`."""
    no_data = _make_nowcast(status=RainStatus.UNKNOWN)
    coord = _make_coordinator(data=no_data)
    assert _make_sensor(_desc("rain_in"), coord)._attr_native_value is None
    assert _make_sensor(_desc("expected_dry_from"), coord)._attr_native_value is None

    empty_coord = _make_coordinator(data=None)
    for desc in SENSORS:
        assert _make_sensor(desc, empty_coord)._attr_native_value is None

    empty_tracked = _tracked_coordinator(data=None)
    for desc in TRACKED_SENSORS:
        assert _tracked(desc.key, empty_tracked)._attr_native_value is None


def test_update_value_lead_time_minutes() -> None:
    data = _make_nowcast(lead_time_minutes=15)
    sensor = _make_sensor(_desc("rain_in"), _make_coordinator(data=data))
    assert sensor._attr_native_value == 15


def test_update_value_lead_time_minutes_none() -> None:
    data = _make_nowcast(lead_time_minutes=None)
    sensor = _make_sensor(_desc("rain_in"), _make_coordinator(data=data))
    assert sensor._attr_native_value is None


def test_update_value_next_rain() -> None:
    ts = datetime(2024, 6, 1, 10, 0, tzinfo=UTC)
    until = datetime(2024, 6, 3, 0, 0, tzinfo=UTC)
    data = _make_nowcast(
        next_rain=ts, next_rain_source="forecast", forecast_until=until
    )
    sensor = _make_sensor(_desc("next_rain"), _make_coordinator(data=data))
    # The state is display text; the timestamp itself is the `at` attribute.
    assert isinstance(sensor._attr_native_value, str)
    attrs = sensor._attr_extra_state_attributes
    assert attrs["at"] == ts.isoformat()
    assert attrs["source"] == "forecast"
    assert attrs["checked_until"] == until.isoformat()


def test_next_rain_says_no_rain_instead_of_unknown() -> None:
    coordinator = _make_coordinator(data=_make_nowcast(status=RainStatus.DRY))
    coordinator.hass.config.language = "de"
    coordinator.hass.config.time_zone = "Europe/Zurich"
    sensor = _make_sensor(_desc("next_rain"), coordinator)
    assert sensor._attr_native_value == "Kein Regen"
    assert sensor._attr_extra_state_attributes["at"] is None


def test_countdown_sensors_are_disabled_by_default() -> None:
    """"Next rain" already shows the countdown; these two mostly read unknown."""
    assert _desc("rain_in").entity_registry_enabled_default is False
    assert _desc("expected_dry_from").entity_registry_enabled_default is False
    assert _desc("next_rain").entity_registry_enabled_default is True
    assert _desc("nowcast_status").entity_registry_enabled_default is True


def test_update_value_event_end() -> None:
    ts = datetime(2024, 6, 1, 11, 0, tzinfo=UTC)
    data = _make_nowcast(event_end=ts)
    sensor = _make_sensor(_desc("expected_dry_from"), _make_coordinator(data=data))
    assert sensor._attr_native_value == ts


# ---------------------------------------------------------------------------
# Tests: nowcast_status extra_state_attributes
# ---------------------------------------------------------------------------


def test_nowcast_status_attrs_with_full_data() -> None:
    ts_start = datetime(2024, 6, 1, 10, 0, tzinfo=UTC)
    ts_end = datetime(2024, 6, 1, 11, 0, tzinfo=UTC)
    ts_horizon = datetime(2024, 6, 1, 12, 0, tzinfo=UTC)
    ts_meas = datetime(2024, 6, 1, 9, 55, tzinfo=UTC)
    ts_manifest = datetime(2024, 6, 1, 9, 50, tzinfo=UTC)

    data = _make_nowcast(
        currently_wet=True,
        protection_active=True,
        event_start=ts_start,
        event_end=ts_end,
        event_end_open=False,
        forecast_horizon_end=ts_horizon,
        measurement_time=ts_meas,
        dry_window_minutes=30,
        warning_lead_minutes=30,
    )
    coordinator = _make_coordinator(data=data)
    coordinator.manifest_generated_at = ts_manifest
    coordinator.frame_failures = 2

    sensor = _make_sensor(_desc("nowcast_status"), coordinator)
    attrs = sensor._attr_extra_state_attributes
    assert attrs is not None
    assert attrs["currently_wet"] is True
    assert attrs["protection_active"] is True
    assert attrs["event_start"] == ts_start.isoformat()
    assert attrs["event_end"] == ts_end.isoformat()
    assert attrs["event_end_open"] is False
    assert attrs["forecast_horizon_end"] == ts_horizon.isoformat()
    assert attrs["measurement_time"] == ts_meas.isoformat()
    assert attrs["manifest_generated_at"] == ts_manifest.isoformat()
    assert attrs["frame_failures"] == 2
    assert attrs["warning_lead_minutes"] == 30
    assert attrs["dry_window_minutes"] == 30


def test_nowcast_status_attrs_null_timestamps_become_none() -> None:
    coordinator = _make_coordinator(data=_make_nowcast())
    coordinator.manifest_generated_at = None

    sensor = _make_sensor(_desc("nowcast_status"), coordinator)
    attrs = sensor._attr_extra_state_attributes
    assert attrs is not None
    assert attrs["event_start"] is None
    assert attrs["event_end"] is None
    assert attrs["forecast_horizon_end"] is None
    assert attrs["measurement_time"] is None
    assert attrs["manifest_generated_at"] is None


def test_non_status_sensor_does_not_set_extra_state_attributes() -> None:
    data = _make_nowcast(lead_time_minutes=10)
    sensor = _make_sensor(_desc("rain_in"), _make_coordinator(data=data))
    assert not hasattr(sensor, "_attr_extra_state_attributes")


# ---------------------------------------------------------------------------
# Tests: unique_id, _handle_coordinator_update
# ---------------------------------------------------------------------------


def test_unique_id_format() -> None:
    entry = _make_entry("entry-123")
    sensor = _make_sensor(_desc("nowcast_status"), entry=entry)
    assert sensor._attr_unique_id == "meteoswiss_radar_entry-123_nowcast_status"


def test_all_sensor_unique_ids_are_distinct() -> None:
    entry = _make_entry("e1")
    ids = [_make_sensor(d, entry=entry)._attr_unique_id for d in SENSORS]
    assert len(ids) == len(set(ids))


def test_handle_coordinator_update_refreshes_value() -> None:
    coordinator = _make_coordinator(data=_make_nowcast(status=RainStatus.DRY))
    sensor = _make_sensor(_desc("nowcast_status"), coordinator)
    assert sensor._attr_native_value == "dry"

    coordinator.data = _make_nowcast(status=RainStatus.ACTIVE)
    sensor._handle_coordinator_update()
    assert sensor._attr_native_value == "active"


# ---------------------------------------------------------------------------
# Tests: the status sensor is a translatable enum
# ---------------------------------------------------------------------------

def test_status_sensor_options_cover_every_rain_status() -> None:
    """A state missing from `options` is rejected by HA as an invalid enum value.

    The options list is derived from RainStatus, so this guards the pairing: a
    new status that is not also a translated state would ship as a raw slug.
    Also guards against HA-reserved state names (`unknown`, `unavailable`),
    which the frontend replaces with its own labels instead of ours (#300).
    """
    expected = {s.value for s in RainStatus}
    assert expected.isdisjoint({"unknown", "unavailable"})

    for group in (SENSORS, TRACKED_SENSORS):
        description = next(d for d in group if d.key == "nowcast_status")
        assert str(description.device_class) == "enum"
        assert set(description.options) == expected


def test_status_sensor_states_are_translated_in_every_language() -> None:
    """Every status needs a `state` entry in strings.json and all translations.

    Without it the frontend falls back to the raw slug, which is what this repo
    shipped before: `dry` in German, French and Italian alike. None of the
    status values may be a Home Assistant reserved state (`unknown` or
    `unavailable`), which would hide the translated text (#300).
    """
    root = pathlib.Path(__file__).resolve().parents[1]
    base = root / "custom_components" / "meteoswiss_radar"
    expected = {s.value for s in RainStatus}
    assert expected.isdisjoint({"unknown", "unavailable"})

    for name in (
        "strings.json",
        *(f"translations/{lang}.json" for lang in ("de", "en", "fr", "it")),
    ):
        payload = json.loads((base / name).read_text(encoding="utf-8"))
        for key in ("nowcast_status", "tracked_nowcast_status"):
            states = payload["entity"]["sensor"][key].get("state", {})
            assert set(states) == expected, (
                f"{name} ({key}) is missing status translations"
            )
            assert all(
                text.strip() for text in states.values()
            ), f"{name} ({key}) has an empty state"


def test_rain_in_has_no_state_class() -> None:
    """Long-term statistics over a countdown that is mostly unknown is noise."""
    description = next(d for d in SENSORS if d.key == "rain_in")

    assert description.state_class is None


# ---------------------------------------------------------------------------
# Tests: tracked person/device sensors (#273, ADR-0013)
# ---------------------------------------------------------------------------


def _tracked_coordinator(
    entity_id: str = "person.alice",
    data: RainNowcast | None = None,
    source: str = "gps",
    age: int | None = 12,
) -> MagicMock:
    coordinator = MagicMock()
    coordinator.location_entity_id = entity_id
    coordinator.data = data
    coordinator.location_source = source
    coordinator.location_age_minutes = age
    # Present on the coordinator; must never reach an entity attribute.
    coordinator._x_km, coordinator._y_km = 600.0, 200.0
    return coordinator


def _tracked(key: str, coordinator: MagicMock, name: str = "Alice"):
    description = next(d for d in TRACKED_SENSORS if d.key == key)
    return MeteoSwissRadarTrackedNowcastSensor(
        coordinator, _make_entry("e1"), description, name
    )


def test_tracked_sensors_are_status_and_rain_in() -> None:
    assert [d.key for d in TRACKED_SENSORS] == ["nowcast_status", "rain_in"]
    assert all(d.entity_registry_enabled_default for d in TRACKED_SENSORS)


def test_tracked_unique_ids_and_placeholder_names_per_entity() -> None:
    ids = set()
    for entity_id, name in (("person.alice", "Alice"), ("device_tracker.p", "P")):
        coordinator = _tracked_coordinator(entity_id)
        for description in TRACKED_SENSORS:
            sensor = _tracked(description.key, coordinator, name)
            assert sensor._attr_unique_id == (
                f"meteoswiss_radar_e1_{entity_id}_{description.key}"
            )
            assert sensor._attr_translation_placeholders == {"name": name}
            ids.add(sensor._attr_unique_id)
    home_ids = {
        _make_sensor(d, entry=_make_entry("e1"))._attr_unique_id for d in SENSORS
    }
    assert len(ids) == 4
    assert not ids & home_ids


def test_tracked_status_attributes_say_how_not_where() -> None:
    coordinator = _tracked_coordinator(
        data=_make_nowcast(status=RainStatus.APPROACHING, lead_time_minutes=15)
    )
    status = _tracked("nowcast_status", coordinator)
    assert status._attr_native_value == "approaching"
    attrs = status._attr_extra_state_attributes
    assert attrs == {"location_source": "gps", "location_age_minutes": 12}
    assert _tracked("rain_in", coordinator)._attr_native_value == 15


@pytest.mark.parametrize("source", ["zone", "none"])
def test_tracked_age_is_only_set_for_gps(source: str) -> None:
    coordinator = _tracked_coordinator(data=_make_nowcast(), source=source, age=5)
    attrs = _tracked("nowcast_status", coordinator)._attr_extra_state_attributes
    assert attrs == {"location_source": source, "location_age_minutes": None}


def test_tracked_sensors_read_no_data_without_position() -> None:
    coordinator = _tracked_coordinator(
        data=_make_nowcast(status=RainStatus.UNKNOWN), source="none", age=None
    )
    assert _tracked("nowcast_status", coordinator)._attr_native_value == "no_data"
    assert _tracked("rain_in", coordinator)._attr_native_value is None


def test_tracked_sensor_updates_from_coordinator() -> None:
    coordinator = _tracked_coordinator(data=_make_nowcast())
    sensor = _tracked("nowcast_status", coordinator)
    coordinator.data = _make_nowcast(status=RainStatus.ACTIVE)
    coordinator.location_source = "zone"
    sensor._handle_coordinator_update()
    assert sensor._attr_native_value == "active"
    assert sensor._attr_extra_state_attributes["location_source"] == "zone"


def test_tracked_translations_carry_the_name_placeholder() -> None:
    root = pathlib.Path(__file__).resolve().parents[1]
    base = root / "custom_components" / "meteoswiss_radar"
    expected = {s.value for s in RainStatus}
    for name in ("strings.json", *(f"translations/{lang}.json"
                                   for lang in ("de", "en", "fr", "it"))):
        sensors = json.loads((base / name).read_text(encoding="utf-8"))[
            "entity"
        ]["sensor"]
        for key in ("tracked_nowcast_status", "tracked_rain_in"):
            assert "{name}" in sensors[key]["name"], f"{name}: {key}"
        assert set(sensors["tracked_nowcast_status"]["state"]) == expected


def test_setup_adds_tracked_sensors_without_a_home_coordinator() -> None:
    coordinator = _tracked_coordinator("person.alice")
    hass = MagicMock()
    hass.data = {DATA_NOWCAST: {"e1": {
        "tracked_coordinators": {"person.alice": coordinator}
    }}}
    hass.states.get.return_value = SimpleNamespace(name="Alice")
    added: list = []
    asyncio.run(async_setup_entry(hass, _make_entry("e1"), added.extend))
    assert [type(e) for e in added] == [MeteoSwissRadarTrackedNowcastSensor] * 2
    assert added[0]._attr_translation_placeholders == {"name": "Alice"}


def test_setup_falls_back_to_object_id_for_the_name() -> None:
    hass = MagicMock()
    hass.states.get.return_value = None
    assert _tracked_name(hass, "person.alice") == "alice"


def test_setup_with_home_and_people_adds_both() -> None:
    hass = MagicMock()
    hass.data = {DATA_NOWCAST: {"e1": {
        "nowcast_coordinator": _make_coordinator(_make_nowcast()),
        "tracked_coordinators": {"person.alice": _tracked_coordinator()},
    }}}
    hass.states.get.return_value = SimpleNamespace(name="Alice")
    added: list = []
    asyncio.run(async_setup_entry(hass, _make_entry("e1"), added.extend))
    assert len(added) == len(SENSORS) + len(TRACKED_SENSORS)
