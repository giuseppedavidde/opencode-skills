# Volume Profile — Purged Walk-Forward Calibration Report

- **Generated**: 2026-11-28T18:13:24+00:00
- **Method**: `purged_walk_forward` (horizon 120 trading days, purge 120d, embargo 5d, round-trip cost 10.0 bps)
- **Sample**: 489 S&P 500 point-in-time symbols, 33 non-overlapping dates (12272 total obs; 9988 strictly OOS across 7 folds, 2014-10-27 to 2026-04-13)
- **Acceptance gate (`accept_probability_artifact`)**: **REJECTED** — out-of-sample Brier 0.2339 is not better than naive 0.2336

## Headline Out-of-Sample Metrics

| Metric | Model (Isotonic PAVA) | Naive Base Rate | Skill / Result |
|---|---:|---:|---:|
| Brier (raw > 0) | 0.233865 | 0.233638 | BSS -0.0970% |
| Log-loss (raw > 0) | 0.661515 | 0.660923 | worse |
| Brier (beat SPY) | 0.250094 | 0.250005 | BSS -0.0360% |

### Non-Overlapping Cross-Sectional Rank IC (Favorability vs Forward Return)

- Raw return IC: mean `-0.0318`, std `0.1397`, t-stat `-1.137` (n=25 dates)
- SPY-excess IC: mean `-0.0318`, std `0.1397`, t-stat `-1.137` (n=25 dates)

## OOS Performance by Volume Profile Zone

| Zone | N | Raw Hit | Beat SPY | Mean Raw | Median Raw | Mean Excess vs SPY | Plan Return | Plan Hit |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `discount` | 2207 | 63.3% | 45.3% | +7.38% | +6.28% | -0.86% | +1.79% | 64.0% |
| `inside` | 2676 | 61.7% | 45.3% | +5.96% | +5.16% | -1.08% | +1.29% | 64.0% |
| `extended` | 5105 | 65.3% | 47.4% | +6.32% | +5.77% | -0.08% | +0.67% | 57.5% |

## OOS Performance Conditioned on Trend (`Close > SMA200`)

| Regime Bucket | N | Raw Hit | Beat SPY | Mean Raw | Mean Excess vs SPY |
|---|---:|---:|---:|---:|---:|
| `discount_uptrend_pullback` | 7 | 14.3% | 14.3% | -4.82% | -10.98% |
| `discount_downtrend_falling_knife` | 2200 | 63.4% | 45.4% | +7.42% | -0.82% |
| `extended_uptrend_momentum` | 5068 | 65.3% | 47.4% | +6.32% | -0.08% |
| `inside_uptrend` | 1161 | 62.5% | 46.4% | +5.72% | -0.81% |
| `inside_downtrend` | 1515 | 61.1% | 44.5% | +6.14% | -1.29% |

## Expanding Purged Folds

| Fold | Train Window | Test Window | N_train | N_test | Brier OOS | Brier Naive | BSS | IC (Raw) |
|---:|---|---|---:|---:|---:|---:|---:|---:|
| 1 | 2011-01-03..2013-11-12 | 2014-10-27..2016-04-04 | 1980 | 1274 | 0.23348 | 0.23269 | -0.34% | -0.0439 |
| 2 | 2011-01-03..2015-10-09 | 2016-09-22..2018-02-28 | 3229 | 1423 | 0.20258 | 0.20244 | -0.07% | +0.0304 |
| 3 | 2011-01-03..2017-09-06 | 2018-08-20..2020-01-27 | 4612 | 1541 | 0.25668 | 0.25647 | -0.08% | -0.1527 |
| 4 | 2011-01-03..2019-08-05 | 2020-07-17..2021-12-20 | 6124 | 1658 | 0.22578 | 0.22578 | +0.00% | +0.0777 |
| 5 | 2011-01-03..2021-06-30 | 2022-06-13..2023-11-16 | 7758 | 1743 | 0.22033 | 0.22033 | -0.00% | -0.0128 |
| 6 | 2011-01-03..2023-05-26 | 2024-05-10..2025-10-17 | 9478 | 1860 | 0.24825 | 0.24795 | -0.12% | -0.0888 |
| 7 | 2011-01-03..2025-04-28 | 2026-04-13..2026-04-13 | 11305 | 489 | 0.27495 | 0.27458 | -0.14% | -0.0341 |

## Known Limitations

1. Historical S&P 500 CSV captures point-in-time entry dates and major delistings (2020-2026) but older delisted names remain underrepresented (residual survivorship bias in raw returns; SPY-excess returns mitigate most drift bias).
2. Daily OHLCV volume profiles approximate volume-at-price uniformly across `[Low, High]`.
3. Fixed 10 bps round-trip cost approximates liquid US large-cap execution, excluding market impact.
