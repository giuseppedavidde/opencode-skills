"""Purged walk-forward evaluation & isotonic calibration of the Volume Profile rule.

Eliminates the overlapping-window bias of daily rolling labels by:

1. Sampling strictly non-overlapping evaluation dates spaced by ``horizon_days``
   (120 trading days by default, matching :data:`signal_engine.HORIZON_DAYS`).
2. Enforcing point-in-time S&P 500 membership (``date_added`` / ``date_removed``)
   when a historical constituents table is supplied.
3. Evaluating expanding walk-forward folds with explicit purging
   (``label_end_date < test_start_date``) and an embargo gap (``embargo_days``
   trading days) between training and test periods (López de Prado, Ch. 7).
4. Fitting exact Pool Adjacent Violators (PAVA) isotonic calibration inside
   each training fold and scoring strictly out-of-sample against the expanding
   naive base rate using Brier score, Brier Skill Score, log-loss, and
   date-level cross-sectional Spearman rank IC.

Zero external ML dependencies: uses only ``numpy``, ``scipy``, and ``pandas``.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

from trading_mcp.analysis.signal_engine import HORIZON_DAYS, build_long_plan
from trading_mcp.analysis.volume_profile import PROFILE_BARS, build_profile, zone_of

DEFAULT_HORIZON_DAYS = HORIZON_DAYS
DEFAULT_EMBARGO_DAYS = 5
DEFAULT_COST_BPS = 10.0  # 5 bps per side for liquid US large caps
MIN_INIT_TRAIN_DATES = 8  # ~4 years of non-overlapping 120d horizons
FOLD_TEST_DATES = 4       # ~2 years per OOS fold


# ── Exact PAVA Isotonic Regression (zero sklearn dependency) ─────────


def fit_isotonic_pava(
    x: np.ndarray,
    y: np.ndarray,
    *,
    increasing: bool = True,
) -> tuple[list[float], list[float]]:
    """Exact Pool Adjacent Violators Algorithm (PAVA) on 1-D inputs.

    Aggregates duplicate ``x`` values into weighted blocks, then merges
    adjacent blocks that violate monotonicity until the solution is exact.

    Returns:
        ``(iso_x, iso_y)`` sorted ascending by ``iso_x``, ready for ``np.interp``.
    """
    x_arr = np.asarray(x, dtype=float)
    y_arr = np.asarray(y, dtype=float)
    valid = np.isfinite(x_arr) & np.isfinite(y_arr)
    x_arr, y_arr = x_arr[valid], y_arr[valid]
    if x_arr.size == 0:
        return [], []

    order = np.argsort(x_arr, kind="mergesort")
    x_sorted, y_sorted = x_arr[order], y_arr[order]
    unique_x, starts, counts = np.unique(x_sorted, return_index=True, return_counts=True)
    means = np.add.reduceat(y_sorted, starts) / counts

    # Each block: [x_min, x_max, weighted_sum, weight, x_values_indices]
    blocks: list[list[Any]] = [
        [float(ux), float(ux), float(m * c), float(c), [idx]]
        for idx, (ux, m, c) in enumerate(zip(unique_x, means, counts))
    ]
    stack: list[list[Any]] = []
    for blk in blocks:
        stack.append(blk)
        while len(stack) >= 2:
            prev, curr = stack[-2], stack[-1]
            prev_mean = prev[2] / prev[3]
            curr_mean = curr[2] / curr[3]
            violates = (prev_mean > curr_mean) if increasing else (prev_mean < curr_mean)
            if not violates:
                break
            prev[1] = curr[1]
            prev[2] += curr[2]
            prev[3] += curr[3]
            prev[4].extend(curr[4])
            stack.pop()

    fitted = np.empty(unique_x.shape[0], dtype=float)
    for blk in stack:
        val = min(1.0, max(0.0, blk[2] / blk[3]))
        for idx in blk[4]:
            fitted[idx] = val

    return [round(float(v), 4) for v in unique_x], [round(float(v), 6) for v in fitted]


def predict_isotonic(x: np.ndarray, iso_x: list[float], iso_y: list[float]) -> np.ndarray:
    """Evaluate a PAVA isotonic knot curve at ``x``."""
    x_arr = np.asarray(x, dtype=float)
    if not iso_x or not iso_y:
        return np.full(x_arr.shape, np.nan, dtype=float)
    return np.clip(np.interp(x_arr, iso_x, iso_y), 0.0, 1.0)


def brier_score(y_true: np.ndarray, y_prob: np.ndarray) -> float:
    """Mean squared probability error."""
    return float(np.mean((np.asarray(y_true, dtype=float) - np.asarray(y_prob, dtype=float)) ** 2))


def log_loss(y_true: np.ndarray, y_prob: np.ndarray, eps: float = 1e-6) -> float:
    """Binary cross-entropy loss with probability clipping."""
    y = np.asarray(y_true, dtype=float)
    p = np.clip(np.asarray(y_prob, dtype=float), eps, 1.0 - eps)
    return float(-np.mean(y * np.log(p) + (1.0 - y) * np.log(1.0 - p)))


# ── Point-in-time panel construction ─────────────────────────────────


def _simulate_plan_return(
    frame: pd.DataFrame,
    pos: int,
    horizon: int,
    entry: float,
    stop: float,
    target: float,
    cost_frac: float,
) -> tuple[float, str]:
    """Conservative first-touch simulation (stop checked before target on same bar)."""
    highs = frame["High"].to_numpy(dtype=float)[pos + 1 : pos + 1 + horizon]
    lows = frame["Low"].to_numpy(dtype=float)[pos + 1 : pos + 1 + horizon]
    closes = frame["Close"].to_numpy(dtype=float)[pos + 1 : pos + 1 + horizon]
    for hi, lo in zip(highs, lows):
        if lo <= stop:
            return (stop / entry - 1.0) - cost_frac, "stop"
        if hi >= target:
            return (target / entry - 1.0) - cost_frac, "target"
    return (float(closes[-1]) / entry - 1.0) - cost_frac, "horizon"


def _pit_active(
    membership: dict[str, tuple[pd.Timestamp | None, pd.Timestamp | None]] | None,
    symbol: str,
    ts: pd.Timestamp,
) -> bool:
    if membership is None:
        return True
    bounds = membership.get(symbol)
    if bounds is None:
        return False
    added, removed = bounds
    if added is not None and ts < added:
        return False
    if removed is not None and ts >= removed:
        return False
    return True


def build_vp_panel(  # pylint: disable=too-many-arguments,too-many-locals,too-many-branches
    ohlcv: dict[str, pd.DataFrame],
    benchmark: pd.DataFrame,
    *,
    membership: dict[str, tuple[pd.Timestamp | None, pd.Timestamp | None]] | None = None,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
    step_days: int | None = None,
    cost_bps: float = DEFAULT_COST_BPS,
    profile_bars: int = PROFILE_BARS,
) -> pd.DataFrame:
    """Build a non-overlapping point-in-time panel using the live VP & plan code.

    Args:
        ohlcv: Mapping ``symbol -> DataFrame`` with ``Open, High, Low, Close,
            Volume`` and optional ``Adj Close``, sorted ascending by date.
        benchmark: Benchmark (SPY) OHLCV DataFrame for excess-return labels.
        membership: Optional point-in-time ``{symbol: (date_added, date_removed)}``.
        horizon_days: Forward return horizon in trading days (default 120).
        step_days: Spacing between evaluation dates (default ``horizon_days`` ->
            strictly non-overlapping evaluation grid).
        cost_bps: Round-trip transaction cost in basis points deducted from returns.
        profile_bars: Lookback window for :func:`volume_profile.build_profile`.
    """
    step = step_days if step_days is not None else horizon_days
    cost_frac = cost_bps / 10_000.0

    bench = benchmark.dropna(subset=["Close"]).sort_index()
    bench_adj = bench["Adj Close"] if "Adj Close" in bench.columns else bench["Close"]
    bench_dates = bench.index
    if len(bench_dates) <= profile_bars + horizon_days:
        return pd.DataFrame()

    # Common non-overlapping calendar anchored on benchmark trading dates
    eval_indices = list(range(profile_bars, len(bench_dates) - horizon_days, step))
    eval_dates = [bench_dates[i] for i in eval_indices]
    spy_fwd_map: dict[pd.Timestamp, tuple[float, pd.Timestamp]] = {}
    for idx in eval_indices:
        dt_start = bench_dates[idx]
        dt_end = bench_dates[idx + horizon_days]
        p0 = float(bench_adj.iloc[idx])
        p1 = float(bench_adj.iloc[idx + horizon_days])
        if p0 > 0 and math.isfinite(p0) and math.isfinite(p1):
            spy_fwd_map[dt_start] = (p1 / p0 - 1.0, dt_end)

    rows: list[dict[str, Any]] = []
    for symbol, raw in sorted(ohlcv.items()):
        frame = raw.dropna(subset=["Open", "High", "Low", "Close", "Volume"]).sort_index()
        if len(frame) < profile_bars + horizon_days + 5:
            continue
        adj = frame["Adj Close"] if "Adj Close" in frame.columns else frame["Close"]
        sma200 = frame["Close"].rolling(200, min_periods=200).mean()
        date_to_pos = {ts: pos for pos, ts in enumerate(frame.index)}

        for dt_start in eval_dates:
            if dt_start not in spy_fwd_map or not _pit_active(membership, symbol, dt_start):
                continue
            pos = date_to_pos.get(dt_start)
            if pos is None or pos < profile_bars or pos + horizon_days >= len(frame):
                continue

            window = frame.iloc[pos - profile_bars + 1 : pos + 1]
            prof = build_profile(window, bars=profile_bars, sensitivity=True)
            if not prof.get("available") or prof.get("score") is None or prof.get("atr") is None:
                continue

            p0_adj = float(adj.iloc[pos])
            p1_adj = float(adj.iloc[pos + horizon_days])
            if not (p0_adj > 0 and math.isfinite(p0_adj) and math.isfinite(p1_adj)):
                continue

            raw_ret = (p1_adj / p0_adj - 1.0) - cost_frac
            spy_ret, label_end = spy_fwd_map[dt_start]
            excess_ret = raw_ret - spy_ret

            score = float(prof["score"])
            fav = 100.0 - score
            zone = zone_of(score)
            sens = prof.get("sensitivity") or {}
            entry = float(frame["Close"].iloc[pos])
            atr = float(prof["atr"])
            sma_val = float(sma200.iloc[pos]) if pd.notna(sma200.iloc[pos]) else float("nan")
            above_sma200 = bool(math.isfinite(sma_val) and entry > sma_val)

            plan = build_long_plan(entry, atr, prof)
            plan_ret: float | None = None
            plan_exit: str | None = None
            if plan["valid"] and plan["stop_price"] is not None and plan["target_price"] is not None:
                plan_ret, plan_exit = _simulate_plan_return(
                    frame, pos, horizon_days, entry, float(plan["stop_price"]),
                    float(plan["target_price"]), cost_frac,
                )

            rows.append({
                "symbol": symbol,
                "date": dt_start,
                "label_end_date": label_end,
                "extension_score": score,
                "favorability": fav,
                "vp_zone": zone,
                "zone_stable": bool(sens.get("zone_stable", True)),
                "above_sma200": above_sma200,
                "fwd_return_raw": raw_ret,
                "spy_fwd_return": spy_ret,
                "excess_return": excess_ret,
                "y_pos": int(raw_ret > 0.0),
                "y_beat_spy": int(excess_ret > 0.0),
                "plan_valid": bool(plan["valid"]),
                "plan_rr": plan["reward_risk"],
                "plan_return": plan_ret,
                "plan_exit": plan_exit,
            })

    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows).sort_values(["date", "symbol"]).reset_index(drop=True)


# ── Purged Walk-Forward Engine ───────────────────────────────────────


@dataclass
class FoldResult:
    """Out-of-sample summary of one expanding purged walk-forward fold."""

    fold: int
    train_start: str
    train_end: str
    test_start: str
    test_end: str
    n_train: int
    n_test: int
    train_base_rate: float
    test_base_rate: float
    brier_oos: float
    brier_naive_oos: float
    brier_skill_score: float
    logloss_oos: float
    logloss_naive_oos: float
    mean_ic_raw: float | None
    mean_ic_excess: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "fold": self.fold,
            "train_start": self.train_start,
            "train_end": self.train_end,
            "test_start": self.test_start,
            "test_end": self.test_end,
            "n_train": self.n_train,
            "n_test": self.n_test,
            "train_base_rate": round(self.train_base_rate, 4),
            "test_base_rate": round(self.test_base_rate, 4),
            "brier_oos": round(self.brier_oos, 6),
            "brier_naive_oos": round(self.brier_naive_oos, 6),
            "brier_skill_score": round(self.brier_skill_score, 5),
            "logloss_oos": round(self.logloss_oos, 6),
            "logloss_naive_oos": round(self.logloss_naive_oos, 6),
            "mean_ic_raw": round(self.mean_ic_raw, 4) if self.mean_ic_raw is not None else None,
            "mean_ic_excess": round(self.mean_ic_excess, 4) if self.mean_ic_excess is not None else None,
        }


def _date_ics(df: pd.DataFrame, score_col: str, target_col: str) -> list[float]:
    ics: list[float] = []
    for _, grp in df.groupby("date"):
        if len(grp) < 10 or grp[score_col].nunique() < 2 or grp[target_col].nunique() < 2:
            continue
        rho, _ = spearmanr(grp[score_col], grp[target_col])
        if math.isfinite(float(rho)):
            ics.append(float(rho))
    return ics


def _ic_summary(ics: list[float]) -> dict[str, Any]:
    if not ics:
        return {"mean_ic": None, "std_ic": None, "n_dates": 0, "t_stat": None}
    arr = np.asarray(ics, dtype=float)
    mean = float(arr.mean())
    std = float(arr.std(ddof=1)) if arr.size > 1 else 0.0
    t_stat = float(mean / (std / math.sqrt(arr.size))) if arr.size > 1 and std > 1e-12 else None
    return {
        "mean_ic": round(mean, 4),
        "std_ic": round(std, 4),
        "n_dates": int(arr.size),
        "t_stat": round(t_stat, 3) if t_stat is not None else None,
    }


def _zone_breakdown(df: pd.DataFrame) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for zone in ("discount", "inside", "extended"):
        sub = df[df["vp_zone"] == zone]
        if sub.empty:
            continue
        plans = sub[sub["plan_return"].notna()]
        out[zone] = {
            "n": int(len(sub)),
            "hit_rate_raw": round(float(sub["y_pos"].mean()), 4),
            "hit_rate_beat_spy": round(float(sub["y_beat_spy"].mean()), 4),
            "mean_return_raw": round(float(sub["fwd_return_raw"].mean()), 4),
            "median_return_raw": round(float(sub["fwd_return_raw"].median()), 4),
            "mean_excess_vs_spy": round(float(sub["excess_return"].mean()), 4),
            "median_excess_vs_spy": round(float(sub["excess_return"].median()), 4),
            "plan_mean_return": round(float(plans["plan_return"].mean()), 4) if len(plans) else None,
            "plan_hit_rate": round(float((plans["plan_return"] > 0).mean()), 4) if len(plans) else None,
        }
    return out


def _trend_conditioned_breakdown(df: pd.DataFrame) -> dict[str, dict[str, Any]]:
    buckets = {
        "discount_uptrend_pullback": (df["vp_zone"] == "discount") & df["above_sma200"],
        "discount_downtrend_falling_knife": (df["vp_zone"] == "discount") & (~df["above_sma200"]),
        "extended_uptrend_momentum": (df["vp_zone"] == "extended") & df["above_sma200"],
        "inside_uptrend": (df["vp_zone"] == "inside") & df["above_sma200"],
        "inside_downtrend": (df["vp_zone"] == "inside") & (~df["above_sma200"]),
    }
    out: dict[str, dict[str, Any]] = {}
    for label, mask in buckets.items():
        sub = df[mask]
        if sub.empty:
            continue
        out[label] = {
            "n": int(len(sub)),
            "hit_rate_raw": round(float(sub["y_pos"].mean()), 4),
            "hit_rate_beat_spy": round(float(sub["y_beat_spy"].mean()), 4),
            "mean_return_raw": round(float(sub["fwd_return_raw"].mean()), 4),
            "mean_excess_vs_spy": round(float(sub["excess_return"].mean()), 4),
        }
    return out


def run_purged_walk_forward(  # pylint: disable=too-many-locals
    panel: pd.DataFrame,
    *,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
    embargo_days: int = DEFAULT_EMBARGO_DAYS,
    min_train_dates: int = MIN_INIT_TRAIN_DATES,
    test_dates_per_fold: int = FOLD_TEST_DATES,
    cost_bps: float = DEFAULT_COST_BPS,
) -> dict[str, Any]:
    """Run expanding purged + embargoed walk-forward calibration on ``panel``."""
    if panel.empty:
        raise ValueError("empty volume-profile panel")

    dates = sorted(panel["date"].unique())
    if len(dates) < min_train_dates + 2:
        raise ValueError(
            f"need at least {min_train_dates + 2} non-overlapping dates, got {len(dates)}"
        )

    embargo_td = pd.Timedelta(days=int(round(embargo_days * 365.0 / 252.0)) + 1)

    folds: list[FoldResult] = []
    oos_y_pos: list[np.ndarray] = []
    oos_p_pos: list[np.ndarray] = []
    oos_naive_pos: list[np.ndarray] = []

    oos_y_spy: list[np.ndarray] = []
    oos_p_spy: list[np.ndarray] = []
    oos_naive_spy: list[np.ndarray] = []

    oos_frames: list[pd.DataFrame] = []
    oos_ics_raw: list[float] = []
    oos_ics_excess: list[float] = []

    cursor = min_train_dates
    fold_idx = 0
    while cursor < len(dates):
        test_slice = dates[cursor : cursor + test_dates_per_fold]
        if not test_slice:
            break
        test_start = pd.Timestamp(test_slice[0])
        test_end = pd.Timestamp(test_slice[-1])
        purge_cutoff = test_start - embargo_td

        # Strict purge: label_end_date must finish BEFORE test_start - embargo
        train_df = panel[panel["label_end_date"] <= purge_cutoff]
        test_df = panel[panel["date"].isin(test_slice)]
        cursor += test_dates_per_fold
        if len(train_df) < 50 or len(test_df) < 20:
            continue

        fold_idx += 1
        x_tr = train_df["favorability"].to_numpy(dtype=float)
        y_tr_pos = train_df["y_pos"].to_numpy(dtype=float)
        y_tr_spy = train_df["y_beat_spy"].to_numpy(dtype=float)

        x_te = test_df["favorability"].to_numpy(dtype=float)
        y_te_pos = test_df["y_pos"].to_numpy(dtype=float)
        y_te_spy = test_df["y_beat_spy"].to_numpy(dtype=float)

        iso_x_pos, iso_y_pos = fit_isotonic_pava(x_tr, y_tr_pos, increasing=True)
        p_te_pos = predict_isotonic(x_te, iso_x_pos, iso_y_pos)
        base_pos = float(y_tr_pos.mean())
        naive_te_pos = np.full_like(y_te_pos, base_pos)

        iso_x_spy, iso_y_spy = fit_isotonic_pava(x_tr, y_tr_spy, increasing=True)
        p_te_spy = predict_isotonic(x_te, iso_x_spy, iso_y_spy)
        base_spy = float(y_tr_spy.mean())
        naive_te_spy = np.full_like(y_te_spy, base_spy)

        b_model = brier_score(y_te_pos, p_te_pos)
        b_naive = brier_score(y_te_pos, naive_te_pos)
        bss = 1.0 - (b_model / b_naive) if b_naive > 0 else 0.0
        ll_model = log_loss(y_te_pos, p_te_pos)
        ll_naive = log_loss(y_te_pos, naive_te_pos)

        ics_raw = _date_ics(test_df, "favorability", "fwd_return_raw")
        ics_exc = _date_ics(test_df, "favorability", "excess_return")
        oos_ics_raw.extend(ics_raw)
        oos_ics_excess.extend(ics_exc)

        folds.append(
            FoldResult(
                fold=fold_idx,
                train_start=pd.Timestamp(train_df["date"].min()).date().isoformat(),
                train_end=pd.Timestamp(train_df["date"].max()).date().isoformat(),
                test_start=test_start.date().isoformat(),
                test_end=test_end.date().isoformat(),
                n_train=int(len(train_df)),
                n_test=int(len(test_df)),
                train_base_rate=base_pos,
                test_base_rate=float(y_te_pos.mean()),
                brier_oos=b_model,
                brier_naive_oos=b_naive,
                brier_skill_score=bss,
                logloss_oos=ll_model,
                logloss_naive_oos=ll_naive,
                mean_ic_raw=float(np.mean(ics_raw)) if ics_raw else None,
                mean_ic_excess=float(np.mean(ics_exc)) if ics_exc else None,
            )
        )

        oos_y_pos.append(y_te_pos)
        oos_p_pos.append(p_te_pos)
        oos_naive_pos.append(naive_te_pos)
        oos_y_spy.append(y_te_spy)
        oos_p_spy.append(p_te_spy)
        oos_naive_spy.append(naive_te_spy)
        oos_frames.append(test_df)

    if not folds:
        raise ValueError("no valid purged walk-forward folds produced")

    all_y_pos = np.concatenate(oos_y_pos)
    all_p_pos = np.concatenate(oos_p_pos)
    all_naive_pos = np.concatenate(oos_naive_pos)

    all_y_spy = np.concatenate(oos_y_spy)
    all_p_spy = np.concatenate(oos_p_spy)
    all_naive_spy = np.concatenate(oos_naive_spy)

    oos_df = pd.concat(oos_frames, ignore_index=True)

    brier_oos = brier_score(all_y_pos, all_p_pos)
    brier_naive_oos = brier_score(all_y_pos, all_naive_pos)
    bss_oos = 1.0 - (brier_oos / brier_naive_oos) if brier_naive_oos > 0 else 0.0

    brier_spy_oos = brier_score(all_y_spy, all_p_spy)
    brier_spy_naive_oos = brier_score(all_y_spy, all_naive_spy)
    bss_spy_oos = 1.0 - (brier_spy_oos / brier_spy_naive_oos) if brier_spy_naive_oos > 0 else 0.0

    # Production isotonic knots fitted on the full non-overlapping sample
    full_iso_x, full_iso_y = fit_isotonic_pava(
        panel["favorability"].to_numpy(dtype=float),
        panel["y_pos"].to_numpy(dtype=float),
        increasing=True,
    )
    full_iso_x_spy, full_iso_y_spy = fit_isotonic_pava(
        panel["favorability"].to_numpy(dtype=float),
        panel["y_beat_spy"].to_numpy(dtype=float),
        increasing=True,
    )

    beats_naive_raw = brier_oos < brier_naive_oos
    beats_naive_spy = brier_spy_oos < brier_spy_naive_oos

    return {
        "version": "1.0.0",
        "signal": "volume_profile_mean_reversion",
        "horizon_days": horizon_days,
        "cost_bps_round_trip": cost_bps,
        "validation": {
            "method": "purged_walk_forward",
            "n_folds": len(folds),
            "purge_gap_trading_days": horizon_days,
            "embargo_trading_days": embargo_days,
            "non_overlapping_step_days": horizon_days,
            "oos_start": folds[0].test_start,
            "oos_end": folds[-1].test_end,
            "n_total_obs": int(len(panel)),
            "n_oos_obs": int(len(oos_df)),
            "n_symbols": int(panel["symbol"].nunique()),
            "n_eval_dates": int(len(dates)),
            "n_oos_dates": int(oos_df["date"].nunique()),
        },
        "metrics": {
            "brier_oos": round(brier_oos, 6),
            "brier_naive_oos": round(brier_naive_oos, 6),
            "brier_skill_score_oos": round(bss_oos, 5),
            "logloss_oos": round(log_loss(all_y_pos, all_p_pos), 6),
            "logloss_naive_oos": round(log_loss(all_y_pos, all_naive_pos), 6),
            "beats_naive_raw": beats_naive_raw,
            "brier_beat_spy_oos": round(brier_spy_oos, 6),
            "brier_beat_spy_naive_oos": round(brier_spy_naive_oos, 6),
            "brier_skill_score_beat_spy_oos": round(bss_spy_oos, 5),
            "beats_naive_beat_spy": beats_naive_spy,
            "oos_base_rate_raw": round(float(all_y_pos.mean()), 4),
            "oos_base_rate_beat_spy": round(float(all_y_spy.mean()), 4),
            "spearman_ic_raw_oos": _ic_summary(oos_ics_raw),
            "spearman_ic_excess_oos": _ic_summary(oos_ics_excess),
        },
        "isotonic_X": full_iso_x,
        "isotonic_Y": full_iso_y,
        "isotonic_beat_spy_X": full_iso_x_spy,
        "isotonic_beat_spy_Y": full_iso_y_spy,
        "oos_by_zone": _zone_breakdown(oos_df),
        "oos_by_trend_regime": _trend_conditioned_breakdown(oos_df),
        "folds": [f.to_dict() for f in folds],
    }


def data_digest(ohlcv: dict[str, pd.DataFrame]) -> tuple[str, str]:
    """Compute a deterministic SHA-256 and manifest string over the input OHLCV panel."""
    lines: list[str] = []
    for sym in sorted(ohlcv):
        df = ohlcv[sym]
        if df.empty:
            continue
        first = pd.Timestamp(df.index[0]).date().isoformat()
        last = pd.Timestamp(df.index[-1]).date().isoformat()
        lines.append(f"{sym},{first},{last},{len(df)}")
    manifest = "\n".join(lines)
    digest = hashlib.sha256(manifest.encode("utf-8")).hexdigest()
    summary = f"{len(lines)} symbols; sha256={digest[:16]}"
    return digest, summary
