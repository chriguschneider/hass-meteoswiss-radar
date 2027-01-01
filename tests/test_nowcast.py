"""Unit tests for MeteoSwiss nowcast coordinator manifest parsing and data update.

These tests run with stdlib + pytest only (no aiohttp, no HA installed):
sys.modules is patched before importing the component so all HA/aiohttp
imports resolve to lightweight stubs.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Minimal stubs — built once at collection time, registered into sys.modules.
# ---------------------------------------------------------------------------

class _ClientError(Exception):
    """Stand-in for aiohttp.ClientError."""


class _FakeResponse:
    """Stand-in for aiohttp.web.Response.

    Mirrors the richer stub in test_proxy.py.  Both test modules register
    lightweight stubs into ``sys.modules`` with ``setdefault`` at import time,
    and this module is collected first — so whichever attributes the proxy code
    (exercised by test_proxy) touches must exist here too, or the shared cached
    integration module ends up bound to an incomplete ``web`` stub.
    """

    def __init__(
        self,
        *,
        body: bytes | None = None,
        content_type: str | None = None,
        charset: str | None = None,
        headers: dict | None = None,
        status: int = 200,
    ) -> None:
        self.status = status
        self.body = body
        self._explicit_headers = headers or {}
        self.compression_enabled = False

    def enable_compression(self) -> None:
        self.compression_enabled = True


class _FakeFileResponse:
    """Stand-in for aiohttp.web.FileResponse."""

    def __init__(self, path, *, headers: dict | None = None, **_kw) -> None:  # noqa: ANN001
        self.path = path
        self.status = 200
        self._explicit_headers = headers or {}
        self.compression_enabled = False

    def enable_compression(self) -> None:
        self.compression_enabled = True


class _FakeWeb:
    Response = _FakeResponse
    FileResponse = _FakeFileResponse


def _make_stubs() -> dict[str, ModuleType]:
    aiohttp = ModuleType("aiohttp")
    aiohttp.ClientError = _ClientError  # type: ignore[attr-defined]
    aiohttp.ClientTimeout = MagicMock(return_value=object())  # type: ignore[attr-defined]
    aiohttp.web = _FakeWeb  # type: ignore[attr-defined]

    ha = ModuleType("homeassistant")
    ha_core = ModuleType("homeassistant.core")
    ha_core.HomeAssistant = object  # type: ignore[attr-defined]
    # Identity stand-in for homeassistant.core.callback.  The entity modules
    # (sensor.py) import it, so this stub must carry it even when test_nowcast
    # wins the sys.modules.setdefault race over the entity test files.
    ha_core.callback = lambda func: func  # type: ignore[attr-defined]
    ha_comp = ModuleType("homeassistant.components")
    ha_http = ModuleType("homeassistant.components.http")

    class _HAView:
        pass

    ha_http.HomeAssistantView = _HAView  # type: ignore[attr-defined]
    ha_http.StaticPathConfig = MagicMock()  # type: ignore[attr-defined]

    ha_frontend = ModuleType("homeassistant.components.frontend")
    ha_frontend.add_extra_js_url = lambda *a, **kw: None  # type: ignore[attr-defined]
    ha_frontend.remove_extra_js_url = lambda *a, **kw: None  # type: ignore[attr-defined]

    ha_cfg = ModuleType("homeassistant.config_entries")
    ha_cfg.ConfigEntry = object  # type: ignore[attr-defined]

    class _ConfigFlow:
        def __init_subclass__(cls, domain: str | None = None, **kwargs: object) -> None:
            super().__init_subclass__(**kwargs)

    ha_cfg.ConfigFlow = _ConfigFlow  # type: ignore[attr-defined]
    ha_cfg.ConfigFlowResult = dict  # type: ignore[attr-defined]

    ha_update = ModuleType("homeassistant.helpers.update_coordinator")

    class _UpdateFailed(Exception):
        pass

    class _DataUpdateCoordinator:
        def __init__(self, hass, logger, name, update_interval):
            self.hass = hass
            self.data = None
            self.listener_updates = 0

        def async_update_listeners(self) -> None:
            self.listener_updates += 1

        def __class_getitem__(cls, item):  # noqa: ANN003
            return cls

    # CoordinatorEntity is only used by the entity modules (sensor.py /
    # binary_sensor.py).  Carry it here too so this stub stays complete when
    # test_nowcast wins the sys.modules.setdefault race over the entity tests.
    class _CoordinatorEntity:
        def __init__(self, coordinator) -> None:  # noqa: ANN001
            super().__init__()
            self.coordinator = coordinator

        def __class_getitem__(cls, item):  # noqa: ANN003
            return cls

        def async_write_ha_state(self) -> None:
            pass

        def _handle_coordinator_update(self) -> None:
            self.async_write_ha_state()

    ha_update.UpdateFailed = _UpdateFailed  # type: ignore[attr-defined]
    ha_update.DataUpdateCoordinator = _DataUpdateCoordinator  # type: ignore[attr-defined]
    ha_update.CoordinatorEntity = _CoordinatorEntity  # type: ignore[attr-defined]

    ha_helpers = ModuleType("homeassistant.helpers")
    ha_client = ModuleType("homeassistant.helpers.aiohttp_client")
    ha_client.async_get_clientsession = MagicMock()  # type: ignore[attr-defined]

    return {
        "aiohttp": aiohttp,
        "homeassistant": ha,
        "homeassistant.components": ha_comp,
        "homeassistant.components.http": ha_http,
        "homeassistant.components.frontend": ha_frontend,
        "homeassistant.config_entries": ha_cfg,
        "homeassistant.core": ha_core,
        "homeassistant.helpers": ha_helpers,
        "homeassistant.helpers.update_coordinator": ha_update,
        "homeassistant.helpers.aiohttp_client": ha_client,
    }


_STUBS = _make_stubs()
for _name, _mod in _STUBS.items():
    sys.modules.setdefault(_name, _mod)

# Import after stubs are in place.
from custom_components.meteoswiss_radar import MeteoSwissRadarProxyView  # noqa: E402
from custom_components.meteoswiss_radar.nowcast import (  # noqa: E402
    MEASUREMENT_MAX_AGE,
    MeteoSwissRadarNowcastCoordinator,
    _flatten_pictures,
    _forecast_frames,
    _latest_measurement,
    _manifest_generated_at,
)
from custom_components.meteoswiss_radar.nowcast_core import RainNowcast, RainStatus  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fixture_animation() -> dict:
    """Load the animation.json fixture."""
    fixture_path = (
        pathlib.Path(__file__).parent / "fixtures" / "animation.json"
    )
    with open(fixture_path) as f:
        return json.load(f)


def _view() -> MeteoSwissRadarProxyView:
    hass = MagicMock()
    # Simulate executor job: run the callable synchronously in tests so that
    # async_add_executor_job remains awaitable without a real thread pool.
    async def _executor(fn, *args):  # noqa: ANN001
        return fn(*args)
    hass.async_add_executor_job = _executor
    return MeteoSwissRadarProxyView(hass)


def _fake_upstream(
    status: int = 200,
    content_type: str = "application/json",
    body: bytes = b"{}",
) -> object:
    """Return an upstream response context-manager mock."""

    class _FakeContent:
        async def iter_chunked(self, size: int):  # noqa: ANN001
            yield body

    resp = MagicMock()
    resp.status = status
    resp.headers = {"Content-Type": content_type}
    resp.content = _FakeContent()

    @asynccontextmanager
    async def _cm(*_a, **_kw):
        yield resp

    session = MagicMock()
    session.get = _cm
    return session


def _inject_session(view: MeteoSwissRadarProxyView, session: object) -> None:
    """Point async_get_clientsession at our fake session for this call."""
    # Mutate the module actually registered in sys.modules, not this file's
    # private _STUBS copy: whichever test module won the setdefault race owns
    # the stub the imported integration is bound to.
    ha_client = sys.modules["homeassistant.helpers.aiohttp_client"]
    ha_client.async_get_clientsession.return_value = session


def _run(coro):  # noqa: ANN001
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Tests: Manifest helpers
# ---------------------------------------------------------------------------

def test_flatten_pictures_extracts_all_pictures() -> None:
    manifest = _fixture_animation()
    pictures = _flatten_pictures(manifest)
    assert len(pictures) == 5
    assert all("timestamp" in pic for pic in pictures)


def test_flatten_pictures_sorts_by_timestamp() -> None:
    manifest = _fixture_animation()
    pictures = _flatten_pictures(manifest)
    timestamps = [float(pic["timestamp"]) for pic in pictures]
    assert timestamps == sorted(timestamps)


def test_flatten_pictures_filters_missing_timestamp() -> None:
    manifest = {
        "map_images": [
            {
                "pictures": [
                    {"data_type": "measurement", "timestamp": 1704114000},
                    {"data_type": "measurement"},  # missing timestamp
                    {"data_type": "forecast", "timestamp": 1704114600},
                ]
            }
        ]
    }
    pictures = _flatten_pictures(manifest)
    assert len(pictures) == 2


def test_flatten_pictures_handles_empty_manifest() -> None:
    manifest = {"map_images": []}
    pictures = _flatten_pictures(manifest)
    assert len(pictures) == 0


def test_flatten_pictures_handles_missing_map_images() -> None:
    manifest = {}
    pictures = _flatten_pictures(manifest)
    assert len(pictures) == 0


def test_latest_measurement_returns_most_recent_measurement() -> None:
    manifest = _fixture_animation()
    pictures = _flatten_pictures(manifest)
    # Use now such that now_ts (which adds 60s) still includes the latest measurement
    now = datetime(2024, 1, 1, 12, 4, 0, tzinfo=UTC)
    measurement = _latest_measurement(pictures, now)
    assert measurement is not None
    assert measurement.get("data_type") == "measurement"
    assert measurement.get("timestamp") == 1704110700


def test_latest_measurement_returns_none_if_no_measurement() -> None:
    manifest = {
        "map_images": [
            {
                "pictures": [
                    {"data_type": "forecast", "timestamp": 1704111000},
                ]
            }
        ]
    }
    pictures = _flatten_pictures(manifest)
    now = datetime(2024, 1, 1, 12, 5, 0, tzinfo=UTC)
    measurement = _latest_measurement(pictures, now)
    assert measurement is None


def test_latest_measurement_ignores_future_measurements() -> None:
    # now_ts = now.timestamp() + 60.0, so use a time early enough that
    # both measurements are in future
    now = datetime(2024, 1, 1, 11, 58, 0, tzinfo=UTC)
    pictures = [
        {"data_type": "measurement", "timestamp": 1704110400, "radar_url": "/path/1"},
        {"data_type": "measurement", "timestamp": 1704110700, "radar_url": "/path/2"},
    ]
    measurement = _latest_measurement(pictures, now)
    assert measurement is None


def test_latest_measurement_ignores_missing_radar_url() -> None:
    pictures = [
        {"data_type": "measurement", "timestamp": 1704110400},
        {"data_type": "measurement", "timestamp": 1704110700, "radar_url": "/path/2"},
    ]
    now = datetime(2024, 1, 1, 12, 4, 0, tzinfo=UTC)
    measurement = _latest_measurement(pictures, now)
    assert measurement is not None
    assert measurement.get("timestamp") == 1704110700  # Only this one has radar_url


def test_forecast_frames_returns_frames_in_range() -> None:
    manifest = _fixture_animation()
    pictures = _flatten_pictures(manifest)
    # start_ts = start.timestamp() - 60.0, so use start that includes the
    # first forecast frame
    start = datetime(2024, 1, 1, 12, 10, 0, tzinfo=UTC)
    end = datetime(2024, 1, 1, 12, 25, 0, tzinfo=UTC)
    frames = _forecast_frames(pictures, start, end)
    assert len(frames) == 2
    assert all(f.get("data_type") == "forecast" for f in frames)


def test_forecast_frames_excludes_measurements() -> None:
    manifest = _fixture_animation()
    pictures = _flatten_pictures(manifest)
    start = datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC)
    end = datetime(2024, 1, 1, 13, 0, 0, tzinfo=UTC)
    frames = _forecast_frames(pictures, start, end)
    assert all(f.get("data_type") == "forecast" for f in frames)


def test_forecast_frames_ignores_missing_radar_url() -> None:
    pictures = [
        {"data_type": "forecast", "timestamp": 1704111000},
        {"data_type": "forecast", "timestamp": 1704111600, "radar_url": "/path/2"},
    ]
    start = datetime(2024, 1, 1, 12, 8, 0, tzinfo=UTC)
    end = datetime(2024, 1, 1, 13, 0, 0, tzinfo=UTC)
    frames = _forecast_frames(pictures, start, end)
    assert len(frames) == 1


def test_forecast_frames_empty_outside_range() -> None:
    manifest = _fixture_animation()
    pictures = _flatten_pictures(manifest)
    start = datetime(2024, 1, 2, 0, 0, 0, tzinfo=UTC)
    end = datetime(2024, 1, 2, 1, 0, 0, tzinfo=UTC)
    frames = _forecast_frames(pictures, start, end)
    assert len(frames) == 0


def test_manifest_generated_at_returns_datetime() -> None:
    manifest = _fixture_animation()
    ts = _manifest_generated_at(manifest)
    assert isinstance(ts, datetime)
    assert ts.tzinfo == UTC
    assert ts.timestamp() == 1704110400


def test_manifest_generated_at_returns_none_if_missing() -> None:
    manifest = {}
    ts = _manifest_generated_at(manifest)
    assert ts is None


def test_manifest_generated_at_returns_none_if_invalid() -> None:
    manifest = {"config": {"timestamp": "invalid"}}
    ts = _manifest_generated_at(manifest)
    assert ts is None


def test_manifest_generated_at_handles_invalid_timestamp() -> None:
    manifest = {"config": {"timestamp": None}}
    ts = _manifest_generated_at(manifest)
    assert ts is None


# ---------------------------------------------------------------------------
# Tests: async_get_json
# ---------------------------------------------------------------------------

def test_async_get_json_parses_json() -> None:
    v = _view()
    payload = json.dumps({"version": "20240101_1200"}).encode()
    _inject_session(v, _fake_upstream(body=payload))

    result = _run(v.async_get_json("product/output/versions.json"))
    assert result == {"version": "20240101_1200"}


def test_async_get_json_gunzips_non_versions_json() -> None:
    v = _view()
    payload = json.dumps({"frames": []}).encode()
    # Upstream returns raw data; _fetch_and_cache compresses it before caching
    _inject_session(v, _fake_upstream(body=payload))

    result = _run(v.async_get_json(
        "product/output/precipitation/animation/version__20240101_1200/de/animation.json"
    ))
    assert result == {"frames": []}


def test_async_get_json_disallowed_path_raises() -> None:
    v = _view()
    with pytest.raises(ValueError, match="not allowlisted"):
        _run(v.async_get_json("product/output/unknown/file.json"))


def test_async_get_json_non_200_status_raises() -> None:
    v = _view()
    _inject_session(v, _fake_upstream(status=502))

    with pytest.raises(RuntimeError, match="HTTP 502"):
        _run(v.async_get_json("product/output/versions.json"))


def test_async_get_json_invalid_json_raises() -> None:
    v = _view()
    _inject_session(v, _fake_upstream(body=b"invalid json"))

    with pytest.raises(RuntimeError, match="Invalid.*JSON"):
        _run(v.async_get_json("product/output/versions.json"))


def test_async_get_json_non_dict_json_raises() -> None:
    v = _view()
    _inject_session(v, _fake_upstream(body=b'["array", "not", "dict"]'))

    with pytest.raises(RuntimeError, match="Unexpected.*JSON type"):
        _run(v.async_get_json("product/output/versions.json"))


def test_async_get_json_concurrent_requests_deduplicate() -> None:
    """Two concurrent calls for the same tail produce one upstream fetch."""
    v = _view()
    calls: list = []

    class _CountingContent:
        async def iter_chunked(self, size: int):  # noqa: ANN001
            yield json.dumps({"version": "1"}).encode()

    @asynccontextmanager
    async def _counting_get(*_a, **_kw):
        calls.append(1)
        await asyncio.sleep(0)  # yield so both tasks can start
        resp = MagicMock()
        resp.status = 200
        resp.headers = {"Content-Type": "application/json"}
        resp.content = _CountingContent()
        yield resp

    session = MagicMock()
    session.get = _counting_get
    _inject_session(v, session)

    async def _run_concurrent() -> None:
        results = await asyncio.gather(
            v.async_get_json("product/output/versions.json"),
            v.async_get_json("product/output/versions.json"),
        )
        assert all(r == {"version": "1"} for r in results)

    _run(_run_concurrent())
    assert len(calls) == 1, "expected exactly one upstream fetch"


# ---------------------------------------------------------------------------
# Tests: Coordinator legend classification
# ---------------------------------------------------------------------------

def test_unrecognized_frame_colour_is_counted_as_failure() -> None:
    """An unmatched manifest/frame colour must surface via frame_failures."""
    now = datetime.now(UTC)
    manifest = _fixture_animation()
    manifest["map_images"] = [
        {
            "pictures": [
                {
                    "data_type": "measurement",
                    "timestamp": (now - timedelta(minutes=5)).timestamp(),
                    "radar_url": "/measurement.json",
                },
                *[
                    {
                        "data_type": "forecast",
                        "timestamp": (now + timedelta(minutes=minutes)).timestamp(),
                        "radar_url": f"/forecast-{minutes}.json",
                    }
                    for minutes in (10, 20, 30)
                ],
            ]
        }
    ]
    frame_path = pathlib.Path(__file__).parent / "fixtures" / "frame.json"
    frame = json.loads(frame_path.read_text(encoding="utf-8"))
    frame["areas"][0]["color"] = "010101"

    class _Proxy:
        async def async_get_json(self, tail: str) -> dict:
            if tail == "product/output/versions.json":
                return {"precipitation/animation": "test"}
            if tail.endswith("/animation.json"):
                return manifest
            return frame

    hass = MagicMock()

    async def _executor(fn, *args):  # noqa: ANN001
        return fn(*args)

    hass.async_add_executor_job = _executor
    coordinator = MeteoSwissRadarNowcastCoordinator(hass, _Proxy(), 0.0, 0.0)
    coordinator._x_km = 610.3328
    coordinator._y_km = 160.6157

    result = _run(coordinator._async_update_data())

    assert result.status.value == "no_data"
    assert coordinator.frame_failures == 4


# ---------------------------------------------------------------------------
# Tests: Staleness conversion
# ---------------------------------------------------------------------------

def test_measurement_staleness_sets_wet_to_none() -> None:
    """Measurement older than MEASUREMENT_MAX_AGE becomes wet=None."""
    from custom_components.meteoswiss_radar.nowcast_core import RainSample

    # A measurement from 20 minutes ago
    old_timestamp = datetime.now(UTC) - timedelta(minutes=20)
    measurement = RainSample(timestamp=old_timestamp, wet=True, source="measurement")

    # Simulate the staleness check from _async_update_data
    now = datetime.now(UTC)
    if measurement is not None and now - measurement.timestamp > MEASUREMENT_MAX_AGE:
        stale_measurement = RainSample(
            timestamp=measurement.timestamp,
            wet=None,
            source=measurement.source,
        )
    else:
        stale_measurement = measurement

    assert stale_measurement.wet is None
    assert stale_measurement.timestamp == measurement.timestamp
    assert stale_measurement.source == measurement.source


def test_measurement_freshness_keeps_wet_status() -> None:
    """Measurement within MEASUREMENT_MAX_AGE keeps its wet status."""
    from custom_components.meteoswiss_radar.nowcast_core import RainSample

    # A measurement from 10 minutes ago
    recent_timestamp = datetime.now(UTC) - timedelta(minutes=10)
    measurement = RainSample(timestamp=recent_timestamp, wet=True, source="measurement")

    # Simulate the staleness check from _async_update_data
    now = datetime.now(UTC)
    if measurement is not None and now - measurement.timestamp > MEASUREMENT_MAX_AGE:
        processed = RainSample(
            timestamp=measurement.timestamp,
            wet=None,
            source=measurement.source,
        )
    else:
        processed = measurement

    assert processed.wet is True


def test_measurement_max_age_constant() -> None:
    """MEASUREMENT_MAX_AGE must be 15 minutes."""
    assert MEASUREMENT_MAX_AGE == timedelta(minutes=15)


# ---------------------------------------------------------------------------
# Tests: MeteoSwissRadarNowcastCoordinator._async_update_data
# ---------------------------------------------------------------------------

_UpdateFailed = sys.modules["homeassistant.helpers.update_coordinator"].UpdateFailed


def _coordinator(proxy: MagicMock | None = None) -> MeteoSwissRadarNowcastCoordinator:
    """Build a coordinator wired to a mock proxy and a synchronous executor."""
    hass = MagicMock()

    async def _executor(fn, *args):  # noqa: ANN001
        return fn(*args)

    hass.async_add_executor_job = _executor
    if proxy is None:
        proxy = MagicMock()
    return MeteoSwissRadarNowcastCoordinator(hass, proxy, 46.95, 7.44)


def _now_ts() -> float:
    return datetime.now(UTC).timestamp()


def _minimal_manifest(base_ts: float) -> dict:
    """Animation manifest with one measurement and two forecast frames."""
    return {
        "config": {"timestamp": base_ts - 600},
        "map_images": [
            {
                "pictures": [
                    {
                        "data_type": "measurement",
                        "timestamp": base_ts - 300,
                        "radar_url": "product/output/radar/rzc/m.json",
                    },
                    {
                        "data_type": "forecast",
                        "timestamp": base_ts + 600,
                        "radar_url": "product/output/inca/precipitation/rate/f1.json",
                    },
                    {
                        "data_type": "forecast",
                        "timestamp": base_ts + 1200,
                        "radar_url": "product/output/inca/precipitation/rate/f2.json",
                    },
                ]
            }
        ],
    }


# Coords that don't cover the Swiss test location (46.95°N, 7.44°E ≈ x=601, y=198 km).
_OUT_OF_RANGE_FRAME = {
    "coords": {"x_min": 0.0, "x_max": 100.0, "y_min": 0.0, "y_max": 100.0}
}


def test_async_update_data_happy_path_returns_rain_nowcast() -> None:
    base = _now_ts()
    manifest = _minimal_manifest(base)

    proxy = MagicMock()
    proxy.async_get_json = AsyncMock(
        side_effect=[
            {"precipitation/animation": "20240101_1200"},  # versions.json
            manifest,                                        # animation.json
            _OUT_OF_RANGE_FRAME,                           # measurement frame
            _OUT_OF_RANGE_FRAME,                           # forecast frame 1
            _OUT_OF_RANGE_FRAME,                           # forecast frame 2
        ]
    )

    result = _run(_coordinator(proxy)._async_update_data())
    assert isinstance(result, RainNowcast)


def test_async_update_data_stores_manifest_generated_at() -> None:
    base = _now_ts()
    manifest = _minimal_manifest(base)

    proxy = MagicMock()
    proxy.async_get_json = AsyncMock(
        side_effect=[
            {"precipitation/animation": "20240101_1200"},
            manifest,
            _OUT_OF_RANGE_FRAME,
            _OUT_OF_RANGE_FRAME,
            _OUT_OF_RANGE_FRAME,
        ]
    )

    coord = _coordinator(proxy)
    _run(coord._async_update_data())
    assert coord.manifest_generated_at is not None


def test_async_update_data_raises_on_missing_animation_version() -> None:
    proxy = MagicMock()
    proxy.async_get_json = AsyncMock(return_value={})  # no precipitation/animation key

    with pytest.raises(_UpdateFailed, match="version is missing"):
        _run(_coordinator(proxy)._async_update_data())


def test_async_update_data_raises_on_empty_manifest() -> None:
    proxy = MagicMock()
    proxy.async_get_json = AsyncMock(
        side_effect=[
            {"precipitation/animation": "20240101_1200"},
            {"map_images": []},
        ]
    )

    with pytest.raises(_UpdateFailed, match="no frames"):
        _run(_coordinator(proxy)._async_update_data())


def test_async_update_data_wraps_network_error_as_update_failed() -> None:
    proxy = MagicMock()
    proxy.async_get_json = AsyncMock(side_effect=RuntimeError("connection refused"))

    with pytest.raises(_UpdateFailed, match="Unable to fetch"):
        _run(_coordinator(proxy)._async_update_data())


def test_async_update_data_reraises_update_failed_unchanged() -> None:
    proxy = MagicMock()
    proxy.async_get_json = AsyncMock(
        side_effect=_UpdateFailed("explicit upstream error")
    )

    with pytest.raises(_UpdateFailed, match="explicit upstream error"):
        _run(_coordinator(proxy)._async_update_data())


def test_async_update_data_adaptive_second_pass_reruns_evaluate() -> None:
    """When the first pass returns ACTIVE and later_meta is non-empty, evaluate_nowcast
    is called a second time after fetching the extended forecast window."""
    import custom_components.meteoswiss_radar.nowcast as _nowcast_mod

    base = _now_ts()
    manifest = {
        "config": {"timestamp": base},
        "map_images": [
            {
                "pictures": [
                    {
                        "data_type": "measurement",
                        "timestamp": base - 300,
                        "radar_url": "product/output/radar/rzc/m.json",
                    },
                    {
                        "data_type": "forecast",
                        "timestamp": base + 600,  # inside 30-min lead window
                        "radar_url": "product/output/inca/precipitation/rate/f1.json",
                    },
                    {
                        "data_type": "forecast",
                        "timestamp": base + 3600,  # beyond lead window → later_meta
                        "radar_url": "product/output/inca/precipitation/rate/f2.json",
                    },
                ]
            }
        ],
    }

    proxy = MagicMock()
    proxy.async_get_json = AsyncMock(
        side_effect=[
            {"precipitation/animation": "20240101_1200"},
            manifest,
            _OUT_OF_RANGE_FRAME,  # measurement frame
            _OUT_OF_RANGE_FRAME,  # f1 (lead)
            _OUT_OF_RANGE_FRAME,  # f2 (later — fetched in adaptive pass)
        ]
    )

    active_nowcast = RainNowcast(
        status=RainStatus.ACTIVE,
        protection_active=True,
        currently_wet=True,
        event_start=None,
        event_end=None,
        event_end_open=False,
        lead_time_minutes=None,
        forecast_horizon_end=None,
        measurement_time=None,
        dry_window_minutes=30,
        warning_lead_minutes=30,
    )

    evaluate_calls: list = []

    def _fake_evaluate(now, measurement, forecast_samples, previous, **_kwargs):  # noqa: ANN001
        evaluate_calls.append(1)
        return active_nowcast

    with patch.object(_nowcast_mod, "evaluate_nowcast", _fake_evaluate):
        result = _run(_coordinator(proxy)._async_update_data())

    # evaluate_nowcast called twice: once for lead window, once after adaptive pass
    assert len(evaluate_calls) == 2
    # All five async_get_json calls were made (versions + manifest + 3 frames)
    assert proxy.async_get_json.call_count == 5
    assert result.status == RainStatus.ACTIVE


def test_dry_day_radar_looks_two_hours_ahead_for_next_rain_only() -> None:
    """On a dry day the radar frames up to 2 h answer "next rain", but they must
    not reach evaluate_nowcast: the protection signal stays on the 30-minute
    window. Frames beyond 2 h are not fetched at all."""
    import custom_components.meteoswiss_radar.nowcast as _nowcast_mod

    base = _now_ts()

    def _pic(data_type: str, offset: int, name: str) -> dict:
        return {
            "data_type": data_type,
            "timestamp": base + offset,
            "radar_url": f"product/output/inca/precipitation/rate/{name}.json",
        }

    manifest = {
        "config": {"timestamp": base},
        "map_images": [
            {
                "pictures": [
                    _pic("measurement", -300, "m"),
                    _pic("forecast", 600, "lead"),
                    _pic("forecast", 3600, "ahead"),
                    _pic("forecast", 3 * 3600, "beyond"),
                ]
            }
        ],
    }
    proxy = MagicMock()
    proxy.async_get_json = AsyncMock(
        side_effect=[
            {"precipitation/animation": "20240101_1200"},
            manifest,
            {"wet": False},  # measurement
            {"wet": False},  # lead
            {"wet": True},  # ahead, 1 h out
        ]
    )
    dry_nowcast = RainNowcast(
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
    seen: list[int] = []

    def _fake_evaluate(now, measurement, forecast_samples, previous, **_kwargs):  # noqa: ANN001
        seen.append(len(forecast_samples))
        return dry_nowcast

    with (
        patch.object(_nowcast_mod, "evaluate_nowcast", _fake_evaluate),
        patch.object(_nowcast_mod, "frame_covers_grid_point", lambda *a: True),
        patch.object(
            _nowcast_mod,
            "frame_is_wet_at_grid_point",
            lambda frame, *a: frame["wet"],
        ),
    ):
        result = _run(_coordinator(proxy)._async_update_data())

    assert seen == [1], "only the lead frame may reach evaluate_nowcast"
    assert proxy.async_get_json.call_count == 5, "the 3 h frame must not be fetched"
    assert result.status is RainStatus.DRY
    assert result.protection_active is False
    assert result.next_rain_source == "radar"
    assert result.next_rain == datetime.fromtimestamp(base + 3600, tz=UTC)


# ---------------------------------------------------------------------------
# Tests: reading the hourly forecast off a weather entity (ADR-0010)
# ---------------------------------------------------------------------------

def _forecast_coordinator(
    entity_id: str | None, response: object = None, raises: Exception | None = None
) -> MeteoSwissRadarNowcastCoordinator:
    """A coordinator whose `weather.get_forecasts` call is scripted."""
    hass = MagicMock()
    hass.states.get.return_value = SimpleNamespace(state="sunny", attributes={})
    hass.services.has_service.return_value = True

    async def _executor(fn, *args):  # noqa: ANN001
        return fn(*args)

    hass.async_add_executor_job = _executor

    async def _call(domain, service, data, **kwargs):  # noqa: ANN001
        assert (domain, service) == ("weather", "get_forecasts")
        assert kwargs["return_response"] is True
        if raises is not None:
            raise raises
        return response

    hass.services.async_call = AsyncMock(side_effect=_call)
    return MeteoSwissRadarNowcastCoordinator(
        hass, MagicMock(), 46.95, 7.44, weather_entity_id=entity_id
    )


def _forecast_response(entity_id: str, forecast: list) -> dict:
    return {entity_id: {"forecast": forecast}}


def test_forecast_hours_are_parsed_from_the_service_response() -> None:
    entity = "weather.home"
    coordinator = _forecast_coordinator(
        entity,
        _forecast_response(
            entity,
            [
                {
                    "datetime": "2026-10-01T15:00:00+00:00",
                    "precipitation": 0.3,
                    "precipitation_probability": 59,
                }
            ],
        ),
    )

    hours = _run(coordinator._async_forecast_hours())

    assert len(hours) == 1
    assert hours[0].precipitation_mm == 0.3
    assert hours[0].probability_percent == 59
    assert coordinator.forecast_available is True


def _rain_start(unit: str | None, amount: float):
    """First rainy hour found for one forecast entry in the given unit."""
    from custom_components.meteoswiss_radar.nowcast_core import next_rain_from_forecast

    entity = "weather.home"
    coordinator = _forecast_coordinator(
        entity,
        _forecast_response(
            entity,
            [
                {
                    "datetime": "2099-10-01T15:00:00+00:00",
                    "precipitation": amount,
                    "precipitation_probability": 80,
                }
            ],
        ),
    )
    attributes = {} if unit is None else {"precipitation_unit": unit}
    coordinator.hass.states.get.return_value = SimpleNamespace(
        state="sunny", attributes=attributes
    )
    hours = _run(coordinator._async_forecast_hours())
    return next_rain_from_forecast(hours, datetime(2099, 1, 1, tzinfo=UTC))


def test_forecast_in_inches_is_converted_to_millimetres() -> None:
    assert _rain_start("in", 0.05) is not None  # 1.27 mm
    assert _rain_start("mm", 0.05) is None
    assert _rain_start("cm", 0.05) is not None  # 0.5 mm


def test_forecast_without_a_unit_is_read_as_millimetres() -> None:
    assert _rain_start(None, 0.05) is None
    assert _rain_start(None, 0.3) is not None
    assert _rain_start("furlongs", 0.05) is None


def test_no_weather_entity_means_no_forecast() -> None:
    """Not configured is not the same as "no rain" -- it must stay unknown."""
    coordinator = _forecast_coordinator(None)

    assert _run(coordinator._async_forecast_hours()) is None
    assert coordinator.forecast_available is None
    coordinator.hass.services.async_call.assert_not_awaited()


@pytest.mark.parametrize(
    ("service_available", "weather_state"),
    [
        (False, SimpleNamespace(state="sunny", attributes={})),
        (True, None),
        (True, SimpleNamespace(state="unavailable", attributes={})),
        (True, SimpleNamespace(state="sunny", attributes={"restored": True})),
    ],
    ids=["service_not_ready", "missing", "unavailable", "restored"],
)
def test_unready_weather_skips_service_and_recovers_on_next_refresh(
    service_available, weather_state,
) -> None:
    """Skip known invalid targets without treating absent forecasts as no rain."""
    entity = "weather.home"
    coordinator = _forecast_coordinator(
        entity,
        _forecast_response(
            entity,
            [{
                "datetime": "2026-10-01T15:00:00+00:00",
                "precipitation": 0.3,
                "precipitation_probability": 59,
            }],
        ),
    )
    coordinator.hass.services.has_service.return_value = service_available
    coordinator.hass.states.get.return_value = weather_state
    coordinator.forecast_available = True

    assert _run(coordinator._async_forecast_hours()) is None
    assert coordinator.forecast_available is False
    coordinator.hass.services.async_call.assert_not_awaited()
    coordinator.hass.states.get.assert_called_once_with(entity)
    coordinator.hass.services.has_service.assert_called_once_with(
        "weather", "get_forecasts"
    )

    coordinator.hass.services.has_service.return_value = True
    coordinator.hass.states.get.return_value = SimpleNamespace(
        state="rainy", attributes={}
    )
    hours = _run(coordinator._async_forecast_hours())

    assert len(hours) == 1
    assert hours[0].precipitation_mm == 0.3
    assert coordinator.forecast_available is True
    coordinator.hass.services.async_call.assert_awaited_once()


def test_unknown_condition_does_not_block_a_valid_forecast() -> None:
    """Weather availability is independent of the current condition value."""
    entity = "weather.home"
    coordinator = _forecast_coordinator(
        entity,
        _forecast_response(
            entity,
            [{
                "datetime": "2026-10-01T15:00:00+00:00",
                "precipitation": 0.3,
                "precipitation_probability": 59,
            }],
        ),
    )
    coordinator.hass.states.get.return_value = SimpleNamespace(
        state="unknown", attributes={"restored": False}
    )

    hours = _run(coordinator._async_forecast_hours())

    assert len(hours) == 1
    assert hours[0].precipitation_mm == 0.3
    assert coordinator.forecast_available is True
    coordinator.hass.services.async_call.assert_awaited_once()


def test_a_failing_weather_entity_does_not_break_the_radar_update() -> None:
    """A weather integration that is slow to start must not fail our update."""
    coordinator = _forecast_coordinator(
        "weather.home", raises=RuntimeError("entity not found")
    )

    assert _run(coordinator._async_forecast_hours()) is None
    assert coordinator.forecast_available is False


def test_an_empty_forecast_reads_as_unavailable() -> None:
    entity = "weather.home"
    coordinator = _forecast_coordinator(entity, _forecast_response(entity, []))

    assert _run(coordinator._async_forecast_hours()) is None
    assert coordinator.forecast_available is False


def test_unusable_forecast_entries_are_dropped() -> None:
    """Daily-only forecasts and partial entries must not pass the thresholds."""
    entity = "weather.home"
    coordinator = _forecast_coordinator(
        entity,
        _forecast_response(
            entity,
            [
                "not a dict",
                {"precipitation": 1.0},  # no datetime
                {"datetime": "nonsense", "precipitation": 1.0},
                {
                    "datetime": "2026-10-01T15:00:00+00:00",
                    "precipitation": True,  # a bool is not a measurement
                    "precipitation_probability": 90,
                },
            ],
        ),
    )

    hours = _run(coordinator._async_forecast_hours())

    assert len(hours) == 1
    assert hours[0].precipitation_mm is None


def test_a_naive_forecast_datetime_is_read_as_utc() -> None:
    """Comparing a naive datetime against an aware `now` would raise."""
    entity = "weather.home"
    coordinator = _forecast_coordinator(
        entity,
        _forecast_response(
            entity,
            [{
                "datetime": "2026-10-01T15:00:00",
                "precipitation": 0.5,
                "precipitation_probability": 70,
            }],
        ),
    )

    hours = _run(coordinator._async_forecast_hours())

    assert hours[0].start.tzinfo is not None


@pytest.mark.parametrize(
    "threshold,measurement_kind,wet_minutes,status,protection,next_source",
    [
        (None, "weak", (10, 20, 30), RainStatus.DRY, False, None),
        (1.0, "weak", (10, 20, 30), RainStatus.DRY, False, None),
        (0.5, "weak", (10, 20, 30), RainStatus.DRY, False, None),
        (0.0, "weak", (10, 20, 30), RainStatus.ACTIVE, True, "radar"),
        (0.0, "dry", (20, 30), RainStatus.APPROACHING, True, "radar"),
        (0.0, "dry", (60,), RainStatus.DRY, False, "radar"),
        (0.0, "dry", (), RainStatus.DRY, False, None),
        (0.0, "unknown", (), RainStatus.UNKNOWN, None, None),
        (0.0, "outside", (), RainStatus.UNKNOWN, None, None),
    ],
)
def test_coordinator_threshold_controls_measurement_and_forecast(
    threshold, measurement_kind, wet_minutes, status, protection, next_source,
) -> None:
    """Exercise the real fixture through the full coordinator, including pass 2.

    Timings and dry variants are synthetic; geometry and colours come from the
    committed real frame/animation fixtures. A threshold of zero must also
    reach the extra frames used only for the next-rain display.
    """
    now = datetime.now(UTC)
    manifest = _fixture_animation()
    measurement_meta = {
        "data_type": "measurement",
        "timestamp": (now - timedelta(minutes=5)).timestamp(),
        "radar_url": "/measurement.json",
    }
    manifest["map_images"] = [{"pictures": [measurement_meta, *[
        {
            "data_type": "forecast",
            "timestamp": (now + timedelta(minutes=minutes)).timestamp(),
            "radar_url": f"/forecast-{minutes}.json",
        }
        for minutes in range(10, 121, 10)
    ]]}]
    frame_path = pathlib.Path(__file__).parent / "fixtures" / "frame.json"
    frame = json.loads(frame_path.read_text(encoding="utf-8"))
    dry = {**frame, "areas": []}
    unknown = {**frame, "areas": [{**frame["areas"][0], "color": "010101"}]}
    outside = {**frame, "coords": {"x_min": 0, "x_max": 1, "y_min": 0, "y_max": 1}}
    measurements = {"weak": frame, "dry": dry, "unknown": unknown, "outside": outside}

    class _Proxy:
        async def async_get_json(self, tail: str) -> dict:
            if tail == "product/output/versions.json":
                return {"precipitation/animation": "test"}
            if tail.endswith("/animation.json"):
                return manifest
            if tail == "measurement.json":
                return measurements[measurement_kind]
            minutes = int(tail.removeprefix("forecast-").removesuffix(".json"))
            return frame if minutes in wet_minutes else dry

    hass = MagicMock()

    async def _executor(fn, *args):
        return fn(*args)

    hass.async_add_executor_job = _executor
    kwargs = {} if threshold is None else {"rain_threshold_mm_h": threshold}
    coordinator = MeteoSwissRadarNowcastCoordinator(hass, _Proxy(), 0.0, 0.0, **kwargs)
    coordinator._x_km, coordinator._y_km = 610.3328, 160.6157
    result = _run(coordinator._async_update_data())
    assert result.status is status
    assert result.protection_active is protection
    assert result.next_rain_source == next_source
    expected_failures = 1 if measurement_kind in ("unknown", "outside") else 0
    assert coordinator.frame_failures == expected_failures
    if status in (RainStatus.ACTIVE, RainStatus.APPROACHING):
        assert result.event_end == now + timedelta(minutes=40)


# ---------------------------------------------------------------------------
# Tests: tracked locations (#273, ADR-0013)
# ---------------------------------------------------------------------------

from custom_components.meteoswiss_radar import nowcast as _nowcast_module  # noqa: E402
from custom_components.meteoswiss_radar.nowcast import (  # noqa: E402
    LOCATION_MAX_AGE,
    resolve_tracked_position,
)

_NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
# Synthetic positions; only the zone/GPS distinction matters to these tests.
_ZONE_HOME = SimpleNamespace(
    state="0", attributes={"latitude": 46.95, "longitude": 7.44},
    last_reported=_NOW - timedelta(days=30),
)
_ZONE_WORK = SimpleNamespace(
    state="0", attributes={"latitude": 47.37, "longitude": 8.54},
    last_reported=_NOW - timedelta(days=30),
)


class _States:
    """The state machine surface the helper uses: `.get(entity_id)`."""

    def __init__(self, states: dict | None = None) -> None:
        self.states = dict(states or {})

    def get(self, entity_id: str) -> object:
        return self.states.get(entity_id)


def _tracker(
    state: str = "not_home",
    *,
    age: timedelta = timedelta(minutes=5),
    **attributes: object,
) -> SimpleNamespace:
    return SimpleNamespace(
        state=state, attributes=attributes, last_reported=_NOW - age
    )


def _gps(age: timedelta = timedelta(minutes=5), **extra: object) -> SimpleNamespace:
    return _tracker(
        age=age,
        latitude=46.5,
        longitude=7.5,
        gps_accuracy=20,
        source_type="gps",
        **extra,
    )


def test_gps_tracker_with_fresh_coordinates_is_used() -> None:
    states = _States({"device_tracker.phone": _gps(age=timedelta(minutes=12))})
    position = resolve_tracked_position(states, "device_tracker.phone", _NOW)
    assert position is not None
    assert (position.latitude, position.longitude) == (46.5, 7.5)
    assert position.source == "gps"
    assert position.age == timedelta(minutes=12)


def test_inaccurate_gps_gives_no_position() -> None:
    phone = _gps()
    phone.attributes["gps_accuracy"] = 1001
    states = _States({"device_tracker.phone": phone, "zone.home": _ZONE_HOME})
    assert resolve_tracked_position(states, "device_tracker.phone", _NOW) is None


def test_gps_accuracy_at_the_limit_is_accepted() -> None:
    phone = _gps()
    phone.attributes["gps_accuracy"] = 1000
    states = _States({"device_tracker.phone": phone})
    assert resolve_tracked_position(states, "device_tracker.phone", _NOW) is not None


def test_stale_gps_gives_no_position() -> None:
    states = _States({
        "device_tracker.phone": _gps(age=LOCATION_MAX_AGE + timedelta(minutes=1)),
        "zone.home": _ZONE_HOME,
    })
    assert resolve_tracked_position(states, "device_tracker.phone", _NOW) is None


def test_non_gps_coordinates_have_no_age_limit() -> None:
    tracker = _tracker(
        age=timedelta(days=1), latitude=46.5, longitude=7.5, source_type="router"
    )
    states = _States({"device_tracker.box": tracker})
    position = resolve_tracked_position(states, "device_tracker.box", _NOW)
    assert position is not None
    assert position.age == timedelta(days=1)


def test_person_follows_its_gps_source_tracker_age() -> None:
    def person() -> SimpleNamespace:
        # The person's own state is fresh; only the source tracker is aged.
        return _tracker(
            age=timedelta(0), latitude=46.5, longitude=7.5, gps_accuracy=20,
            source="device_tracker.phone",
        )

    stale = _States({
        "person.alice": person(),
        "device_tracker.phone": _gps(age=timedelta(hours=4)),
    })
    fresh = _States({
        "person.alice": person(),
        "device_tracker.phone": _gps(age=timedelta(hours=1)),
    })
    assert resolve_tracked_position(stale, "person.alice", _NOW) is None
    position = resolve_tracked_position(fresh, "person.alice", _NOW)
    assert position is not None
    assert position.source == "gps"
    assert position.age == timedelta(hours=1)


def test_person_home_through_router_uses_zone_centre_without_age_limit() -> None:
    states = _States({
        "person.bob": _tracker(
            "home", age=timedelta(days=2), source="device_tracker.router",
            in_zones=["zone.home"],
        ),
        "device_tracker.router": _tracker(
            "home", age=timedelta(days=2), source_type="router"
        ),
        "zone.home": _ZONE_HOME,
    })
    position = resolve_tracked_position(states, "person.bob", _NOW)
    assert position is not None
    assert (position.latitude, position.longitude) == (46.95, 7.44)
    assert position.source == "zone"
    assert position.age is None


def test_first_zone_with_coordinates_wins() -> None:
    states = _States({
        "person.bob": _tracker(
            "Work", in_zones=["zone.gone", "zone.work", "zone.home"]
        ),
        "zone.work": _ZONE_WORK,
        "zone.home": _ZONE_HOME,
    })
    position = resolve_tracked_position(states, "person.bob", _NOW)
    assert position is not None
    assert (position.latitude, position.longitude) == (47.37, 8.54)


def test_home_without_in_zones_uses_zone_home() -> None:
    """HA 2024.7 has no `in_zones`; "home" is then the one usable zone."""
    states = _States({
        "device_tracker.router": _tracker("home", age=timedelta(days=3)),
        "zone.home": _ZONE_HOME,
    })
    position = resolve_tracked_position(states, "device_tracker.router", _NOW)
    assert position is not None
    assert position.source == "zone"
    assert (position.latitude, position.longitude) == (46.95, 7.44)


def test_empty_in_zones_at_home_gives_no_position() -> None:
    states = _States({
        "device_tracker.router": _tracker("home", in_zones=[]),
        "zone.home": _ZONE_HOME,
    })
    assert resolve_tracked_position(states, "device_tracker.router", _NOW) is None


def test_not_home_without_coordinates_gives_no_position() -> None:
    states = _States({
        "device_tracker.router": _tracker("not_home"),
        "zone.home": _ZONE_HOME,
    })
    assert resolve_tracked_position(states, "device_tracker.router", _NOW) is None


def test_missing_entity_gives_no_position() -> None:
    states = _States({"zone.home": _ZONE_HOME})
    assert resolve_tracked_position(states, "device_tracker.phone", _NOW) is None


@pytest.mark.parametrize("state", ["unavailable", "unknown"])
def test_unusable_entity_state_gives_no_position(state: str) -> None:
    phone = _gps(in_zones=["zone.home"])
    phone.state = state
    states = _States({"device_tracker.phone": phone, "zone.home": _ZONE_HOME})
    assert resolve_tracked_position(states, "device_tracker.phone", _NOW) is None


@pytest.mark.parametrize(
    "latitude, longitude",
    [("46.5", "7.5"), (None, 7.5), (float("nan"), 7.5), (True, 7.5),
     (46.5, float("inf")), (91.0, 7.5)],
)
def test_non_numeric_coordinates_are_not_a_position(latitude, longitude) -> None:
    states = _States({
        "device_tracker.phone": _tracker(
            latitude=latitude, longitude=longitude, source_type="gps"
        )
    })
    assert resolve_tracked_position(states, "device_tracker.phone", _NOW) is None


def _grid(latitude: float, longitude: float) -> tuple[float, float]:
    """Synthetic map: (46.0, 7.0) is the fixture's wet point, 0.01 deg = 1 km."""
    return 610.3328 + (longitude - 7.0) * 100, 160.6157 + (latitude - 46.0) * 100


_OUTSIDE = {"x_min": 0, "x_max": 1, "y_min": 0, "y_max": 1}


def _tracked_setup(states: _States, frame_for=None):  # noqa: ANN001
    """A tracked coordinator over the real frame fixture at a synthetic place.

    Timings are synthetic; geometry and colours come from the committed real
    frame/animation fixtures, as in the threshold test above.
    """
    now = datetime.now(UTC)
    manifest = _fixture_animation()
    manifest["map_images"] = [{"pictures": [
        {
            "data_type": "measurement",
            "timestamp": (now - timedelta(minutes=5)).timestamp(),
            "radar_url": "/measurement.json",
        },
        *[
            {
                "data_type": "forecast",
                "timestamp": (now + timedelta(minutes=m)).timestamp(),
                "radar_url": f"/forecast-{m}.json",
            }
            for m in range(10, 121, 10)
        ],
    ]}]
    frame_path = pathlib.Path(__file__).parent / "fixtures" / "frame.json"
    frame = json.loads(frame_path.read_text(encoding="utf-8"))

    async def _get(tail: str) -> dict:
        if tail == "product/output/versions.json":
            return {"precipitation/animation": "test"}
        if tail.endswith("/animation.json"):
            return manifest
        return frame_for(frame) if frame_for else frame

    proxy = MagicMock()
    proxy.async_get_json = AsyncMock(side_effect=_get)
    hass = MagicMock()
    # A home location that must never be used for a tracked entity.
    hass.config.latitude, hass.config.longitude = 46.0, 7.0

    async def _executor(fn, *args):  # noqa: ANN001
        return fn(*args)

    hass.async_add_executor_job = _executor
    hass.states = states
    hass.services.has_service.return_value = True
    hass.services.async_call = AsyncMock()
    coordinator = MeteoSwissRadarNowcastCoordinator(
        hass, proxy, rain_threshold_mm_h=0.0,
        location_entity_id="device_tracker.phone",
    )
    return coordinator, proxy, hass


def _phone_at(latitude: float, longitude: float) -> _States:
    phone = SimpleNamespace(
        state="not_home",
        attributes={
            "latitude": latitude, "longitude": longitude,
            "gps_accuracy": 10, "source_type": "gps",
        },
        last_reported=datetime.now(UTC) - timedelta(minutes=7, seconds=5),
    )
    return _States({"device_tracker.phone": phone})


def test_tracked_coordinator_evaluates_at_the_resolved_position() -> None:
    coordinator, _, hass = _tracked_setup(_phone_at(46.0, 7.0))
    with patch.object(_nowcast_module, "wgs84_to_grid_km", _grid):
        result = _run(coordinator._async_update_data())
    assert result.status is RainStatus.ACTIVE
    assert (coordinator._x_km, coordinator._y_km) == _grid(46.0, 7.0)
    assert coordinator.location_in_radar_coverage is True
    assert coordinator.location_source == "gps"
    assert coordinator.location_age_minutes == 7


def test_tracked_coordinator_never_reads_the_weather_forecast() -> None:
    coordinator, _, hass = _tracked_setup(_phone_at(46.0, 7.0))
    with patch.object(_nowcast_module, "wgs84_to_grid_km", _grid):
        _run(coordinator._async_update_data())
    hass.services.async_call.assert_not_called()
    assert coordinator.forecast_available is None


def test_tracked_coordinator_without_position_reads_no_data() -> None:
    """No position: no_data, no frames fetched, and never the home location."""
    coordinator, proxy, _ = _tracked_setup(_States())
    coordinator.data = RainNowcast(
        status=RainStatus.ACTIVE, protection_active=True, currently_wet=True,
        event_start=None, event_end=None, event_end_open=True,
        lead_time_minutes=None, forecast_horizon_end=None, measurement_time=None,
        dry_window_minutes=30, warning_lead_minutes=30,
    )
    result = _run(coordinator._async_update_data())
    assert result.status is RainStatus.UNKNOWN
    assert result.status.value == "no_data"
    assert result.lead_time_minutes is None
    assert result.protection_active is None
    assert coordinator.location_source == "none"
    assert coordinator.location_age_minutes is None
    assert coordinator._x_km is None and coordinator._y_km is None
    proxy.async_get_json.assert_not_called()


def test_tracked_coordinator_outside_coverage_reads_no_data() -> None:
    coordinator, _, _ = _tracked_setup(
        _phone_at(46.0, 7.0), frame_for=lambda f: {**f, "coords": _OUTSIDE}
    )
    with patch.object(_nowcast_module, "wgs84_to_grid_km", _grid):
        result = _run(coordinator._async_update_data())
    assert result.status is RainStatus.UNKNOWN
    assert result.status.value == "no_data"
    assert result.lead_time_minutes is None
    assert coordinator.location_in_radar_coverage is False


def test_outside_coverage_does_not_carry_an_active_event() -> None:
    """An ACTIVE event from inside coverage must not survive outside it."""
    outside = {"on": False}

    def _frames(frame: dict) -> dict:
        return {**frame, "coords": _OUTSIDE} if outside["on"] else frame

    coordinator, _, _ = _tracked_setup(_phone_at(46.0, 7.0), frame_for=_frames)
    with patch.object(_nowcast_module, "wgs84_to_grid_km", _grid):
        coordinator.data = _run(coordinator._async_update_data())
        assert coordinator.data.status is RainStatus.ACTIVE
        outside["on"] = True
        second = _run(coordinator._async_update_data())
    assert second.status is RainStatus.UNKNOWN
    assert second.status.value == "no_data"


@pytest.mark.parametrize(
    "longitude, keeps_previous", [(7.019, True), (7.02, False), (7.5, False)]
)
def test_a_jump_of_two_km_resets_previous(longitude, keeps_previous) -> None:
    states = _phone_at(46.0, 7.0)
    coordinator, _, _ = _tracked_setup(states)
    seen: list = []
    real = _nowcast_module.evaluate_nowcast

    def _spy(**kwargs):  # noqa: ANN003
        seen.append(kwargs["previous"])
        return real(**kwargs)

    with (
        patch.object(_nowcast_module, "wgs84_to_grid_km", _grid),
        patch.object(_nowcast_module, "evaluate_nowcast", _spy),
    ):
        coordinator.data = _run(coordinator._async_update_data())
        assert seen and all(previous is None for previous in seen)
        seen.clear()
        states.states["device_tracker.phone"].attributes["longitude"] = longitude
        _run(coordinator._async_update_data())
    expected = coordinator.data if keeps_previous else None
    assert seen and all(previous is expected for previous in seen)


def test_lost_position_resets_previous_when_found_again() -> None:
    states = _phone_at(46.0, 7.0)
    coordinator, _, _ = _tracked_setup(states)
    with patch.object(_nowcast_module, "wgs84_to_grid_km", _grid):
        coordinator.data = _run(coordinator._async_update_data())
        phone = states.states.pop("device_tracker.phone")
        coordinator.data = _run(coordinator._async_update_data())
        assert coordinator.data.status is RainStatus.UNKNOWN
        states.states["device_tracker.phone"] = phone
        coordinator._resolve_tracked_point(datetime.now(UTC))
        assert coordinator._previous_for_point() is None


def test_home_coordinator_keeps_its_fixed_point_and_previous() -> None:
    coordinator = _coordinator()
    assert coordinator.location_entity_id is None
    assert coordinator._x_km is not None
    coordinator.data = object()
    assert coordinator._previous_for_point() is coordinator.data


# ---------------------------------------------------------------------------
# Tests: setup of tracked coordinators (#273)
# ---------------------------------------------------------------------------

import custom_components.meteoswiss_radar as _integration  # noqa: E402


def _setup_with(options: dict, *, home_in_coverage: bool):
    """Run _async_setup_nowcast with recording coordinators."""
    created: list = []

    def _factory(*args, **kwargs):  # noqa: ANN002, ANN003
        coordinator = MagicMock()
        coordinator.kwargs = kwargs
        coordinator.async_refresh = AsyncMock()
        coordinator.location_in_radar_coverage = (
            home_in_coverage if "location_entity_id" not in kwargs else True
        )
        created.append(coordinator)
        return coordinator

    hass = MagicMock()
    hass.data = {}
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    entry = MagicMock()
    entry.entry_id = "eid"
    entry.options = options
    with patch.object(_nowcast_module, "MeteoSwissRadarNowcastCoordinator", _factory):
        _run(_integration._async_setup_nowcast(
            hass, entry, MagicMock(), latitude=46.95, longitude=7.44,
        ))
    return hass, created


def test_empty_option_leaves_setup_unchanged() -> None:
    hass, created = _setup_with({"nowcast_enabled": True}, home_in_coverage=True)
    assert len(created) == 1
    assert hass.data[_integration.DATA_NOWCAST]["eid"] == {
        "nowcast_coordinator": created[0]
    }
    hass.config_entries.async_forward_entry_setups.assert_awaited_once()


def test_home_outside_coverage_without_people_still_skips_everything() -> None:
    hass, created = _setup_with({"nowcast_enabled": True}, home_in_coverage=False)
    assert len(created) == 1
    assert _integration.DATA_NOWCAST not in hass.data
    hass.config_entries.async_forward_entry_setups.assert_not_called()


def test_people_are_set_up_when_home_is_outside_coverage() -> None:
    options = {
        "nowcast_enabled": True,
        "weather_entity_id": "weather.home",
        "tracked_location_entities": ["person.alice", "device_tracker.phone"],
    }
    hass, _ = _setup_with(options, home_in_coverage=False)
    entry_data = hass.data[_integration.DATA_NOWCAST]["eid"]
    assert "nowcast_coordinator" not in entry_data
    tracked = entry_data["tracked_coordinators"]
    assert list(tracked) == ["person.alice", "device_tracker.phone"]
    for entity_id, coordinator in tracked.items():
        assert coordinator.kwargs["location_entity_id"] == entity_id
        # Radar only: the weather entity forecasts home (ADR-0010).
        assert coordinator.kwargs["weather_entity_id"] is None
        assert coordinator.kwargs["protection_min_hold_minutes"] == 0
        assert "latitude" not in coordinator.kwargs
        coordinator.async_refresh.assert_awaited_once()
    hass.config_entries.async_forward_entry_setups.assert_awaited_once()


def test_people_sit_next_to_home_when_home_is_covered() -> None:
    options = {"nowcast_enabled": True, "tracked_location_entities": ["person.alice"]}
    hass, created = _setup_with(options, home_in_coverage=True)
    entry_data = hass.data[_integration.DATA_NOWCAST]["eid"]
    assert entry_data["nowcast_coordinator"] is created[0]
    assert list(entry_data["tracked_coordinators"]) == ["person.alice"]


@pytest.mark.parametrize(
    "stored, expected",
    [
        (None, []),
        ([], []),
        ("person.alice", ["person.alice"]),
        (["person.alice", " person.alice ", "device_tracker.p"],
         ["person.alice", "device_tracker.p"]),
        (["weather.home", 42, None, "zone.home"], []),
        ({"person.alice": True}, []),
    ],
)
def test_tracked_entities_option_reader(stored, expected) -> None:
    entry = MagicMock()
    entry.options = {} if stored is None else {"tracked_location_entities": stored}
    assert _integration.tracked_location_entities(entry) == expected


# ---------------------------------------------------------------------------
# Tests: a changed home location reloads the entry (#299)
# ---------------------------------------------------------------------------

def _watch(latitude: float = 46.95, longitude: float = 7.44):
    hass = MagicMock()
    hass.config.latitude = latitude
    hass.config.longitude = longitude
    hass.config_entries.async_reload = AsyncMock()
    unsub = MagicMock()
    hass.bus.async_listen.return_value = unsub
    entry = MagicMock()
    entry.entry_id = "eid"
    _integration._watch_home_location(hass, entry)
    event_type, handler = hass.bus.async_listen.call_args.args
    return hass, entry, unsub, event_type, handler


def test_changed_home_location_reloads_the_entry_once() -> None:
    hass, _, _, event_type, handler = _watch()
    assert event_type == "core_config_updated"
    hass.config.latitude = 47.37
    _run(handler(SimpleNamespace(data={"latitude": 47.37})))
    hass.config_entries.async_reload.assert_awaited_once_with("eid")


def test_another_core_setting_does_not_reload() -> None:
    hass, _, _, _, handler = _watch()
    _run(handler(SimpleNamespace(data={"time_zone": "Europe/Zurich"})))
    hass.config_entries.async_reload.assert_not_awaited()


def test_location_listener_is_dropped_on_unload() -> None:
    _, entry, unsub, _, _ = _watch()
    entry.async_on_unload.assert_called_once_with(unsub)
