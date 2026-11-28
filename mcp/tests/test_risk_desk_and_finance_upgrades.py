"""Offline tests for risk desk, journal, health, forward-variance earnings, and options fixes."""

from __future__ import annotations

import asyncio
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from fastmcp import Client

from trading_mcp.analysis import dividends as divmod_
from trading_mcp.analysis import event_risk, iv_surface, options_market as om, pricing, risk_desk
from trading_mcp.data import risk_free
from trading_mcp.mcp import initialize_mcp


def _call_tool(server: Any, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    async def _run() -> dict[str, Any]:
        async with Client(server) as client:
            res = await client.call_tool(name, args or {})
            return dict(res.structured_content or {})

    return asyncio.run(_run())


class TestAccountProfileAndSizing:
    """Profile persistence, PDT rules, undefined-risk blocking, and US sizing caps."""

    def test_unconfigured_profile_never_invents_quantity(self, tmp_path: Path) -> None:
        prof = risk_desk.load_account_profile(tmp_path)
        assert prof["configured"] is False
        assert "equity" in prof["missing_fields"]

        sized = risk_desk.size_position_calc(
            ticker="NVDA",
            instrument="stock",
            entry_price=140.0,
            stop_price=130.0,
            base=tmp_path,
        )
        assert sized["configured"] is False
        assert sized["recommended_qty"] is None
        assert sized["risk_per_unit"] == pytest.approx(10.0)
        assert sized["limiting_constraint"] == "unconfigured_profile"

    def test_profile_persistence_pdt_and_cash_restriction(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="cash accounts cannot allow undefined-risk"):
            risk_desk.save_account_profile(
                equity=15_000.0, margin_type="cash", allow_undefined_risk=True, base=tmp_path
            )

        saved = risk_desk.save_account_profile(
            equity=18_000.0,
            currency="USD",
            risk_per_trade_pct=1.0,
            max_portfolio_heat_pct=6.0,
            margin_type="reg_t",
            allow_undefined_risk=False,
            base=tmp_path,
        )
        assert saved["configured"] is True
        assert saved["pdt_restricted"] is True
        assert any("PDT" in w for w in saved["warnings"])

    def test_stock_sizing_with_earnings_gap_and_regime_scaling(self, tmp_path: Path) -> None:
        risk_desk.save_account_profile(
            equity=100_000.0,
            risk_per_trade_pct=1.0,
            max_portfolio_heat_pct=6.0,
            max_stress_loss_pct=3.0,
            margin_type="reg_t",
            base=tmp_path,
        )
        # Base risk budget = $1,000; SELECTIVE scales 0.5x -> $500.
        # Entry 100, stop 95, 10% earnings gap -> risk/share = 100 - 95*0.9 = 14.5 -> floor(500/14.5) = 34.
        res = risk_desk.size_position_calc(
            ticker="AAPL",
            instrument="stock",
            entry_price=100.0,
            stop_price=95.0,
            regime_window="SELECTIVE",
            earnings_gap_pct=0.10,
            base=tmp_path,
        )
        assert res["recommended_qty"] == 34
        assert res["risk_per_unit"] == pytest.approx(14.5)
        assert res["regime_multiplier"] == pytest.approx(0.5)
        assert res["limiting_constraint"] == "risk_budget"

    def test_defined_risk_spread_and_naked_block(self, tmp_path: Path) -> None:
        risk_desk.save_account_profile(
            equity=50_000.0,
            risk_per_trade_pct=1.0,
            max_portfolio_heat_pct=6.0,
            margin_type="reg_t",
            allow_undefined_risk=False,
            base=tmp_path,
        )
        spread = risk_desk.size_position_calc(
            ticker="SPY",
            instrument="defined_risk_option",
            max_loss_per_contract=350.0,
            base=tmp_path,
        )
        # $500 risk budget / $350 max loss -> 1 contract
        assert spread["recommended_qty"] == 1
        assert spread["unit"] == "contracts"

        naked = risk_desk.size_position_calc(
            ticker="NVDA",
            instrument="naked_option",
            spot=130.0,
            strike=120.0,
            credit_per_share=2.5,
            stress_loss_per_contract=1200.0,
            base=tmp_path,
        )
        assert naked["recommended_qty"] == 0
        assert naked["limiting_constraint"] == "blocked_undefined_risk"

    def test_reg_t_naked_margin_formula(self) -> None:
        # 20% * 100 - OTM(10) = 10; 10% * 90 = 9 -> max(10, 9) + 2 credit = 12 * 100 = 1200.
        margin = risk_desk.reg_t_naked_margin_per_contract(
            spot=100.0, strike=90.0, credit_per_share=2.0, option_type="put"
        )
        assert margin == pytest.approx(1200.0)


class TestPortfolioRiskAndJournal:
    """SPY beta-weighted delta, correlated stress, concentration, and journal stats."""

    def test_beta_weighted_delta_stress_and_concentration(self, tmp_path: Path) -> None:
        risk_desk.save_account_profile(
            equity=100_000.0,
            max_portfolio_heat_pct=6.0,
            max_single_ticker_pct=20.0,
            max_sector_pct=35.0,
            base=tmp_path,
        )
        report = risk_desk.compute_portfolio_risk(
            [
                {
                    "ticker": "NVDA",
                    "shares": 200,
                    "price": 130.0,
                    "entry_price": 130.0,
                    "stop_price": 115.0,
                    "beta": 1.8,
                    "sector": "Technology",
                    "next_earnings": "2026-11-20",
                },
                {
                    "ticker": "AMD",
                    "delta_shares": 100,
                    "price": 150.0,
                    "max_loss": 4000.0,
                    "gamma_dollars_per_1pct": -200.0,
                    "theta_dollars_per_day": 45.0,
                    "vega_dollars_per_vol_point": -120.0,
                    "beta": 1.6,
                    "sector": "Technology",
                    "next_earnings": "2026-11-20",
                },
            ],
            spy_price=500.0,
            fetch_market=False,
            base=tmp_path,
        )
        # NVDA delta$ = 26000 * 1.8 = 46800; AMD delta$ = 15000 * 1.6 = 24000 -> total BWD = 70800
        assert report["beta_weighted_delta_dollars"] == pytest.approx(70_800.0)
        assert report["beta_weighted_delta_spy_shares"] == pytest.approx(141.6)
        # Heat: NVDA 200*15=3000 + AMD 4000 = 7000 > 6% of 100k
        assert report["total_open_heat_dollars"] == pytest.approx(7000.0)
        assert report["within_heat_limit"] is False
        assert any("portfolio heat" in w for w in report["warnings"])
        assert any("sector concentration" in w for w in report["warnings"])
        assert any("clustered earnings" in w for w in report["warnings"])
        assert len(report["stress_scenarios"]) == 3
        assert report["stress_scenarios"][1]["estimated_pnl_dollars"] < -10_000.0

    def test_journal_log_close_and_small_sample_honesty(self, tmp_path: Path) -> None:
        logged = risk_desk.append_recommendation(
            ticker="AAPL",
            workflow_type="NEW_ANALYSIS",
            action="LONG_TERM_BUY",
            instrument="stock",
            entry=200.0,
            stop=190.0,
            target=220.0,
            horizon_days=120,
            data_as_of="2026-11-28T15:00:00Z",
            sources=["yfinance:chart"],
            base=tmp_path,
        )
        rec_id = logged["record"]["rec_id"]
        risk_desk.append_recommendation(
            ticker="AAPL",
            workflow_type="NEW_ANALYSIS",
            action="LONG_TERM_BUY",
            instrument="stock",
            rec_id=rec_id,
            outcome={"exit_price": 220.0, "exit_reason": "target_1"},
            base=tmp_path,
        )
        review = risk_desk.summarize_recommendations(base=tmp_path)
        assert review["total_logged"] == 1
        assert review["closed_count"] == 1
        assert review["hit_rate"] == pytest.approx(1.0)
        assert review["avg_r"] == pytest.approx(2.0)
        assert review["sample_significant"] is False
        assert any("small sample" in w for w in review["warnings"])


class TestForwardVarianceEarningsMove:
    """Mon-Thu earnings weeks have no pre-event expiry; forward variance isolates the jump."""

    def test_post_event_forward_variance_recovers_exact_event_sigma(self, monkeypatch) -> None:
        now = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)
        event_dt = datetime(2026, 6, 3, 21, 0, tzinfo=timezone.utc)
        checked = om.SpotCheck(
            symbol="NVDA", price=100.0, as_of=now.isoformat(), source="test",
            freshness="realtime", session_state="regular", usable=True,
        )
        ctx = om.MarketContext(
            ticker="NVDA", now=now, spot=checked, style=pricing.STYLE_AMERICAN,
            events=None,
            dividends=divmod_.DividendModel(model="none", q=0.0, q_source="test"),
            curve=risk_free.RateCurve(
                points=[risk_free.CurvePoint(symbol="^IRX", tenor_years=0.25, convention="discount", rate=0.04, stale=False)],
                fallback=risk_free.RiskFreeSnapshot(value=0.04),
            ),
            source=None,
        )
        e1, e2 = "2026-06-05", "2026-06-12"
        t1, t2 = ctx.tte(e1), ctx.tte(e2)
        sigma_diff = 0.30
        sigma_event = 0.08  # true 8% 1-SD earnings move
        iv1 = math.sqrt((t1 * sigma_diff ** 2 + sigma_event ** 2) / t1)
        iv2 = math.sqrt((t2 * sigma_diff ** 2 + sigma_event ** 2) / t2)

        fake_smiles = {
            e1: iv_surface.SmileFit(expiry=e1, T=t1, spot=100.0, forward=100.0, rate=0.04, q=0.0,
                                    style="american", iv_model="american", atm_iv=iv1, straddle_move=9.0),
            e2: iv_surface.SmileFit(expiry=e2, T=t2, spot=100.0, forward=100.0, rate=0.04, q=0.0,
                                    style="american", iv_model="american", atm_iv=iv2, straddle_move=10.5),
        }
        monkeypatch.setattr(event_risk.iv_surface, "build_smile", lambda view, c: fake_smiles[view.expiry])
        dummy_views = {
            e1: om.ChainView("NVDA", e1, om.SideQuotes.from_frame(None), om.SideQuotes.from_frame(None), "t", None, False, 0.0, None, None),
            e2: om.ChainView("NVDA", e2, om.SideQuotes.from_frame(None), om.SideQuotes.from_frame(None), "t", None, False, 0.0, None, None),
        }

        res = event_risk.implied_event_move(ctx, [e1, e2], event_dt, views=dummy_views)
        assert res["method"] == "forward_variance_post_event"
        assert res["move_1sd_pct"] == pytest.approx(8.0, abs=0.05)
        assert res["diffusive_iv_pct"] == pytest.approx(30.0, abs=0.1)


class TestMcpEndToEndUpgrades:
    """MCP boundary checks for health, risk tools, and defined-risk strategy suggestions."""

    def test_health_and_account_tools_via_mcp(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TRADING_DATA_DIR", str(tmp_path / "data"))
        server = initialize_mcp(str(tmp_path), str(tmp_path))

        health = _call_tool(server, "health")
        assert health["status"] in ("ok", "degraded")
        assert health["lockfile"]["found"] is True

        prof0 = _call_tool(server, "get_account_profile")
        assert prof0["configured"] is False

        prof1 = _call_tool(
            server,
            "set_account_profile",
            {"equity": 50_000.0, "risk_per_trade_pct": 1.0, "margin_type": "reg_t"},
        )
        assert prof1["configured"] is True
        assert prof1["pdt_restricted"] is False

        sized = _call_tool(
            server,
            "size_position",
            {"ticker": "AAPL", "instrument": "defined_risk_option", "max_loss_per_contract": 250.0},
        )
        assert sized["recommended_qty"] == 2

    def test_suggest_options_strategy_is_defined_risk_and_blocks_all_avoid_variants(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from trading_mcp.tools import _options_tools
        from trading_mcp.data import result_cache as rc

        monkeypatch.setattr(rc, "CACHE_DIR", tmp_path)
        monkeypatch.setattr(rc, "CACHE_FILE", tmp_path / "rc.json")
        rc.result_cache.clear_all()

        server = initialize_mcp(str(tmp_path), str(tmp_path))

        # Avoid (60d horizon) must return No Entry
        avoid = _call_tool(
            server,
            "suggest_options_strategy",
            {"ticker": "XYZ", "composite_score": 68.0, "verdict": "Avoid (60d horizon)", "iv_rank": 75.0},
        )
        assert avoid["strategy_name"] == "No Entry"

        # High score + high IV with default allow_undefined_risk=False -> Bull Put Spread, NOT Synthetic Long 2:1
        monkeypatch.setattr(_options_tools, "get_corporate_events", lambda *a, **k: type("E", (), {"next_earnings": None})())
        monkeypatch.setattr(_options_tools.data_provider, "get_hist", lambda *a, **k: pd.DataFrame())
        bull = _call_tool(
            server,
            "suggest_options_strategy",
            {"ticker": "AAPL", "composite_score": 82.0, "verdict": "Long-Term Investment", "iv_rank": 80.0},
        )
        assert bull["strategy_name"] == "Bull Put Spread"
        assert bull["defined_risk"] is True

    def test_resolve_atm_iv_rejects_corrupt_vendor_iv_and_solves_from_mid(self) -> None:
        from trading_mcp.tools._options_tools import _resolve_atm_iv

        # Corrupt yfinance 0.00001 with no bid/ask -> rejected cleanly
        bad_df = pd.DataFrame({"strike": [100.0], "impliedVolatility": [1e-5], "bid": [np.nan], "ask": [np.nan]})
        iv, src = _resolve_atm_iv(bad_df, 100.0, 30 / 365.0, 0.04, 0.0, True)
        assert iv is None
        assert src == "corrupt_or_missing"

        # Corrupt vendor IV with valid bid/ask -> recovers exact mid-solved IV (~0.30)
        true_px = float(pricing.bs_price(100.0, 100.0, 30 / 365.0, 0.04, 0.0, 0.30, True)[0])
        mid_df = pd.DataFrame({
            "strike": [100.0],
            "impliedVolatility": [1e-5],
            "bid": [true_px - 0.05],
            "ask": [true_px + 0.05],
        })
        iv2, src2 = _resolve_atm_iv(mid_df, 100.0, 30 / 365.0, 0.04, 0.0, True)
        assert src2 == "mid_solve"
        assert iv2 == pytest.approx(0.30, abs=0.01)
