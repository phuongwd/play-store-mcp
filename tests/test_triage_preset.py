"""Tests for the triage preset: tool surface, compact output, filters, vitals."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
import structlog
from fastmcp import Client

from play_store_mcp import cli, runtime, server, triage
from play_store_mcp.client import PlayStoreClient, PlayStoreClientError
from play_store_mcp.models import Review, TrackReleaseSummary
from tests import preset_size

if TYPE_CHECKING:
    from collections.abc import Iterator

PACKAGE = "com.example.app"


def _review(**overrides: Any) -> Review:
    fields: dict[str, Any] = {
        "review_id": "r1",
        "author_name": "A",
        "star_rating": 2,
        "comment": "Crashes on start",
        "language": "de_DE",
        "device": "a52q",
        "android_version": "34",
        "app_version_code": 51200,
        "app_version_name": "5.12.0",
        "last_modified": datetime(2026, 12, 10, 8, 0, tzinfo=UTC),
    }
    fields.update(overrides)
    return Review(**fields)


def _call(tool: str, args: dict[str, Any], fake: Any) -> Any:
    async def run() -> Any:
        async with Client(triage.mcp) as client:
            with patch.object(triage, "get_client_from_context", return_value=fake):
                return await client.call_tool_mcp(tool, args)

    return asyncio.run(run())


def _call_json(tool: str, args: dict[str, Any], fake: Any) -> Any:
    result = _call(tool, args, fake)
    assert not result.isError, result.content[0].text
    assert result.structuredContent is None
    return json.loads(result.content[0].text)


# ---------------------------------------------------------------------------
# Tool surface
# ---------------------------------------------------------------------------


def test_preset_exposes_only_read_tools_without_output_schema() -> None:
    async def run() -> Any:
        async with Client(triage.mcp) as client:
            return await client.list_tools_mcp()

    tools = asyncio.run(run()).tools
    assert sorted(t.name for t in tools) == ["releases", "review", "reviews", "vitals"]
    for tool in tools:
        assert tool.outputSchema is None
        assert len(tool.description or "") <= 120
        # No nullable anyOf wrappers: every parameter is a single plain type.
        for spec in tool.inputSchema["properties"].values():
            assert "anyOf" not in spec


@pytest.fixture
def _no_preset_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("PLAY_STORE_MCP_PRESET", raising=False)
    monkeypatch.delenv("PLAY_STORE_MCP_LOG_LEVEL", raising=False)
    yield
    # main() reconfigured logging for the preset; put the suite's quiet level back.
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))


@pytest.mark.usefixtures("_no_preset_env")
def test_main_preset_runs_triage_server_quietly(capsys: pytest.CaptureFixture[str]) -> None:
    with (
        patch.object(triage.mcp, "run") as triage_run,
        patch.object(server.mcp, "run") as full_run,
    ):
        cli.main(["--preset", "triage"])
    triage_run.assert_called_once_with(transport="stdio", show_banner=False, log_level="WARNING")
    full_run.assert_not_called()
    # Default under the preset: warnings and errors only.
    log = structlog.get_logger("probe")
    log.info("info-line")
    log.warning("warning-line")
    err = capsys.readouterr().err
    assert "info-line" not in err
    assert "Starting Play Store MCP Server" not in err
    assert "warning-line" in err


@pytest.mark.usefixtures("_no_preset_env")
def test_main_preset_log_level_env_turns_on_debug(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLAY_STORE_MCP_LOG_LEVEL", "debug")
    with patch.object(triage.mcp, "run") as triage_run:
        cli.main(["--preset", "triage"])
    triage_run.assert_called_once_with(transport="stdio", show_banner=False, log_level="DEBUG")


@pytest.mark.usefixtures("_no_preset_env")
def test_main_preset_network_transport_serves_triage() -> None:
    with patch.object(runtime, "run_http") as run_http:
        cli.main(["--preset", "triage", "--transport", "streamable-http"])
    run_http.assert_called_once_with("streamable-http", "127.0.0.1", 8000, triage.mcp)


@pytest.mark.usefixtures("_no_preset_env")
@pytest.mark.parametrize("value", ["triage", "Triage", " TRIAGE "])
def test_main_preset_from_env_ignores_case(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("PLAY_STORE_MCP_PRESET", value)
    with (
        patch.object(triage.mcp, "run") as triage_run,
        patch.object(server.mcp, "run") as full_run,
    ):
        cli.main([])
    triage_run.assert_called_once()
    full_run.assert_not_called()


@pytest.mark.usefixtures("_no_preset_env")
def test_main_preset_flag_ignores_case() -> None:
    with patch.object(triage.mcp, "run") as triage_run:
        cli.main(["--preset", "Triage"])
    triage_run.assert_called_once()


@pytest.mark.usefixtures("_no_preset_env")
def test_main_unknown_preset_env_fails_fast(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PLAY_STORE_MCP_PRESET", "triag")
    with (
        patch.object(triage.mcp, "run") as triage_run,
        patch.object(server.mcp, "run") as full_run,
        pytest.raises(SystemExit) as exc,
    ):
        cli.main([])
    assert exc.value.code == 2
    assert "PLAY_STORE_MCP_PRESET='triag' is not a known preset (choose from: triage)" in (
        capsys.readouterr().err
    )
    triage_run.assert_not_called()
    full_run.assert_not_called()


@pytest.mark.usefixtures("_no_preset_env")
def test_main_unknown_preset_flag_fails_fast() -> None:
    with patch.object(server.mcp, "run") as full_run, pytest.raises(SystemExit) as exc:
        cli.main(["--preset", "lean"])
    assert exc.value.code == 2
    full_run.assert_not_called()


def test_preset_import_does_not_build_full_server() -> None:
    """The entry point and the triage server load without importing server.py."""
    code = (
        "import sys\n"
        "import play_store_mcp\n"
        "from play_store_mcp import triage\n"
        "assert 'play_store_mcp.server' not in sys.modules, 'full server was built'\n"
    )
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("PLAY_STORE_MCP_", "CODE_MODE"))
    }
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=False
    )
    assert result.returncode == 0, result.stderr
    assert "code-mode" not in result.stderr


def test_main_without_preset_runs_full_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PLAY_STORE_MCP_PRESET", raising=False)
    monkeypatch.delenv("PLAY_STORE_MCP_READ_ONLY", raising=False)
    monkeypatch.setattr(server, "READ_ONLY", False)
    with patch.object(server.mcp, "run") as full_run:
        server.main([])
    full_run.assert_called_once_with(transport="stdio")
    assert server.READ_ONLY is False


# ---------------------------------------------------------------------------
# Reviews: trimming, compact rows, filters
# ---------------------------------------------------------------------------


def test_trim_collapses_whitespace_and_cuts() -> None:
    assert triage._trim("\tHello\n  world", 300) == "Hello world"
    assert triage._trim("abcdefghij", 8) == "abcde..."
    assert triage._trim("abcdefghij", 0) == "abcdefghij"


def test_review_row_fields() -> None:
    row = triage.review_row(_review(developer_reply="Thanks"))
    assert dict(zip(triage._REVIEW_COLS, row, strict=True)) == {
        "id": "r1",
        "stars": 2,
        "date": "2026-12-10",
        "lang": "de_DE",
        "ver": "5.12.0",
        "vc": 51200,
        "device": "a52q",
        "sdk": 34,
        "replied": True,
        "text": "Crashes on start",
    }


def test_review_row_non_numeric_os_and_no_date() -> None:
    row = triage.review_row(_review(android_version=None, last_modified=None))
    assert row[triage._REVIEW_COLS.index("sdk")] is None
    assert row[triage._REVIEW_COLS.index("date")] is None
    assert row[triage._REVIEW_COLS.index("replied")] is False


@pytest.mark.parametrize(
    ("kwargs", "expected_ids"),
    [
        ({}, ["a", "b", "c"]),
        ({"stars": (1, 2)}, ["a", "b"]),
        ({"version": "5.11.0"}, ["c"]),
        ({"version": "51200"}, ["a", "b"]),
        ({"lang": "de"}, ["a"]),
        ({"lang": "EN"}, ["b", "c"]),
        ({"since": "2026-12-09"}, ["a", "b"]),
        ({"since": "2026-12-09T12:00:00Z"}, ["a", "b"]),
        ({"stars": (1,), "lang": "de"}, []),
    ],
)
def test_filter_reviews(kwargs: dict[str, Any], expected_ids: list[str]) -> None:
    reviews = [
        _review(review_id="a", star_rating=2, language="de_DE"),
        _review(
            review_id="b",
            star_rating=1,
            language="en",
            last_modified=datetime(2026, 12, 9, tzinfo=UTC),
        ),
        _review(
            review_id="c",
            star_rating=5,
            language="en_GB",
            app_version_name="5.11.0",
            app_version_code=51100,
            last_modified=datetime(2026, 12, 1, tzinfo=UTC),
        ),
    ]
    assert [r.review_id for r in triage.filter_reviews(reviews, **kwargs)] == expected_ids


def test_filter_reviews_rejects_bad_since() -> None:
    with pytest.raises(ValueError, match="since must be a date"):
        triage.filter_reviews([_review()], since="last week")


def test_reviews_tool_on_50_review_fixture() -> None:
    fake = MagicMock()
    fake.get_reviews.return_value = preset_size.fixture_reviews()
    data = _call_json("reviews", {"package": PACKAGE}, fake)

    fake.get_reviews.assert_called_once_with(package_name=PACKAGE, max_results=50)
    assert data["cols"] == triage._REVIEW_COLS
    assert len(data["rows"]) == 50
    text_at = triage._REVIEW_COLS.index("text")
    assert all(len(row[text_at]) <= triage.DEFAULT_MAX_CHARS for row in data["rows"])
    assert any(row[text_at].endswith("...") for row in data["rows"])
    assert not any(row[text_at].startswith("\t") for row in data["rows"])


def test_reviews_tool_with_filter_fetches_the_week_then_limits() -> None:
    fake = MagicMock()
    fake.get_reviews.return_value = [
        _review(review_id=str(i), star_rating=1 + i % 5) for i in range(20)
    ]
    data = _call_json("reviews", {"package": PACKAGE, "stars": [1], "limit": 3}, fake)

    fake.get_reviews.assert_called_once_with(package_name=PACKAGE, max_results=500)
    assert [row[0] for row in data["rows"]] == ["0", "5", "10"]


def test_reviews_tool_bad_since_is_a_tool_error() -> None:
    fake = MagicMock()
    fake.get_reviews.return_value = [_review()]
    assert _call("reviews", {"package": PACKAGE, "since": "yesterday"}, fake).isError


def test_review_tool_returns_full_text_and_reply() -> None:
    fake = MagicMock()
    fake.get_review.return_value = _review(
        comment="x" * 1000,
        developer_reply="Thanks",
        developer_reply_time=datetime(2026, 12, 11, tzinfo=UTC),
    )
    data = _call_json("review", {"package": PACKAGE, "review_id": "r1"}, fake)

    fake.get_review.assert_called_once_with(package_name=PACKAGE, review_id="r1")
    assert len(data["text"]) == 1000
    assert data["replied"] is True
    assert data["reply"] == "Thanks"
    assert data["replyDate"] == "2026-12-11"


def test_review_tool_without_reply_has_no_reply_keys() -> None:
    fake = MagicMock()
    fake.get_review.return_value = _review()
    data = _call_json("review", {"package": PACKAGE, "review_id": "r1"}, fake)
    assert "reply" not in data
    assert data["replied"] is False


# ---------------------------------------------------------------------------
# Releases
# ---------------------------------------------------------------------------


def test_releases_tool_compact_rows() -> None:
    fake = MagicMock()
    fake.list_track_releases.return_value = [
        TrackReleaseSummary(
            release_name="5.12.0",
            track="production",
            lifecycle_state="PUBLISHED",
            active_artifacts=[{"versionCode": 51201}, {"versionCode": 51200}],
        ),
        TrackReleaseSummary(release_name="5.13.0", lifecycle_state="IN_REVIEW"),
    ]
    data = _call_json("releases", {"package": PACKAGE}, fake)

    fake.list_track_releases.assert_called_once_with(PACKAGE, "production")
    assert data == {
        "cols": ["name", "state", "vcs"],
        "rows": [["5.12.0", "PUBLISHED", [51200, 51201]], ["5.13.0", "IN_REVIEW", []]],
    }


# ---------------------------------------------------------------------------
# Vitals
# ---------------------------------------------------------------------------


def _row(metrics: dict[str, str], version_code: str | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {
        "startTime": {"year": 2026, "month": 12, "day": 12, "timeZone": {"id": "LA"}},
        "metrics": [{"metric": k, "decimalValue": {"value": v}} for k, v in metrics.items()],
    }
    if version_code is not None:
        row["dimensions"] = [{"dimension": "versionCode", "int64Value": version_code}]
    return row


def _crash(rate: str, users: str, vc: str | None = None) -> dict[str, Any]:
    metrics = {
        "crashRate28dUserWeighted": rate,
        "userPerceivedCrashRate28dUserWeighted": "0.001",
        "distinctUsers": users,
    }
    return _row(metrics, vc)


def _anr(rate: str, vc: str | None = None) -> dict[str, Any]:
    metrics = {
        "anrRate28dUserWeighted": rate,
        "userPerceivedAnrRate28dUserWeighted": "0.0004",
        "distinctUsers": "1",
    }
    return _row(metrics, vc)


def test_summarize_vitals_overall_and_top_versions() -> None:
    summary = triage.summarize_vitals(
        crash_all=[_crash("0.0123456", "9000")],
        anr_all=[_anr("0.002")],
        crash_by_vc=[
            _crash("0.01", "100", "51100"),
            _crash("0.02", "8000", "51200"),
            _crash("0.03", "900", "51101"),
        ],
        anr_by_vc=[_anr("0.004", "51200"), _anr("0.005", "51100")],
        versions=2,
    )
    assert summary["day"] == "2026-12-12"
    assert summary["all"] == {"crash": 0.01235, "uCrash": 0.001, "anr": 0.002, "uAnr": 0.0004}
    assert summary["cols"] == triage._VITALS_COLS
    assert summary["rows"] == [
        [51200, 8000, 0.02, 0.001, 0.004, 0.0004],
        [51101, 900, 0.03, 0.001, None, None],
    ]


def test_summarize_vitals_empty() -> None:
    summary = triage.summarize_vitals([], [], [], [], versions=5)
    assert summary["day"] is None
    assert summary["rows"] == []
    assert summary["all"]["crash"] is None


def test_vitals_tool_queries_overall_and_per_version() -> None:
    fake = MagicMock()
    fake.query_vitals.side_effect = [
        [_crash("0.01", "10")],
        [_anr("0.002")],
        [_crash("0.01", "10", "51200")],
        [_anr("0.002", "51200")],
    ]
    data = _call_json("vitals", {"package": PACKAGE}, fake)

    kinds = [
        (c.args[1], c.args[3] if len(c.args) > 3 else None)
        for c in fake.query_vitals.call_args_list
    ]
    assert kinds == [
        ("crash", None),
        ("anr", None),
        ("crash", ["versionCode"]),
        ("anr", ["versionCode"]),
    ]
    assert data["rows"] == [[51200, 10, 0.01, 0.001, 0.002, 0.0004]]


# ---------------------------------------------------------------------------
# Client: Reporting API query and credential reuse
# ---------------------------------------------------------------------------

_LATEST_END = {"year": 2026, "month": 3, "day": 1, "hours": 0, "timeZone": {"id": "LA"}}


@pytest.fixture
def reporting() -> Any:
    """A client whose androidpublisher and Reporting API services are mocks."""
    creds = MagicMock()
    services = {"androidpublisher": MagicMock(), "playdeveloperreporting": MagicMock()}
    with (
        patch(
            "play_store_mcp.client.service_account.Credentials.from_service_account_info",
            return_value=creds,
        ) as from_info,
        patch("play_store_mcp.client.build", side_effect=lambda api, *_a, **_k: services[api]),
    ):
        client = PlayStoreClient(credentials_json={"type": "service_account"})
        yield client, services["playdeveloperreporting"], creds, from_info


def test_query_vitals_uses_latest_daily_day(reporting: Any) -> None:
    client, service, creds, from_info = reporting
    crashrate = service.vitals.return_value.crashrate.return_value
    crashrate.get.return_value.execute.return_value = {
        "freshnessInfo": {
            "freshnesses": [
                {"aggregationPeriod": "HOURLY", "latestEndTime": {"year": 2026}},
                {"aggregationPeriod": "DAILY", "latestEndTime": _LATEST_END},
            ]
        }
    }
    crashrate.query.return_value.execute.return_value = {"rows": [{"metrics": []}]}

    rows = client.query_vitals(PACKAGE, "crash", ["crashRate"], ["versionCode"])

    assert rows == [{"metrics": []}]
    name = f"apps/{PACKAGE}/crashRateMetricSet"
    crashrate.get.assert_called_once_with(name=name)
    body = crashrate.query.call_args.kwargs["body"]
    assert crashrate.query.call_args.kwargs["name"] == name
    assert body["timelineSpec"] == {
        "aggregationPeriod": "DAILY",
        "startTime": {"year": 2026, "month": 2, "day": 28, "timeZone": {"id": "LA"}},
        "endTime": {"year": 2026, "month": 3, "day": 1, "timeZone": {"id": "LA"}},
    }
    assert body["metrics"] == ["crashRate"]
    assert body["dimensions"] == ["versionCode"]
    creds.with_scopes.assert_called_once_with(
        ["https://www.googleapis.com/auth/playdeveloperreporting"]
    )
    # The key is read once, even though two services are built from it.
    from_info.assert_called_once()


def test_query_vitals_anr_uses_anr_metric_set(reporting: Any) -> None:
    client, service, _, _ = reporting
    anrrate = service.vitals.return_value.anrrate.return_value
    anrrate.get.return_value.execute.return_value = {
        "freshnessInfo": {
            "freshnesses": [{"aggregationPeriod": "DAILY", "latestEndTime": _LATEST_END}]
        }
    }
    anrrate.query.return_value.execute.return_value = {}

    assert client.query_vitals(PACKAGE, "anr", ["anrRate"]) == []
    anrrate.get.assert_called_once_with(name=f"apps/{PACKAGE}/anrRateMetricSet")


def test_query_vitals_without_daily_freshness_errors(reporting: Any) -> None:
    client, service, _, _ = reporting
    service.vitals.return_value.crashrate.return_value.get.return_value.execute.return_value = {}
    with pytest.raises(PlayStoreClientError, match="no DAILY data"):
        client.query_vitals(PACKAGE, "crash", ["crashRate"])


@pytest.mark.parametrize(
    ("package", "kind", "message"),
    [(PACKAGE, "memory", "Unknown vitals kind"), ("bad/../name", "crash", "Invalid package")],
)
def test_query_vitals_rejects_bad_input(
    reporting: Any, package: str, kind: str, message: str
) -> None:
    client, _, _, _ = reporting
    with pytest.raises(PlayStoreClientError, match=message):
        client.query_vitals(package, kind, ["crashRate"])


def test_credentials_from_one_shot_file_are_read_once(tmp_path: Any) -> None:
    """A key fed through a pipe (/dev/fd/N) can be read once; both services must work."""
    key_file = tmp_path / "key.json"
    key_file.write_text(json.dumps({"type": "service_account"}), encoding="utf-8")
    with (
        patch(
            "play_store_mcp.client.service_account.Credentials.from_service_account_info"
        ) as from_info,
        patch("play_store_mcp.client.build"),
    ):
        client = PlayStoreClient(credentials_json=str(key_file))
        client._get_service()
        key_file.unlink()
        client._get_reporting_service()
    from_info.assert_called_once()


# ---------------------------------------------------------------------------
# Size: the point of the preset
# ---------------------------------------------------------------------------


def test_preset_is_much_smaller_than_full_server(capsys: pytest.CaptureFixture[str]) -> None:
    sizes = preset_size.measure()
    _, full_list, full_call = sizes["full"]
    triage_tools, triage_list, triage_call = sizes["triage"]
    with capsys.disabled():
        print(f"\nsizes (count, tools/list bytes, 50-review bytes): {sizes}")
    assert triage_tools == 4
    assert triage_list * 20 < full_list
    assert triage_call * 3 < full_call


def test_query_vitals_http_error_becomes_client_error(reporting: Any) -> None:
    from googleapiclient.errors import HttpError

    client, service, _, _ = reporting
    response = MagicMock(status=403, reason="Forbidden")
    service.vitals.return_value.crashrate.return_value.get.return_value.execute.side_effect = (
        HttpError(response, b"{}")
    )
    with pytest.raises(PlayStoreClientError, match="Failed to query crash vitals"):
        client.query_vitals(PACKAGE, "crash", ["crashRate"])


def test_vitals_names_exist_in_bundled_reporting_definition() -> None:
    """Methods, metrics and dimension the preset sends exist in Google's v1beta1 definition."""
    from importlib import resources

    document = json.loads(
        resources.files("googleapiclient")
        .joinpath("discovery_cache", "documents", "playdeveloperreporting.v1beta1.json")
        .read_text(encoding="utf-8")
    )
    vitals = document["resources"]["vitals"]["resources"]
    for resource in ("crashrate", "anrrate"):
        assert {"get", "query"} <= set(vitals[resource]["methods"])
    schemas = document["schemas"]
    prefix = "GooglePlayDeveloperReportingV1beta1"
    crash_doc = schemas[f"{prefix}CrashRateMetricSet"]["description"]
    anr_doc = schemas[f"{prefix}AnrRateMetricSet"]["description"]
    for metric in [*triage._CRASH_METRICS, "distinctUsers"]:
        assert f"`{metric}`" in crash_doc
    for metric in [*triage._ANR_METRICS, "distinctUsers"]:
        assert f"`{metric}`" in anr_doc
    request = schemas[f"{prefix}QueryCrashRateMetricSetRequest"]["properties"]
    assert "`versionCode`" in request["dimensions"]["description"]
    freshness = schemas[f"{prefix}FreshnessInfoFreshness"]["properties"]
    assert {"aggregationPeriod", "latestEndTime"} <= set(freshness)
