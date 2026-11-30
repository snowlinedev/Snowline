"""The optional source-IP allowlist (REMOTE_FRONT_ALLOWED_SOURCE_CIDRS): the
machine-to-machine endpoints refuse off-list addresses; the browser-facing and
discovery endpoints never do."""

from __future__ import annotations

import ipaddress

import anyio
import httpx
import pytest

from snowline_remote_front.config import Config, ConfigError

from ._helpers import ISSUER, build_config, build_front, full_grant

NETS = (ipaddress.ip_network("160.79.104.0/21"), ipaddress.ip_network("153.61.208.0/20"))
INSIDE = "160.79.105.7"
OUTSIDE = "203.0.113.9"
HEADER = "Fly-Client-IP"


def _front(**overrides):
    return build_front(
        config=build_config(
            allowed_source_networks=NETS, client_ip_header=HEADER, **overrides
        )
    )


def _client(app, ip: str | None, *, peer: str = "172.16.0.1"):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(peer, 4000)),
        base_url=ISSUER,
        follow_redirects=False,
        headers={HEADER: ip} if ip is not None else {},
    )


async def _statuses(app, ip, **kw):
    async with _client(app, ip, **kw) as c:
        return {
            "mcp": (await c.post("/mcp", json={})).status_code,
            "token": (await c.post("/token", data={})).status_code,
            "register": (await c.post("/register", json={})).status_code,
            "revoke": (await c.post("/revoke", data={})).status_code,
            "login": (await c.get("/login")).status_code,
            "authorize": (await c.get("/authorize")).status_code,
            "as_meta": (await c.get("/.well-known/oauth-authorization-server")).status_code,
            "prm": (await c.get("/.well-known/oauth-protected-resource/mcp")).status_code,
        }


def test_off_list_address_is_refused_on_machine_endpoints_only():
    got = anyio.run(_statuses, _front(), OUTSIDE)
    assert {got[k] for k in ("mcp", "token", "register", "revoke")} == {403}
    # Browser + discovery endpoints are reached (whatever they answer, it is
    # not the allowlist's 403).
    assert got["as_meta"] == 200 and got["prm"] == 200
    assert got["login"] != 403 and got["authorize"] != 403


def test_listed_address_reaches_the_endpoints():
    got = anyio.run(_statuses, _front(), INSIDE)
    assert got["mcp"] == 401  # past the allowlist, into the bearer check
    assert 403 not in (got["token"], got["register"], got["revoke"])


def test_full_flow_from_a_listed_address():
    async def run():
        app = _front()
        async with _client(app, INSIDE) as c:
            grant = await full_grant(c)
            resp = await c.post(
                "/mcp", json={"x": 1},
                headers={"Authorization": f"Bearer {grant['tokens']['access_token']}"},
            )
            return resp.status_code

    assert anyio.run(run) == 200


def test_valid_token_from_off_list_address_is_still_refused():
    async def run():
        app = _front()
        async with _client(app, INSIDE) as c:
            token = (await full_grant(c))["tokens"]["access_token"]
        async with _client(app, OUTSIDE) as c:
            return (
                await c.post("/mcp", json={}, headers={"Authorization": f"Bearer {token}"})
            ).status_code

    assert anyio.run(run) == 403


@pytest.mark.parametrize("ip", [None, "", "not-an-ip", f"{INSIDE}, {OUTSIDE}"])
def test_missing_or_unparsable_header_fails_closed(ip):
    # The socket peer is deliberately a LISTED address: header mode must not
    # fall back to it.
    got = anyio.run(lambda: _statuses(_front(), ip, peer=INSIDE))
    assert got["mcp"] == 403


def test_duplicate_header_fails_closed():
    async def run():
        app = _front()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ISSUER
        ) as c:
            return (
                await c.post("/mcp", json={}, headers=[(HEADER, INSIDE), (HEADER, OUTSIDE)])
            ).status_code

    assert anyio.run(run) == 403


def test_ipv4_mapped_ipv6_matches_the_ipv4_range():
    got = anyio.run(_statuses, _front(), f"::ffff:{INSIDE}")
    assert got["mcp"] == 401


def test_without_header_config_the_socket_peer_is_used():
    app = build_front(config=build_config(allowed_source_networks=NETS))
    # A spoofed header is ignored when no header is configured.
    assert anyio.run(lambda: _statuses(app, INSIDE, peer=OUTSIDE))["mcp"] == 403
    assert anyio.run(lambda: _statuses(app, OUTSIDE, peer=INSIDE))["mcp"] == 401


def test_unset_means_no_restriction():
    app = build_front()
    assert anyio.run(_statuses, app, OUTSIDE)["mcp"] == 401


def _env(**extra):
    return {
        "REMOTE_FRONT_ISSUER_URL": "https://x.fly.dev",
        "REMOTE_FRONT_UPSTREAM": "http://mini:8850/remote/mcp/",
        "REMOTE_FRONT_OWNER_PASSWORD": "pw",
        **extra,
    }


def test_cidrs_parse():
    assert Config.from_env(_env()).allowed_source_networks is None
    assert Config.from_env(_env()).client_ip_header is None
    cfg = Config.from_env(
        _env(
            REMOTE_FRONT_ALLOWED_SOURCE_CIDRS="160.79.104.0/21, 153.61.208.0/20 ,",
            REMOTE_FRONT_CLIENT_IP_HEADER="Fly-Client-IP",
        )
    )
    assert cfg.allowed_source_networks == NETS
    assert cfg.client_ip_header == "Fly-Client-IP"


@pytest.mark.parametrize("bad", ["160.79.104.1/21", "nope", "160.79.104.0/33"])
def test_malformed_cidr_is_a_config_error(bad):
    with pytest.raises(ConfigError, match="ALLOWED_SOURCE_CIDRS"):
        Config.from_env(_env(REMOTE_FRONT_ALLOWED_SOURCE_CIDRS=bad))
