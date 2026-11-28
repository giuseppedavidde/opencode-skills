"""Offline tests for US macro/OpEx calendar automation and purged walk-forward VP calibration."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from research.vp_calibration import walk_forward as wf
from trading_mcp.analysis import options_calc as oc
from trading_mcp.analysis import signal_engine
from trading_mcp.calibration import load_artifact, write_lock
from trading_mcp.data import macro_calendar as mc
from trading_mcp.data.backends.base import ChainData
from trading_mcp.data.quotes import Quote


class TestUsDerivativeAndMacroCalendar:
    """Deterministic OpEx/Quad-Witching/VIX expiries, official schedules, and parsers."""

    def test_monthly_opex_and_good_friday_rollback(self) -> None:
        # 2025-04-18 is Good Friday (3rd Friday of April 2025) -> rolled back to Thu 2025-04-17.
        assert mc.monthly_opex(2025, 4) == date(2025, 4, 17)
        # December 2026 3rd Friday is 2026-12-18 (Quad Witching).
        assert mc.monthly_opex(2026, 12) == date(2026, 12, 18)
        assert mc.is_quad_witching(12) is True
        assert mc.is_quad_witching(11) is False

    def test_vix_monthly_expiry_cboe_rule(self) -> None:
        # January 2027 3rd Friday is 2027-01-15 -> 30 days prior is Wed 2026-12-16.
        assert mc.vix_monthly_expiry(2026, 12) == date(2026, 12, 16)
        assert mc.vix_monthly_expiry(2026, 12).weekday() == 2  # Wednesday

    def test_upcoming_macro_events_december_2026(self) -> None:
        now = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)
        res = mc.upcoming_macro_events(now=now, horizon_days=25)
        kinds = [ev["kind"] for ev in res["events"]]
        assert {"NFP", "FOMC", "CPI", "VIX_EXPIRY", "QUAD_WITCHING", "PCE"} <= set(kinds)
        assert res["next_high_impact"]["kind"] == "NFP"
        assert res["next_high_impact"]["date"] == "2026-12-04"
        assert res["event_risk_48h"] is True
        assert res["event_risk_7d"] is True
        assert res["next_opex"]["kind"] == "QUAD_WITCHING"
        assert res["next_opex"]["date"] == "2026-12-18"
        fomc = next(ev for ev in res["events"] if ev["kind"] == "FOMC")
        assert fomc["date"] == "2026-12-09" and fomc["sep"] is True
        assert res["warnings"] == []

    def test_horizon_past_official_coverage_emits_warning(self) -> None:
        now = datetime(2027, 11, 20, 15, 0, tzinfo=timezone.utc)
        res = mc.upcoming_macro_events(now=now, horizon_days=90)
        assert any("FOMC official schedule verified only through" in w for w in res["warnings"])
        assert any("CPI official schedule verified only through" in w for w in res["warnings"])

    def test_official_html_and_json_parsers(self) -> None:
        fomc_html = """
        <div class="panel">
          <div class="panel-heading">2028 FOMC Meetings</div>
          <div class="fomc-meeting">
            <div class="fomc-meeting__month">March</div>
            <div class="fomc-meeting__date">14-15*</div>
          </div>
          <div class="fomc-meeting">
            <div class="fomc-meeting__month">April/May</div>
            <div class="fomc-meeting__date">30-1</div>
          </div>
        </div>
        """
        fomc = mc.parse_fomc_html(fomc_html)
        assert fomc == [
            {"date": "2028-03-15", "time": "14:00", "sep": True},
            {"date": "2028-05-01", "time": "14:00", "sep": False},
        ]

        bls_html = """
        <table><tr><td>January 2028</td><td>Feb. 10, 2028</td><td>08:30 AM</td></tr></table>
        """
        assert mc.parse_bls_release_html(bls_html) == [{"date": "2028-02-10", "time": "08:30"}]

        bea_json = {
            "Personal Income and Outlays": {
                "release_dates": ["2028-01-27T13:30:00+00:00", "2028-06-30T12:30:00+00:00"]
            }
        }
        assert mc.parse_bea_release_json(bea_json) == [
            {"date": "2028-01-27", "time": "08:30"},
            {"date": "2028-06-30", "time": "08:30"},
        ]

    def test_analyze_options_includes_macro_events_and_quad_witching_flag(self) -> None:
        now = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)  # Mon before FOMC Dec 9 & CPI Dec 10
        expiry = "2026-12-18"  # Quarterly Quad Witching

        class FakeProvider:
            def get_options_expirations(self, ticker: str) -> list[str]:
                return [expiry]

            def get_quote(self, ticker: str) -> Quote:
                return Quote(
                    symbol=ticker,
                    price=100.0,
                    as_of=now.isoformat(),
                    source="test",
                    freshness="realtime",
                )

            def get_info_with_meta(self, ticker: str):
                from trading_mcp.data.provider import InfoMeta

                return {"quoteType": "ETF", "currency": "USD"}, InfoMeta(symbol=ticker)

            def get_options_chain(self, ticker: str, exp: str) -> ChainData:
                calls = pd.DataFrame({
                    "strike": [95.0, 100.0, 105.0],
                    "bid": [5.8, 2.2, 0.5],
                    "ask": [6.0, 2.4, 0.6],
                    "lastPrice": [5.9, 2.3, 0.55],
                    "volume": [200, 500, 300],
                    "openInterest": [1000, 2000, 1500],
                    "impliedVolatility": [0.25, 0.24, 0.25],
                })
                puts = pd.DataFrame({
                    "strike": [95.0, 100.0, 105.0],
                    "bid": [0.6, 2.1, 5.7],
                    "ask": [0.7, 2.3, 5.9],
                    "lastPrice": [0.65, 2.2, 5.8],
                    "volume": [200, 500, 300],
                    "openInterest": [1000, 2000, 1500],
                    "impliedVolatility": [0.26, 0.24, 0.25],
                })
                return ChainData(
                    calls=calls,
                    puts=puts,
                    source="test",
                    spot=100.0,
                    expiry=exp,
                    as_of=now.isoformat(),
                    as_of_basis="quote_time",
                )

        res = oc.analyze_options_position(
            "SPY",
            [{"type": "call", "strike": 100.0, "qty": 1, "entry_premium": 2.30}],
            expiry,
            now=now,
            source=FakeProvider(),
        )
        assert res.get("error") is None
        macro_block = res["events"]["macro_events_before_last_expiry"]
        kinds = {ev["kind"] for ev in macro_block["events"]}
        assert {"FOMC", "CPI", "VIX_EXPIRY", "QUAD_WITCHING"} <= kinds
        flag_names = {f["flag"] for f in res["management_flags"]}
        assert "macro_event_within_7d" in flag_names
        assert "quad_witching_expiry" in flag_names


class TestPurgedWalkForwardVpCalibration:
    """PAVA isotonic regression, strict purging, and locked artifact verification."""

    def test_pava_isotonic_is_monotone_and_exact(self) -> None:
        x = np.array([10.0, 20.0, 20.0, 40.0, 60.0, 80.0])
        y = np.array([0.2, 0.8, 0.6, 0.4, 0.5, 0.9])
        iso_x, iso_y = wf.fit_isotonic_pava(x, y, increasing=True)
        assert iso_x == [10.0, 20.0, 40.0, 60.0, 80.0]
        assert all(iso_y[i] <= iso_y[i + 1] + 1e-12 for i in range(len(iso_y) - 1))
        # Points 20 (w=2, mean=0.7), 40 (w=1, mean=0.4), 60 (w=1, mean=0.5) pool to (1.4+0.4+0.5)/4 = 0.575
        assert iso_y[1] == pytest.approx(0.575, abs=1e-5)
        assert iso_y[2] == pytest.approx(0.575, abs=1e-5)
        assert iso_y[3] == pytest.approx(0.575, abs=1e-5)
        preds = wf.predict_isotonic(np.array([10.0, 50.0, 80.0]), iso_x, iso_y)
        assert preds[0] == pytest.approx(0.2)
        assert preds[1] == pytest.approx(0.575)
        assert preds[2] == pytest.approx(0.9)

    def test_purged_walk_forward_enforces_strict_label_purge(self) -> None:
        # Synthetic panel with a true signal where favorability predicts y_pos
        rng = np.random.default_rng(42)
        dates = pd.date_range("2015-01-05", periods=16, freq="170D")
        rows = []
        for dt in dates:
            end = dt + pd.Timedelta(days=168)
            for s in range(30):
                fav = float(rng.choice([20.0, 40.0, 60.0, 80.0]))
                prob = 0.30 + 0.006 * fav
                y_pos = int(rng.random() < prob)
                ret = 0.12 if y_pos else -0.08
                rows.append({
                    "symbol": f"S{s:02d}",
                    "date": dt,
                    "label_end_date": end,
                    "extension_score": 100.0 - fav,
                    "favorability": fav,
                    "vp_zone": "discount" if fav >= 60 else ("extended" if fav <= 40 else "inside"),
                    "zone_stable": True,
                    "above_sma200": True,
                    "fwd_return_raw": ret,
                    "spy_fwd_return": 0.03,
                    "excess_return": ret - 0.03,
                    "y_pos": y_pos,
                    "y_beat_spy": int(ret > 0.03),
                    "plan_valid": True,
                    "plan_rr": 2.0,
                    "plan_return": ret,
                    "plan_exit": "horizon",
                })
        panel = pd.DataFrame(rows)
        res = wf.run_purged_walk_forward(
            panel, horizon_days=120, embargo_days=5, min_train_dates=6, test_dates_per_fold=3
        )
        assert res["validation"]["method"] == "purged_walk_forward"
        assert res["validation"]["n_folds"] >= 2
        assert res["metrics"]["brier_oos"] < res["metrics"]["brier_naive_oos"]
        assert res["metrics"]["beats_naive_raw"] is True
        for fold in res["folds"]:
            assert fold["train_end"] < fold["test_start"]

    def test_committed_vp_calibration_artifact_verifies_with_full_provenance(self) -> None:
        path = signal_engine._BUNDLED_VP_CALIBRATION
        assert path.is_file(), "bundled vp_calibration.json must exist"
        artifact = load_artifact(
            path,
            name="vp_calibration",
            source="vp_calibration",
            code_root=signal_engine._MCP_ROOT,
        )
        assert artifact is not None
        assert artifact.verified is True, artifact.verification_note
        assert artifact.provenance == "payload+code+data"

        status = signal_engine.calibration_status(25.0, path=path)
        assert status["calibration_verified"] is True
        assert status["calibration_provenance"] == "payload+code+data"
        assert status["validation_status"] in ("calibrated_walk_forward", "walk_forward_tested_no_edge")

    def test_signal_engine_accepts_winning_walk_forward_artifact(self, tmp_path: Path) -> None:
        artifact_path = tmp_path / "vp_calibration.json"
        payload = {
            "version": "1.0.0",
            "validation": {
                "method": "purged_walk_forward",
                "n_oos_obs": 1000,
                "oos_start": "2020-01-01",
                "oos_end": "2026-01-01",
            },
            "metrics": {"brier_oos": 0.19, "brier_naive_oos": 0.23},
            "isotonic_X": [20.0, 50.0, 80.0],
            "isotonic_Y": [0.45, 0.60, 0.78],
        }
        artifact_path.write_text(json.dumps(payload), encoding="utf-8")
        write_lock(artifact_path)

        status = signal_engine.calibration_status(20.0, path=artifact_path)
        assert status["calibration_status"] == "calibrated"
        assert status["validation_status"] == "calibrated_walk_forward"
        assert status["hit_rate_calibrated"] == pytest.approx(0.78)
