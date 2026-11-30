"""Config parsing (fail-loud on the load-bearing values) and the persistent
store's restart survival (a redeploy must not force re-adding the connector), plus
a light import-purity guard (the app never imports the platform, fly, or
tailscale)."""

from __future__ import annotations

import sys

import anyio
import pytest

from snowline_remote_front.config import Config, ConfigError
from snowline_remote_front.store import SqliteStore

from ._helpers import (
    REDIRECT_URI,
    build_config,
    build_front,
    front_client,
    full_grant,
)


def test_config_from_env_requires_load_bearing_values():
    with pytest.raises(ConfigError):
        Config.from_env({})  # nothing set
    with pytest.raises(ConfigError):
        # upstream + owner password still missing
        Config.from_env({"REMOTE_FRONT_ISSUER_URL": "https://x.fly.dev"})


def test_config_from_env_defaults_resource_and_generates_signing_key():
    cfg = Config.from_env(
        {
            "REMOTE_FRONT_ISSUER_URL": "https://x.fly.dev/",
            "REMOTE_FRONT_UPSTREAM": "http://mini.ts.net:8850/remote/mcp",
            "REMOTE_FRONT_OWNER_PASSWORD": "hunter2",
            "REMOTE_FRONT_MAX_CLIENTS": "7",
        }
    )
    assert cfg.issuer_url == "https://x.fly.dev"
    assert cfg.resource_url == "https://x.fly.dev/mcp"
    assert cfg.resource_path == "/mcp"
    # No signing key supplied → an ephemeral one is generated (never empty).
    assert cfg.signing_key
    assert cfg.max_clients == 7


def test_sqlite_prune_evicts_only_tokenless_clients(tmp_path):
    """The DCR cap's SQLite path: oldest token-LESS clients are evicted to make
    room; a client holding a live refresh token is never evicted; a store full
    of active clients reports no room."""
    import time

    from mcp.server.auth.provider import RefreshToken
    from mcp.shared.auth import OAuthClientInformationFull

    store = SqliteStore(str(tmp_path / "prune.db"))
    for i in range(3):
        store.put_client(
            OAuthClientInformationFull(
                client_id=f"client-{i}", redirect_uris=[REDIRECT_URI]
            )
        )
    # The OLDEST client holds a live refresh token — it must survive the prune.
    store.put_refresh_token(
        RefreshToken(
            token="rt-live",
            client_id="client-0",
            scopes=[],
            expires_at=int(time.time()) + 3600,
        )
    )

    # Cap 3 with 3 stored: room for one more means evicting exactly one — the
    # oldest TOKENLESS client (client-1, since client-0 is protected).
    assert store.prune_clients(3) is True
    assert store.get_client("client-0") is not None  # active — kept
    assert store.get_client("client-1") is None  # oldest tokenless — evicted
    assert store.get_client("client-2") is not None

    # Give every remaining client a token: no room can be made under cap 1.
    store.put_refresh_token(
        RefreshToken(
            token="rt-live-2",
            client_id="client-2",
            scopes=[],
            expires_at=int(time.time()) + 3600,
        )
    )
    assert store.prune_clients(1) is False


def test_sqlite_store_survives_restart(tmp_path):
    """A client registration + refresh token issued against a SqliteStore are
    still there after the app is torn down and rebuilt on the SAME file — the
    connector keeps working across a redeploy without re-auth."""
    db = str(tmp_path / "remote-front.db")
    config = build_config()

    async def _grant(app):
        async with front_client(app) as client:
            return await full_grant(client)

    app1 = build_front(config=config, store=SqliteStore(db))
    grant = anyio.run(_grant, app1)
    client_id = grant["registration"]["client_id"]
    refresh = grant["tokens"]["refresh_token"]

    # "Restart": a fresh app + fresh store object on the same DB file.
    store2 = SqliteStore(db)
    assert store2.get_client(client_id) is not None
    assert store2.get_refresh_token(refresh) is not None

    # And the reopened store can service a refresh (connector recovers post-restart).
    app2 = build_front(config=config, store=store2)

    async def _refresh(app):
        async with front_client(app) as client:
            return await client.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh,
                    "client_id": client_id,
                    "client_secret": grant["registration"]["client_secret"],
                },
            )

    resp = anyio.run(_refresh, app2)
    assert resp.status_code == 200, resp.text
    assert resp.json()["access_token"]


def test_import_purity_no_platform_fly_or_tailscale():
    # Importing the app must not drag in the Snowline platform, fly, or tailscale
    # (issue #120: zero platform code changes; fly/tailscale are DEPLOY-only).
    # Run in a FRESH interpreter — in the combined workspace test run the
    # platform's own tests have already imported `snowline_platform` into this
    # process's sys.modules, so a global check here would be polluted. A
    # subprocess isolates "what does importing THIS package pull in".
    import subprocess

    code = (
        "import sys; import snowline_remote_front; from snowline_remote_front import app;"
        "bad=[m for m in sys.modules if m.split('.')[0] in {'snowline_platform','fly','tailscale'}];"
        "assert not bad, bad; print('clean')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert "clean" in result.stdout


def test_corrupt_stored_records_read_as_absent(tmp_path, caplog):
    """A schema-drifted / truncated blob must degrade to "unknown record" — the
    recoverable path every caller already handles (re-register, re-authorize) —
    instead of raising a ValidationError that 500s the whole OAuth flow. Loudly:
    the discard is logged."""
    import logging

    from mcp.server.auth.provider import RefreshToken
    from mcp.shared.auth import OAuthClientInformationFull

    from snowline_remote_front.store import InMemoryStore

    sqlite_store = SqliteStore(str(tmp_path / "corrupt.db"))
    memory_store = InMemoryStore()
    for store in (sqlite_store, memory_store):
        store.put_client(
            OAuthClientInformationFull(client_id="c-1", redirect_uris=[REDIRECT_URI])
        )
        store.put_refresh_token(
            RefreshToken(
                token="rt-1", client_id="c-1", scopes=[], expires_at=2**31 - 1
            )
        )

    # Corrupt both records in place, the way an older model version or a
    # truncated write would leave them.
    sqlite_store._put("clients", "c-1", '{"nope": true}')
    sqlite_store._put("refresh_tokens", "rt-1", "not-json-at-all")
    memory_store._clients["c-1"] = '{"nope": true}'
    memory_store._refresh["rt-1"] = "not-json-at-all"

    with caplog.at_level(logging.WARNING):
        for store in (sqlite_store, memory_store):
            assert store.get_client("c-1") is None
            assert store.get_refresh_token("rt-1") is None
            # And the prune walk over an unreadable token row still works.
            assert store.prune_clients(1) is True
    assert "unreadable stored" in caplog.text


def _env(**extra):
    return {
        "REMOTE_FRONT_ISSUER_URL": "https://x.fly.dev",
        "REMOTE_FRONT_UPSTREAM": "http://mini:8850/remote/mcp/",
        "REMOTE_FRONT_OWNER_PASSWORD": "pw",
        **extra,
    }


def test_allowed_redirect_hosts_parse():
    assert Config.from_env(_env()).allowed_redirect_hosts is None
    assert Config.from_env(
        _env(REMOTE_FRONT_ALLOWED_REDIRECT_HOSTS=" ")
    ).allowed_redirect_hosts is None
    cfg = Config.from_env(
        _env(REMOTE_FRONT_ALLOWED_REDIRECT_HOSTS="Claude.ai, claude.com ,")
    )
    assert cfg.allowed_redirect_hosts == frozenset({"claude.ai", "claude.com"})


@pytest.mark.parametrize(
    "bad", ["https://claude.ai", "claude.ai/api", "claude.ai:443"]
)
def test_allowed_redirect_hosts_must_be_bare_hostnames(bad):
    """A scheme/path/port would never match a hostname and silently lock every
    client out — refuse it at boot instead."""
    with pytest.raises(ConfigError, match="bare hostname"):
        Config.from_env(_env(REMOTE_FRONT_ALLOWED_REDIRECT_HOSTS=bad))
