"""Unit tests for MeteoSwissRadarProxyView hardening and caching (issues #10, #11, #17).

These tests run with stdlib + pytest only (no aiohttp, no HA installed):
sys.modules is patched before importing the component so all HA/aiohttp
imports resolve to lightweight stubs.
"""

from __future__ import annotations

import asyncio
import pathlib
import sys
from contextlib import asynccontextmanager
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


# ---------------------------------------------------------------------------
# Minimal stubs — built once at collection time, registered into sys.modules.
# ---------------------------------------------------------------------------

class _ClientError(Exception):
    """Stand-in for aiohttp.ClientError."""


class _FakeResponse:
    """Stand-in for aiohttp.web.Response."""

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

    def __repr__(self) -> str:
        return (
            f"_FakeResponse(status={self.status}, "
            f"Content-Encoding={self._explicit_headers.get('Content-Encoding')!r})"
        )


class _FakeFileResponse:
    """Stand-in for aiohttp.web.FileResponse."""

    def __init__(self, path, *, headers: dict | None = None, **_kw) -> None:  # noqa: ANN001
        self.path = path
        self.status = 200
        self._explicit_headers = headers or {}
        self.compression_enabled = False

    def enable_compression(self) -> None:
        self.compression_enabled = True

    def __repr__(self) -> str:
        return f"_FakeFileResponse(path={self.path!r})"


class _FakeWeb:
    Response = _FakeResponse
    FileResponse = _FakeFileResponse


def _make_stubs() -> dict[str, ModuleType]:
    aiohttp = ModuleType("aiohttp")
    aiohttp.ClientError = _ClientError  # type: ignore[attr-defined]
    aiohttp.ClientTimeout = MagicMock(return_value=object())  # type: ignore[attr-defined]
    aiohttp.web = _FakeWeb  # type: ignore[attr-defined]

    ha = ModuleType("homeassistant")
    ha_comp = ModuleType("homeassistant.components")
    ha_frontend = ModuleType("homeassistant.components.frontend")
    ha_frontend.add_extra_js_url = lambda *a, **kw: None  # type: ignore[attr-defined]
    ha_frontend.remove_extra_js_url = lambda *a, **kw: None  # type: ignore[attr-defined]
    ha_http = ModuleType("homeassistant.components.http")

    class _HAView:
        pass

    ha_http.HomeAssistantView = _HAView  # type: ignore[attr-defined]
    ha_http.StaticPathConfig = MagicMock()  # type: ignore[attr-defined]
    ha_cfg = ModuleType("homeassistant.config_entries")
    ha_cfg.ConfigEntry = object  # type: ignore[attr-defined]

    class _ConfigFlow:
        def __init_subclass__(cls, domain: str | None = None, **kwargs: object) -> None:
            super().__init_subclass__(**kwargs)

    ha_cfg.ConfigFlow = _ConfigFlow  # type: ignore[attr-defined]
    ha_cfg.ConfigFlowResult = dict  # type: ignore[attr-defined]

    class _OptionsFlow:
        """Stand-in for OptionsFlow; HA supplies hass/config_entry for real."""

    ha_cfg.OptionsFlow = _OptionsFlow  # type: ignore[attr-defined]
    ha_core = ModuleType("homeassistant.core")
    ha_core.HomeAssistant = object  # type: ignore[attr-defined]
    # Identity stand-in for homeassistant.core.callback.  The entity modules
    # (sensor.py) import it, so this stub must carry it even when test_proxy
    # wins the sys.modules.setdefault race over the entity test files.
    ha_core.callback = lambda func: func  # type: ignore[attr-defined]
    ha_helpers = ModuleType("homeassistant.helpers")
    ha_client = ModuleType("homeassistant.helpers.aiohttp_client")
    ha_client.async_get_clientsession = MagicMock()  # type: ignore[attr-defined]

    # Entity registry stub for the nowcast opt-in migration (#197). `entries`
    # is what a test sets to say "this entry already owns these entities".
    # voluptuous ships with Home Assistant, not with the stdlib-only test env.
    # The options flow only builds a schema, so a pass-through is enough.
    vol = ModuleType("voluptuous")

    class _Marker:
        def __init__(
            self, key: str, default: object = None, description: object = None
        ) -> None:
            self.key = key
            self.default = default
            self.description = description

        def __hash__(self) -> int:
            return hash(self.key)

        def __eq__(self, other: object) -> bool:
            return self.key == getattr(other, "key", other)

    vol.Schema = lambda schema, **kwargs: schema  # type: ignore[attr-defined]
    # Validators are pass-throughs: the flow only builds a schema here, it never
    # runs it -- Home Assistant validates the submitted input on its side.
    vol.All = lambda *validators: validators  # type: ignore[attr-defined]
    vol.Coerce = lambda typ: typ  # type: ignore[attr-defined]
    vol.Range = lambda **kwargs: kwargs  # type: ignore[attr-defined]
    vol.Required = _Marker  # type: ignore[attr-defined]
    vol.Optional = _Marker  # type: ignore[attr-defined]

    # Selector stubs: the options flow only builds the schema here, so the
    # selector needs to be constructible, not functional.
    ha_sel = ModuleType("homeassistant.helpers.selector")

    class _EntitySelectorConfig(dict):
        def __init__(self, **kwargs: object) -> None:
            super().__init__(**kwargs)

    class _EntitySelector:
        def __init__(self, config: object = None) -> None:
            self.config = config

    ha_sel.EntitySelector = _EntitySelector  # type: ignore[attr-defined]
    ha_sel.EntitySelectorConfig = _EntitySelectorConfig  # type: ignore[attr-defined]
    ha_sel.NumberSelector = _EntitySelector  # type: ignore[attr-defined]
    ha_sel.NumberSelectorConfig = _EntitySelectorConfig  # type: ignore[attr-defined]
    ha_sel.NumberSelectorMode = SimpleNamespace(BOX="box", SLIDER="slider")  # type: ignore[attr-defined]
    ha_sel.SelectSelector = _EntitySelector  # type: ignore[attr-defined]
    ha_sel.SelectSelectorConfig = _EntitySelectorConfig  # type: ignore[attr-defined]
    ha_sel.SelectSelectorMode = SimpleNamespace(LIST="list")  # type: ignore[attr-defined]

    # `section` wraps a nested schema; the stub keeps it inspectable.
    ha_flow = ModuleType("homeassistant.data_entry_flow")

    class _Section:
        def __init__(self, schema: object, options: object = None) -> None:
            self.schema = schema
            self.options = options

    ha_flow.section = _Section  # type: ignore[attr-defined]

    ha_er = ModuleType("homeassistant.helpers.entity_registry")
    ha_er.entries = []  # type: ignore[attr-defined]
    ha_er.async_get = lambda hass: ha_er  # type: ignore[attr-defined]
    ha_er.async_entries_for_config_entry = (  # type: ignore[attr-defined]
        lambda registry, entry_id: list(registry.entries)
    )

    return {
        "aiohttp": aiohttp,
        "homeassistant": ha,
        "homeassistant.components": ha_comp,
        "homeassistant.components.frontend": ha_frontend,
        "homeassistant.components.http": ha_http,
        "homeassistant.config_entries": ha_cfg,
        "homeassistant.core": ha_core,
        "homeassistant.data_entry_flow": ha_flow,
        "homeassistant.helpers": ha_helpers,
        "homeassistant.helpers.aiohttp_client": ha_client,
        "homeassistant.helpers.entity_registry": ha_er,
        "homeassistant.helpers.selector": ha_sel,
        "voluptuous": vol,
    }


_STUBS = _make_stubs()
for _name, _mod in _STUBS.items():
    sys.modules.setdefault(_name, _mod)

# Another test module collected earlier (e.g. test_nowcast) may have won the
# setdefault race and registered its own equivalent stubs — those are the
# classes the imported integration is actually bound to. Rebind our local
# references to the registered stubs so identity checks in the tests below
# (`isinstance(resp, _FakeFileResponse)`, `except aiohttp.ClientError`) match
# the objects the integration constructs and raises.
_ClientError = sys.modules["aiohttp"].ClientError
_FakeWeb = sys.modules["aiohttp"].web
_FakeResponse = _FakeWeb.Response
_FakeFileResponse = _FakeWeb.FileResponse

# The winning stub may predate attributes only this module needs (config_flow
# imports OptionsFlow and callback). Fill those in on whatever module won rather
# than copying the whole stub set into every test file -- that duplication is
# what makes this scaffolding brittle in the first place (#207).
for _mod_name, _attrs in (
    ("homeassistant.config_entries", ("OptionsFlow",)),
    ("homeassistant.core", ("callback",)),
    (
        "homeassistant.helpers.selector",
        (
            "NumberSelector", "NumberSelectorConfig", "NumberSelectorMode",
            "SelectSelector", "SelectSelectorConfig", "SelectSelectorMode",
        ),
    ),
):
    _registered = sys.modules[_mod_name]
    for _attr in _attrs:
        if not hasattr(_registered, _attr):
            setattr(_registered, _attr, getattr(_STUBS[_mod_name], _attr))

# Import after stubs are in place.
from custom_components.meteoswiss_radar import (  # noqa: E402
    MeteoSwissRadarCardView,
    MeteoSwissRadarProxyView,
    MeteoSwissRadarVendorView,
    _LRU_MAX_BYTES,
    _MAX_BODY_BYTES,
    _UPSTREAM_TIMEOUT,
    _VERSIONS_TTL,
    async_setup_entry,
    async_unload_entry,
)
import custom_components.meteoswiss_radar as _integration  # noqa: E402
from custom_components.meteoswiss_radar.config_flow import (  # noqa: E402
    MeteoSwissRadarOptionsFlow,
)

# Shorthand used in every test.
_VERSIONS_TAIL = "product/output/versions.json"
_ANIMATION_TAIL = (
    "product/output/precipitation/animation"
    "/version__20240101_1200/en/animation.json"
)
_RADAR_TAIL = "product/output/radar/rzc/radar_rzc.20240101_1200.json"
_INCA_TAIL = (
    "product/output/inca/precipitation/rate"
    "/version__20240101_1200/rate_20240101_1200.json"
)
# Overlay tails (issue #92)
_SNOW_TAIL = (
    "product/output/inca/precipitation/type/snow"
    "/version__20240101_1200/snow_20240101_1200.json"
)
_SNOWRAIN_TAIL = (
    "product/output/inca/precipitation/type/snowrain"
    "/version__20240101_1200/snowrain_20240101_1200.json"
)
_FREEZINGRAIN_TAIL = (
    "product/output/inca/precipitation/type/freezing-rain"
    "/version__20240101_1200/freezingrain_20240101_1200.json"
)
_LIGHTNING_TAIL = (
    "product/output/lightning"
    "/version__20240101_1200/lightning.json"
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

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


def _counting_upstream(
    body: bytes = b"{}",
    delay: bool = False,
) -> tuple[object, list]:
    """Upstream mock that records each call as (args, kwargs).

    len(calls) gives the call count; calls[i] gives the positional and keyword
    arguments passed to session.get for the i-th call, enabling assertions on
    the upstream URL, allow_redirects, and timeout (issue #77).
    """
    calls: list = []

    class _FakeContent:
        async def iter_chunked(self, size: int):  # noqa: ANN001
            yield body

    @asynccontextmanager
    async def _cm(*_a, **_kw):
        calls.append((_a, _kw))
        if delay:
            await asyncio.sleep(0)  # yield so a second coroutine can start
        resp = MagicMock()
        resp.status = 200
        resp.headers = {"Content-Type": "application/json"}
        resp.content = _FakeContent()
        yield resp

    session = MagicMock()
    session.get = _cm
    return session, calls


def _inject_session(view: MeteoSwissRadarProxyView, session: object) -> None:
    """Point async_get_clientsession at our fake session for this call."""
    # Mutate the module actually registered in sys.modules, not this file's
    # private _STUBS copy: another test module (collected earlier) may have won
    # the setdefault race and registered its own stub, which is the one the
    # imported integration is bound to.
    ha_client = sys.modules["homeassistant.helpers.aiohttp_client"]
    ha_client.async_get_clientsession.return_value = session


def _run(coro):  # noqa: ANN001
    return asyncio.run(coro)


def _get(
    view: MeteoSwissRadarProxyView, tail: str, accept_encoding: str = "gzip"
) -> _FakeResponse:
    request = MagicMock()
    request.headers = {"Accept-Encoding": accept_encoding}
    return _run(view.get(request, tail))


# ---------------------------------------------------------------------------
# Tests: allowlist gate (unchanged behaviour)
# ---------------------------------------------------------------------------

def test_disallowed_path_returns_404() -> None:
    v = _view()
    resp = _get(v, "product/output/unknown/file.json")
    assert resp.status == 404


# ---------------------------------------------------------------------------
# Tests: redirect hardening
# ---------------------------------------------------------------------------

def test_301_redirect_returns_502() -> None:
    v = _view()
    _inject_session(v, _fake_upstream(status=301))
    resp = _get(v, _VERSIONS_TAIL)
    assert resp.status == 502


def test_302_redirect_returns_502() -> None:
    v = _view()
    _inject_session(v, _fake_upstream(status=302))
    resp = _get(v, _VERSIONS_TAIL)
    assert resp.status == 502


def test_307_redirect_returns_502() -> None:
    v = _view()
    _inject_session(v, _fake_upstream(status=307))
    resp = _get(v, _VERSIONS_TAIL)
    assert resp.status == 502


# ---------------------------------------------------------------------------
# Tests: 404 pass-through (manifest-rollover signal for the card)
# ---------------------------------------------------------------------------

def test_404_passes_through() -> None:
    v = _view()
    _inject_session(v, _fake_upstream(status=404))
    resp = _get(v, _VERSIONS_TAIL)
    assert resp.status == 404


# ---------------------------------------------------------------------------
# Tests: upstream error status mapping → 502
# ---------------------------------------------------------------------------

def test_401_returns_502() -> None:
    v = _view()
    _inject_session(v, _fake_upstream(status=401))
    resp = _get(v, _VERSIONS_TAIL)
    assert resp.status == 502


def test_403_returns_502() -> None:
    v = _view()
    _inject_session(v, _fake_upstream(status=403))
    resp = _get(v, _VERSIONS_TAIL)
    assert resp.status == 502


def test_500_returns_502() -> None:
    v = _view()
    _inject_session(v, _fake_upstream(status=500))
    resp = _get(v, _VERSIONS_TAIL)
    assert resp.status == 502


# ---------------------------------------------------------------------------
# Tests: non-JSON content-type → 502 (unchanged behaviour, verify still works)
# ---------------------------------------------------------------------------

def test_html_content_type_returns_502() -> None:
    v = _view()
    _inject_session(v, _fake_upstream(status=200, content_type="text/html"))
    resp = _get(v, _VERSIONS_TAIL)
    assert resp.status == 502


# ---------------------------------------------------------------------------
# Tests: body size cap → 502
# ---------------------------------------------------------------------------

def test_oversized_body_returns_502() -> None:
    oversized = b"x" * (_MAX_BODY_BYTES + 1)
    v = _view()
    _inject_session(v, _fake_upstream(body=oversized))
    resp = _get(v, _VERSIONS_TAIL)
    assert resp.status == 502


def test_exactly_max_body_is_accepted() -> None:
    exactly = b"x" * _MAX_BODY_BYTES
    v = _view()
    _inject_session(v, _fake_upstream(body=exactly))
    resp = _get(v, _VERSIONS_TAIL)
    assert resp.status == 200


# ---------------------------------------------------------------------------
# Tests: network error mapping
# ---------------------------------------------------------------------------

def test_timeout_returns_504() -> None:
    @asynccontextmanager
    async def _raise(*_a, **_kw):
        raise TimeoutError("timed out")
        yield

    session = MagicMock()
    session.get = _raise
    v = _view()
    _inject_session(v, session)
    resp = _get(v, _VERSIONS_TAIL)
    assert resp.status == 504


def test_client_error_returns_502() -> None:
    @asynccontextmanager
    async def _raise(*_a, **_kw):
        raise _ClientError("connection refused")
        yield

    session = MagicMock()
    session.get = _raise
    v = _view()
    _inject_session(v, session)
    resp = _get(v, _VERSIONS_TAIL)
    assert resp.status == 502


# ---------------------------------------------------------------------------
# Tests: happy path — 200 JSON response
# ---------------------------------------------------------------------------

def test_200_json_returns_200_with_body() -> None:
    payload = b'{"foo": 1}'
    v = _view()
    _inject_session(v, _fake_upstream(body=payload))
    resp = _get(v, _VERSIONS_TAIL)
    assert resp.status == 200
    assert resp.body == payload


def test_200_json_animation_tail_returns_200() -> None:
    v = _view()
    _inject_session(v, _fake_upstream(body=b'{"frames": []}'))
    resp = _get(v, _ANIMATION_TAIL)
    assert resp.status == 200


# ---------------------------------------------------------------------------
# Tests: compression
# ---------------------------------------------------------------------------

def test_200_response_has_compression_enabled() -> None:
    v = _view()
    _inject_session(v, _fake_upstream(body=b'{"foo": 1}'))
    resp = _get(v, _VERSIONS_TAIL)
    assert resp.status == 200
    assert resp.compression_enabled


def test_error_response_does_not_call_enable_compression() -> None:
    v = _view()
    _inject_session(v, _fake_upstream(status=502))
    resp = _get(v, _VERSIONS_TAIL)
    assert resp.status == 502
    assert not resp.compression_enabled


def test_cache_hit_with_gzip_serves_precompressed_body() -> None:
    """Cache hit with gzip accept-encoding serves pre-compressed body directly.

    Regression test for issue #74: every response (including cache hits) must
    not recompress the body. Compress once at cache-put, serve gzipped if
    Accept-Encoding allows.
    """
    session, calls = _counting_upstream(body=b'{"frames": []}')
    v = _view()
    _inject_session(v, session)

    # First request (cache miss) hits upstream.
    resp1 = _get(v, _ANIMATION_TAIL, accept_encoding="gzip")
    assert resp1.status == 200
    assert len(calls) == 1

    # Second request (cache hit) must not recompress.
    resp2 = _get(v, _ANIMATION_TAIL, accept_encoding="gzip")
    assert resp2.status == 200
    assert len(calls) == 1, "cache hit must not hit upstream"
    # With gzip accept-encoding, the response must have Content-Encoding: gzip
    # and must NOT call enable_compression (to avoid double-compression).
    assert resp2._explicit_headers.get("Content-Encoding") == "gzip"
    assert not resp2.compression_enabled, (
        "pre-compressed cache hits must not call enable_compression"
    )


def test_cache_hit_without_gzip_serves_decompressed_body() -> None:
    """Cache hit without gzip accept-encoding gets decompressed body.

    LRU stores only gzipped bytes; gzip.decompress() recovers the raw body for
    the rare client that does not accept gzip (issue #136).
    """
    payload = b'{"frames": []}'
    session, calls = _counting_upstream(body=payload)
    v = _view()
    _inject_session(v, session)

    # First request (populates the LRU with gzipped bytes).
    _get(v, _ANIMATION_TAIL, accept_encoding="gzip")
    assert len(calls) == 1

    # Second request without gzip accept-encoding.
    resp2 = _get(v, _ANIMATION_TAIL, accept_encoding="deflate")
    assert resp2.status == 200
    assert len(calls) == 1, "cache hit must not hit upstream"
    # Without gzip in Accept-Encoding, no Content-Encoding: gzip header.
    assert resp2._explicit_headers.get("Content-Encoding") != "gzip"
    # Decompressed body must match original payload.
    assert resp2.body == payload
    # enable_compression() called so aiohttp can negotiate other encodings.
    assert resp2.compression_enabled


def test_cache_miss_with_gzip_serves_precompressed_body() -> None:
    """Cache miss (first request) with gzip accept-encoding serves pre-compressed body.

    Regression test for issue #135: the miss/joiner path must serve the pre-compressed
    tuple instead of calling enable_compression() on the raw body (double-compress).
    """
    session, calls = _counting_upstream(body=b'{"frames": []}')
    v = _view()
    _inject_session(v, session)

    resp = _get(v, _ANIMATION_TAIL, accept_encoding="gzip")
    assert resp.status == 200
    assert len(calls) == 1
    # On the miss path the response must already carry Content-Encoding: gzip
    # and must NOT call enable_compression (that would double-compress).
    assert resp._explicit_headers.get("Content-Encoding") == "gzip"
    assert not resp.compression_enabled, (
        "miss path must not call enable_compression when gzip is pre-applied"
    )


def test_cache_miss_without_gzip_serves_decompressed_body() -> None:
    """Cache miss without gzip: decompressed body returned with enable_compression.

    LRU stores only gzipped bytes; on a miss the body is gzipped before caching
    and returned as gzip. _build_response decompresses for non-gzip clients (#136).
    """
    payload = b'{"frames": []}'
    session, calls = _counting_upstream(body=payload)
    v = _view()
    _inject_session(v, session)

    resp = _get(v, _ANIMATION_TAIL, accept_encoding="deflate")
    assert resp.status == 200
    assert resp._explicit_headers.get("Content-Encoding") != "gzip"
    assert resp.body == payload
    assert resp.compression_enabled


def test_inflight_joiner_with_gzip_gets_precompressed_body() -> None:
    """Joiners on the in-flight path receive the pre-compressed tuple (issue #135).

    Before the fix, joiners got raw bytes and called enable_compression(), causing
    a second gzip pass.  After the fix they get the (raw, gzipped) tuple and serve
    the pre-compressed body without re-compressing.
    """

    async def _run() -> None:
        session, calls = _counting_upstream(body=b'{"frames": []}', delay=True)
        v = _view()
        _inject_session(v, session)
        request = MagicMock()
        request.headers = {"Accept-Encoding": "gzip"}

        results = await asyncio.gather(
            v.get(request, _ANIMATION_TAIL),
            v.get(request, _ANIMATION_TAIL),
        )
        assert all(r.status == 200 for r in results)
        for resp in results:
            assert resp._explicit_headers.get("Content-Encoding") == "gzip", (
                "both leader and joiner must serve pre-compressed body"
            )
            assert not resp.compression_enabled, (
                "neither leader nor joiner may call enable_compression"
                " on a pre-compressed body"
            )

    asyncio.run(_run())


def test_gzip_q0_explicit_refusal_serves_decompressed_body() -> None:
    """Accept-Encoding: gzip;q=0 is an explicit refusal — serve raw body (issue #137).

    The old `"gzip" in accept_encoding` substring check would treat this as
    acceptance and serve gzip bytes that the client declared it won't decode.
    """
    payload = b'{"frames": []}'
    session, _ = _counting_upstream(body=payload)
    v = _view()
    _inject_session(v, session)

    # Populate the LRU first with a gzip-accepting request.
    _get(v, _ANIMATION_TAIL, accept_encoding="gzip")

    # Now request with gzip explicitly refused via q=0.
    resp = _get(v, _ANIMATION_TAIL, accept_encoding="gzip;q=0, identity")
    assert resp.status == 200
    assert resp._explicit_headers.get("Content-Encoding") != "gzip", (
        "gzip;q=0 must not yield a gzip-encoded response"
    )
    assert resp.body == payload, "body must be the raw (decompressed) payload"
    assert resp.compression_enabled


def test_vary_accept_encoding_present_on_animation_response() -> None:
    """Non-versions.json responses carry Vary: Accept-Encoding (issue #137)."""
    session, _ = _counting_upstream(body=b'{"frames": []}')
    v = _view()
    _inject_session(v, session)

    resp = _get(v, _ANIMATION_TAIL, accept_encoding="gzip")
    assert resp._explicit_headers.get("Vary") == "Accept-Encoding"


def test_vary_accept_encoding_absent_on_versions_json() -> None:
    """versions.json is no-store; no negotiation → no Vary header (issue #137)."""
    session, _ = _counting_upstream(body=b'{"version": 1}')
    v = _view()
    _inject_session(v, session)

    resp = _get(v, _VERSIONS_TAIL)
    assert "Vary" not in resp._explicit_headers


# ---------------------------------------------------------------------------
# Tests: _accepts_gzip helper (RFC 9110 q-value parsing)
# ---------------------------------------------------------------------------

def _accepts_gzip(header: str) -> bool:
    return _integration._accepts_gzip(header)


@pytest.mark.parametrize("header,expected", [
    # Normal gzip acceptance
    ("gzip", True),
    ("gzip, deflate", True),
    ("deflate, gzip", True),
    ("gzip;q=1", True),
    ("gzip;q=0.5", True),
    # Wildcard acceptance covers gzip when gzip is not listed
    ("*", True),
    ("*;q=0.5", True),
    # Explicit gzip refusal (the bug scenario from issue #137)
    ("gzip;q=0", False),
    ("gzip;q=0, identity", False),
    ("identity, gzip;q=0.0", False),
    # No gzip at all
    ("", False),
    ("deflate", False),
    ("br", False),
    # Wildcard refused → gzip also refused
    ("*;q=0", False),
    # gzip explicit takes precedence over wildcard
    ("gzip;q=0, *;q=1", False),
    ("gzip;q=1, *;q=0", True),
    # Edge cases: whitespace
    ("  gzip  ;  q=0.8  ", True),
    ("  gzip  ;  q=0  ", False),
])
def test_accepts_gzip_parametrized(header: str, expected: bool) -> None:
    assert _accepts_gzip(header) is expected, (
        f"_accepts_gzip({header!r}) expected {expected}"
    )


def test_compression_uses_executor_job() -> None:
    """gzip.compress must be dispatched via async_add_executor_job, not inline.

    Regression test for issue #135: inline gzip.compress at compresslevel 9 on
    bodies up to 2 MB blocks the HA event loop.
    """
    executor_calls: list = []

    async def _run() -> None:
        hass = MagicMock()

        async def _executor(fn, *args):  # noqa: ANN001
            executor_calls.append((fn, args))
            return fn(*args)

        hass.async_add_executor_job = _executor

        v = MeteoSwissRadarProxyView(hass)
        session, _ = _counting_upstream(body=b'{"frames": []}')
        _inject_session(v, session)
        request = MagicMock()
        request.headers = {"Accept-Encoding": "gzip"}
        await v.get(request, _ANIMATION_TAIL)

    asyncio.run(_run())
    assert len(executor_calls) == 1, (
        "gzip.compress must be called exactly once via async_add_executor_job"
    )
    fn, args = executor_calls[0]
    import gzip as _gzip
    assert fn is _gzip.compress, "the executor job must be gzip.compress"
    assert args[1] == 6, "must use compresslevel 6, not the default 9"


# ---------------------------------------------------------------------------
# Tests: in-flight deduplication
# ---------------------------------------------------------------------------

def test_concurrent_requests_for_same_frame_produce_one_upstream_fetch() -> None:
    """Two concurrent GETs for the same immutable frame → exactly one upstream fetch."""
    session, calls = _counting_upstream(body=b'{"frames": []}', delay=True)

    async def _run() -> None:
        v = _view()
        _inject_session(v, session)
        request = MagicMock()
        results = await asyncio.gather(
            v.get(request, _ANIMATION_TAIL),
            v.get(request, _ANIMATION_TAIL),
        )
        assert all(r.status == 200 for r in results)

    asyncio.run(_run())
    assert len(calls) == 1, f"expected 1 upstream fetch, got {len(calls)}"


def test_concurrent_requests_for_versions_json_produce_one_upstream_fetch() -> None:
    """Two concurrent GETs for versions.json → exactly one upstream fetch."""
    session, calls = _counting_upstream(body=b'{"version": 1}', delay=True)

    async def _run() -> None:
        v = _view()
        _inject_session(v, session)
        request = MagicMock()
        results = await asyncio.gather(
            v.get(request, _VERSIONS_TAIL),
            v.get(request, _VERSIONS_TAIL),
        )
        assert all(r.status == 200 for r in results)

    asyncio.run(_run())
    assert len(calls) == 1, f"expected 1 upstream fetch, got {len(calls)}"


def test_leader_cancelled_waiter_still_receives_200() -> None:
    """Leader is cancelled mid-fetch; the joined waiter still receives 200.

    Regression test for issue #69: the old implementation explicitly cancelled
    the in-flight Future when the leader got CancelledError, which killed every
    joiner even though their clients were still connected.  The fix runs the
    fetch as a detached Task that survives leader cancellation.
    """

    async def _run() -> None:
        # An event that the test releases once both tasks are suspended so the
        # upstream response can be delivered in a controlled order.
        ready = asyncio.Event()
        release = asyncio.Event()

        class _BlockingContent:
            async def iter_chunked(self, _size: int):  # noqa: ANN001
                ready.set()
                await release.wait()
                yield b'{"frames": []}'

        @asynccontextmanager
        async def _blocking_get(*_a, **_kw):
            resp = MagicMock()
            resp.status = 200
            resp.headers = {"Content-Type": "application/json"}
            resp.content = _BlockingContent()
            yield resp

        session = MagicMock()
        session.get = _blocking_get

        v = _view()
        _inject_session(v, session)
        request = MagicMock()

        leader = asyncio.create_task(v.get(request, _ANIMATION_TAIL))
        joiner = asyncio.create_task(v.get(request, _ANIMATION_TAIL))

        # Wait until the fetch has started (blocked inside _BlockingContent).
        await ready.wait()
        # Give the joiner a chance to register on the shield.
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        # Cancel the leader; the detached fetch task must survive.
        leader.cancel()
        try:
            await leader
        except asyncio.CancelledError:
            pass

        # Release the upstream response — the fetch task completes and the
        # joiner should receive the 200.
        release.set()
        resp = await asyncio.wait_for(joiner, timeout=5.0)
        assert resp.status == 200

    asyncio.run(_run())


def test_concurrent_502_both_receive_502_one_upstream_call() -> None:
    """Two concurrent GETs, upstream 502: both callers get 502; one fetch."""

    async def _run() -> None:
        calls: list = []
        release = asyncio.Event()

        class _SlowContent:
            async def iter_chunked(self, _size: int):  # noqa: ANN001
                yield b""

        @asynccontextmanager
        async def _get(*_a, **_kw):
            calls.append(1)
            await release.wait()
            resp = MagicMock()
            resp.status = 502
            resp.headers = {"Content-Type": "application/json"}
            resp.content = _SlowContent()
            yield resp

        session = MagicMock()
        session.get = _get

        v = _view()
        _inject_session(v, session)
        request = MagicMock()

        t1 = asyncio.create_task(v.get(request, _ANIMATION_TAIL))
        t2 = asyncio.create_task(v.get(request, _ANIMATION_TAIL))
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        release.set()
        results = await asyncio.gather(t1, t2)

        assert all(r.status == 502 for r in results)
        assert len(calls) == 1, f"expected 1 upstream call, got {len(calls)}"

    asyncio.run(_run())


def test_fetch_task_exception_seen_by_waiter_and_inflight_cleared() -> None:
    """Unexpected exception in the fetch task: joiner sees it; _inflight is empty."""

    async def _run() -> None:
        release = asyncio.Event()

        class _BrokenContent:
            async def iter_chunked(self, _size: int):  # noqa: ANN001
                await release.wait()
                raise RuntimeError("boom")
                yield  # make it an async generator

        @asynccontextmanager
        async def _get(*_a, **_kw):
            resp = MagicMock()
            resp.status = 200
            resp.headers = {"Content-Type": "application/json"}
            resp.content = _BrokenContent()
            yield resp

        session = MagicMock()
        session.get = _get

        v = _view()
        _inject_session(v, session)
        request = MagicMock()

        leader = asyncio.create_task(v.get(request, _ANIMATION_TAIL))
        joiner = asyncio.create_task(v.get(request, _ANIMATION_TAIL))
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        release.set()
        with pytest.raises(RuntimeError, match="boom"):
            await leader
        with pytest.raises(RuntimeError, match="boom"):
            await joiner

        # No stuck entry — done_callback must have removed it.
        assert _ANIMATION_TAIL not in v._inflight

    asyncio.run(_run())


def test_error_response_not_cached_second_request_refetches() -> None:
    """A 502 response is not cached; the next sequential request goes upstream."""
    calls: list = []

    @asynccontextmanager
    async def _get(*_a, **_kw):
        calls.append(1)
        resp = MagicMock()
        resp.status = 502
        resp.headers = {"Content-Type": "application/json"}
        resp.content = MagicMock()
        yield resp

    session = MagicMock()
    session.get = _get

    v = _view()
    _inject_session(v, session)

    _get_coro = v.get(MagicMock(), _ANIMATION_TAIL)
    asyncio.run(_get_coro)
    _get_coro2 = v.get(MagicMock(), _ANIMATION_TAIL)
    asyncio.run(_get_coro2)

    assert len(calls) == 2, (
        "error responses must not be cached; upstream must be called twice"
    )


# ---------------------------------------------------------------------------
# Tests: versions.json TTL cache
# ---------------------------------------------------------------------------

def test_versions_json_cache_hit_within_ttl() -> None:
    """Second request within TTL window does not hit upstream."""
    session, calls = _counting_upstream(body=b'{"version": 1}')
    v = _view()
    _inject_session(v, session)

    _get(v, _VERSIONS_TAIL)
    _get(v, _VERSIONS_TAIL)

    assert len(calls) == 1, "expected cache hit on second request"


def test_versions_json_cache_miss_after_ttl() -> None:
    """Second request after TTL expiry re-fetches from upstream."""
    session, calls = _counting_upstream(body=b'{"version": 1}')
    v = _view()
    _inject_session(v, session)

    _get(v, _VERSIONS_TAIL)

    # Expire the cache by back-dating its timestamp.
    ts, body = v._versions_cache
    v._versions_cache = (ts - _VERSIONS_TTL - 1.0, body)

    _get(v, _VERSIONS_TAIL)

    assert len(calls) == 2, "expected upstream re-fetch after TTL expiry"


# ---------------------------------------------------------------------------
# Tests: LRU cache for immutable frames
# ---------------------------------------------------------------------------

def test_immutable_frame_cache_hit() -> None:
    """Second request for the same frame uses the LRU cache."""
    session, calls = _counting_upstream(body=b'{"frames": []}')
    v = _view()
    _inject_session(v, session)

    _get(v, _ANIMATION_TAIL)
    _get(v, _ANIMATION_TAIL)

    assert len(calls) == 1, "expected LRU cache hit on second request"


def test_lru_evicts_oldest_entry_when_full() -> None:
    """Byte-bounded LRU (gz-only) evicts oldest entry when budget exceeded.

    Uses near-incompressible data so gz_size ≈ raw_size, making it easy to
    reason about how many entries fit before eviction fires (issue #136).
    """
    import gzip as _gzip
    import os

    v = _view()
    # ~512 KB of random (incompressible) data per entry — gz ≈ raw size.
    raw = os.urandom(512 * 1024)
    gz = _gzip.compress(raw, 6)
    gz_size = len(gz)

    # How many entries fit within the budget?
    entries_that_fit = _LRU_MAX_BYTES // gz_size
    # Add enough to guarantee eviction.
    entry_count = entries_that_fit + 3

    tails = []
    for i in range(entry_count):
        tail = f"product/output/radar/rzc/radar_rzc.20240101_{i:04d}.json"
        v._cache_put(tail, gz)
        tails.append(tail)

    # Budget respected.
    assert v._lru_bytes <= _LRU_MAX_BYTES, (
        f"LRU byte budget violated: {v._lru_bytes} > {_LRU_MAX_BYTES}"
    )
    # Newest entry present.
    assert tails[-1] in v._lru, "newest entry missing from LRU"
    # Some entries evicted.
    assert len(v._lru) <= entries_that_fit + 1, (
        f"too many entries in LRU: {len(v._lru)}"
    )


def test_lru_byte_bounded_full_manifest_sweep() -> None:
    """Full-manifest sweep (~291 frames) fits in budget with gz-only accounting.

    With the old raw+gz double-counting, a 100 KB frame cost ~100 KB + ~gz_size,
    limiting the cache to ~180 frames before thrash. With gz-only accounting, the
    same 20 MB budget holds ~7× more entries, so all 291 frames stay resident.
    """
    import gzip as _gzip
    import os

    v = _view()
    frame_count = 291
    # Use ~30 KB of random data per frame (incompressible → gz ≈ raw), so the
    # budget maths is straightforward: 291 × 30 KB ≈ 8.7 MB < 20 MB.
    raw_frame = os.urandom(30 * 1024)
    gz_frame = _gzip.compress(raw_frame, 6)
    gz_size = len(gz_frame)

    for i in range(frame_count):
        tail = (
            f"product/output/precipitation/animation"
            f"/version__2024010{i // 100:01d}_{i % 100:04d}/en/animation.json"
        )
        v._cache_put(tail, gz_frame)

    # Budget respected (allow one frame overage tolerance).
    assert v._lru_bytes <= _LRU_MAX_BYTES + gz_size, (
        f"byte budget violated after {frame_count} frames: "
        f"{v._lru_bytes} > {_LRU_MAX_BYTES + gz_size}"
    )
    # With 20 MB budget and ~30 KB gz frames, all 291 frames should fit.
    assert len(v._lru) == frame_count, (
        f"expected all {frame_count} frames cached, got {len(v._lru)}"
    )


def test_lru_does_not_cache_versions_json() -> None:
    """versions.json must not enter the LRU; it has its own TTL cache."""
    v = _view()
    v._cache_put(_VERSIONS_TAIL, b'{"version": 1}')
    assert _VERSIONS_TAIL not in v._lru
    assert v._versions_cache is not None


def test_lru_byte_accounting_counts_gzipped_bytes_only() -> None:
    """_lru_bytes must track gzipped size only, not raw+gzipped (issue #136)."""
    import gzip as _gzip

    v = _view()
    raw = b'{"t":1,"lat":47.4,"lon":8.5}' * 100  # ~2.8 KB — compresses well
    gz = _gzip.compress(raw, 6)

    v._cache_put(_ANIMATION_TAIL, gz)

    assert v._lru_bytes == len(gz), (
        f"_lru_bytes should equal gzipped size {len(gz)}, got {v._lru_bytes}"
    )
    assert v._lru_bytes < len(raw), "gzipped JSON must be smaller than raw"


def test_lru_sizes_attribute_absent() -> None:
    """_lru_sizes must not exist — it was the redundant parallel structure (#136)."""
    v = _view()
    assert not hasattr(v, "_lru_sizes"), (
        "_lru_sizes was dropped in #136; reintroducing it re-introduces the drift risk"
    )


def test_lru_overwrite_updates_byte_accounting() -> None:
    """Overwriting an existing LRU entry must subtract old gz size, add new gz size."""
    import gzip as _gzip

    v = _view()
    small_gz = _gzip.compress(b'{"v":1}', 6)
    large_gz = _gzip.compress(b'{"v":2}' * 1000, 6)

    v._cache_put(_ANIMATION_TAIL, small_gz)
    assert v._lru_bytes == len(small_gz)

    v._cache_put(_ANIMATION_TAIL, large_gz)
    assert v._lru_bytes == len(large_gz), (
        "overwrite must replace old accounting, not accumulate"
    )


# ---------------------------------------------------------------------------
# Tests: allowlist — all four legal path forms reach upstream (positive)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tail", [
    _VERSIONS_TAIL,
    _ANIMATION_TAIL,
    _RADAR_TAIL,
    _INCA_TAIL,
    _SNOW_TAIL,
    _SNOWRAIN_TAIL,
    _FREEZINGRAIN_TAIL,
    _LIGHTNING_TAIL,
])
def test_allowed_path_reaches_upstream(tail: str) -> None:
    """Every allowed path form must contact upstream and return 200."""
    session, calls = _counting_upstream()
    v = _view()
    _inject_session(v, session)
    resp = _get(v, tail)
    assert resp.status == 200
    assert len(calls) == 1, f"upstream must be called once for {tail!r}"


# ---------------------------------------------------------------------------
# Tests: allowlist — disallowed paths blocked before upstream (negative)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tail", [
    # Traversal as prefix
    "../product/output/versions.json",
    "%2e%2e%2fproduct/output/versions.json",
    "..%2fproduct/output/versions.json",
    # Embedded traversal
    "product/output/../output/versions.json",
    # Prefix junk
    "xproduct/output/versions.json",
    # Suffix junk
    "product/output/versions.json.bak",
    # Query smuggling via literal ?/#
    "product/output/versions.json?foo=bar",
    "product/output/versions.json#anchor",
    # Query smuggling via percent-encoded ?
    "product/output/versions.json%3ffoo=bar",
    # Wrong digit count in timestamp (radar)
    "product/output/radar/rzc/radar_rzc.2024010_1200.json",   # 7-digit date
    "product/output/radar/rzc/radar_rzc.20240101_120.json",   # 3-digit time
    # Language code wrong length (animation): must be exactly [a-z]{2}
    "product/output/precipitation/animation/version__20240101_1200/eng/animation.json",
    "product/output/precipitation/animation/version__20240101_1200/12/animation.json",
    # INCA path outside precipitation/rate
    "product/output/inca/wind/rate/version__20240101_1200/rate_20240101_1200.json",
    "product/output/inca/precipitation/other/version__20240101_1200/other_20240101_1200.json",
    # Near-miss rejects for overlay type paths (issue #92)
    # Unknown precipitation type
    "product/output/inca/precipitation/type/hail/version__20240101_1200/hail_20240101_1200.json",
    # Cross-mismatched directory vs. filename (freezing-rain dir with snowrain file)
    "product/output/inca/precipitation/type/freezing-rain/version__20240101_1200/snowrain_20240101_1200.json",
    # Cross-mismatched: snowrain dir with snow file
    "product/output/inca/precipitation/type/snowrain/version__20240101_1200/snow_20240101_1200.json",
    # Cross-mismatched: snow dir with freezingrain file
    "product/output/inca/precipitation/type/snow/version__20240101_1200/freezingrain_20240101_1200.json",
    # Lightning with extra sub-path (e.g. language segment not in the pattern)
    "product/output/lightning/version__20240101_1200/de/lightning.json",
    # Lightning with wrong filename
    "product/output/lightning/version__20240101_1200/lightning_20240101_1200.json",
])
def test_disallowed_path_returns_404_without_upstream(tail: str) -> None:
    """Blocked paths must return 404; upstream must never be contacted."""
    session, calls = _counting_upstream()
    v = _view()
    _inject_session(v, session)
    resp = _get(v, tail)
    assert resp.status == 404
    assert len(calls) == 0, f"upstream must not be contacted for {tail!r}"


# ---------------------------------------------------------------------------
# Tests: Cache-Control headers
# ---------------------------------------------------------------------------

def test_versions_json_cache_control_is_no_store() -> None:
    v = _view()
    _inject_session(v, _fake_upstream(body=b'{"version": 1}'))
    resp = _get(v, _VERSIONS_TAIL)
    assert resp.status == 200
    assert resp._explicit_headers.get("Cache-Control") == "no-store"


@pytest.mark.parametrize("tail", [
    _ANIMATION_TAIL,
    _RADAR_TAIL,
    _INCA_TAIL,
    _SNOW_TAIL,
    _SNOWRAIN_TAIL,
    _FREEZINGRAIN_TAIL,
    _LIGHTNING_TAIL,
])
def test_immutable_path_cache_control_is_private(tail: str) -> None:
    """Immutable frames must use private (not public) max-age caching.

    private instead of public: the proxy endpoint requires HA auth, so
    responses must never be stored in a shared cache (see issue #57).
    """
    v = _view()
    _inject_session(v, _fake_upstream(body=b'{"frames": []}'))
    resp = _get(v, tail)
    assert resp.status == 200
    cc = resp._explicit_headers.get("Cache-Control", "")
    assert "private" in cc
    assert "max-age=86400" in cc
    assert "immutable" in cc
    assert "public" not in cc


# ---------------------------------------------------------------------------
# Tests: lifecycle
# ---------------------------------------------------------------------------

def test_async_setup_entry_is_idempotent() -> None:
    """Second async_setup_entry must return True without registering views again."""
    hass = MagicMock()
    hass.data = {}
    hass.http.async_register_static_paths = AsyncMock()
    entry = MagicMock()

    _run(async_setup_entry(hass, entry))
    first_count = hass.http.register_view.call_count

    _run(async_setup_entry(hass, entry))
    second_count = hass.http.register_view.call_count

    assert first_count == 3, "expected three view registrations on first setup"
    assert second_count == 3, "second setup must not register views again"


def test_reload_reregisters_card_resource(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reload (unload then setup) must re-add the card's extra-JS URL.

    Regression test for issue #67: async_unload_entry removes the extra-JS URL,
    so async_setup_entry must add it again -- otherwise every dashboard loses
    the card until a full HA restart.
    """
    added: list[str] = []
    removed: list[str] = []
    monkeypatch.setattr(
        _integration, "add_extra_js_url", lambda hass, url: added.append(url)
    )
    monkeypatch.setattr(
        _integration, "remove_extra_js_url", lambda hass, url: removed.append(url)
    )

    hass = MagicMock()
    hass.data = {}
    hass.http.async_register_static_paths = AsyncMock()
    entry = MagicMock()

    _run(async_setup_entry(hass, entry))
    assert added == ["/meteoswiss_radar/frontend/meteoswiss-radar-card.js"]

    _run(async_unload_entry(hass, entry))
    assert removed == ["/meteoswiss_radar/frontend/meteoswiss-radar-card.js"]

    # The reload: setup again after unload must restore the card resource...
    _run(async_setup_entry(hass, entry))
    assert added == [
        "/meteoswiss_radar/frontend/meteoswiss-radar-card.js",
        "/meteoswiss_radar/frontend/meteoswiss-radar-card.js",
    ], "reload must re-register the card resource"

    # ...but must not re-register the (non-unregisterable) HTTP views.
    assert hass.http.register_view.call_count == 3, (
        "views must be registered only once across a reload"
    )


def test_setup_does_not_duplicate_card_resource_without_unload() -> None:
    """Two setups without an intervening unload must add the URL only once."""
    added: list[str] = []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            _integration, "add_extra_js_url", lambda hass, url: added.append(url)
        )
        hass = MagicMock()
        hass.data = {}
        hass.http.async_register_static_paths = AsyncMock()
        entry = MagicMock()

        _run(async_setup_entry(hass, entry))
        _run(async_setup_entry(hass, entry))

    assert added == ["/meteoswiss_radar/frontend/meteoswiss-radar-card.js"]


# ---------------------------------------------------------------------------
# Tests: vendor view — version-agnostic serving (issue #70)
# ---------------------------------------------------------------------------

def _get_vendor(tag: str, filename: str) -> _FakeResponse:
    view = MeteoSwissRadarVendorView()
    request = MagicMock()
    return _run(view.get(request, tag, filename))


@pytest.mark.parametrize("tag", ["0.7.0", "0.8.0", "0.9.0", "99.99.99", "anything"])
def test_vendor_any_tag_resolves(tag: str) -> None:
    """Every tag -- old, current, or future -- resolves the same on-disk file.

    This is the fix for issue #70: a card left open across an upgrade (old tag)
    and a new card on a not-yet-restarted process (new tag) both resolve.
    """
    resp = _get_vendor(tag, "leaflet.js")
    assert resp.status == 200
    assert resp.path.parts[-3:] == ("frontend", "vendor", "leaflet.js")


@pytest.mark.parametrize(
    "filename,expected_type",
    [
        ("leaflet.js", "text/javascript"),
        ("leaflet.css", "text/css"),
        ("images/marker-icon.png", "image/png"),
        ("images/marker-shadow.png", "image/png"),
    ],
)
def test_vendor_allowed_files_resolve_with_content_type(
    filename: str, expected_type: str
) -> None:
    resp = _get_vendor("0.8.0", filename)
    assert resp.status == 200
    assert resp._explicit_headers.get("Content-Type") == expected_type


def test_vendor_cache_control_is_private_immutable() -> None:
    resp = _get_vendor("0.8.0", "leaflet.js")
    assert resp.status == 200
    assert (
        resp._explicit_headers.get("Cache-Control")
        == "private, max-age=86400, immutable"
    )


@pytest.mark.parametrize(
    "filename",
    [
        # Not on the allowlist.
        "leaflet.js.bak",
        "evil.js",
        "leaflet.min.js",
        "index.html",
        "images/",
        "images/logo.svg",
        # Traversal attempts.
        "../__init__.py",
        "../../const.py",
        "..%2f__init__.py",
        "images/../../__init__.py",
    ],
)
def test_vendor_disallowed_or_traversal_returns_404(filename: str) -> None:
    """Anything off the allowlist -- including traversal -- must 404."""
    resp = _get_vendor("0.8.0", filename)
    assert resp.status == 404
    assert not isinstance(resp, _FakeFileResponse)


def test_config_flow_aborts_on_second_instance() -> None:
    """async_step_user must abort with single_instance_allowed when an entry exists."""
    from custom_components.meteoswiss_radar.config_flow import (
        MeteoSwissRadarConfigFlow,
    )

    flow = object.__new__(MeteoSwissRadarConfigFlow)
    flow._async_current_entries = lambda: [object()]
    flow.async_abort = lambda reason: {"type": "abort", "reason": reason}

    result = _run(flow.async_step_user())
    assert result == {"type": "abort", "reason": "single_instance_allowed"}


# ---------------------------------------------------------------------------
# Tests: upstream request arguments (issue #77)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tail", [
    _VERSIONS_TAIL,
    _ANIMATION_TAIL,
    _RADAR_TAIL,
    _INCA_TAIL,
    _SNOW_TAIL,
    _SNOWRAIN_TAIL,
    _FREEZINGRAIN_TAIL,
    _LIGHTNING_TAIL,
])
def test_upstream_request_uses_correct_url_redirects_and_timeout(tail: str) -> None:
    """session.get must be called with the full upstream URL, allow_redirects=False,
    and the module-level timeout object — so removing any of those three args would
    be caught by the test suite (issue #77).
    """
    session, calls = _counting_upstream()
    v = _view()
    _inject_session(v, session)
    resp = _get(v, tail)
    assert resp.status == 200
    assert len(calls) == 1

    args, kwargs = calls[0]
    expected_url = f"https://www.meteoschweiz.admin.ch/{tail}"
    assert args == (expected_url,), f"wrong positional args to session.get: {args!r}"
    assert kwargs.get("allow_redirects") is False, (
        "allow_redirects=False must be passed; 3xx hardening depends on it"
    )
    assert kwargs.get("timeout") is _UPSTREAM_TIMEOUT, (
        "module-level _UPSTREAM_TIMEOUT must be passed to session.get"
    )


# ---------------------------------------------------------------------------
# Tests: MeteoSwissRadarCardView (issue #77)
# ---------------------------------------------------------------------------

def _card_view() -> MeteoSwissRadarCardView:
    return MeteoSwissRadarCardView()


def _get_card(view: MeteoSwissRadarCardView) -> _FakeResponse | _FakeFileResponse:
    request = MagicMock()
    return _run(view.get(request))


def test_card_view_no_cache_header() -> None:
    """Successful card response must carry Cache-Control: no-cache."""
    resp = _get_card(_card_view())
    assert resp.status == 200
    assert isinstance(resp, _FakeFileResponse)
    assert resp._explicit_headers.get("Cache-Control") == "no-cache"


def test_card_view_missing_file_returns_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the card file is absent on disk, the view must return 404."""
    monkeypatch.setattr(pathlib.Path, "is_file", lambda self: False)
    resp = _get_card(_card_view())
    assert resp.status == 404
    assert not isinstance(resp, _FakeFileResponse)


# ---------------------------------------------------------------------------
# Tests: async_unload_entry (issue #77)
# ---------------------------------------------------------------------------

def test_async_unload_entry_returns_true() -> None:
    """async_unload_entry must return True."""
    hass = MagicMock()
    hass.data = {}
    entry = MagicMock()
    result = _run(async_unload_entry(hass, entry))
    assert result is True


def test_async_unload_entry_removes_card_resource(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """async_unload_entry must remove the card's extra-JS URL exactly once."""
    removed: list[str] = []
    monkeypatch.setattr(
        _integration, "remove_extra_js_url", lambda hass, url: removed.append(url)
    )
    hass = MagicMock()
    hass.data = {_integration.DOMAIN: True}
    entry = MagicMock()

    _run(async_unload_entry(hass, entry))

    assert removed == ["/meteoswiss_radar/frontend/meteoswiss-radar-card.js"]
    assert _integration.DOMAIN not in hass.data


# ---------------------------------------------------------------------------
# Tests: local nowcast opt-in (#197)
# ---------------------------------------------------------------------------

def _registry_stub():
    """The registered entity_registry stub (another module may have won setdefault)."""
    return sys.modules["homeassistant.helpers.entity_registry"]


def _registry_entry(domain: str):
    """A registry entry stand-in exposing only the `.domain` the gate reads."""
    entry = MagicMock()
    entry.domain = domain
    return entry


def _entry_with_options(options: dict):
    """A config entry whose `options` is a real Mapping, not a MagicMock.

    The gate ignores a non-Mapping `options` on purpose, so a bare MagicMock
    entry (what the other lifecycle tests use) reads as "no explicit choice".
    """
    entry = MagicMock()
    entry.options = options
    entry.entry_id = "entry-197"
    return entry


def _hass_in_switzerland():
    hass = MagicMock()
    hass.data = {}
    hass.http.async_register_static_paths = AsyncMock()
    # Zurich: a location the nowcast would happily accept, so the only thing
    # deciding these tests is the opt-in itself.
    hass.config.latitude = 47.3769
    hass.config.longitude = 8.5417
    return hass


def _setup_and_record(hass, entry, monkeypatch: pytest.MonkeyPatch) -> list:
    """Run async_setup_entry with the nowcast setup replaced by a recorder."""
    calls: list = []

    async def _record(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(_integration, "_async_setup_nowcast", _record)
    monkeypatch.setattr(_integration, "add_extra_js_url", lambda hass, url: None)
    _run(async_setup_entry(hass, entry))
    return calls


def test_nowcast_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fresh entry gets no nowcast entities: the option defaults to off (#197)."""
    _registry_stub().entries = []
    calls = _setup_and_record(
        _hass_in_switzerland(), _entry_with_options({}), monkeypatch
    )

    assert calls == [], "nowcast must not be set up without the opt-in"


def test_nowcast_option_enables_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    """The opt-in switches the entities on."""
    _registry_stub().entries = []
    calls = _setup_and_record(
        _hass_in_switzerland(),
        _entry_with_options({"nowcast_enabled": True}),
        monkeypatch,
    )

    assert len(calls) == 1
    assert calls[0][1]["latitude"] == 47.3769


def test_existing_entities_migrate_to_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """An entry that predates the option keeps its entities.

    Someone running v0.15.0/v0.16.0 already has a rain-protection binary sensor
    wired into an automation; introducing the option must not silently take it
    away, so an entry that already owns nowcast entities reads as enabled.
    """
    _registry_stub().entries = [_registry_entry("binary_sensor")]
    calls = _setup_and_record(
        _hass_in_switzerland(), _entry_with_options({}), monkeypatch
    )

    assert len(calls) == 1, "an entry with existing nowcast entities must stay enabled"


def test_explicit_opt_out_beats_existing_entities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Turning the option off removes the entities even though they exist."""
    _registry_stub().entries = [_registry_entry("sensor")]
    calls = _setup_and_record(
        _hass_in_switzerland(),
        _entry_with_options({"nowcast_enabled": False}),
        monkeypatch,
    )

    assert calls == [], "an explicit False must win over the registry fallback"


def test_unrelated_entities_do_not_enable_nowcast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only sensor/binary_sensor entities of this entry imply the old behaviour."""
    _registry_stub().entries = [_registry_entry("camera")]
    calls = _setup_and_record(
        _hass_in_switzerland(), _entry_with_options({}), monkeypatch
    )

    assert calls == []


def test_setup_registers_one_options_update_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Toggling the option must reload the entry, and only one listener is added."""
    _registry_stub().entries = []
    hass = _hass_in_switzerland()
    entry = _entry_with_options({})
    _setup_and_record(hass, entry, monkeypatch)

    assert entry.add_update_listener.call_count == 1
    assert entry.async_on_unload.call_count == 1

    # A second setup without an unload short-circuits, so no second listener.
    _setup_and_record(hass, entry, monkeypatch)
    assert entry.add_update_listener.call_count == 1


def _unique_id_entry(unique_id: str):
    entry = MagicMock()
    entry.domain = "sensor"
    entry.unique_id = unique_id
    entry.entity_id = f"sensor.{unique_id}"
    return entry


def _stale_cleanup_setup(options: dict, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Run setup against a registry holding home + tracked sensors A and B."""
    prefix = f"{_integration.DOMAIN}_entry-197_"
    ids = [
        f"{prefix}{key}"
        for key in ("nowcast_status", "rain_in", "next_rain", "expected_dry_from")
    ] + [
        f"{prefix}{tracked}_{key}"
        for tracked in ("person.a", "device_tracker.b")
        for key in ("nowcast_status", "rain_in")
    ]
    registry = _registry_stub()
    registry.entries = [_unique_id_entry(uid) for uid in ids]
    removed: list[str] = []
    registry.async_remove = removed.append
    _setup_and_record(
        _hass_in_switzerland(), _entry_with_options(options), monkeypatch
    )
    return [entity_id.removeprefix("sensor.") for entity_id in removed]


def test_removed_tracked_entity_loses_its_sensors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    removed = _stale_cleanup_setup(
        {"nowcast_enabled": True, "tracked_location_entities": ["person.a"]},
        monkeypatch,
    )
    prefix = f"{_integration.DOMAIN}_entry-197_device_tracker.b_"
    assert sorted(removed) == [f"{prefix}nowcast_status", f"{prefix}rain_in"]


def test_empty_tracked_option_removes_all_tracked_sensors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    removed = _stale_cleanup_setup({"nowcast_enabled": True}, monkeypatch)
    assert len(removed) == 4
    assert all("person." in r or "device_tracker." in r for r in removed)


def test_nowcast_disabled_removes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _stale_cleanup_setup({"nowcast_enabled": False}, monkeypatch) == []


def test_options_flow_resolves_entry_via_handler() -> None:
    """The options form must resolve the entry from `self.handler`, not
    `self.config_entry`.

    `OptionsFlow.config_entry` only exists from HA 2024.12, but the manifest
    supports 2024.7.0. On the older floor, reading `self.config_entry` raises
    AttributeError and the options dialog fails to open. The empty `OptionsFlow`
    stub reproduces that floor: it has no `config_entry`, so a step that reached
    for it would raise here too.
    """
    _registry_stub().entries = []
    entry = _entry_with_options({"nowcast_enabled": True})

    flow = MeteoSwissRadarOptionsFlow()
    flow.handler = entry.entry_id
    flow.hass = MagicMock()
    flow.hass.config_entries.async_get_entry = MagicMock(return_value=entry)
    flow.async_show_form = lambda **kwargs: kwargs

    result = _run(flow.async_step_init())

    flow.hass.config_entries.async_get_entry.assert_called_once_with(entry.entry_id)
    assert result["step_id"] == "init"
    # The Required markers carry the defaults the dialog will preselect. Looked
    # up by key rather than unpacked, so adding an option does not break this.
    schema = result["data_schema"]
    markers = {marker.key: marker for marker in schema}
    # Sections nest their own schema; flatten one level to reach the fields.
    for value in schema.values():
        if hasattr(value, "schema"):
            markers.update({inner.key: inner for inner in value.schema})
    # The explicit True resolves without touching the registry fallback.
    assert markers["nowcast_enabled"].default is True
    assert markers["protection_min_hold_minutes"].default == 30


def test_options_flow_stores_sections_as_flat_options() -> None:
    """The dialog groups fields in sections, but every reader in __init__ looks
    up flat keys. The number selector also submits a float, which
    `protection_min_hold_minutes` would reject in favour of the default.
    """
    flow = MeteoSwissRadarOptionsFlow()
    flow.async_create_entry = lambda **kwargs: kwargs

    result = _run(
        flow.async_step_init(
            {
                "nowcast_enabled": True,
                "rain_protection": {"protection_min_hold_minutes": 45.0},
                "forecast": {"weather_entity_id": "weather.home"},
            }
        )
    )

    assert result["data"] == {
        "nowcast_enabled": True,
        "protection_min_hold_minutes": 45,
        "weather_entity_id": "weather.home",
    }
    assert type(result["data"]["protection_min_hold_minutes"]) is int
    entry = _entry_with_options(result["data"])
    assert _integration.protection_min_hold_minutes(entry) == 45


def test_options_flow_keeps_tracked_entities_as_a_flat_list() -> None:
    """The people picker lives in its own section but is stored flat (#273)."""
    flow = MeteoSwissRadarOptionsFlow()
    flow.async_create_entry = lambda **kwargs: kwargs
    picked = ["person.alice", "device_tracker.phone"]

    result = _run(
        flow.async_step_init(
            {
                "nowcast_enabled": True,
                "rain_protection": {"protection_min_hold_minutes": 30},
                "forecast": {},
                "tracked_locations": {"tracked_location_entities": picked},
            }
        )
    )

    assert result["data"]["tracked_location_entities"] == picked
    assert "tracked_locations" not in result["data"]
    entry = _entry_with_options(result["data"])
    assert _integration.tracked_location_entities(entry) == picked

    # Reopening suggests the stored list in an optional multi-entity picker.
    flow.handler = entry.entry_id
    flow.hass = MagicMock()
    flow.hass.config_entries.async_get_entry.return_value = entry
    flow.async_show_form = lambda **kwargs: kwargs
    reopened = _run(flow.async_step_init())
    sections = {m.key: v for m, v in reopened["data_schema"].items()}
    marker, selector = next(iter(sections["tracked_locations"].schema.items()))
    assert marker.key == "tracked_location_entities"
    assert marker.description == {"suggested_value": picked}
    # Optional without a default: an empty picker must still submit.
    assert marker.default is None
    assert selector.config["domain"] == ["person", "device_tracker"]
    assert selector.config["multiple"] is True


def test_options_flow_cleared_people_mean_none() -> None:
    flow = MeteoSwissRadarOptionsFlow()
    flow.async_create_entry = lambda **kwargs: kwargs
    result = _run(
        flow.async_step_init(
            {"nowcast_enabled": True, "tracked_locations": {}}
        )
    )
    assert "tracked_location_entities" not in result["data"]
    entry = _entry_with_options(result["data"])
    assert _integration.tracked_location_entities(entry) == []


def test_options_flow_cleared_weather_entity_means_radar_only() -> None:
    flow = MeteoSwissRadarOptionsFlow()
    flow.async_create_entry = lambda **kwargs: kwargs

    result = _run(
        flow.async_step_init(
            {
                "nowcast_enabled": True,
                "rain_protection": {"protection_min_hold_minutes": 30},
                "forecast": {},
            }
        )
    )

    assert "weather_entity_id" not in result["data"]
    entry = _entry_with_options(result["data"])
    assert _integration.forecast_weather_entity(entry) is None


# ---------------------------------------------------------------------------
# Tests: the weather entity option (ADR-0010)
# ---------------------------------------------------------------------------

def test_weather_entity_option_is_read_when_set() -> None:
    entry = _entry_with_options({"weather_entity_id": "weather.home"})

    assert _integration.forecast_weather_entity(entry) == "weather.home"


def test_weather_entity_option_is_trimmed() -> None:
    entry = _entry_with_options({"weather_entity_id": "  weather.home  "})

    assert _integration.forecast_weather_entity(entry) == "weather.home"


@pytest.mark.parametrize("stored", ["", "   ", None, 42, True])
def test_unusable_weather_entity_reads_as_radar_only(stored: object) -> None:
    """Anything that is not a usable entity id must mean "radar only".

    Returning the raw value would hand a service call an entity id of `42`,
    which fails every update rather than once at setup.
    """
    entry = _entry_with_options({"weather_entity_id": stored})

    assert _integration.forecast_weather_entity(entry) is None


def test_missing_weather_entity_option_reads_as_radar_only() -> None:
    assert _integration.forecast_weather_entity(_entry_with_options({})) is None


# ---------------------------------------------------------------------------
# Tests: configurable radar threshold (ADR-0011)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("stored", [0, 0.0, 1, 1.0])
def test_rain_threshold_preserves_numeric_options(stored) -> None:
    entry = _entry_with_options({"rain_threshold_mm_h": stored})
    assert _integration.rain_threshold_mm_h(entry) == float(stored)


@pytest.mark.parametrize(
    "stored",
    [
        None, True, False, "0", "1", -0.1, 0.5, 2.5, 60, 60.1,
        float("nan"), float("inf"), {}, 10**400,
    ],
)
def test_invalid_rain_threshold_keeps_released_default(stored) -> None:
    entry = _entry_with_options({"rain_threshold_mm_h": stored})
    assert _integration.rain_threshold_mm_h(entry) == 1.0


def test_missing_rain_threshold_keeps_released_default() -> None:
    assert _integration.rain_threshold_mm_h(_entry_with_options({})) == 1.0
    assert _integration.rain_threshold_mm_h(MagicMock()) == 1.0


@pytest.mark.parametrize("choice, expected", [("0", 0.0), ("1", 1.0)])
def test_options_flow_stores_threshold_choice_as_number(choice, expected) -> None:
    flow = MeteoSwissRadarOptionsFlow()
    flow.async_create_entry = lambda **kwargs: kwargs
    result = _run(flow.async_step_init({
        "nowcast_enabled": True,
        "rain_detection": {"rain_threshold_mm_h": choice},
        "rain_protection": {"protection_min_hold_minutes": 45.0},
        "forecast": {"weather_entity_id": "weather.home"},
    }))
    assert result["data"] == {
        "nowcast_enabled": True,
        "rain_threshold_mm_h": expected,
        "protection_min_hold_minutes": 45,
        "weather_entity_id": "weather.home",
    }
    assert type(result["data"]["rain_threshold_mm_h"]) is float
    entry = _entry_with_options(result["data"])
    assert _integration.rain_threshold_mm_h(entry) == expected
    flow.handler = entry.entry_id
    flow.hass = MagicMock()
    flow.hass.config_entries.async_get_entry.return_value = entry
    flow.async_show_form = lambda **kwargs: kwargs
    reopened = _run(flow.async_step_init())
    sections = {marker.key: value for marker, value in reopened["data_schema"].items()}
    marker = next(iter(sections["rain_detection"].schema))
    assert marker.default == choice


@pytest.mark.parametrize(
    "options, expected",
    [
        ({}, "1"), ({"rain_threshold_mm_h": 0}, "0"),
        ({"rain_threshold_mm_h": 1.0}, "1"),
        ({"rain_threshold_mm_h": 0.5}, "1"),
        ({"rain_threshold_mm_h": 60}, "1"),
    ],
)
def test_options_flow_threshold_default_and_selector(options, expected) -> None:
    flow = MeteoSwissRadarOptionsFlow()
    flow.handler = "entry-197"
    flow.hass = MagicMock()
    flow.hass.config_entries.async_get_entry.return_value = _entry_with_options(options)
    flow.async_show_form = lambda **kwargs: kwargs
    result = _run(flow.async_step_init())
    sections = {marker.key: value for marker, value in result["data_schema"].items()}
    fields = sections["rain_detection"].schema
    marker, selector = next(iter(fields.items()))
    assert marker.key == "rain_threshold_mm_h"
    assert marker.default == expected
    assert selector.config["options"] == ["1", "0"]
    assert selector.config["translation_key"] == "rain_threshold_mm_h"
    assert selector.config["mode"] == "list"
    assert selector.config["custom_value"] is False
    assert selector.config["multiple"] is False


def test_setup_passes_zero_threshold_to_coordinator(monkeypatch) -> None:
    from custom_components.meteoswiss_radar import nowcast

    coordinator = MagicMock()
    coordinator.async_refresh = AsyncMock()
    coordinator.location_in_radar_coverage = True
    factory = MagicMock(return_value=coordinator)
    monkeypatch.setattr(nowcast, "MeteoSwissRadarNowcastCoordinator", factory)
    hass = _hass_in_switzerland()
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    entry = _entry_with_options({"rain_threshold_mm_h": 0.0})
    _run(_integration._async_setup_nowcast(
        hass, entry, MagicMock(), latitude=47.3769, longitude=8.5417,
    ))
    assert factory.call_args.kwargs["rain_threshold_mm_h"] == 0.0
    assert hass.data[_integration.DATA_NOWCAST][entry.entry_id][
        "nowcast_coordinator"
    ] is coordinator
