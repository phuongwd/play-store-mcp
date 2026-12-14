"""Runtime shared by the full server and the presets.

Logging, the shared Play Store client, the lifespan and the HTTP runner live
here so a preset can import them without building the full tool server.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import json
import logging
import os
import sys
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, TypedDict

import structlog
import uvicorn
from fastmcp.server.dependencies import get_http_headers
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from play_store_mcp.client import PlayStoreClient, PlayStoreClientError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from fastmcp import FastMCP

LOG_LEVEL_ENV = "PLAY_STORE_MCP_LOG_LEVEL"


def log_level_name(default: str = "INFO") -> str:
    """Return the log level from PLAY_STORE_MCP_LOG_LEVEL, or ``default`` when unset."""
    name = (os.environ.get(LOG_LEVEL_ENV) or default).strip().upper()
    return name if isinstance(logging.getLevelName(name), int) else default


def configure_logging(default_level: str = "INFO") -> None:
    """Send structured logs to stderr (stdout is reserved for MCP JSON-RPC).

    Tracebacks never render local variables: a frame that handles credentials
    can hold the service account key, and the log must not repeat it.
    """
    structlog.configure(
        processors=[
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.add_log_level,
            structlog.dev.ConsoleRenderer(
                exception_formatter=structlog.dev.RichTracebackFormatter(show_locals=False)
            ),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelName(log_level_name(default_level))
        ),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
    )


configure_logging()
logger = structlog.get_logger(__name__)


def env_read_only() -> bool:
    """Return True if PLAY_STORE_MCP_READ_ONLY is set to a truthy value."""
    return os.environ.get("PLAY_STORE_MCP_READ_ONLY", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def get_client_from_context() -> PlayStoreClient:
    """Resolve a PlayStoreClient for the current request.

    Per-request credentials in the X-Google-Credentials /
    X-Google-Credentials-Base64 headers take precedence; otherwise the shared
    client from the lifespan is used.

    Raises:
        PlayStoreClientError: if credentials are invalid or unavailable.
    """
    headers = get_http_headers() or {}

    if "x-google-credentials" in headers:
        try:
            creds_json = json.loads(headers["x-google-credentials"])
        except json.JSONDecodeError as e:
            raise PlayStoreClientError(f"Invalid JSON in X-Google-Credentials header: {e}") from e
        return PlayStoreClient(credentials_json=creds_json)

    if "x-google-credentials-base64" in headers:
        try:
            creds_bytes = base64.b64decode(headers["x-google-credentials-base64"])
            creds_json = json.loads(creds_bytes.decode("utf-8"))
        except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as e:
            raise PlayStoreClientError(
                f"Invalid base64 or JSON in X-Google-Credentials-Base64 header: {e}"
            ) from e
        return PlayStoreClient(credentials_json=creds_json)

    client: PlayStoreClient | None = _shared_state.get("client")
    if client is not None:
        return client

    raise PlayStoreClientError(
        "No credentials provided. Set X-Google-Credentials or X-Google-Credentials-Base64 header, "
        "or configure server with GOOGLE_PLAY_STORE_CREDENTIALS environment variable."
    )


class AppState(TypedDict):
    """Shared state threaded through the FastMCP lifespan context.

    A TypedDict, not a dataclass, so every existing subscript access
    (``_shared_state["client"]``, including the dict-style access FastMCP's
    yielded lifespan context and the tests use) keeps working unchanged --
    this only adds mypy key-name and value-type checking, no runtime behavior
    change.
    """

    client: PlayStoreClient | None
    credentials_updated: bool


# Shared fallback client, used when a request carries no per-request
# credential header. Populated by the lifespan on startup and swapped by the
# /credentials route. Module-level so custom routes and get_client_from_context
# can reach it without depending on framework-internal context plumbing.
_shared_state: AppState = {"client": None, "credentials_updated": False}


@asynccontextmanager
async def lifespan(_server: FastMCP) -> AsyncIterator[AppState]:
    """Initialize the shared PlayStoreClient on startup."""
    logger.info("Initializing Play Store MCP Server")
    try:
        client = PlayStoreClient()
        # Validate credentials off the event loop: _get_service() does blocking
        # discovery/auth, matching the offload used by the /credentials route.
        _ = await asyncio.to_thread(client._get_service)  # noqa: SLF001
        logger.info("Play Store client initialized successfully")
        _shared_state["client"] = client
    except PlayStoreClientError as e:
        logger.warning("Play Store client initialization failed", error=str(e))
        _shared_state["client"] = None

    yield _shared_state

    logger.info("Shutting down Play Store MCP Server")


# Recommended minimum length for PLAY_STORE_MCP_ADMIN_TOKEN, below which
# run_http logs a startup warning. `openssl rand -hex 32` (the documented
# recommendation) produces a 64-char token; this is a low bar, not a target.
_MIN_ADMIN_TOKEN_LENGTH = 16


def _dns_rebinding_disabled() -> bool:
    """Return True when DNS-rebinding (Host-header) protection is disabled."""
    return bool(os.environ.get("PLAY_STORE_MCP_DISABLE_DNS_REBINDING"))


def _is_wildcard_bind(host: str) -> bool:
    """Return True if host binds all interfaces (unspecified address) or is unset."""
    if not host:
        return True
    try:
        return ipaddress.ip_address(host).is_unspecified
    except ValueError:
        return False


def run_http(transport: str, host: str, port: int, server: FastMCP) -> None:
    """Serve a network transport with DNS-rebinding (Host-header) protection.

    fastmcp v3 has no constructor-level transport security; we attach Starlette
    TrustedHostMiddleware (which is exactly Host-header validation) unless
    PLAY_STORE_MCP_DISABLE_DNS_REBINDING is set.

    Downloads are always confined to a base directory by the client (defaulting
    to the working directory when PLAY_STORE_MCP_DOWNLOAD_DIR is unset), so a
    network transport is safe to start either way. When the variable is unset we
    only warn - a network-exposed deployment should point it at a writable
    directory to control where APK/AAB downloads land, rather than defaulting to
    the process working directory (which may be read-only on some hosts).
    """
    if not os.environ.get("PLAY_STORE_MCP_DOWNLOAD_DIR"):
        logger.warning(
            "PLAY_STORE_MCP_DOWNLOAD_DIR is not set; APK/AAB downloads will be confined to "
            "the server's working directory. Set it to a writable directory to control where "
            "downloads are written on a network-exposed deployment.",
            transport=transport,
        )
    admin_token = os.environ.get("PLAY_STORE_MCP_ADMIN_TOKEN")
    if admin_token and len(admin_token) < _MIN_ADMIN_TOKEN_LENGTH:
        logger.warning(
            "PLAY_STORE_MCP_ADMIN_TOKEN is shorter than recommended; a weak token makes "
            "the /credentials endpoint's Bearer-token check easier to brute-force. Use a "
            "long random value, e.g. `openssl rand -hex 32`.",
            token_length=len(admin_token),
            recommended_minimum=_MIN_ADMIN_TOKEN_LENGTH,
        )
    middleware: list[Middleware] = []
    if not _dns_rebinding_disabled():
        allowed = ["localhost", "127.0.0.1", "[::1]"]
        if _is_wildcard_bind(host):
            # Wildcard bind: the reachable Host header is unknown, so protection
            # stays localhost-only. Remote deployments should terminate at a
            # reverse proxy and set PLAY_STORE_MCP_DISABLE_DNS_REBINDING.
            logger.warning(
                "DNS-rebinding protection allows only localhost on a wildcard bind; "
                "set PLAY_STORE_MCP_DISABLE_DNS_REBINDING=1 for remote access behind a proxy",
                host=host,
            )
        else:
            allowed.append(host)
        middleware.append(Middleware(TrustedHostMiddleware, allowed_hosts=allowed))
    # transport is constrained to the non-stdio argparse choices ("sse" /
    # "streamable-http"), both valid http_app transports; argparse types it as str.
    app = server.http_app(transport=transport, middleware=middleware)  # type: ignore[arg-type]
    uvicorn.run(app, host=host, port=port)
