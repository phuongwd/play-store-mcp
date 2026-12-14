"""Triage preset: a small read-only tool surface with compact output.

Opt-in with ``--preset triage`` (or ``PLAY_STORE_MCP_PRESET=triage``). Built for
a bot that reads user feedback and vitals on a schedule, where every token in
the tool list and in each result counts. Only read tools are registered here;
nothing replies, edits, uploads or changes a release.

Tools return compact JSON strings: no output schema in ``tools/list``, no
duplicated structured content, no raw API JSON. Lists use a ``cols`` header
and ``rows`` arrays so field names are sent once, not once per item.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from fastmcp import FastMCP

from play_store_mcp.runtime import get_client_from_context, lifespan

if TYPE_CHECKING:
    from play_store_mcp.models import Review

# A review text is cut to this many characters in lists; review() returns it whole.
DEFAULT_MAX_CHARS = 300
# reviews.list only returns reviews created or modified in the last 7 days.
# With a filter, fetch up to this many so the filter sees the whole week.
_FILTER_FETCH_CAP = 500
_REVIEW_COLS = ["id", "stars", "date", "lang", "ver", "vc", "device", "sdk", "replied", "text"]
_VITALS_COLS = ["vc", "users", "crash", "uCrash", "anr", "uAnr"]
_CRASH_METRICS = ["crashRate28dUserWeighted", "userPerceivedCrashRate28dUserWeighted"]
_ANR_METRICS = ["anrRate28dUserWeighted", "userPerceivedAnrRate28dUserWeighted"]

mcp = FastMCP("Play Store MCP (triage)", lifespan=lifespan)


def _dump(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _trim(text: str, max_chars: int) -> str:
    text = " ".join(text.split())
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    return text[: max_chars - 3].rstrip() + "..."


def _day(value: datetime | None) -> str | None:
    return value.date().isoformat() if value else None


def _sdk(review: Review) -> int | None:
    version = review.android_version or ""
    return int(version) if version.isdigit() else None


def review_row(review: Review, max_chars: int = DEFAULT_MAX_CHARS) -> list[Any]:
    """Return one review as a row matching ``_REVIEW_COLS``."""
    return [
        review.review_id,
        review.star_rating,
        _day(review.last_modified),
        review.language,
        review.app_version_name,
        review.app_version_code,
        review.device,
        _sdk(review),
        review.developer_reply is not None,
        _trim(review.comment, max_chars),
    ]


def _parse_since(since: str) -> date:
    try:
        return date.fromisoformat(since[:10])
    except ValueError:
        raise ValueError(f"since must be a date like 2026-12-01, got {since!r}") from None


def filter_reviews(
    reviews: list[Review],
    since: str = "",
    stars: tuple[int, ...] = (),
    version: str = "",
    lang: str = "",
) -> list[Review]:
    """Keep reviews that match every given filter."""
    since_day = _parse_since(since) if since else None
    lang_prefix = lang.lower() if lang else None
    kept = []
    for review in reviews:
        if since_day and (not review.last_modified or review.last_modified.date() < since_day):
            continue
        if stars and review.star_rating not in stars:
            continue
        if version and version not in {review.app_version_name, str(review.app_version_code)}:
            continue
        if lang_prefix and not review.language.lower().startswith(lang_prefix):
            continue
        kept.append(review)
    return kept


@mcp.tool(output_schema=None)
def reviews(
    package: str,
    since: str = "",
    stars: tuple[int, ...] = (),
    version: str = "",
    lang: str = "",
    limit: int = 50,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """Reviews from the last 7 days. since=YYYY-MM-DD, stars=[1,2], version=name or code, lang=prefix."""
    has_filter = bool(since or stars or version or lang)
    limit = max(1, min(limit, _FILTER_FETCH_CAP))
    fetched = get_client_from_context().get_reviews(
        package_name=package, max_results=_FILTER_FETCH_CAP if has_filter else limit
    )
    kept = filter_reviews(fetched, since, stars, version, lang)[:limit]
    return _dump({"cols": _REVIEW_COLS, "rows": [review_row(r, max_chars) for r in kept]})


@mcp.tool(output_schema=None)
def review(package: str, review_id: str) -> str:
    """One review with full text and the developer reply."""
    r = get_client_from_context().get_review(package_name=package, review_id=review_id)
    result = dict(zip(_REVIEW_COLS, review_row(r, max_chars=0), strict=True))
    if r.developer_reply is not None:
        result["reply"] = r.developer_reply
        result["replyDate"] = _day(r.developer_reply_time)
    return _dump(result)


def _rate(value: str | None) -> float | None:
    return round(float(value), 5) if value is not None else None


def _metrics(row: dict[str, Any]) -> dict[str, Any]:
    return {
        m.get("metric"): (m.get("decimalValue") or {}).get("value") for m in row.get("metrics", [])
    }


def _version_code(row: dict[str, Any]) -> str | None:
    for dim in row.get("dimensions", []):
        if dim.get("dimension") == "versionCode":
            value: str | None = dim.get("int64Value") or dim.get("stringValue")
            return value
    return None


def _row_day(rows: list[dict[str, Any]]) -> str | None:
    start = rows[0].get("startTime") if rows else None
    if not start:
        return None
    return date(start["year"], start["month"], start["day"]).isoformat()


def summarize_vitals(
    crash_all: list[dict[str, Any]],
    anr_all: list[dict[str, Any]],
    crash_by_vc: list[dict[str, Any]],
    anr_by_vc: list[dict[str, Any]],
    versions: int,
) -> dict[str, Any]:
    """Fold Reporting API rows into overall rates plus the top versions by users."""
    crash_overall = _metrics(crash_all[0]) if crash_all else {}
    anr_overall = _metrics(anr_all[0]) if anr_all else {}
    by_vc: dict[str, dict[str, Any]] = {}
    for row in crash_by_vc:
        by_vc.setdefault(_version_code(row) or "?", {})["crash"] = _metrics(row)
    for row in anr_by_vc:
        by_vc.setdefault(_version_code(row) or "?", {})["anr"] = _metrics(row)

    def users(entry: dict[str, Any]) -> float:
        return float(entry.get("crash", {}).get("distinctUsers") or 0)

    top = sorted(by_vc.items(), key=lambda item: users(item[1]), reverse=True)[:versions]
    rows = [
        [
            int(vc) if vc.isdigit() else vc,
            int(users(entry)),
            _rate(entry.get("crash", {}).get(_CRASH_METRICS[0])),
            _rate(entry.get("crash", {}).get(_CRASH_METRICS[1])),
            _rate(entry.get("anr", {}).get(_ANR_METRICS[0])),
            _rate(entry.get("anr", {}).get(_ANR_METRICS[1])),
        ]
        for vc, entry in top
    ]
    return {
        "day": _row_day(crash_all or crash_by_vc),
        "window": "28d user-weighted",
        "all": {
            "crash": _rate(crash_overall.get(_CRASH_METRICS[0])),
            "uCrash": _rate(crash_overall.get(_CRASH_METRICS[1])),
            "anr": _rate(anr_overall.get(_ANR_METRICS[0])),
            "uAnr": _rate(anr_overall.get(_ANR_METRICS[1])),
        },
        "cols": _VITALS_COLS,
        "rows": rows,
    }


@mcp.tool(output_schema=None)
def vitals(package: str, versions: int = 5) -> str:
    """Crash and ANR rates (28d, fractions) overall and for the top versions by users. u=user-perceived."""
    client = get_client_from_context()
    crash = [*_CRASH_METRICS, "distinctUsers"]
    anr = [*_ANR_METRICS, "distinctUsers"]
    return _dump(
        summarize_vitals(
            client.query_vitals(package, "crash", crash),
            client.query_vitals(package, "anr", anr),
            client.query_vitals(package, "crash", crash, ["versionCode"]),
            client.query_vitals(package, "anr", anr, ["versionCode"]),
            max(1, versions),
        )
    )


@mcp.tool(output_schema=None)
def releases(package: str, track: str = "production") -> str:
    """Releases on a track with review state and version codes."""
    summaries = get_client_from_context().list_track_releases(package, track)
    rows = [
        [
            s.release_name,
            s.lifecycle_state,
            sorted(int(a["versionCode"]) for a in s.active_artifacts if "versionCode" in a),
        ]
        for s in summaries
    ]
    return _dump({"cols": ["name", "state", "vcs"], "rows": rows})
