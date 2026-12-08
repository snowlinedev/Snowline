"""Optional standby upstream: a background prober with hysteresis.

The remote front forwards every MCP request to ONE upstream. With
`REMOTE_FRONT_STANDBY_UPSTREAM` set it has two — the PRIMARY
(`REMOTE_FRONT_UPSTREAM`) and the STANDBY — and this module decides which one
new requests go to. The policy mirrors the spoke's local failover front
(`snowline_platform.front`), reimplemented here because this package is a
separate deployable and must not import the platform:

  * **Routing is a background prober with hysteresis, never per-request.** A
    prober GETs the PRIMARY's health URL every `probe_interval` seconds
    (default 5 s, timeout 2 s). Only the primary is probed: the standby is
    where traffic goes when the primary is not answering, whatever its own
    state. A probe SUCCEEDS iff it gets HTTP 200; a non-200, a connect failure
    or a timeout is a FAILURE.
  * The current upstream flips primary→standby after `fail_threshold`
    consecutive failures (default 2, ~10 s) and back standby→primary only after
    `recover_threshold` consecutive successes (default 6, ~30 s stable) — a
    flapping primary keeps the front on the standby rather than flapping with
    it. Every flip is logged at WARNING with both counters.
  * At boot the first probe runs BEFORE the front serves anything and seeds the
    initial upstream directly (primary when it answered, standby when not) — a
    restart with the primary down must not spend the first `fail_threshold`
    probes sending requests into a dead host.

The health URL of an upstream is its `scheme://host:port` plus
`REMOTE_FRONT_UPSTREAM_HEALTH_PATH` (default `/health`) — NOT relative to the
MCP path.

With no standby configured none of this runs: `UpstreamRouter.current()`
always answers the primary and no prober task is started.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

log = logging.getLogger("snowline_remote_front.failover")

PRIMARY = "primary"
STANDBY = "standby"

DEFAULT_HEALTH_PATH = "/health"
DEFAULT_PROBE_INTERVAL = 5.0
DEFAULT_PROBE_TIMEOUT = 2.0
DEFAULT_FAIL_THRESHOLD = 2
DEFAULT_RECOVER_THRESHOLD = 6


def _utcnow() -> datetime:
    return datetime.now(UTC)


def health_url(upstream_url: str, health_path: str) -> str:
    """`scheme://host:port` of `upstream_url` + `health_path` (the MCP path of
    the upstream is dropped)."""
    parts = urlsplit(upstream_url)
    return f"{parts.scheme}://{parts.netloc}{health_path}"


class UpstreamRouter:
    """Which upstream new requests go to, plus the counters behind it.

    `seed(ok)` and `record(ok)` are the ONLY mutators and the clock is
    injected, so the hysteresis is tested without a real prober or clock.
    With `standby_url=None` the router is inert: always the primary."""

    def __init__(
        self,
        primary_url: str,
        standby_url: str | None = None,
        *,
        health_path: str = DEFAULT_HEALTH_PATH,
        fail_threshold: int = DEFAULT_FAIL_THRESHOLD,
        recover_threshold: int = DEFAULT_RECOVER_THRESHOLD,
        now: Callable[[], datetime] = _utcnow,
    ) -> None:
        self.primary_url = primary_url
        self.standby_url = standby_url
        self.health_path = health_path
        self.fail_threshold = fail_threshold
        self.recover_threshold = recover_threshold
        self._now = now
        self.upstream: str = PRIMARY
        self.primary_healthy: bool | None = None
        self.last_probe_at: datetime | None = None
        self.last_flip_at: datetime | None = None
        self.flips = 0
        self.consecutive_failures = 0
        self.consecutive_successes = 0
        self.seeded = False

    @property
    def failover_enabled(self) -> bool:
        return self.standby_url is not None

    @property
    def primary_health_url(self) -> str:
        return health_url(self.primary_url, self.health_path)

    def current(self) -> tuple[str, str]:
        """(role, url) for a request starting NOW. Read once per request."""
        if self.upstream == STANDBY and self.standby_url is not None:
            return STANDBY, self.standby_url
        return PRIMARY, self.primary_url

    def seed(self, ok: bool) -> None:
        """The boot probe: set the initial upstream straight from it (no
        hysteresis — there is no prior state to protect), and count it."""
        self._count(ok)
        if self.failover_enabled:
            self.upstream = PRIMARY if ok else STANDBY
        self.seeded = True
        log.warning(
            "remote-front: boot probe of primary %s — starting on upstream=%s",
            "ok" if ok else "FAILED",
            self.upstream,
        )

    def record(self, ok: bool) -> str | None:
        """Account one probe result; returns the new role on a flip, else
        None."""
        self._count(ok)
        if not self.failover_enabled:
            return None
        target: str | None = None
        if ok and self.upstream == STANDBY and self.consecutive_successes >= self.recover_threshold:
            target = PRIMARY
        elif not ok and self.upstream == PRIMARY and self.consecutive_failures >= self.fail_threshold:
            target = STANDBY
        if target is None:
            return None
        previous = self.upstream
        self.upstream = target
        self.flips += 1
        self.last_flip_at = self.last_probe_at
        log.warning(
            "remote-front: FLIP %s -> %s (primary %s; consecutive_failures=%d "
            "consecutive_successes=%d; flips=%d)",
            previous,
            target,
            "healthy again" if ok else "unhealthy",
            self.consecutive_failures,
            self.consecutive_successes,
            self.flips,
        )
        return target

    def _count(self, ok: bool) -> None:
        self.last_probe_at = self._now()
        self.primary_healthy = ok
        if ok:
            self.consecutive_successes += 1
            self.consecutive_failures = 0
        else:
            self.consecutive_failures += 1
            self.consecutive_successes = 0


async def probe_once(client: httpx.AsyncClient, url: str, timeout: float) -> bool:
    """One health probe: True iff HTTP 200 within the timeout."""
    try:
        resp = await client.get(url, timeout=timeout)
    except httpx.HTTPError:
        return False
    return resp.status_code == 200


async def probe_loop(
    router: UpstreamRouter,
    probe: Callable[[], Awaitable[bool]],
    *,
    interval: float,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> None:
    """Probe forever, feeding `router`. Never raises out: a bug in one
    iteration is logged and counted as a failed probe, not a dead prober."""
    while True:
        await sleep(interval)
        try:
            ok = await probe()
        except Exception:  # the prober must outlive anything
            log.exception("remote-front: probe raised; counting it as a failure")
            ok = False
        router.record(ok)
