"""US macro release & options-expiration calendar (FOMC, CPI, PCE, NFP, OpEx, VIX).

Combines two deterministic, authoritative sources:

1. **US derivative expirations** (computed for any year via
   :mod:`trading_mcp.data.market_calendar`):
   - **Monthly OpEx**: third Friday of every month (rolled back to the
     preceding NYSE trading day if that Friday is a holiday, e.g. Good Friday).
   - **Quad Witching**: March, June, September, and December monthly OpEx.
   - **VIX Monthly Settlement**: CBOE rule — Wednesday 30 calendar days prior
     to the third Friday (or holiday-adjusted Thursday) of the following
     calendar month, rolled back if the settlement day itself is a holiday
     (AM settlement at 09:30 ET).
2. **Official US government macro release schedules**:
   - Bundled snapshot ``us_macro_schedule.json`` verified against
     ``federalreserve.gov`` (FOMC), ``bls.gov`` (CPI, Employment Situation /
     NFP), and ``apps.bea.gov`` (Personal Income and Outlays / PCE).
   - Optional live refresh (``refresh_us_macro_calendar`` or
     ``TRADING_MACRO_CALENDAR_LIVE=1``) with a 24-hour private disk cache that
     merges newly published dates (e.g. 2028+) without ever discarding
     verified bundled dates.

Every query checks ``coverage_until`` per series and emits an explicit warning
when the requested horizon exceeds verified official publication dates.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from trading_mcp.data import market_calendar as mcal
from trading_mcp.data.cache_paths import atomic_write_json, cache_dir, read_json
from trading_mcp.timeutil import iso, require_aware, to_datetime, utc_now

logger = logging.getLogger(__name__)

NY_TZ = ZoneInfo("America/New_York")
SCHEDULE_FILE = Path(__file__).resolve().parent / "us_macro_schedule.json"
CACHE_TTL_SECONDS = 24 * 3600.0
HIGH_IMPACT_KINDS = frozenset({"FOMC", "CPI", "PCE", "NFP"})
QUAD_WITCHING_MONTHS = frozenset({3, 6, 9, 12})

FOMC_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
BLS_CPI_URL = "https://www.bls.gov/schedule/news_release/cpi.htm"
BLS_NFP_URL = "https://www.bls.gov/schedule/news_release/empsit.htm"
BEA_JSON_URL = "https://apps.bea.gov/API/signup/release_dates.json"

_MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

_MEM_LOCK = threading.Lock()
_MEM_SCHEDULE: dict[str, Any] | None = None
_MEM_LOADED_AT: float = 0.0


class MacroEvent(BaseModel):
    """One scheduled US macro release or options expiration."""

    kind: str
    title: str
    date: str
    timestamp: str
    days_until: float
    impact: str
    settlement: str | None = None
    sep: bool | None = None
    source: str
    verified: bool = True


# ── Deterministic US derivative expirations ──────────────────────────


def _third_friday(year: int, month: int) -> date:
    first = date(year, month, 1)
    offset = (4 - first.weekday()) % 7
    return first + timedelta(days=offset + 14)


def monthly_opex(year: int, month: int) -> date:
    """Standard US monthly equity/index options expiry (3rd Friday, OCC holiday rollback)."""
    candidate = _third_friday(year, month)
    if not mcal.is_trading_day("US", candidate):
        return mcal.previous_trading_day("US", candidate)
    return candidate


def is_quad_witching(month: int) -> bool:
    """True for quarterly expiration months (March, June, September, December)."""
    return month in QUAD_WITCHING_MONTHS


def vix_monthly_expiry(year: int, month: int) -> date:
    """CBOE monthly VIX settlement date (Wednesday 30 days prior to next month's 3rd Friday)."""
    next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)
    next_opex = monthly_opex(next_year, next_month)
    candidate = next_opex - timedelta(days=30)
    if not mcal.is_trading_day("US", candidate):
        return mcal.previous_trading_day("US", candidate)
    return candidate


def _iter_months(start: date, end: date) -> list[tuple[int, int]]:
    months: list[tuple[int, int]] = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        months.append((year, month))
        if month == 12:
            year, month = year + 1, 1
        else:
            month += 1
    return months


# ── Official schedule parsing (optional live refresh) ────────────────


def parse_fomc_html(html_text: str) -> list[dict[str, Any]]:
    """Parse FOMC meeting decision dates from ``federalreserve.gov`` HTML."""
    from bs4 import BeautifulSoup  # pylint: disable=import-outside-toplevel

    soup = BeautifulSoup(html_text, "html.parser")
    events: list[dict[str, Any]] = []
    seen: set[str] = set()
    for panel in soup.select(".panel"):
        heading = panel.select_one(".panel-heading")
        if not heading:
            continue
        year_match = re.search(r"\b(20\d{2})\b", heading.get_text(" ", strip=True))
        if not year_match:
            continue
        year = int(year_match.group(1))
        for row in panel.select(".fomc-meeting"):
            m_el = row.select_one(".fomc-meeting__month")
            d_el = row.select_one(".fomc-meeting__date")
            if not m_el or not d_el:
                continue
            m_text = m_el.get_text(" ", strip=True)
            d_text = d_el.get_text(" ", strip=True)
            # Split-month meetings like "April/May" take the second month for day 2.
            parts = [p.strip().lower().rstrip(".") for p in re.split(r"[/\-]", m_text) if p.strip()]
            month_num = _MONTH_MAP.get(parts[-1]) if parts else None
            days = [int(x) for x in re.findall(r"\d+", d_text)]
            if month_num is None or not days:
                continue
            decision_day = days[-1]
            try:
                dt = date(year, month_num, decision_day)
            except ValueError:
                continue
            day_iso = dt.isoformat()
            if day_iso in seen:
                continue
            seen.add(day_iso)
            sep = "*" in d_text or month_num in (3, 6, 9, 12)
            events.append({"date": day_iso, "time": "14:00", "sep": sep})
    return sorted(events, key=lambda item: item["date"])


def parse_bls_release_html(html_text: str) -> list[dict[str, Any]]:
    """Parse release dates from BLS ``cpi.htm`` or ``empsit.htm`` tables."""
    from bs4 import BeautifulSoup  # pylint: disable=import-outside-toplevel

    soup = BeautifulSoup(html_text, "html.parser")
    events: list[dict[str, Any]] = []
    seen: set[str] = set()
    date_re = re.compile(r"([A-Za-z]{3,9})\.?\s+(\d{1,2}),\s*(20\d{2})")
    time_re = re.compile(r"(\d{1,2}):(\d{2})\s*(AM|PM)", re.IGNORECASE)
    for tr in soup.select("table tr"):
        cols = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(cols) < 2:
            continue
        dm = date_re.search(cols[1])
        if not dm:
            continue
        month_num = _MONTH_MAP.get(dm.group(1).lower())
        if month_num is None:
            continue
        try:
            day_iso = date(int(dm.group(3)), month_num, int(dm.group(2))).isoformat()
        except ValueError:
            continue
        if day_iso in seen:
            continue
        seen.add(day_iso)
        hh_mm = "08:30"
        if len(cols) >= 3:
            tm = time_re.search(cols[2])
            if tm:
                hour, minute, ampm = int(tm.group(1)), int(tm.group(2)), tm.group(3).upper()
                if ampm == "PM" and hour != 12:
                    hour += 12
                elif ampm == "AM" and hour == 12:
                    hour = 0
                hh_mm = f"{hour:02d}:{minute:02d}"
        events.append({"date": day_iso, "time": hh_mm})
    return sorted(events, key=lambda item: item["date"])


def parse_bea_release_json(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse ``Personal Income and Outlays`` (PCE) ISO timestamps from BEA JSON."""
    block = payload.get("Personal Income and Outlays")
    if not isinstance(block, dict):
        return []
    raw_dates = block.get("release_dates")
    if not isinstance(raw_dates, list):
        return []
    events: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_dates:
        moment = to_datetime(raw)
        if moment is None:
            continue
        local = moment.astimezone(NY_TZ)
        day_iso = local.date().isoformat()
        if day_iso in seen:
            continue
        seen.add(day_iso)
        events.append({"date": day_iso, "time": local.strftime("%H:%M")})
    return sorted(events, key=lambda item: item["date"])


# ── Schedule loading, merging & caching ──────────────────────────────


def _load_bundled_schedule() -> dict[str, Any]:
    return json.loads(SCHEDULE_FILE.read_text(encoding="utf-8"))


def _cache_file() -> Path | None:
    root = cache_dir("macro_calendar")
    return (root / "us_macro_schedule.json") if root is not None else None


def _merge_series(base: list[dict[str, Any]], extra: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {item["date"]: dict(item) for item in base if item.get("date")}
    for item in extra:
        if item.get("date"):
            merged[item["date"]] = dict(item)
    return [merged[k] for k in sorted(merged)]


def refresh_us_macro_calendar(*, timeout: float = 10.0) -> dict[str, Any]:
    """Fetch official Fed/BLS/BEA schedules, merge with bundled snapshot, and cache for 24h."""
    from curl_cffi import requests as c_req  # pylint: disable=import-outside-toplevel

    schedule = _load_bundled_schedule()
    coverage = dict(schedule.get("coverage_until") or {})
    fetched_any = False

    def _get(url: str) -> str | None:
        try:
            resp = c_req.get(url, impersonate="chrome", timeout=timeout)
            return resp.text if resp.status_code == 200 else None
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning("Macro calendar refresh failed for %s: %s", url, type(exc).__name__)
            return None

    fed_html = _get(FOMC_URL)
    if fed_html:
        parsed = parse_fomc_html(fed_html)
        if parsed:
            schedule["FOMC"] = _merge_series(schedule.get("FOMC", []), parsed)
            coverage["FOMC"] = max(coverage.get("FOMC", ""), schedule["FOMC"][-1]["date"])
            fetched_any = True

    cpi_html = _get(BLS_CPI_URL)
    if cpi_html:
        parsed = parse_bls_release_html(cpi_html)
        if parsed:
            schedule["CPI"] = _merge_series(schedule.get("CPI", []), parsed)
            coverage["CPI"] = max(coverage.get("CPI", ""), schedule["CPI"][-1]["date"])
            fetched_any = True

    nfp_html = _get(BLS_NFP_URL)
    if nfp_html:
        parsed = parse_bls_release_html(nfp_html)
        if parsed:
            schedule["NFP"] = _merge_series(schedule.get("NFP", []), parsed)
            coverage["NFP"] = max(coverage.get("NFP", ""), schedule["NFP"][-1]["date"])
            fetched_any = True

    bea_text = _get(BEA_JSON_URL)
    if bea_text:
        try:
            parsed = parse_bea_release_json(json.loads(bea_text))
        except ValueError:
            parsed = []
        if parsed:
            schedule["PCE"] = _merge_series(schedule.get("PCE", []), parsed)
            coverage["PCE"] = max(coverage.get("PCE", ""), schedule["PCE"][-1]["date"])
            fetched_any = True

    schedule["coverage_until"] = coverage
    if fetched_any:
        schedule["as_of"] = utc_now().date().isoformat()
        schedule["live_refreshed_at"] = iso(utc_now())
        target = _cache_file()
        if target is not None:
            atomic_write_json(target, schedule)
    with _MEM_LOCK:
        global _MEM_SCHEDULE, _MEM_LOADED_AT  # pylint: disable=global-statement
        _MEM_SCHEDULE = schedule
        _MEM_LOADED_AT = time.time()
    return schedule


def clear_macro_calendar_cache() -> None:
    """Clear in-memory macro calendar snapshot (called by ``clear_macro_cache``)."""
    with _MEM_LOCK:
        global _MEM_SCHEDULE, _MEM_LOADED_AT  # pylint: disable=global-statement
        _MEM_SCHEDULE = None
        _MEM_LOADED_AT = 0.0


def load_schedule(*, allow_live: bool | None = None) -> dict[str, Any]:
    """Load the US macro schedule (memory -> fresh disk cache -> bundled -> optional live)."""
    global _MEM_SCHEDULE, _MEM_LOADED_AT  # pylint: disable=global-statement
    now_ts = time.time()
    with _MEM_LOCK:
        if _MEM_SCHEDULE is not None and now_ts - _MEM_LOADED_AT < CACHE_TTL_SECONDS:
            return _MEM_SCHEDULE

    cached_path = _cache_file()
    if cached_path is not None and cached_path.is_file():
        data = read_json(cached_path)
        if isinstance(data, dict) and data.get("schema") == 1:
            refreshed = to_datetime(data.get("live_refreshed_at"))
            if refreshed is not None and (utc_now() - refreshed).total_seconds() < CACHE_TTL_SECONDS:
                with _MEM_LOCK:
                    _MEM_SCHEDULE = data
                    _MEM_LOADED_AT = now_ts
                return data

    live_enabled = (
        allow_live
        if allow_live is not None
        else os.environ.get("TRADING_MACRO_CALENDAR_LIVE", "").strip() in ("1", "true", "yes")
    )
    if live_enabled:
        return refresh_us_macro_calendar()

    bundled = _load_bundled_schedule()
    with _MEM_LOCK:
        _MEM_SCHEDULE = bundled
        _MEM_LOADED_AT = now_ts
    return bundled


# ── Event querying ───────────────────────────────────────────────────


def _parse_ny_timestamp(day_iso: str, hh_mm: str) -> datetime:
    hour, minute = (int(part) for part in hh_mm.split(":", 1))
    return datetime.combine(date.fromisoformat(day_iso), dt_time(hour, minute), tzinfo=NY_TZ)


def upcoming_macro_events(  # pylint: disable=too-many-locals,too-many-branches
    *,
    now: datetime | None = None,
    horizon_days: int = 30,
    until: datetime | None = None,
    include_opex: bool = True,
    include_vix_expiry: bool = True,
    schedule: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return upcoming US macro releases and derivative expirations in ``(now, until]``."""
    moment = require_aware(now, "now") if now is not None else utc_now()
    end = require_aware(until, "until") if until is not None else (moment + timedelta(days=horizon_days))
    if end <= moment:
        end = moment + timedelta(days=1)

    data = schedule if schedule is not None else load_schedule()
    sources_map = dict(data.get("sources") or {})
    coverage = dict(data.get("coverage_until") or {})
    events: list[MacroEvent] = []
    warnings: list[str] = []

    titles = {
        "FOMC": "FOMC Rate Decision",
        "CPI": "US CPI Release (BLS)",
        "NFP": "US Nonfarm Payrolls / Employment Situation (BLS)",
        "PCE": "US Personal Income & Outlays / PCE Inflation (BEA)",
    }

    for kind in ("FOMC", "CPI", "NFP", "PCE"):
        cov_str = coverage.get(kind)
        if cov_str and end.astimezone(NY_TZ).date() > date.fromisoformat(cov_str):
            warnings.append(
                f"{kind} official schedule verified only through {cov_str}; "
                "check official calendar for later dates"
            )
        src = str(sources_map.get(kind) or "official_schedule")
        for item in data.get(kind) or []:
            ts = _parse_ny_timestamp(item["date"], item.get("time", "08:30"))
            if not moment < ts <= end:
                continue
            sep = bool(item.get("sep")) if kind == "FOMC" else None
            title = f"{titles[kind]} (SEP / Dot Plot)" if sep else titles[kind]
            events.append(
                MacroEvent(
                    kind=kind,
                    title=title,
                    date=item["date"],
                    timestamp=iso(ts, tz=NY_TZ),
                    days_until=round((ts - moment).total_seconds() / 86400.0, 2),
                    impact="high",
                    sep=sep,
                    source=src,
                )
            )

    start_day = moment.astimezone(NY_TZ).date()
    end_day = end.astimezone(NY_TZ).date()
    for year, month in _iter_months(start_day, end_day):
        if include_opex:
            opex_day = monthly_opex(year, month)
            opex_ts = mcal.expiry_datetime(opex_day, "US", mcal.SETTLEMENT_PM)
            if moment < opex_ts <= end:
                quad = is_quad_witching(month)
                events.append(
                    MacroEvent(
                        kind="QUAD_WITCHING" if quad else "OPEX",
                        title="US Quarterly Quad Witching OpEx" if quad else "US Monthly Options Expiration (OpEx)",
                        date=opex_day.isoformat(),
                        timestamp=iso(opex_ts, tz=NY_TZ),
                        days_until=round((opex_ts - moment).total_seconds() / 86400.0, 2),
                        impact="high" if quad else "medium",
                        settlement="PM (equity/ETF) / AM (SPX/NDX/RUT monthly)",
                        source="calendar:nyse_occ_rule",
                    )
                )
        if include_vix_expiry:
            vix_day = vix_monthly_expiry(year, month)
            vix_ts = mcal.expiry_datetime(vix_day, "^VIX", mcal.SETTLEMENT_AM)
            if moment < vix_ts <= end:
                events.append(
                    MacroEvent(
                        kind="VIX_EXPIRY",
                        title="CBOE VIX Monthly Options/Futures Settlement",
                        date=vix_day.isoformat(),
                        timestamp=iso(vix_ts, tz=NY_TZ),
                        days_until=round((vix_ts - moment).total_seconds() / 86400.0, 2),
                        impact="medium",
                        settlement="AM",
                        source="calendar:cboe_vix_rule",
                    )
                )

    events.sort(key=lambda ev: (ev.timestamp, ev.kind))
    high_impact = [ev for ev in events if ev.kind in HIGH_IMPACT_KINDS]
    opex_events = [ev for ev in events if ev.kind in ("OPEX", "QUAD_WITCHING")]

    next_high = high_impact[0] if high_impact else None
    next_opex = opex_events[0] if opex_events else None

    return {
        "as_of": data.get("as_of"),
        "window_start": iso(moment, tz=NY_TZ),
        "window_end": iso(end, tz=NY_TZ),
        "event_risk_48h": bool(next_high is not None and next_high.days_until <= 2.0),
        "event_risk_7d": bool(next_high is not None and next_high.days_until <= 7.0),
        "next_high_impact": next_high.model_dump() if next_high is not None else None,
        "next_opex": next_opex.model_dump() if next_opex is not None else None,
        "events": [ev.model_dump() for ev in events],
        "coverage_until": coverage,
        "sources": sorted(set(sources_map.values()) | {"calendar:nyse_occ_rule", "calendar:cboe_vix_rule"}),
        "warnings": warnings,
    }


def macro_events_before(
    until: datetime,
    *,
    now: datetime | None = None,
    schedule: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return US macro releases and OpEx/Quad Witching falling before ``until``."""
    return upcoming_macro_events(
        now=now,
        until=until,
        include_opex=True,
        include_vix_expiry=True,
        schedule=schedule,
    )
