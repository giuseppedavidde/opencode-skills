"""CLI runner for the purged walk-forward Volume Profile calibration study.

Usage::

    python -m research.vp_calibration.run_calibration
    python -m research.vp_calibration.run_calibration --max-symbols 120

Outputs in ``mcp/research/vp_calibration/output/``:

- ``vp_calibration.json``       locked calibration artifact consumed by ``signal_engine.py``
- ``vp_calibration.lock.json``  SHA-256 fingerprint + code_sha256 + data_sha256
- ``report.md``                 human-readable purged walk-forward report
"""

from __future__ import annotations

import argparse
import json
import logging
import pickle
from pathlib import Path
from typing import Any

import pandas as pd
import yfinance as yf

from trading_mcp.calibration import accept_probability_artifact, load_artifact, write_lock
from trading_mcp.timeutil import utc_iso

from .walk_forward import (
    DEFAULT_COST_BPS,
    DEFAULT_EMBARGO_DAYS,
    DEFAULT_HORIZON_DAYS,
    build_vp_panel,
    data_digest,
    run_purged_walk_forward,
)

LOGGER = logging.getLogger("vp_calibration")

PACKAGE_DIR = Path(__file__).resolve().parent
MCP_ROOT = PACKAGE_DIR.parents[1]
UNIVERSE_CSV = MCP_ROOT / "src" / "trading_mcp" / "data" / "historical_universe_sp500.csv"
CACHE_DIR = PACKAGE_DIR / "data_cache"
OUTPUT_DIR = PACKAGE_DIR / "output"

PERIOD_START = "2010-01-01"
PERIOD_END = "2026-11-28"
DOWNLOAD_CHUNK = 80
CODE_FILES = (
    "src/trading_mcp/analysis/volume_profile.py",
    "src/trading_mcp/analysis/signal_engine.py",
    "research/vp_calibration/walk_forward.py",
)


def load_pit_membership(csv_path: Path = UNIVERSE_CSV) -> dict[str, tuple[pd.Timestamp | None, pd.Timestamp | None]]:
    """Load point-in-time S&P 500 membership bounds ``{symbol: (added, removed)}``."""
    frame = pd.read_csv(csv_path, comment="#")
    frame.columns = [str(col).strip() for col in frame.columns]
    bounds: dict[str, tuple[pd.Timestamp | None, pd.Timestamp | None]] = {}
    for _, row in frame.iterrows():
        sym = str(row.get("symbol", "")).strip().upper()
        if not sym:
            continue
        added_raw = str(row.get("date_added", "")).strip()
        removed_raw = str(row.get("date_removed", "")).strip()
        added = pd.to_datetime(added_raw, errors="coerce") if added_raw and added_raw.lower() != "nan" else pd.NaT
        removed = pd.to_datetime(removed_raw, errors="coerce") if removed_raw and removed_raw.lower() != "nan" else pd.NaT
        bounds[sym] = (None if pd.isna(added) else added, None if pd.isna(removed) else removed)
    return bounds


def _extract_symbol(raw: pd.DataFrame, symbol: str) -> pd.DataFrame | None:
    if raw.empty:
        return None
    if isinstance(raw.columns, pd.MultiIndex):
        if symbol not in raw.columns.get_level_values(0):
            return None
        sub = raw[symbol].copy()
    else:
        sub = raw.copy()
    cols = [c for c in ("Open", "High", "Low", "Close", "Adj Close", "Volume") if c in sub.columns]
    if not {"Open", "High", "Low", "Close", "Volume"} <= set(cols):
        return None
    sub = sub.loc[:, cols].dropna(subset=["Open", "High", "Low", "Close", "Volume"])
    if len(sub) < 300:
        return None
    sub.index = pd.to_datetime(sub.index).tz_localize(None)
    return sub.sort_index()


def fetch_panel_ohlcv(
    symbols: list[str],
    *,
    start: str = PERIOD_START,
    end: str = PERIOD_END,
    use_cache: bool = True,
) -> tuple[dict[str, pd.DataFrame], pd.DataFrame]:
    """Download raw + Adj Close daily bars for ``symbols`` and SPY (cached on disk)."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE_DIR / f"vp_ohlcv_{start}_{end}_n{len(symbols)}.pkl"
    if use_cache and cache_file.exists():
        with cache_file.open("rb") as handle:
            cached = pickle.load(handle)
        return cached["ohlcv"], cached["spy"]

    ohlcv: dict[str, pd.DataFrame] = {}
    for pos in range(0, len(symbols), DOWNLOAD_CHUNK):
        chunk = symbols[pos : pos + DOWNLOAD_CHUNK]
        LOGGER.info("Downloading chunk %d-%d of %d", pos, pos + len(chunk), len(symbols))
        raw = yf.download(
            chunk,
            start=start,
            end=end,
            auto_adjust=False,
            group_by="ticker",
            threads=True,
            progress=False,
        )
        for sym in chunk:
            df = _extract_symbol(raw, sym)
            if df is not None:
                ohlcv[sym] = df

    spy_raw = yf.download(
        ["SPY"],
        start=start,
        end=end,
        auto_adjust=False,
        group_by="ticker",
        threads=False,
        progress=False,
    )
    spy = _extract_symbol(spy_raw, "SPY")
    if spy is None:
        raise RuntimeError("failed to download SPY benchmark")

    with cache_file.open("wb") as handle:
        pickle.dump({"ohlcv": ohlcv, "spy": spy}, handle, protocol=pickle.HIGHEST_PROTOCOL)
    return ohlcv, spy


def render_markdown(artifact: dict[str, Any], accepted: bool, reason: str) -> str:
    """Render a concise, honest Markdown report of the purged walk-forward study."""
    val = artifact["validation"]
    met = artifact["metrics"]
    lines = [
        "# Volume Profile — Purged Walk-Forward Calibration Report",
        "",
        f"- **Generated**: {artifact.get('generated_at')}",
        f"- **Method**: `{val['method']}` (horizon {artifact['horizon_days']} trading days, "
        f"purge {val['purge_gap_trading_days']}d, embargo {val['embargo_trading_days']}d, "
        f"round-trip cost {artifact['cost_bps_round_trip']} bps)",
        f"- **Sample**: {val['n_symbols']} S&P 500 point-in-time symbols, {val['n_eval_dates']} "
        f"non-overlapping dates ({val['n_total_obs']} total obs; {val['n_oos_obs']} strictly OOS "
        f"across {val['n_folds']} folds, {val['oos_start']} to {val['oos_end']})",
        f"- **Acceptance gate (`accept_probability_artifact`)**: **{'ACCEPTED' if accepted else 'REJECTED'}** — {reason}",
        "",
        "## Headline Out-of-Sample Metrics",
        "",
        "| Metric | Model (Isotonic PAVA) | Naive Base Rate | Skill / Result |",
        "|---|---:|---:|---:|",
        f"| Brier (raw > 0) | {met['brier_oos']:.6f} | {met['brier_naive_oos']:.6f} | BSS {met['brier_skill_score_oos']:+.4%} |",
        f"| Log-loss (raw > 0) | {met['logloss_oos']:.6f} | {met['logloss_naive_oos']:.6f} | {'better' if met['logloss_oos'] < met['logloss_naive_oos'] else 'worse'} |",
        f"| Brier (beat SPY) | {met['brier_beat_spy_oos']:.6f} | {met['brier_beat_spy_naive_oos']:.6f} | BSS {met['brier_skill_score_beat_spy_oos']:+.4%} |",
        "",
        "### Non-Overlapping Cross-Sectional Rank IC (Favorability vs Forward Return)",
        "",
        f"- Raw return IC: mean `{met['spearman_ic_raw_oos']['mean_ic']}`, "
        f"std `{met['spearman_ic_raw_oos']['std_ic']}`, "
        f"t-stat `{met['spearman_ic_raw_oos']['t_stat']}` (n={met['spearman_ic_raw_oos']['n_dates']} dates)",
        f"- SPY-excess IC: mean `{met['spearman_ic_excess_oos']['mean_ic']}`, "
        f"std `{met['spearman_ic_excess_oos']['std_ic']}`, "
        f"t-stat `{met['spearman_ic_excess_oos']['t_stat']}` (n={met['spearman_ic_excess_oos']['n_dates']} dates)",
        "",
        "## OOS Performance by Volume Profile Zone",
        "",
        "| Zone | N | Raw Hit | Beat SPY | Mean Raw | Median Raw | Mean Excess vs SPY | Plan Return | Plan Hit |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for zone, row in (artifact.get("oos_by_zone") or {}).items():
        pr = f"{row['plan_mean_return']:+.2%}" if row["plan_mean_return"] is not None else "n/a"
        ph = f"{row['plan_hit_rate']:.1%}" if row["plan_hit_rate"] is not None else "n/a"
        lines.append(
            f"| `{zone}` | {row['n']} | {row['hit_rate_raw']:.1%} | {row['hit_rate_beat_spy']:.1%} | "
            f"{row['mean_return_raw']:+.2%} | {row['median_return_raw']:+.2%} | "
            f"{row['mean_excess_vs_spy']:+.2%} | {pr} | {ph} |"
        )

    lines.extend([
        "",
        "## OOS Performance Conditioned on Trend (`Close > SMA200`)",
        "",
        "| Regime Bucket | N | Raw Hit | Beat SPY | Mean Raw | Mean Excess vs SPY |",
        "|---|---:|---:|---:|---:|---:|",
    ])
    for bucket, row in (artifact.get("oos_by_trend_regime") or {}).items():
        lines.append(
            f"| `{bucket}` | {row['n']} | {row['hit_rate_raw']:.1%} | {row['hit_rate_beat_spy']:.1%} | "
            f"{row['mean_return_raw']:+.2%} | {row['mean_excess_vs_spy']:+.2%} |"
        )

    lines.extend([
        "",
        "## Expanding Purged Folds",
        "",
        "| Fold | Train Window | Test Window | N_train | N_test | Brier OOS | Brier Naive | BSS | IC (Raw) |",
        "|---:|---|---|---:|---:|---:|---:|---:|---:|",
    ])
    for fold in artifact.get("folds") or []:
        ic_str = f"{fold['mean_ic_raw']:+.4f}" if fold["mean_ic_raw"] is not None else "n/a"
        lines.append(
            f"| {fold['fold']} | {fold['train_start']}..{fold['train_end']} | "
            f"{fold['test_start']}..{fold['test_end']} | {fold['n_train']} | {fold['n_test']} | "
            f"{fold['brier_oos']:.5f} | {fold['brier_naive_oos']:.5f} | "
            f"{fold['brier_skill_score']:+.2%} | {ic_str} |"
        )

    lines.extend([
        "",
        "## Known Limitations",
        "",
        "1. Historical S&P 500 CSV captures point-in-time entry dates and major delistings (2020-2026) "
        "but older delisted names remain underrepresented (residual survivorship bias in raw returns; "
        "SPY-excess returns mitigate most drift bias).",
        "2. Daily OHLCV volume profiles approximate volume-at-price uniformly across `[Low, High]`.",
        "3. Fixed 10 bps round-trip cost approximates liquid US large-cap execution, excluding market impact.",
        "",
    ])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run purged walk-forward VP calibration")
    parser.add_argument("--max-symbols", type=int, default=0, help="Limit universe size (0 = all)")
    parser.add_argument("--no-cache", action="store_true", help="Force fresh yfinance download")
    parser.add_argument("--horizon", type=int, default=DEFAULT_HORIZON_DAYS)
    parser.add_argument("--embargo", type=int, default=DEFAULT_EMBARGO_DAYS)
    parser.add_argument("--cost-bps", type=float, default=DEFAULT_COST_BPS)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    membership = load_pit_membership()
    symbols = sorted(membership)
    if args.max_symbols > 0:
        symbols = symbols[: args.max_symbols]

    ohlcv, spy = fetch_panel_ohlcv(symbols, use_cache=not args.no_cache)
    LOGGER.info("Building non-overlapping VP panel on %d symbols...", len(ohlcv))
    panel = build_vp_panel(
        ohlcv,
        spy,
        membership=membership,
        horizon_days=args.horizon,
        step_days=args.horizon,
        cost_bps=args.cost_bps,
    )
    LOGGER.info("Panel built: %d non-overlapping rows across %d dates", len(panel), panel["date"].nunique())

    artifact = run_purged_walk_forward(
        panel,
        horizon_days=args.horizon,
        embargo_days=args.embargo,
        cost_bps=args.cost_bps,
    )
    artifact["generated_at"] = utc_iso()
    artifact["universe"] = {
        "name": "sp500_historical",
        "source": "src/trading_mcp/data/historical_universe_sp500.csv",
        "period_start": PERIOD_START,
        "period_end": PERIOD_END,
        "point_in_time_filtered": True,
    }

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    artifact_path = OUTPUT_DIR / "vp_calibration.json"
    artifact_path.write_text(
        json.dumps(artifact, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    digest, manifest = data_digest(ohlcv)
    write_lock(
        artifact_path,
        code_files=CODE_FILES,
        code_root=MCP_ROOT,
        data_sha256=digest,
        data_manifest=manifest,
    )

    loaded = load_artifact(artifact_path, name="vp_calibration", source="vp_calibration", code_root=MCP_ROOT)
    accepted, reason = accept_probability_artifact(loaded)
    report_md = render_markdown(artifact, accepted, reason)
    (OUTPUT_DIR / "report.md").write_text(report_md, encoding="utf-8")

    print(f"Wrote {artifact_path} (provenance={loaded.provenance if loaded else 'none'})")
    print(f"Acceptance gate: {'ACCEPTED' if accepted else 'REJECTED'} — {reason}")
    print(f"OOS Brier raw: {artifact['metrics']['brier_oos']} vs naive {artifact['metrics']['brier_naive_oos']}")
    print(f"OOS Brier beat-SPY: {artifact['metrics']['brier_beat_spy_oos']} vs naive {artifact['metrics']['brier_beat_spy_naive_oos']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
