"""Regressions: VP artifact lock/verification, IV session dates, dropped sentiment reasons."""

# pylint: disable=protected-access

from __future__ import annotations

from datetime import date, datetime

import pytest

from trading_mcp.analysis import sentiment_web
from trading_mcp.analysis import signal_engine
from trading_mcp.analysis.sentiment_6d import compute_sentiment_6d
from trading_mcp.data import market_calendar as mcal
from trading_mcp.data.options_chain import _session_date


def test_bundled_vp_calibration_verifies_and_reports_no_edge() -> None:
    """The committed artifact must verify against its lock and report no edge."""
    status = signal_engine.calibration_status(80.0, signal_engine._BUNDLED_VP_CALIBRATION)
    assert status["calibration_verified"] is True
    assert status["validation_status"] == "walk_forward_tested_no_edge"


def test_session_date_from_chain_as_of() -> None:
    """Chain ``as_of`` wins over the exchange date; ``None`` falls back to it."""
    assert _session_date(datetime(2026, 11, 27, 17, 59, 39), "GME") == date(2026, 11, 27)
    assert _session_date(date(2026, 11, 27), "GME") == date(2026, 11, 27)
    assert _session_date("2026-11-27T17:59:39+00:00", "GME") == date(2026, 11, 27)
    assert _session_date(None, "GME") == mcal.exchange_today("GME")


def test_sentiment_detail_reports_unavailable_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed source keeps its reason in ``detail`` instead of a silent null."""
    monkeypatch.setattr(
        sentiment_web, "fetch_yfinance_news", lambda *a, **k: (None, "Yahoo failed")
    )
    monkeypatch.setattr(
        sentiment_web, "fetch_finviz_news", lambda *a, **k: (None, "Finviz failed")
    )
    monkeypatch.setattr(sentiment_web, "fetch_wsb_hotlist", lambda *a, **k: None)
    info = {
        "shortPercentOfFloat": 0.0883,
        "shortRatio": 5.2,
        "heldPercentInstitutions": 0.37,
    }
    _score, detail, subs = compute_sentiment_6d(
        "GME", info, None, None, wsb_hotlist=None, fetch_news=True, options=False
    )
    assert "unavailable" in detail.lower()
    assert "News unavailable: Finviz failed" in detail
    assert "Social unavailable: No WSB data" in detail
    assert subs["web_news"] is None
    assert subs["social_media"] is None
