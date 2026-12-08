"""Assemble the remote-front ASGI app.

Wiring, top to bottom:

  - `create_protected_resource_routes` (RFC 9728) — /.well-known/oauth-protected-resource/<path>
  - `create_auth_routes` (RFC 8414 + 7591) — AS metadata, /authorize, /token,
    /register (DCR), /revoke
  - the single-user /login page
  - the protected MCP proxy, mounted at the resource path behind
    `RequireAuthMiddleware` (the spec-correct 401 + WWW-Authenticate that triggers
    Claude.ai's discovery walk)
  - app-wide `AuthenticationMiddleware(BearerAuthBackend(...))` that populates the
    request principal from the bearer token; only the proxy mount ENFORCES it.

This is a plain ASGI app: no fly, no tailscale, no Snowline platform imports. It
runs and is fully testable against a mock upstream.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.routing import Route

from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.provider import ProviderTokenVerifier
from mcp.server.auth.routes import (
    build_resource_metadata_url,
    create_auth_routes,
    create_protected_resource_routes,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions

from snowline_remote_front.config import Config
from snowline_remote_front.failover import UpstreamRouter, probe_loop, probe_once
from snowline_remote_front.login import login_routes
from snowline_remote_front.provider import RemoteFrontProvider
from snowline_remote_front.source_ip import SourceIPAllowlist
from snowline_remote_front.proxy import UpstreamProxy, build_upstream_client
from snowline_remote_front.store import InMemoryStore, SqliteStore, Store
from snowline_remote_front.tokens import AccessTokenCodec

log = logging.getLogger("snowline_remote_front.app")


def create_app(
    config: Config,
    *,
    store: Store | None = None,
    upstream_client=None,
) -> Starlette:
    """Build the ASGI app for `config`.

    `store` / `upstream_client` are injection seams for tests (an in-memory store
    and an httpx client bound to a stub upstream); in deploy both default from
    config — a SqliteStore when `store_path` is set, else in-memory, and a pooled
    upstream client with the configured connect timeout."""
    if store is None:
        store = SqliteStore(config.store_path) if config.store_path else InMemoryStore()

    # The codec both mints and verifies; `expected_resource` closes the RFC 8707
    # loop — the provider stamps this resource on every token, and verification
    # rejects a token bearing any other (or no) `res` claim.
    codec = AccessTokenCodec(
        config.signing_key, expected_resource=config.resource_url
    )
    provider = RemoteFrontProvider(
        store=store,
        codec=codec,
        issuer_url=config.issuer_url,
        subject=config.subject,
        access_ttl=config.access_ttl,
        refresh_ttl=config.refresh_ttl,
        canonical_resource=config.resource_url,
        max_clients=config.max_clients,
        allowed_redirect_hosts=config.allowed_redirect_hosts,
    )
    verifier = ProviderTokenVerifier(provider)

    issuer_url = AnyHttpUrl(config.issuer_url)
    resource_url = AnyHttpUrl(config.resource_url)

    # RFC 9728 protected-resource metadata: points Claude.ai at the AS (issuer).
    prm_routes = create_protected_resource_routes(
        resource_url=resource_url,
        authorization_servers=[issuer_url],
        resource_name="Snowline remote MCP",
    )
    # RFC 8414 AS metadata + /authorize + /token + /register (DCR) + /revoke.
    auth_routes = create_auth_routes(
        provider=provider,
        issuer_url=issuer_url,
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
    )

    # The resource-metadata URL advertised in the 401 WWW-Authenticate, so a
    # bare/expired/bad token bounces Claude.ai into the discovery walk.
    resource_metadata_url = build_resource_metadata_url(resource_url)

    # The protected proxy, gated by RequireAuthMiddleware. required_scopes=[] —
    # single resource owner, any valid token passes (scope isn't an authorization
    # axis here); the gate is simply "a valid access token, or nothing reaches
    # the tailnet". It is served as a Route at the EXACT resource path (not a
    # Mount, which would force a /mcp/ sub-path + trailing-slash redirect):
    # Starlette serves a non-function endpoint as a raw ASGI app, so the
    # auth+proxy chain runs directly on GET/POST/DELETE to /mcp.
    router = UpstreamRouter(
        config.upstream_url,
        config.standby_upstream_url,
        health_path=config.upstream_health_path,
        fail_threshold=config.fail_threshold,
        recover_threshold=config.recover_threshold,
    )
    proxy = RequireAuthMiddleware(
        UpstreamProxy(router),
        required_scopes=[],
        resource_metadata_url=resource_metadata_url,
    )

    routes = [
        *prm_routes,
        *auth_routes,
        *login_routes(provider, config.owner_password, config.owner_username),
        Route(
            config.resource_path,
            endpoint=proxy,
            methods=["GET", "POST", "DELETE"],
        ),
    ]

    @asynccontextmanager
    async def lifespan(app: Starlette):
        app.state.upstream_client = upstream_client or build_upstream_client(
            connect_timeout=config.upstream_connect_timeout
        )
        task: asyncio.Task | None = None
        if router.failover_enabled:
            client = app.state.upstream_client

            async def probe() -> bool:
                return await probe_once(
                    client, router.primary_health_url, config.probe_timeout
                )

            # The boot probe runs BEFORE serving and seeds the initial upstream.
            router.seed(await probe())
            task = asyncio.create_task(
                probe_loop(router, probe, interval=config.probe_interval),
                name="remote-front-prober",
            )
        app.state.prober_task = task
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            # Only close a client we created; an injected one is the caller's.
            if upstream_client is None:
                await app.state.upstream_client.aclose()

    middleware = [Middleware(AuthenticationMiddleware, backend=BearerAuthBackend(verifier))]
    if config.allowed_source_networks is not None:
        # Outermost, so an off-list caller is refused before token
        # verification, registration or any upstream work. Browser-facing
        # /authorize + /login and the discovery metadata stay open.
        middleware.insert(
            0,
            Middleware(
                SourceIPAllowlist,
                networks=config.allowed_source_networks,
                guarded_paths=frozenset(
                    {config.resource_path, "/token", "/register", "/revoke"}
                ),
                client_ip_header=config.client_ip_header,
            ),
        )

    app = Starlette(
        routes=routes,
        middleware=middleware,
        lifespan=lifespan,
    )
    # Expose for tests + set the injected upstream client eagerly: httpx's
    # ASGITransport does NOT run lifespan events, so an injected client (tests)
    # must be reachable without entering the lifespan. In deploy `upstream_client`
    # is None here and the lifespan builds + owns the pooled client.
    app.state.provider = provider
    app.state.store = store
    app.state.upstream_router = router
    app.state.prober_task = None
    if upstream_client is not None:
        app.state.upstream_client = upstream_client
    return app
