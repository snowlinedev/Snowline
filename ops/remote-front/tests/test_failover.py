"""Optional standby upstream (failover.py): the hysteresis state machine, the
prober loop, config parsing/validation, "standby unset = no prober, same
behaviour", and proxy routing — requests go to whichever upstream is current,
an in-flight request keeps its upstream across a flip, and a failing request is
never retried on the other upstream.

Deterministic throughout: the clock, the probe and the sleep are injected; no
real sleeps, no sockets."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

import anyio
import httpx
import pytest

from snowline_remote_front.config import Config, ConfigError
from snowline_remote_front.failover import (
    PRIMARY,
    STANDBY,
    UpstreamRouter,
    health_url,
    probe_loop,
    probe_once,
)

from ._helpers import build_config, build_front, front_client, full_grant

PRIMARY_URL = "http://primary.test:8851/remote/mcp/"
STANDBY_URL = "http://standby.test:8851/remote/mcp/"


class FakeClock:
    def __init__(self) -> None:
        self.t = datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        self.t += timedelta(seconds=5)
        return self.t


def _router(**kw) -> UpstreamRouter:
    kw.setdefault("now", FakeClock())
    return UpstreamRouter(PRIMARY_URL, STANDBY_URL, **kw)


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------


def test_health_url_is_origin_plus_path_not_under_mcp_path():
    assert health_url(PRIMARY_URL, "/health") == "http://primary.test:8851/health"
    assert health_url("https://h.example/a/b", "/x/y") == "https://h.example/x/y"
    assert _router().primary_health_url == "http://primary.test:8851/health"


def test_starts_on_primary_and_seed_sets_upstream_directly():
    up = _router()
    assert up.current() == (PRIMARY, PRIMARY_URL)
    up.seed(False)  # primary down at boot: no hysteresis, straight to standby
    assert up.current() == (STANDBY, STANDBY_URL)
    assert up.seeded and up.flips == 0 and up.consecutive_failures == 1

    up2 = _router()
    up2.seed(True)
    assert up2.current() == (PRIMARY, PRIMARY_URL)


def test_fails_over_after_fail_threshold_consecutive_failures(caplog):
    up = _router()
    up.seed(True)
    assert up.record(False) is None  # 1 failure < 2
    assert up.current()[0] == PRIMARY
    with caplog.at_level(logging.WARNING, logger="snowline_remote_front.failover"):
        assert up.record(False) == STANDBY
    assert up.current() == (STANDBY, STANDBY_URL)
    assert up.flips == 1 and up.last_flip_at == up.last_probe_at
    flip = [r for r in caplog.records if "FLIP" in r.getMessage()]
    assert len(flip) == 1 and flip[0].levelno == logging.WARNING
    msg = flip[0].getMessage()
    assert "primary -> standby" in msg
    assert "consecutive_failures=2" in msg and "consecutive_successes=0" in msg
    # The log names roles, never the tailnet URLs.
    assert "primary.test" not in msg and "standby.test" not in msg


def test_a_success_resets_the_failure_run():
    up = _router()
    up.seed(True)
    for ok in (False, True, False, True, False):
        assert up.record(ok) is None
    assert up.current()[0] == PRIMARY


def test_fails_back_only_after_recover_threshold_consecutive_successes():
    up = _router()
    up.seed(False)
    for _ in range(5):
        assert up.record(True) is None
        assert up.current()[0] == STANDBY
    assert up.record(True) == PRIMARY
    assert up.current() == (PRIMARY, PRIMARY_URL)
    assert up.consecutive_successes == 6


def test_flapping_primary_keeps_the_front_on_the_standby():
    up = _router()
    up.seed(False)
    # Five good, one bad, repeatedly: never six in a row -> never fails back.
    for _ in range(4):
        for ok in (True, True, True, True, True, False):
            assert up.record(ok) is None
    assert up.current()[0] == STANDBY
    assert up.flips == 0


def test_custom_thresholds():
    up = _router(fail_threshold=1, recover_threshold=1)
    up.seed(True)
    assert up.record(False) == STANDBY
    assert up.record(True) == PRIMARY
    assert up.flips == 2


def test_without_standby_router_never_leaves_primary():
    up = UpstreamRouter(PRIMARY_URL, None, now=FakeClock())
    assert not up.failover_enabled
    up.seed(False)
    for _ in range(10):
        assert up.record(False) is None
    assert up.current() == (PRIMARY, PRIMARY_URL)


# ---------------------------------------------------------------------------
# Prober
# ---------------------------------------------------------------------------


def _probe_client(statuses: dict[str, object], seen: list[str]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        outcome = statuses.get(request.url.host, 200)
        if isinstance(outcome, Exception):
            raise outcome
        return httpx.Response(outcome, json={"status": "ok"})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_probe_once_is_true_only_on_200():
    async def run():
        seen: list[str] = []
        results = []
        for outcome in (200, 503, 404, httpx.ConnectError("down"), httpx.ReadTimeout("slow")):
            async with _probe_client({"primary.test": outcome}, seen) as client:
                results.append(
                    await probe_once(client, "http://primary.test:8851/health", 2.0)
                )
        return results, seen

    results, seen = anyio.run(run)
    assert results == [True, False, False, False, False]
    assert set(seen) == {"http://primary.test:8851/health"}


def test_probe_loop_feeds_router_and_survives_a_raising_probe(caplog):
    up = _router()
    up.seed(True)
    script = iter([True, RuntimeError("bug"), False])
    sleeps: list[float] = []

    async def probe() -> bool:
        item = next(script)
        if isinstance(item, Exception):
            raise item
        return item

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) > 3:
            raise asyncio.CancelledError

    async def run():
        with pytest.raises(asyncio.CancelledError):
            await probe_loop(up, probe, interval=5.0, sleep=sleep)

    with caplog.at_level(logging.ERROR, logger="snowline_remote_front.failover"):
        anyio.run(run)
    assert sleeps == [5.0, 5.0, 5.0, 5.0]
    # The raising probe counted as a failure: with the next real failure that
    # is two in a row -> standby.
    assert up.current()[0] == STANDBY
    assert any("probe raised" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

BASE_ENV = {
    "REMOTE_FRONT_ISSUER_URL": "https://front.example",
    "REMOTE_FRONT_UPSTREAM": PRIMARY_URL,
    "REMOTE_FRONT_OWNER_PASSWORD": "pw",
    "REMOTE_FRONT_SIGNING_KEY": "k" * 32,
}


def test_config_defaults_have_no_standby():
    cfg = Config.from_env(dict(BASE_ENV))
    assert cfg.standby_upstream_url is None
    assert cfg.upstream_health_path == "/health"
    assert (cfg.probe_interval, cfg.probe_timeout) == (5.0, 2.0)
    assert (cfg.fail_threshold, cfg.recover_threshold) == (2, 6)


def test_config_reads_every_failover_knob():
    cfg = Config.from_env(
        {
            **BASE_ENV,
            "REMOTE_FRONT_STANDBY_UPSTREAM": f"  {STANDBY_URL}  ",
            "REMOTE_FRONT_UPSTREAM_HEALTH_PATH": "/healthz",
            "REMOTE_FRONT_PROBE_INTERVAL": "3",
            "REMOTE_FRONT_PROBE_TIMEOUT": "1.5",
            "REMOTE_FRONT_FAIL_THRESHOLD": "3",
            "REMOTE_FRONT_RECOVER_THRESHOLD": "10",
        }
    )
    assert cfg.standby_upstream_url == STANDBY_URL
    assert cfg.upstream_health_path == "/healthz"
    assert (cfg.probe_interval, cfg.probe_timeout) == (3.0, 1.5)
    assert (cfg.fail_threshold, cfg.recover_threshold) == (3, 10)


@pytest.mark.parametrize(
    "overrides, needle",
    [
        ({"REMOTE_FRONT_PROBE_INTERVAL": "soon"}, "REMOTE_FRONT_PROBE_INTERVAL"),
        ({"REMOTE_FRONT_FAIL_THRESHOLD": "2.5"}, "REMOTE_FRONT_FAIL_THRESHOLD"),
        ({"REMOTE_FRONT_PROBE_INTERVAL": "0"}, "REMOTE_FRONT_PROBE_INTERVAL"),
        ({"REMOTE_FRONT_PROBE_TIMEOUT": "-1"}, "REMOTE_FRONT_PROBE_TIMEOUT"),
        ({"REMOTE_FRONT_PROBE_TIMEOUT": "nan"}, "REMOTE_FRONT_PROBE_TIMEOUT"),
        ({"REMOTE_FRONT_RECOVER_THRESHOLD": "0"}, "REMOTE_FRONT_RECOVER_THRESHOLD"),
        ({"REMOTE_FRONT_UPSTREAM_HEALTH_PATH": "health"}, "HEALTH_PATH"),
        ({"REMOTE_FRONT_UPSTREAM_HEALTH_PATH": "/health?x=1"}, "HEALTH_PATH"),
        ({"REMOTE_FRONT_STANDBY_UPSTREAM": "standby.test:8851/remote/mcp/"},
         "REMOTE_FRONT_STANDBY_UPSTREAM"),
        ({"REMOTE_FRONT_STANDBY_UPSTREAM": "ftp://standby.test/remote/mcp/"},
         "REMOTE_FRONT_STANDBY_UPSTREAM"),
        ({"REMOTE_FRONT_STANDBY_UPSTREAM": STANDBY_URL + "?a=b"},
         "REMOTE_FRONT_STANDBY_UPSTREAM"),
        ({"REMOTE_FRONT_STANDBY_UPSTREAM": PRIMARY_URL.rstrip("/")}, "same URL"),
        ({"REMOTE_FRONT_STANDBY_UPSTREAM": STANDBY_URL,
          "REMOTE_FRONT_UPSTREAM": "/remote/mcp/"}, "REMOTE_FRONT_UPSTREAM="),
    ],
)
def test_config_rejects_bad_failover_values_loudly(overrides, needle):
    with pytest.raises(ConfigError) as exc:
        Config.from_env({**BASE_ENV, **overrides})
    assert needle in str(exc.value)


# ---------------------------------------------------------------------------
# App lifespan + proxy routing
# ---------------------------------------------------------------------------


class Upstreams:
    """A MockTransport standing in for both machines: records every request
    by host, answers /health per `health`, and the MCP path per `mcp`."""

    def __init__(self, health=None, mcp=None) -> None:
        self.health = health or {}
        self.mcp = mcp or {}
        self.requests: list[tuple[str, str, str]] = []
        self.on_mcp = None

    async def handler(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        self.requests.append((request.method, host, path))
        if path == "/health":
            return httpx.Response(self.health.get(host, 200), json={"status": "ok"})
        if self.on_mcp is not None:
            await self.on_mcp()
        outcome = self.mcp.get(host, 200)
        if isinstance(outcome, Exception):
            raise outcome
        # A real stream (not pre-read `json=` content): the proxy relays it
        # with `aiter_raw`.
        return httpx.Response(
            outcome,
            headers={
                "content-type": "application/json",
                "X-Snowline-Upstream": "spoofed-by-upstream",
            },
            stream=httpx.ByteStream(json.dumps({"served_by": host}).encode()),
        )

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))

    def hits(self, host: str, path_prefix: str = "/remote/mcp") -> int:
        return sum(1 for _, h, p in self.requests if h == host and p.startswith(path_prefix))


def _failover_config(**kw) -> Config:
    return build_config(
        upstream_url=PRIMARY_URL, standby_upstream_url=STANDBY_URL, **kw
    )


async def _mcp_post(client: httpx.AsyncClient, access: str) -> httpx.Response:
    return await client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {access}"},
        json={"jsonrpc": "2.0", "method": "tools/call", "id": 1,
              "params": {"name": "pm__briefing"}},
    )


def test_standby_unset_runs_no_prober_and_routes_to_primary(caplog):
    ups = Upstreams()
    app = build_front(
        config=build_config(upstream_url=PRIMARY_URL), upstream_client=ups.client()
    )

    async def run():
        async with app.router.lifespan_context(app):
            assert app.state.prober_task is None
            assert not app.state.upstream_router.failover_enabled
            async with front_client(app) as client:
                grant = await full_grant(client)
                return await _mcp_post(client, grant["tokens"]["access_token"])

    with caplog.at_level("INFO", logger="snowline_remote_front.proxy"):
        resp = anyio.run(run)
    assert resp.status_code == 200
    assert resp.json() == {"served_by": "primary.test"}
    assert resp.headers["x-snowline-upstream"] == "primary"
    # No probe was ever sent: every upstream request was the MCP one.
    assert [r for r in ups.requests if r[2] == "/health"] == []
    assert ups.requests == [("POST", "primary.test", "/remote/mcp/")]
    caller = [r.getMessage() for r in caplog.records if r.getMessage().startswith("caller ")]
    assert len(caller) == 1 and caller[0].endswith("upstream=primary")


def test_lifespan_boot_probe_seeds_standby_and_starts_prober():
    ups = Upstreams(health={"primary.test": 503})
    app = build_front(config=_failover_config(), upstream_client=ups.client())

    async def run():
        async with app.router.lifespan_context(app):
            task = app.state.prober_task
            assert task is not None and not task.done()
            router = app.state.upstream_router
            assert router.seeded and router.current()[0] == STANDBY
            async with front_client(app) as client:
                grant = await full_grant(client)
                resp = await _mcp_post(client, grant["tokens"]["access_token"])
        assert task.cancelled()
        return resp

    resp = anyio.run(run)
    assert resp.json() == {"served_by": "standby.test"}
    assert resp.headers["x-snowline-upstream"] == "standby"
    # Only the PRIMARY is probed, at origin + /health.
    probes = [r for r in ups.requests if r[2] == "/health"]
    assert probes == [("GET", "primary.test", "/health")]


def test_requests_follow_the_current_upstream_across_flips(caplog):
    ups = Upstreams()
    app = build_front(config=_failover_config(), upstream_client=ups.client())
    router = app.state.upstream_router
    router.seed(True)

    async def run():
        out = []
        async with front_client(app) as client:
            access = (await full_grant(client))["tokens"]["access_token"]
            out.append(await _mcp_post(client, access))
            router.record(False)
            router.record(False)  # -> standby
            out.append(await _mcp_post(client, access))
            for _ in range(6):
                router.record(True)  # -> primary
            out.append(await _mcp_post(client, access))
        return out

    with caplog.at_level("INFO", logger="snowline_remote_front.proxy"):
        a, b, c = anyio.run(run)
    assert [r.json()["served_by"] for r in (a, b, c)] == [
        "primary.test", "standby.test", "primary.test"
    ]
    # The front's header wins over anything the upstream sent under that name.
    assert [r.headers.get_list("x-snowline-upstream") for r in (a, b, c)] == [
        ["primary"], ["standby"], ["primary"]
    ]
    caller = [r.getMessage() for r in caplog.records if r.getMessage().startswith("caller ")]
    assert [line.rsplit(" ", 1)[1] for line in caller] == [
        "upstream=primary", "upstream=standby", "upstream=primary"
    ]
    assert all("primary.test" not in line and "standby.test" not in line for line in caller)


def test_in_flight_request_finishes_on_its_original_upstream():
    ups = Upstreams()
    app = build_front(config=_failover_config(), upstream_client=ups.client())
    router = app.state.upstream_router
    router.seed(True)

    async def flip_mid_request():
        ups.on_mcp = None  # flip once
        router.record(False)
        router.record(False)

    async def run():
        async with front_client(app) as client:
            access = (await full_grant(client))["tokens"]["access_token"]
            ups.on_mcp = flip_mid_request
            first = await _mcp_post(client, access)
            second = await _mcp_post(client, access)
        return first, second

    first, second = anyio.run(run)
    assert router.current()[0] == STANDBY
    assert first.json()["served_by"] == "primary.test"
    assert first.headers["x-snowline-upstream"] == "primary"
    assert second.json()["served_by"] == "standby.test"


def test_failing_request_is_a_clean_502_and_never_retried_on_the_other_upstream():
    ups = Upstreams(mcp={"primary.test": httpx.ConnectError("primary.test refused")})
    app = build_front(config=_failover_config(), upstream_client=ups.client())
    app.state.upstream_router.seed(True)

    async def run():
        async with front_client(app) as client:
            access = (await full_grant(client))["tokens"]["access_token"]
            return await _mcp_post(client, access)

    resp = anyio.run(run)
    assert resp.status_code == 502
    assert resp.json()["error"] == "upstream_unavailable"
    assert resp.headers["x-snowline-upstream"] == "primary"
    assert "primary.test" not in resp.text and "standby.test" not in resp.text
    assert ups.hits("primary.test") == 1
    assert ups.hits("standby.test") == 0
