"""Remote-front configuration — env-driven, no secrets in code.

Every knob is an env var; `Config.from_env()` reads them once at boot. The app
logic takes a `Config` object, so tests build one explicitly and never touch the
process environment. fly.io injects the secrets (signing key, owner credential)
and the upstream/issuer URLs as ordinary env + `fly secrets` — see the runbook.
"""

from __future__ import annotations

import ipaddress
import logging
import math
import os
import secrets
from dataclasses import dataclass
from urllib.parse import urlparse, urlsplit

from snowline_remote_front.failover import (
    DEFAULT_FAIL_THRESHOLD,
    DEFAULT_HEALTH_PATH,
    DEFAULT_PROBE_INTERVAL,
    DEFAULT_PROBE_TIMEOUT,
    DEFAULT_RECOVER_THRESHOLD,
)

log = logging.getLogger("snowline_remote_front.config")


class ConfigError(ValueError):
    """A missing/malformed remote-front config value, raised at boot. We FAIL
    LOUD on the load-bearing values (issuer, upstream, owner credential) rather
    than defaulting them, because a silent default here is either an open door
    (empty owner password) or a dead endpoint (no upstream)."""


# Access tokens are deliberately SHORT-LIVED (issue #120: "short-lived bearer
# ... refresh supported so the connector doesn't need weekly re-auth"). 15
# minutes bounds the blast radius of a leaked access token; the refresh token
# (30 days) is what keeps an idle connector working without a manual re-auth.
DEFAULT_ACCESS_TTL = 900
DEFAULT_REFRESH_TTL = 60 * 60 * 24 * 30

# The single fixed resource owner's subject id (RFC 7662/9068 `sub`). Single-user
# by design — there is no user database; the "login" step is one fixed credential.
DEFAULT_SUBJECT = "owner"

# Bound the CONNECT to the upstream so a down primary / severed tailnet fails
# fast with a clean 502 instead of hanging (issue #120 acceptance: "the front
# returns clean upstream errors, not hangs"). The READ timeout is intentionally
# unbounded (see proxy.py) so a long-lived SSE stream is not cut off.
DEFAULT_UPSTREAM_CONNECT_TIMEOUT = 10.0

# Cap on STORED client registrations (open DCR + a public endpoint = a
# disk-fill vector on the fly volume otherwise). At the cap the store evicts
# the oldest client with no live refresh token; if every stored client is
# active, new registrations are refused. 256 is orders of magnitude beyond a
# single owner's real connector count while keeping worst-case disk use tiny.
DEFAULT_MAX_CLIENTS = 256


def _parse_hosts(raw: str) -> frozenset[str] | None:
    """Comma-separated hostnames -> a lowercase set; blank/unset -> None (no
    restriction). A value with a scheme, path or port is a config error: the
    list is HOSTS, and a silently-never-matching entry would lock every client
    out."""
    hosts = [h.strip().lower() for h in raw.split(",") if h.strip()]
    if not hosts:
        return None
    for host in hosts:
        if any(ch in host for ch in "/:@ "):
            raise ConfigError(
                f"REMOTE_FRONT_ALLOWED_REDIRECT_HOSTS entry {host!r} must be a "
                "bare hostname (no scheme, port or path)"
            )
    return frozenset(hosts)


def _parse_cidrs(
    raw: str,
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] | None:
    """Comma-separated CIDR ranges (or single addresses) -> networks;
    blank/unset -> None (no restriction). A malformed entry is a config error:
    a typo must not silently become "nobody" or "everybody"."""
    entries = [e.strip() for e in raw.split(",") if e.strip()]
    if not entries:
        return None
    networks = []
    for entry in entries:
        try:
            networks.append(ipaddress.ip_network(entry, strict=True))
        except ValueError as exc:
            raise ConfigError(
                f"REMOTE_FRONT_ALLOWED_SOURCE_CIDRS entry {entry!r} is not a "
                f"valid CIDR range ({exc})"
            ) from None
    return tuple(networks)


def _check_upstream_url(key: str, value: str) -> None:
    """An upstream that the prober derives a health URL from must be an
    absolute http(s) URL with a host and no query/fragment."""
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError(f"{key}={value!r} is not an absolute http(s) URL")
    if parts.query or parts.fragment:
        raise ConfigError(f"{key}={value!r} must not carry a query or fragment")


@dataclass(frozen=True)
class Config:
    # The public OAuth issuer / authorization-server base URL, fly-terminated
    # TLS (e.g. https://snowline-remote.fly.dev). AS metadata + /authorize +
    # /token + /register hang off this.
    issuer_url: str
    # The MCP resource URL Claude.ai is pointed at as a connector (RFC 9728
    # resource identifier), e.g. https://snowline-remote.fly.dev/mcp. Defaults to
    # issuer_url + "/mcp".
    resource_url: str
    # The upstream gateway surface over the tailnet, e.g.
    # http://mini.tailXXXX.ts.net:8850/remote/mcp. Config, NOT hardwired `main`
    # (issue #120 §4): point it at a dedicated read-heavy surface.
    upstream_url: str
    # The single fixed resource-owner credential checked at the /login step.
    owner_password: str
    # HMAC key that signs (and locally verifies) access tokens. A fly secret in
    # deploy; an ephemeral per-process key is generated with a WARNING if unset
    # (fine for local/dev — refresh tokens live in the store, so even a rotated
    # signing key doesn't force a re-auth: a stale access token 401s, the client
    # refreshes, and gets a token under the new key).
    signing_key: str
    # Optional username the /login step ALSO requires (unset → password-only).
    owner_username: str | None = None
    subject: str = DEFAULT_SUBJECT
    access_ttl: int = DEFAULT_ACCESS_TTL
    refresh_ttl: int = DEFAULT_REFRESH_TTL
    upstream_connect_timeout: float = DEFAULT_UPSTREAM_CONNECT_TIMEOUT
    # Path to a SQLite file for the persistent store (client registrations +
    # refresh tokens). Unset → in-memory store (tests, and the accepted "lose
    # live sessions on restart" degradation if no volume is attached). With a fly
    # volume the file persists, so restarting the app never forces re-adding the
    # connector (issue #120 acceptance).
    store_path: str | None = None
    # Cap on stored DCR client registrations (see DEFAULT_MAX_CLIENTS).
    max_clients: int = DEFAULT_MAX_CLIENTS
    # Redirect HOSTS allowed to register / use an OAuth client
    # (REMOTE_FRONT_ALLOWED_REDIRECT_HOSTS, comma-separated, e.g.
    # "claude.ai,claude.com"). None (unset) keeps registration open to any
    # redirect URI. Listed hosts must use https; listing `localhost` also
    # admits http loopback redirects (CLI clients).
    allowed_redirect_hosts: frozenset[str] | None = None
    # Source address ranges allowed to call the machine-to-machine endpoints
    # (the MCP resource, /token, /register, /revoke) —
    # REMOTE_FRONT_ALLOWED_SOURCE_CIDRS, comma-separated CIDRs. None (unset)
    # = no restriction. /authorize, /login and discovery are never restricted
    # (the owner's browser reaches them). See source_ip.py.
    allowed_source_networks: (
        tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] | None
    ) = None
    # Header carrying the real client address when a trusted proxy fronts the
    # app (REMOTE_FRONT_CLIENT_IP_HEADER; fly.io: Fly-Client-IP). Unset → the
    # socket peer. Only name a header the proxy itself sets.
    client_ip_header: str | None = None
    # Optional STANDBY upstream (REMOTE_FRONT_STANDBY_UPSTREAM): a second
    # machine serving the same surface. None (unset) = single upstream, no
    # prober — exactly the pre-failover behaviour. See failover.py.
    standby_upstream_url: str | None = None
    # Probe path on each upstream's scheme://host:port (NOT under the MCP path).
    upstream_health_path: str = DEFAULT_HEALTH_PATH
    probe_interval: float = DEFAULT_PROBE_INTERVAL
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT
    fail_threshold: int = DEFAULT_FAIL_THRESHOLD
    recover_threshold: int = DEFAULT_RECOVER_THRESHOLD

    def __post_init__(self) -> None:
        # Failover knobs are validated whether or not a standby is set, so a
        # typo is caught at boot rather than on the day the standby is added.
        if not self.upstream_health_path.startswith("/"):
            raise ConfigError(
                f"REMOTE_FRONT_UPSTREAM_HEALTH_PATH={self.upstream_health_path!r} "
                "must be an absolute path starting with '/'"
            )
        if any(ch in self.upstream_health_path for ch in "?# "):
            raise ConfigError(
                f"REMOTE_FRONT_UPSTREAM_HEALTH_PATH={self.upstream_health_path!r} "
                "must be a bare path (no query, fragment or spaces)"
            )
        if not all(
            math.isfinite(v) and v > 0 for v in (self.probe_interval, self.probe_timeout)
        ):
            raise ConfigError(
                "REMOTE_FRONT_PROBE_INTERVAL and REMOTE_FRONT_PROBE_TIMEOUT must be "
                "finite numbers > 0"
            )
        if self.fail_threshold < 1 or self.recover_threshold < 1:
            raise ConfigError(
                "REMOTE_FRONT_FAIL_THRESHOLD and REMOTE_FRONT_RECOVER_THRESHOLD must be >= 1"
            )
        if self.standby_upstream_url is not None:
            _check_upstream_url("REMOTE_FRONT_UPSTREAM", self.upstream_url)
            _check_upstream_url("REMOTE_FRONT_STANDBY_UPSTREAM", self.standby_upstream_url)
            if self.standby_upstream_url.rstrip("/") == self.upstream_url.rstrip("/"):
                raise ConfigError(
                    "REMOTE_FRONT_STANDBY_UPSTREAM is the same URL as "
                    "REMOTE_FRONT_UPSTREAM — a standby must be a different machine"
                )

    @property
    def resource_path(self) -> str:
        """The path component of `resource_url` — where the protected MCP proxy
        is mounted (e.g. "/mcp")."""
        return urlparse(self.resource_url).path or "/mcp"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Config":
        env = dict(os.environ if env is None else env)

        def required(key: str) -> str:
            val = env.get(key, "").strip()
            if not val:
                raise ConfigError(
                    f"{key} is required (see docs/ops/remote-front-runbook.md)"
                )
            return val

        def number(key: str, default, cast):
            raw = env.get(key, "").strip()
            if not raw:
                return default
            try:
                return cast(raw)
            except ValueError:
                raise ConfigError(f"{key}={raw!r} is not a valid number") from None

        issuer = required("REMOTE_FRONT_ISSUER_URL").rstrip("/")
        resource = env.get("REMOTE_FRONT_RESOURCE_URL", "").strip() or f"{issuer}/mcp"
        upstream = required("REMOTE_FRONT_UPSTREAM")
        owner_password = required("REMOTE_FRONT_OWNER_PASSWORD")

        signing_key = env.get("REMOTE_FRONT_SIGNING_KEY", "").strip()
        if not signing_key:
            signing_key = secrets.token_urlsafe(48)
            log.warning(
                "REMOTE_FRONT_SIGNING_KEY unset — generated an ephemeral signing "
                "key. Access tokens issued now become invalid on the next "
                "restart (clients recover via refresh token). Set a fly secret "
                "for stable access tokens."
            )

        return cls(
            issuer_url=issuer,
            resource_url=resource,
            upstream_url=upstream,
            owner_password=owner_password,
            signing_key=signing_key,
            owner_username=env.get("REMOTE_FRONT_OWNER_USERNAME", "").strip() or None,
            subject=env.get("REMOTE_FRONT_SUBJECT", "").strip() or DEFAULT_SUBJECT,
            access_ttl=int(env.get("REMOTE_FRONT_ACCESS_TTL") or DEFAULT_ACCESS_TTL),
            refresh_ttl=int(env.get("REMOTE_FRONT_REFRESH_TTL") or DEFAULT_REFRESH_TTL),
            upstream_connect_timeout=float(
                env.get("REMOTE_FRONT_UPSTREAM_CONNECT_TIMEOUT")
                or DEFAULT_UPSTREAM_CONNECT_TIMEOUT
            ),
            store_path=env.get("REMOTE_FRONT_STORE_PATH", "").strip() or None,
            allowed_redirect_hosts=_parse_hosts(
                env.get("REMOTE_FRONT_ALLOWED_REDIRECT_HOSTS", "")
            ),
            max_clients=int(
                env.get("REMOTE_FRONT_MAX_CLIENTS") or DEFAULT_MAX_CLIENTS
            ),
            allowed_source_networks=_parse_cidrs(
                env.get("REMOTE_FRONT_ALLOWED_SOURCE_CIDRS", "")
            ),
            client_ip_header=env.get("REMOTE_FRONT_CLIENT_IP_HEADER", "").strip()
            or None,
            standby_upstream_url=env.get("REMOTE_FRONT_STANDBY_UPSTREAM", "").strip()
            or None,
            upstream_health_path=env.get("REMOTE_FRONT_UPSTREAM_HEALTH_PATH", "").strip()
            or DEFAULT_HEALTH_PATH,
            probe_interval=number(
                "REMOTE_FRONT_PROBE_INTERVAL", DEFAULT_PROBE_INTERVAL, float
            ),
            probe_timeout=number(
                "REMOTE_FRONT_PROBE_TIMEOUT", DEFAULT_PROBE_TIMEOUT, float
            ),
            fail_threshold=number(
                "REMOTE_FRONT_FAIL_THRESHOLD", DEFAULT_FAIL_THRESHOLD, int
            ),
            recover_threshold=number(
                "REMOTE_FRONT_RECOVER_THRESHOLD", DEFAULT_RECOVER_THRESHOLD, int
            ),
        )
