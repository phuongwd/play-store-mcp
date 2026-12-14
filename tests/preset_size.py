"""Measure wire size of tools/list and a 50-review list: full server vs triage preset.

Uses the mocked reviews.list response in tests/fixtures; makes no API calls.
Run directly to print the numbers (CODE_MODE decides the full server's surface):

    CODE_MODE=0 uv run python tests/preset_size.py
    uv run python tests/preset_size.py
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

os.environ.setdefault("PLAY_STORE_MCP_LOG_LEVEL", "CRITICAL")

from fastmcp import Client, FastMCP

from play_store_mcp import server, triage
from play_store_mcp.client import _parse_review

FIXTURE = Path(__file__).parent / "fixtures" / "reviews_list_50.json"
PACKAGE = "com.example.app"


def fixture_reviews() -> list[Any]:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return [r for r in (_parse_review(item) for item in data["reviews"]) if r is not None]


def _wire(value: Any) -> int:
    """Bytes of a value as compact JSON, the way it goes over JSON-RPC."""
    dumped = value.model_dump(by_alias=True, exclude_none=True, mode="json")
    return len(json.dumps(dumped, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


async def _measure(app: FastMCP, tool: str, args: dict[str, Any]) -> tuple[int, int, int]:
    """Return (tool count, tools/list bytes, call result bytes)."""
    fake = type("FakeClient", (), {"get_reviews": lambda *_a, **_k: fixture_reviews()})()
    async with Client(app) as client:
        tools = await client.list_tools_mcp()
        with (
            patch.object(server, "get_client_from_context", return_value=fake),
            patch.object(triage, "get_client_from_context", return_value=fake),
        ):
            result = await client.call_tool_mcp(tool, args)
    return len(tools.tools), _wire(tools), _wire(result)


def measure() -> dict[str, tuple[int, int, int]]:
    """Sizes for the full server (as configured) and the triage preset."""
    return {
        "full": asyncio.run(
            _measure(server.mcp, "get_reviews", {"package_name": PACKAGE, "max_results": 50})
        ),
        "triage": asyncio.run(_measure(triage.mcp, "reviews", {"package": PACKAGE})),
    }


if __name__ == "__main__":
    code_mode = server._code_mode_enabled()
    for name, (count, list_bytes, call_bytes) in measure().items():
        label = f"{name} (code mode)" if name == "full" and code_mode else name
        print(
            f"{label:18} tools={count:3} tools/list={list_bytes:7} B (~{list_bytes // 4} tok)"
            f"  50 reviews={call_bytes:6} B (~{call_bytes // 4} tok)"
        )
