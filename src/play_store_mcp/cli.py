"""Command-line entry point.

Imports the full tool server only when no preset is selected, so a preset
starts without building (and logging about) the 118-tool surface.
"""

from __future__ import annotations

import argparse
import os
from typing import TYPE_CHECKING, Any

from play_store_mcp import runtime

if TYPE_CHECKING:
    from fastmcp import FastMCP

PRESETS = ("triage",)
PRESET_ENV = "PLAY_STORE_MCP_PRESET"


def _preset_name(value: str) -> str:
    """Normalize a preset name: case and surrounding spaces do not matter."""
    return value.strip().lower()


def _env_preset(parser: argparse.ArgumentParser) -> str | None:
    """Return the preset named by PLAY_STORE_MCP_PRESET, or exit on an unknown name."""
    raw = os.environ.get(PRESET_ENV, "")
    name = _preset_name(raw)
    if not name:
        return None
    if name not in PRESETS:
        parser.error(
            f"{PRESET_ENV}={raw!r} is not a known preset (choose from: {', '.join(PRESETS)})"
        )
    return name


def _load_preset() -> tuple[FastMCP, dict[str, Any]]:
    """Return the preset server and its stdio run options, with quiet logging.

    Only warnings and errors reach stderr unless PLAY_STORE_MCP_LOG_LEVEL says
    otherwise. The fastmcp banner is off: a scheduled bot has no use for it.
    """
    level = runtime.log_level_name(default="WARNING")
    runtime.configure_logging(default_level=level)
    # PRESETS has one entry today: triage.
    from play_store_mcp.triage import mcp as app  # noqa: PLC0415

    return app, {"show_banner": False, "log_level": level}


def main(argv: list[str] | None = None) -> None:
    """Run the Play Store MCP Server."""
    parser = argparse.ArgumentParser(description="Play Store MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default=os.environ.get("MCP_TRANSPORT", "stdio"),
        help="Transport protocol (default: stdio, or set MCP_TRANSPORT env var)",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("MCP_HOST", "127.0.0.1"),
        help="Host to bind to for network transports (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("MCP_PORT", "8000")),
        help="Port to bind to for network transports (default: 8000)",
    )
    parser.add_argument(
        "--credentials",
        default=os.environ.get("GOOGLE_PLAY_STORE_CREDENTIALS"),
        help="Path to service account JSON key or JSON content (default: GOOGLE_PLAY_STORE_CREDENTIALS env var)",
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        default=runtime.env_read_only(),
        help="Disable all write operations (or set PLAY_STORE_MCP_READ_ONLY=1)",
    )
    parser.add_argument(
        "--preset",
        type=_preset_name,
        choices=PRESETS,
        default=_env_preset(parser),
        help="triage: only read tools for reviews, vitals and releases, compact output; "
        f"implies --read-only (or set {PRESET_ENV}=triage)",
    )
    args = parser.parse_args(argv)

    if args.credentials:
        os.environ["GOOGLE_PLAY_STORE_CREDENTIALS"] = args.credentials

    run_options: dict[str, Any] = {}
    if args.preset is not None:
        # A preset registers read tools only, so it is read-only by construction.
        app, run_options = _load_preset()
        read_only = True
    else:
        from play_store_mcp import server  # noqa: PLC0415

        server.set_read_only(args.read_only)
        app, read_only = server.mcp, server.READ_ONLY

    runtime.logger.info(
        "Starting Play Store MCP Server",
        transport=args.transport,
        host=args.host if args.transport != "stdio" else None,
        port=args.port if args.transport != "stdio" else None,
        read_only=read_only,
        preset=args.preset,
    )

    if args.transport == "stdio":
        app.run(transport="stdio", **run_options)
    else:
        runtime.run_http(args.transport, args.host, args.port, app)
