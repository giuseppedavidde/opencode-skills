"""Unit tests for the options pricing and position math (no network).

Covers Merton dividend-adjusted put-call parity, American BBSR early exercise,
signed P&L for short legs, strike-aware spread and multi-expiry classification,
exact break-even root finding, bounded vs unbounded payoff probabilities, and
expanded stress scenarios including upside rally and post-earnings IV crush.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone

import pytest

from trading_mcp.analysis import dividends as divmod_
from trading_mcp.analysis import options_calc as oc
from trading_mcp.analysis import options_market as om
from trading_mcp.analysis import pricing
from trading_mcp.data import risk_free


def _expiry(days: int = 45) -> str:
    return (date.today() + timedelta(days=days)).strftime("%Y-%m-%d")


def _ctx(spot: float = 100.0, rate: float = 0.05, style: str = pricing.STYLE_EUROPEAN) -> om.MarketContext:
    now = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)
    checked = om.SpotCheck(
        symbol="TEST",
        price=spot,
        as_of=now.isoformat(),
        source="test",
        freshness="realtime",
        session_state="regular",
        usable=True,
    )
    divs = divmod_.DividendModel(model="none", q=0.0, q_source="test")
    curve = risk_free.RateCurve(
        points=[risk_free.CurvePoint(symbol="^IRX", tenor_years=0.25, convention="discount", rate=rate, stale=False)],
        fallback=risk_free.RiskFreeSnapshot(value=rate),
    )
    return om.MarketContext(
        ticker="TEST",
        now=now,
        spot=checked,
        style=style,
        events=None,
        dividends=divs,
        curve=curve,
        source=None,
    )


def _leg(opt_type: str, strike: float, qty: int, entry: float, expiry: str, idx: int = 0) -> oc.LegInput:
    leg = oc.LegInput(idx, opt_type, strike, qty, entry, expiry)
    leg.eff_expiry = expiry
    return leg


class TestDividendAdjustedPricing:
    """Merton extension and American BBSR early-exercise invariants."""

    def test_put_call_parity_with_dividend(self) -> None:
        spot, strike, tte, rate, q, sigma = 100.0, 105.0, 1.0, 0.05, 0.03, 0.2
        call = float(pricing.bs_price(spot, strike, tte, rate, q, sigma, True)[0])
        put = float(pricing.bs_price(spot, strike, tte, rate, q, sigma, False)[0])
        parity = spot * math.exp(-q * tte) - strike * math.exp(-rate * tte)
        assert call - put == pytest.approx(parity, abs=1e-8)

    def test_q_zero_matches_plain_black_scholes(self) -> None:
        call = float(pricing.bs_price(100.0, 100.0, 0.5, 0.04, 0.0, 0.25, True)[0])
        euro = float(pricing.european_price(100.0, 100.0, 0.5, 0.04, 0.0, 0.25, True)[0])
        assert call == pytest.approx(euro, abs=1e-10)
        greeks = pricing.bs_greeks(100.0, 90.0, 1.0, 0.05, 0.04, 0.2, True)
        assert float(greeks["delta"][0]) <= math.exp(-0.04) + 1e-9

    def test_american_put_exceeds_european_put_at_positive_rates(self) -> None:
        euro = float(pricing.european_price(80.0, 100.0, 1.0, 0.05, 0.0, 0.25, False)[0])
        amer = float(pricing.american_price(80.0, 100.0, 1.0, 0.05, 0.0, 0.25, False)[0])
        assert amer > euro
        assert amer >= 20.0 - 1e-9


class TestSignedPnl:
    """A short leg must lose money when the mark rises."""

    def test_short_leg_pnl_at_expiry(self) -> None:
        ctx = _ctx(spot=100.0, rate=0.0)
        expiry = "2026-07-17"
        legs = [_leg("call", 100.0, -1, 5.0, expiry)]
        valuer = oc.Valuer(ctx, legs, [0.30], 100)
        t_h = ctx.tte(expiry)
        # At expiry, spot 120, strike 100 -> intrinsic 20, entry 5 -> loss -1500.
        assert float(valuer.pnl([120.0], t_h)[0]) == pytest.approx(-1500.0)
        # At expiry, spot 100 -> intrinsic 0, entry 5 -> profit +500.
        assert float(valuer.pnl([100.0], t_h)[0]) == pytest.approx(500.0)


class TestSpreadClassification:
    """Bull vs bear must depend on the strike order, not on leg count."""

    def test_vertical_and_straddle_names(self) -> None:
        exp = "2026-07-17"
        assert oc.classify([_leg("call", 105.0, 1, 10.0, exp, 0), _leg("call", 95.0, -1, 14.0, exp, 1)]) == "Bear Call Spread"
        assert oc.classify([_leg("call", 95.0, 1, 10.0, exp, 0), _leg("call", 105.0, -1, 5.0, exp, 1)]) == "Bull Call Spread"
        assert oc.classify([_leg("put", 95.0, 1, 6.0, exp, 0), _leg("put", 105.0, -1, 12.0, exp, 1)]) == "Bull Put Spread"
        assert oc.classify([_leg("put", 105.0, 1, 12.0, exp, 0), _leg("put", 95.0, -1, 6.0, exp, 1)]) == "Bear Put Spread"
        assert oc.classify([_leg("call", 100.0, 1, 5.0, exp, 0), _leg("put", 100.0, 1, 5.0, exp, 1)]) == "Long Straddle"

    def test_multi_expiry_calendar_and_diagonal(self) -> None:
        assert oc.classify([
            _leg("call", 100.0, -1, 3.0, "2026-07-17", 0),
            _leg("call", 100.0, 1, 5.0, "2026-09-18", 1),
        ]) == "Long Call Calendar"
        assert oc.classify([
            _leg("call", 105.0, -1, 2.0, "2026-07-17", 0),
            _leg("call", 95.0, 1, 9.0, "2026-09-18", 1),
        ]) == "Long Call Diagonal"


class TestBreakevensProbabilitiesAndStress:
    """Exact break-evens, bounded/unbounded flags, probabilities, and stress grid."""

    def test_short_put_and_bull_call_spread_breakevens(self) -> None:
        ctx = _ctx(spot=100.0, rate=0.05)
        exp = "2026-07-17"
        t_h = ctx.tte(exp)

        put_val = oc.Valuer(ctx, [_leg("put", 95.0, -1, 3.0, exp)], [0.25], 100)
        put_pay = oc.payoff_analysis(put_val, 100.0, t_h, 0.25, [95.0])
        assert put_pay["breakevens"] == pytest.approx([92.0], abs=1e-3)
        assert put_pay["max_profit"] == pytest.approx(300.0, abs=1e-2)
        assert put_pay["max_loss"] == pytest.approx(-9200.0, abs=1.0)

        spread_legs = [_leg("call", 95.0, 1, 7.0, exp, 0), _leg("call", 105.0, -1, 3.0, exp, 1)]
        spread_val = oc.Valuer(ctx, spread_legs, [0.25, 0.25], 100)
        spread_pay = oc.payoff_analysis(spread_val, 100.0, t_h, 0.25, [95.0, 105.0])
        assert spread_pay["breakevens"] == pytest.approx([99.0], abs=1e-3)
        assert spread_pay["max_profit_unbounded"] is False
        assert spread_pay["max_loss_unbounded"] is False

        probs = oc.probabilities(spread_val, spread_pay, None, ctx, t_h, 0.25, [105.0])
        assert probs["measure"] == "risk_neutral"
        assert 0.0 <= probs["profit_prob"] <= 1.0
        assert probs["profit_prob"] + probs["loss_prob"] == pytest.approx(1.0, abs=0.02)

    def test_long_call_unbounded_profit_and_stress_scenarios(self) -> None:
        ctx = _ctx(spot=100.0, rate=0.05)
        exp = "2026-07-17"
        t_h = ctx.tte(exp)
        valuer = oc.Valuer(ctx, [_leg("call", 105.0, 1, 2.0, exp)], [0.35], 100)
        pay = oc.payoff_analysis(valuer, 100.0, t_h, 0.35, [105.0])
        assert pay["max_profit_unbounded"] is True
        assert pay["max_loss_unbounded"] is False

        events = {"before_horizon": True, "implied_move": {"move_1sd_pct": 8.0}}
        _, stress = oc.scenario_grid(valuer, 100.0, t_h, [], events=events)
        names = [row["name"] for row in stress]
        assert "spot +20%" in names
        assert "spot +20% and IV -10 points" in names
        assert any("earnings down 8.0%" in n for n in names)
        assert any("earnings up 8.0%" in n for n in names)

