---
name: options-strategy-suggestions
description: >
  Suggests options strategy from stock analysis verdict + IV regime.
  Use when user asks "what options strategy", "strategia opzioni",
  "how to trade [ticker] with options", or after stock analysis.

metadata:
  argument-hint: "[ticker with analysis context]"
---

# Options Strategy Suggestions

## Execution

### Via MCP (server already running)
```
Call: suggest_options_strategy(
    ticker="<TICKER>",
    composite_score=<SCORE>,
    verdict="<VERDICT>",
    risk_tolerance="medium",
    allow_undefined_risk=False
)
```
The MCP tool reads historical 1Y IV rank (falling back to 30-day IV/RV ratio),
checks upcoming earnings, and returns **defined-risk structures by default**.
Any verdict starting with `Avoid` returns `No Entry`.

### Defined-risk strategy matrix (default: `allow_undefined_risk=False`)

| Outlook | Score | IV / RV Regime | Earnings <= 30d | Strategy | Target DTE |
|---------|-------|----------------|-----------------|----------|------------|
| Avoid* | any | any | any | **No Entry** | — |
| Bullish | any | HIGH (`IVR > 70` or `IV/RV >= 1.25`) | No | Bull Put Spread | 30-45 |
| Bullish | ≥ 70 | LOW / NORMAL | any | LEAPS Call (~0.75-0.80 Δ) | 300+ |
| Bullish | < 70 or unknown IV | any / earnings | any | Bull Call Spread | 45-60 |
| Neutral | < 60 | HIGH | No | Iron Condor | 30-45 |
| Neutral | < 60 | LOW / NORMAL / earnings | any | Long Calendar Spread | 25-35 / 55-75 |
| Bearish | any | HIGH | No | Bear Call Spread | 30-45 |
| Bearish | any | LOW / NORMAL / earnings | any | Bear Put Spread | 45-60 |

Undefined-risk structures (`Synthetic Long 2:1`, `Cash-Secured Put`) are only
proposed when the user explicitly requests undefined risk AND the account
profile allows it (`allow_undefined_risk=True`).

## Output
1. **Strategy name** + defined-risk structure description
2. **Rationale** — verdict, IV rank or IV/RV_30d ratio, earnings window
3. **Candidate verification** — compare 4-5 expiries with `analyze_options`
4. **Sizing** — run `size_position` against account profile and portfolio heat
5. **Exit plan** — 50% credit TP, 1R stop, 21-DTE time stop, earnings rule
6. **Warnings** — earnings IV crush, ex-dividend assignment, liquidity (limit orders only)
