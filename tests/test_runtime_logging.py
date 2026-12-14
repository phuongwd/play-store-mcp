"""Tests for the shared logging setup in runtime.py."""

from __future__ import annotations

import secrets

import pytest
import structlog

from play_store_mcp import runtime


def _load_key(private_key: str) -> None:
    # The key is a local of this frame; the traceback must not print it.
    raise ValueError(f"bad key of length {len(private_key)}")


@pytest.mark.usefixtures("restore_quiet_logging")
def test_exception_traceback_does_not_render_locals(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Built at run time, so the value never shows up in the rendered source lines.
    secret = secrets.token_hex(16)
    monkeypatch.setenv("PLAY_STORE_MCP_LOG_LEVEL", "ERROR")
    runtime.configure_logging()

    try:
        _load_key(secret)
    except ValueError:
        structlog.get_logger("probe").exception("Failed to load credentials")

    err = capsys.readouterr().err
    assert "Failed to load credentials" in err
    assert "_load_key" in err  # the traceback itself is still there
    assert secret not in err


@pytest.mark.parametrize(
    ("env", "default", "expected"),
    [
        (None, "INFO", "INFO"),
        (None, "WARNING", "WARNING"),
        ("debug", "WARNING", "DEBUG"),
        (" Error ", "INFO", "ERROR"),
        ("noisy", "WARNING", "WARNING"),
    ],
)
def test_log_level_name(
    monkeypatch: pytest.MonkeyPatch, env: str | None, default: str, expected: str
) -> None:
    if env is None:
        monkeypatch.delenv("PLAY_STORE_MCP_LOG_LEVEL", raising=False)
    else:
        monkeypatch.setenv("PLAY_STORE_MCP_LOG_LEVEL", env)
    assert runtime.log_level_name(default) == expected
