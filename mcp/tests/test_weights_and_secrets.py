"""Modifier scale, weights loading, secret files and the scanner modifier path."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from trading_mcp.config import _secret_from_file
from trading_mcp.weights_config import WeightsConfig, load_weights


def _synthetic_ohlcv(bars: int = 250) -> pd.DataFrame:
    """Deterministic OHLCV frame with a datetime index (no network)."""
    rng = np.random.default_rng(7)
    close = 20.0 + np.cumsum(rng.normal(0.02, 0.15, bars))
    index = pd.date_range("2025-01-01", periods=bars, freq="B")
    return pd.DataFrame(
        {
            "Open": close - 0.1,
            "High": close + 0.3,
            "Low": close - 0.3,
            "Close": close,
            "Volume": rng.integers(500_000, 2_000_000, bars).astype(float),
        },
        index=index,
    )


def _no_hotlist() -> None:
    """Stand-in for the WSB hotlist in the offline scanner test."""
    return None


class TestModifierScale:
    """Defaults and JSON overrides of ``ModifierScale``."""

    def test_modifier_scale_defaults(self) -> None:
        """Every modifier weight has its documented default."""
        scale = WeightsConfig().modifier_scale  # pylint: disable=no-member
        values = scale.model_dump()  # pylint: disable=no-member
        assert values["multi_timeframe"] == 0.2
        assert values["market_structure"] == 0.10
        assert values["squeeze_play"] == 0.2
        assert values["sot_weis_wave"] == 0.2

    def test_load_weights_custom_modifier_scale(self, tmp_path: Path) -> None:
        """A file overrides only the given keys; the rest keeps the default."""
        path = tmp_path / "weights.json"
        path.write_text(
            json.dumps(
                {"modifier_scale": {"multi_timeframe": 0.35, "squeeze_play": 0.45}}
            ),
            encoding="utf-8",
        )
        values = load_weights(path).modifier_scale.model_dump()  # pylint: disable=no-member
        assert values["multi_timeframe"] == pytest.approx(0.35)
        assert values["squeeze_play"] == pytest.approx(0.45)
        assert values["market_structure"] == 0.10


class TestSecretFromFile:
    """``config._secret_from_file``: path from env, value stripped, never logged."""

    def test_strips_content(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Surrounding whitespace does not reach the key."""
        path = tmp_path / "key.txt"
        path.write_text("  my_secret_key \n", encoding="utf-8")
        monkeypatch.setenv("TEST_SECRET_FILE", str(path))
        assert _secret_from_file("TEST_SECRET_FILE") == "my_secret_key"

    def test_missing_path_is_none(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """An unreadable path degrades to ``None``."""
        monkeypatch.setenv("TEST_SECRET_FILE", str(tmp_path / "absent.txt"))
        assert _secret_from_file("TEST_SECRET_FILE") is None

    def test_blank_file_is_none(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A file with only whitespace is not a key."""
        path = tmp_path / "blank.txt"
        path.write_text("   \n\t\n", encoding="utf-8")
        monkeypatch.setenv("TEST_SECRET_FILE", str(path))
        assert _secret_from_file("TEST_SECRET_FILE") is None

    def test_unset_variable_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An unset variable means no file lookup."""
        monkeypatch.delenv("TEST_SECRET_FILE", raising=False)
        assert _secret_from_file("TEST_SECRET_FILE") is None


class TestProcessTickerModifierScale:  # pylint: disable=too-few-public-methods
    """``process_ticker`` reads ``wcfg.modifier_scale`` and must never fail on it.

    The scanner data entry points (``_fetch_with_retry``, ``_spot_price``) and
    the network-bound helpers are patched, so the run is offline and
    deterministic.
    """

    def test_process_ticker_no_attribute_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A deterministic OHLCV frame yields a scored row, not an exception."""
        from trading_mcp.analysis import (  # pylint: disable=import-outside-toplevel
            fundamentals,
            scanner,
        )

        hist = _synthetic_ohlcv()
        info = {"sector": "Consumer Cyclical", "shortPercentOfFloat": 0.12}

        monkeypatch.setattr(
            scanner, "_fetch_with_retry", lambda symbol, max_retries=2: (None, info, hist)
        )
        monkeypatch.setattr(
            scanner, "_spot_price", lambda symbol, frame: (25.0, "2026-01-02", "close")
        )
        monkeypatch.setattr(scanner, "_get_spx_hist", pd.DataFrame)
        monkeypatch.setattr(scanner, "_get_wsb_hotlist", _no_hotlist)
        monkeypatch.setattr(
            scanner,
            "compute_sentiment_6d",
            lambda *a, **k: (55.0, "mocked", {"news": 55.0}),
        )
        monkeypatch.setattr(
            scanner, "compute_squeeze_play", lambda *a, **k: (55, "mocked")
        )
        monkeypatch.setattr(
            scanner, "compute_earnings_surprise", lambda *a, **k: (None, "mocked")
        )
        monkeypatch.setattr(
            scanner, "compute_fundamentals", lambda raw: (55.0, "mocked")
        )
        monkeypatch.setattr(
            scanner, "compute_competitive_positioning", lambda raw: (50.0, "mocked")
        )
        monkeypatch.setattr(
            fundamentals, "compute_fundamentals_enriched", lambda raw: raw
        )

        result = scanner.process_ticker(
            {"symbol": "GME", "name": "GameStop"}, fetch_news=False
        )

        assert result is not None
        assert isinstance(result, dict)
        assert result["final_score"] is not None
        assert "modifiers" in result
