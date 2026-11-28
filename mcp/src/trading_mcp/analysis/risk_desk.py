"""Account profile, US equity/options position sizing, portfolio risk & journal.

Deterministic risk-desk calculations shared by the MCP tools:

- **Account profile**: private JSON under ``$TRADING_DATA_DIR`` (or
  ``$XDG_DATA_HOME/trading_mcp``, mode 0700/0600). Unconfigured accounts return
  ``configured=False`` and never invent equity or share counts.
- **Position sizing**: enforces per-trade risk budget (with macro-regime
  scaling), remaining portfolio heat, stress-loss cap, single-ticker
  concentration, US Reg-T / cash buying power, and undefined-risk blocks.
  Flags US Pattern Day Trader (PDT) accounts (margin < $25,000) and T+1 cash
  settlement.
- **Portfolio risk**: aggregates open heat, SPY beta-weighted delta, net
  Greeks, correlated SPY spot+IV stress scenarios, sector/ticker concentration,
  and clustered event risk.
- **Recommendation journal**: append-only JSONL recording entries and outcomes
  with R-multiple expectancy, profit factor, and small-sample warnings.
"""

from __future__ import annotations

import json
import math
import os
import threading
import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from trading_mcp.data.cache_paths import atomic_write_json, is_private, read_json, secure_dir
from trading_mcp.timeutil import utc_iso

APP_DIR_NAME = "trading_mcp"
DATA_DIR_ENV = "TRADING_DATA_DIR"
PROFILE_FILE = "account_profile.json"
JOURNAL_FILE = "recommendations.jsonl"

VALID_MARGIN_TYPES = ("cash", "reg_t", "portfolio_margin")
VALID_INSTRUMENTS = ("stock", "defined_risk_option", "cash_secured_put", "naked_option")
REGIME_MULTIPLIERS: dict[str, float] = {
    "FULL": 1.0,
    "NORMAL": 1.0,
    "SELECTIVE": 0.5,
    "DEFENSIVE": 0.25,
}
PDT_THRESHOLD_USD = 25_000.0
MIN_SIGNIFICANT_SAMPLE = 30

_LOCK = threading.Lock()


class AccountProfile(BaseModel):
    """Persisted trading account profile."""

    equity: float = Field(gt=0.0, description="Account equity in account currency")
    currency: str = Field(default="USD", description="ISO 4217 currency code")
    risk_per_trade_pct: float = Field(default=1.0, gt=0.0, le=10.0, description="Max risk per trade (% equity)")
    max_portfolio_heat_pct: float = Field(default=6.0, gt=0.0, le=50.0, description="Max open portfolio heat (% equity)")
    max_stress_loss_pct: float = Field(default=3.0, gt=0.0, le=30.0, description="Max single-trade stress loss (% equity)")
    margin_type: str = Field(default="reg_t", description="cash | reg_t | portfolio_margin")
    allow_undefined_risk: bool = Field(default=False, description="Allow naked short option strategies")
    max_single_ticker_pct: float = Field(default=20.0, gt=0.0, le=100.0, description="Max single-ticker notional (% equity)")
    max_sector_pct: float = Field(default=35.0, gt=0.0, le=100.0, description="Max sector notional/heat (% equity)")
    updated_at: str = Field(default_factory=utc_iso)


def data_root() -> Path | None:
    """Resolve the private persistent data directory for profile & journal."""
    override = os.environ.get(DATA_DIR_ENV, "").strip()
    if override:
        target = Path(override).expanduser()
        return secure_dir(target) if target.is_absolute() else None
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg and os.path.isabs(xdg):
        return secure_dir(Path(xdg) / APP_DIR_NAME)
    try:
        home = Path.home()
    except (RuntimeError, OSError, KeyError):
        return None
    if not str(home) or not home.is_absolute():
        return None
    return secure_dir(home / ".local" / "share" / APP_DIR_NAME)


def _profile_path(base: Path | None = None) -> Path | None:
    root = secure_dir(base) if base is not None else data_root()
    return (root / PROFILE_FILE) if root is not None else None


def _journal_path(base: Path | None = None) -> Path | None:
    root = secure_dir(base) if base is not None else data_root()
    return (root / JOURNAL_FILE) if root is not None else None


def _pdt_flag(profile: AccountProfile) -> bool:
    return (
        profile.currency.upper() == "USD"
        and profile.margin_type in ("reg_t", "portfolio_margin")
        and profile.equity < PDT_THRESHOLD_USD
    )


def load_account_profile(base: Path | None = None) -> dict[str, Any]:
    """Read the persisted account profile; never invents defaults for equity."""
    path = _profile_path(base)
    raw = read_json(path) if path is not None else None
    if not isinstance(raw, dict) or raw.get("equity") is None:
        return {
            "configured": False,
            "profile": None,
            "pdt_restricted": None,
            "missing_fields": [
                "equity",
                "currency",
                "risk_per_trade_pct",
                "max_portfolio_heat_pct",
                "margin_type",
            ],
            "profile_path": str(path) if path is not None else None,
            "warnings": [
                "account profile is not configured: report per-unit risk only and ask the user "
                "before proposing share or contract quantities"
            ],
        }
    try:
        profile = AccountProfile.model_validate(raw)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        return {
            "configured": False,
            "profile": None,
            "pdt_restricted": None,
            "missing_fields": ["equity", "currency", "risk_per_trade_pct", "margin_type"],
            "profile_path": str(path) if path is not None else None,
            "warnings": [f"stored account profile invalid ({type(exc).__name__}): reconfigure it"],
        }
    pdt = _pdt_flag(profile)
    warnings: list[str] = []
    if pdt:
        warnings.append(
            f"US PDT rule applies: margin account equity ${profile.equity:,.2f} < $25,000 "
            "(max 3 day trades per rolling 5 business days)"
        )
    return {
        "configured": True,
        "profile": profile.model_dump(),
        "pdt_restricted": pdt,
        "missing_fields": [],
        "profile_path": str(path) if path is not None else None,
        "warnings": warnings,
    }


def save_account_profile(
    *,
    equity: float,
    currency: str = "USD",
    risk_per_trade_pct: float = 1.0,
    max_portfolio_heat_pct: float = 6.0,
    max_stress_loss_pct: float = 3.0,
    margin_type: str = "reg_t",
    allow_undefined_risk: bool = False,
    max_single_ticker_pct: float = 20.0,
    max_sector_pct: float = 35.0,
    base: Path | None = None,
) -> dict[str, Any]:
    """Validate and atomically persist the trading account profile."""
    margin_norm = str(margin_type).strip().lower()
    if margin_norm not in VALID_MARGIN_TYPES:
        raise ValueError(f"margin_type must be one of {VALID_MARGIN_TYPES}, got {margin_type!r}")
    if margin_norm == "cash" and allow_undefined_risk:
        raise ValueError("cash accounts cannot allow undefined-risk naked options")
    profile = AccountProfile(
        equity=float(equity),
        currency=str(currency).strip().upper() or "USD",
        risk_per_trade_pct=float(risk_per_trade_pct),
        max_portfolio_heat_pct=float(max_portfolio_heat_pct),
        max_stress_loss_pct=float(max_stress_loss_pct),
        margin_type=margin_norm,
        allow_undefined_risk=bool(allow_undefined_risk),
        max_single_ticker_pct=float(max_single_ticker_pct),
        max_sector_pct=float(max_sector_pct),
        updated_at=utc_iso(),
    )
    path = _profile_path(base)
    if path is None:
        raise OSError("persistent data directory unavailable")
    with _LOCK:
        ok = atomic_write_json(path, profile.model_dump())
    if not ok:
        raise OSError(f"failed to write account profile to {path}")
    return load_account_profile(base)


def reg_t_naked_margin_per_contract(
    *,
    spot: float,
    strike: float,
    credit_per_share: float,
    option_type: str,
    multiplier: int = 100,
) -> float:
    """US Reg-T initial margin for one naked short equity option contract.

    FINRA/CBOE formula: ``max(20% * spot - OTM, 10% * strike) * mult + credit * mult``.
    """
    is_call = str(option_type).strip().lower().startswith("c")
    otm = max(0.0, strike - spot) if is_call else max(0.0, spot - strike)
    base = max(0.20 * spot - otm, 0.10 * strike)
    return round((base + max(0.0, credit_per_share)) * multiplier, 2)


def size_position_calc(  # pylint: disable=too-many-arguments,too-many-locals,too-many-branches,too-many-statements
    *,
    ticker: str,
    instrument: str,
    entry_price: float | None = None,
    stop_price: float | None = None,
    max_loss_per_contract: float | None = None,
    stress_loss_per_contract: float | None = None,
    strike: float | None = None,
    spot: float | None = None,
    credit_per_share: float = 0.0,
    option_type: str = "put",
    current_open_heat_dollars: float = 0.0,
    regime_window: str | None = None,
    earnings_gap_pct: float | None = None,
    contract_multiplier: int = 100,
    profile_override: dict[str, Any] | None = None,
    base: Path | None = None,
) -> dict[str, Any]:
    """Compute exact integer shares or contracts under all risk and margin caps."""
    symbol = str(ticker).strip().upper()
    inst = str(instrument).strip().lower()
    if inst not in VALID_INSTRUMENTS:
        return {
            "ticker": symbol,
            "error": f"instrument must be one of {VALID_INSTRUMENTS}, got {instrument!r}",
            "error_kind": "blocking",
            "degraded": True,
        }

    warnings: list[str] = []
    unit_label = "shares" if inst == "stock" else "contracts"

    # 1. Per-unit risk & buying power (works even before profile is configured)
    risk_per_unit: float | None = None
    stress_per_unit: float | None = None
    bp_per_unit: float | None = None
    notional_per_unit: float | None = None

    if inst == "stock":
        if entry_price is None or stop_price is None or entry_price <= 0 or stop_price <= 0:
            return {
                "ticker": symbol,
                "error": "stock sizing requires positive entry_price and stop_price",
                "error_kind": "blocking",
                "degraded": True,
            }
        raw_risk = abs(entry_price - stop_price)
        if raw_risk <= 0:
            return {
                "ticker": symbol,
                "error": "entry_price and stop_price must differ",
                "error_kind": "blocking",
                "degraded": True,
            }
        if earnings_gap_pct is not None and earnings_gap_pct > 0:
            if entry_price > stop_price:
                risk_per_unit = entry_price - stop_price * (1.0 - earnings_gap_pct)
            else:
                risk_per_unit = stop_price * (1.0 + earnings_gap_pct) - entry_price
            warnings.append(
                f"earnings gap buffer ({earnings_gap_pct * 100:.1f}%) applied: "
                f"risk/share ${raw_risk:.4f} -> ${risk_per_unit:.4f}"
            )
        else:
            risk_per_unit = raw_risk
        stress_per_unit = max(risk_per_unit, entry_price * 0.20)
        notional_per_unit = entry_price
    elif inst == "defined_risk_option":
        if max_loss_per_contract is None or max_loss_per_contract <= 0:
            return {
                "ticker": symbol,
                "error": "defined_risk_option requires max_loss_per_contract > 0 (in dollars)",
                "error_kind": "blocking",
                "degraded": True,
            }
        risk_per_unit = float(max_loss_per_contract)
        stress_per_unit = float(stress_loss_per_contract) if stress_loss_per_contract and stress_loss_per_contract > 0 else risk_per_unit
        bp_per_unit = risk_per_unit
        notional_per_unit = risk_per_unit
    elif inst == "cash_secured_put":
        if strike is None or strike <= 0:
            return {
                "ticker": symbol,
                "error": "cash_secured_put requires strike > 0",
                "error_kind": "blocking",
                "degraded": True,
            }
        assignment_cash = max(0.0, (strike - max(0.0, credit_per_share)) * contract_multiplier)
        stress_default = round(strike * 0.20 * contract_multiplier, 2)
        stress_per_unit = float(stress_loss_per_contract) if stress_loss_per_contract and stress_loss_per_contract > 0 else stress_default
        risk_per_unit = stress_per_unit
        bp_per_unit = assignment_cash
        notional_per_unit = strike * contract_multiplier
    else:  # naked_option
        if strike is None or strike <= 0 or spot is None or spot <= 0:
            return {
                "ticker": symbol,
                "error": "naked_option requires positive spot and strike",
                "error_kind": "blocking",
                "degraded": True,
            }
        if stress_loss_per_contract is None or stress_loss_per_contract <= 0:
            return {
                "ticker": symbol,
                "error": "naked_option requires explicit stress_loss_per_contract > 0 (e.g. spot -20% + IV +20 pts)",
                "error_kind": "blocking",
                "degraded": True,
            }
        risk_per_unit = float(stress_loss_per_contract)
        stress_per_unit = float(stress_loss_per_contract)
        bp_per_unit = reg_t_naked_margin_per_contract(
            spot=spot, strike=strike, credit_per_share=credit_per_share,
            option_type=option_type, multiplier=contract_multiplier,
        )
        notional_per_unit = strike * contract_multiplier

    # 2. Load account profile
    if profile_override is not None:
        profile = AccountProfile.model_validate(profile_override)
        configured = True
    else:
        loaded = load_account_profile(base)
        configured = bool(loaded["configured"])
        profile = AccountProfile.model_validate(loaded["profile"]) if configured else None

    if not configured or profile is None:
        warnings.append(
            "account profile is not configured: no quantity proposed; ask the user for equity, "
            "risk_per_trade_pct, max_portfolio_heat_pct and margin_type"
        )
        return {
            "ticker": symbol,
            "instrument": inst,
            "unit": unit_label,
            "configured": False,
            "recommended_qty": None,
            "risk_per_unit": round(risk_per_unit, 4),
            "stress_loss_per_unit": round(stress_per_unit, 2),
            "buying_power_per_unit": round(bp_per_unit, 2) if bp_per_unit is not None else None,
            "limiting_constraint": "unconfigured_profile",
            "warnings": warnings,
        }

    # 3. Undefined-risk policy gate
    if inst == "naked_option" and not profile.allow_undefined_risk:
        warnings.append(
            "blocked: account profile has allow_undefined_risk=False; use a defined-risk spread "
            "or ask explicit user confirmation to enable undefined risk"
        )
        return {
            "ticker": symbol,
            "instrument": inst,
            "unit": unit_label,
            "configured": True,
            "recommended_qty": 0,
            "risk_per_unit": round(risk_per_unit, 4),
            "stress_loss_per_unit": round(stress_per_unit, 2),
            "buying_power_per_unit": round(bp_per_unit, 2) if bp_per_unit is not None else None,
            "limiting_constraint": "blocked_undefined_risk",
            "warnings": warnings,
        }

    # 4. Buying power per unit for stock depends on margin_type
    if inst == "stock" and entry_price is not None:
        if profile.margin_type == "cash":
            bp_per_unit = entry_price
        elif profile.margin_type == "reg_t":
            bp_per_unit = entry_price * 0.50
        else:
            bp_per_unit = entry_price * 0.25

    if _pdt_flag(profile):
        warnings.append(
            f"US PDT account (${profile.equity:,.2f} < $25,000): avoid same-day round trips beyond 3 in 5 business days"
        )
    if profile.margin_type == "cash":
        warnings.append("cash account (US T+1 settlement): verify settled funds before opening to avoid good-faith violations")

    # 5. Budgets with macro regime multiplier
    window_norm = str(regime_window).strip().upper() if regime_window else "NORMAL"
    regime_mult = REGIME_MULTIPLIERS.get(window_norm, 1.0)
    if regime_mult < 1.0:
        warnings.append(f"macro window {window_norm}: per-trade risk budget scaled by {regime_mult:.2f}x")

    risk_budget = profile.equity * (profile.risk_per_trade_pct / 100.0) * regime_mult
    max_heat_dollars = profile.equity * (profile.max_portfolio_heat_pct / 100.0)
    remaining_heat = max(0.0, max_heat_dollars - max(0.0, float(current_open_heat_dollars)))
    stress_budget = profile.equity * (profile.max_stress_loss_pct / 100.0)
    concentration_budget = profile.equity * (profile.max_single_ticker_pct / 100.0)
    # Keep 50% margin buffer against forced liquidation in stress
    bp_budget = profile.equity * (0.95 if profile.margin_type == "cash" else 0.50)

    caps: dict[str, int] = {
        "risk_budget": int(math.floor(risk_budget / risk_per_unit)) if risk_per_unit > 0 else 0,
        "portfolio_heat": int(math.floor(remaining_heat / risk_per_unit)) if risk_per_unit > 0 else 0,
        "stress_budget": int(math.floor(stress_budget / stress_per_unit)) if stress_per_unit > 0 else 0,
    }
    if bp_per_unit is not None and bp_per_unit > 0:
        caps["buying_power"] = int(math.floor(bp_budget / bp_per_unit))
    if notional_per_unit is not None and notional_per_unit > 0 and inst in ("stock", "cash_secured_put"):
        caps["single_ticker_concentration"] = int(math.floor(concentration_budget / notional_per_unit))

    limiting = min(caps, key=lambda name: caps[name])
    qty = max(0, caps[limiting])

    if qty == 0:
        warnings.append(
            f"recommended quantity is 0 (limited by {limiting}): one unit exceeds the allowed budget; "
            "narrow the spread width or skip the trade"
        )

    total_risk = qty * risk_per_unit
    total_stress = qty * stress_per_unit
    total_bp = qty * bp_per_unit if bp_per_unit is not None else None
    new_heat_dollars = max(0.0, float(current_open_heat_dollars)) + total_risk

    return {
        "ticker": symbol,
        "instrument": inst,
        "unit": unit_label,
        "configured": True,
        "currency": profile.currency,
        "equity": profile.equity,
        "regime_window": window_norm,
        "regime_multiplier": regime_mult,
        "recommended_qty": qty,
        "limiting_constraint": limiting,
        "caps_by_constraint": caps,
        "risk_per_unit": round(risk_per_unit, 4),
        "stress_loss_per_unit": round(stress_per_unit, 2),
        "buying_power_per_unit": round(bp_per_unit, 2) if bp_per_unit is not None else None,
        "total_risk_dollars": round(total_risk, 2),
        "total_risk_pct_equity": round(total_risk / profile.equity * 100.0, 3),
        "total_stress_loss_dollars": round(total_stress, 2),
        "total_stress_loss_pct_equity": round(total_stress / profile.equity * 100.0, 3),
        "total_buying_power_dollars": round(total_bp, 2) if total_bp is not None else None,
        "portfolio_heat_after_dollars": round(new_heat_dollars, 2),
        "portfolio_heat_after_pct": round(new_heat_dollars / profile.equity * 100.0, 3),
        "max_portfolio_heat_pct": profile.max_portfolio_heat_pct,
        "warnings": warnings,
    }


def compute_portfolio_risk(  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
    positions: list[dict[str, Any]],
    *,
    spy_price: float | None = None,
    profile_override: dict[str, Any] | None = None,
    fetch_market: bool = False,
    base: Path | None = None,
) -> dict[str, Any]:
    """Aggregate open heat, SPY beta-weighted delta, Greeks, stress & concentration.

    Each position dict accepts:
      - ``ticker`` (str, required)
      - ``shares`` (float, for stock) or ``delta_shares`` (float, for options/combined)
      - ``price`` (float, underlying spot; auto-fetched if ``fetch_market=True``)
      - ``stop_price`` (float, for stock risk) or ``max_loss`` (float, positive $, for options)
      - ``stress_loss`` (float, positive $)
      - ``gamma_dollars_per_1pct`` (float, optional)
      - ``theta_dollars_per_day`` (float, optional)
      - ``vega_dollars_per_vol_point`` (float, optional)
      - ``beta`` (float, vs SPY; defaults to 1.0 with a warning if unavailable)
      - ``sector`` (str, optional)
      - ``expiry`` (str YYYY-MM-DD, optional)
      - ``next_earnings`` (str YYYY-MM-DD, optional)
    """
    if not positions:
        return {
            "n_positions": 0,
            "total_open_heat_dollars": 0.0,
            "total_open_heat_pct_equity": 0.0,
            "beta_weighted_delta_dollars": 0.0,
            "beta_weighted_delta_spy_shares": 0.0,
            "greeks": {
                "net_delta_dollars": 0.0,
                "gamma_dollars_per_1pct": 0.0,
                "theta_dollars_per_day": 0.0,
                "vega_dollars_per_vol_point": 0.0,
            },
            "stress_scenarios": [],
            "concentration": {"by_ticker": {}, "by_sector": {}},
            "positions": [],
            "warnings": ["no positions provided"],
        }

    provider = None
    if fetch_market:
        from trading_mcp.data.provider import data_provider as provider  # pylint: disable=import-outside-toplevel

    if spy_price is None and provider is not None:
        q_spy = provider.get_quote("SPY")
        if q_spy.price is not None:
            spy_price = float(q_spy.price)

    if profile_override is not None:
        profile = AccountProfile.model_validate(profile_override)
    else:
        loaded = load_account_profile(base)
        profile = AccountProfile.model_validate(loaded["profile"]) if loaded["configured"] else None

    warnings: list[str] = []
    rows: list[dict[str, Any]] = []
    by_ticker_heat: dict[str, float] = {}
    by_ticker_notional: dict[str, float] = {}
    by_sector_notional: dict[str, float] = {}
    earnings_dates: dict[str, list[str]] = {}

    total_heat = 0.0
    total_delta_dollars = 0.0
    total_bwd_dollars = 0.0
    total_gamma_1pct = 0.0
    total_theta = 0.0
    total_vega = 0.0
    total_notional = 0.0
    missing_beta: list[str] = []

    for idx, pos in enumerate(positions):
        ticker = str(pos.get("ticker", "")).strip().upper()
        if not ticker:
            warnings.append(f"position {idx} skipped: missing ticker")
            continue

        spot = pos.get("price")
        beta = pos.get("beta")
        sector = pos.get("sector")
        next_earn = pos.get("next_earnings")

        if provider is not None:
            if spot is None:
                q = provider.get_quote(ticker)
                if q.price is not None:
                    spot = float(q.price)
            if beta is None or not sector or not next_earn:
                info = provider.get_info(ticker) or {}
                if beta is None and info.get("beta") is not None:
                    beta = float(info["beta"])
                if not sector and info.get("sector"):
                    sector = str(info["sector"])
                if not next_earn:
                    from trading_mcp.data.events import parse_corporate_events  # pylint: disable=import-outside-toplevel

                    ev = parse_corporate_events(ticker, info, spot=spot)
                    if ev.next_earnings and ev.next_earnings.start:
                        next_earn = ev.next_earnings.start[:10]

        spot_val = float(spot) if spot is not None and math.isfinite(float(spot)) else None
        if beta is None or not math.isfinite(float(beta)):
            beta_val = 1.0
            missing_beta.append(ticker)
        else:
            beta_val = float(beta)
        sector_val = str(sector).strip() if sector else "Unknown"

        shares = float(pos.get("shares") or 0.0)
        if pos.get("delta_shares") is not None:
            delta_shares = float(pos["delta_shares"])
        else:
            delta_shares = shares

        delta_dollars = (
            float(pos["delta_dollars"])
            if pos.get("delta_dollars") is not None
            else (delta_shares * spot_val if spot_val is not None else 0.0)
        )
        bwd_dollars = delta_dollars * beta_val
        gamma_1pct = float(pos.get("gamma_dollars_per_1pct") or 0.0)
        theta_day = float(pos.get("theta_dollars_per_day") or 0.0)
        vega_pt = float(pos.get("vega_dollars_per_vol_point") or 0.0)

        # Open heat for this position
        heat: float | None = None
        if pos.get("max_loss") is not None:
            heat = abs(float(pos["max_loss"]))
        elif shares != 0 and pos.get("stop_price") is not None:
            ref_entry = float(pos["entry_price"]) if pos.get("entry_price") is not None else (spot_val or 0.0)
            heat = abs(ref_entry - float(pos["stop_price"])) * abs(shares)
        elif pos.get("stress_loss") is not None:
            heat = abs(float(pos["stress_loss"]))
        elif spot_val is not None and shares != 0:
            heat = abs(shares) * spot_val * 0.20
            warnings.append(f"{ticker}: no stop_price/max_loss given; 20% stress proxy used for heat")
        else:
            heat = 0.0
            warnings.append(f"{ticker}: missing stop_price/max_loss; heat could not be verified")

        notional = (
            abs(float(pos["notional"]))
            if pos.get("notional") is not None
            else abs(delta_dollars)
        )

        total_heat += heat
        total_delta_dollars += delta_dollars
        total_bwd_dollars += bwd_dollars
        total_gamma_1pct += gamma_1pct
        total_theta += theta_day
        total_vega += vega_pt
        total_notional += notional

        by_ticker_heat[ticker] = by_ticker_heat.get(ticker, 0.0) + heat
        by_ticker_notional[ticker] = by_ticker_notional.get(ticker, 0.0) + notional
        by_sector_notional[sector_val] = by_sector_notional.get(sector_val, 0.0) + notional
        if next_earn:
            earnings_dates.setdefault(str(next_earn)[:10], []).append(ticker)

        rows.append({
            "ticker": ticker,
            "sector": sector_val,
            "spot": round(spot_val, 4) if spot_val is not None else None,
            "beta": round(beta_val, 3),
            "delta_dollars": round(delta_dollars, 2),
            "beta_weighted_delta_dollars": round(bwd_dollars, 2),
            "gamma_dollars_per_1pct": round(gamma_1pct, 2),
            "theta_dollars_per_day": round(theta_day, 2),
            "vega_dollars_per_vol_point": round(vega_pt, 2),
            "open_heat_dollars": round(heat, 2),
            "notional_dollars": round(notional, 2),
            "next_earnings": next_earn,
        })

    if missing_beta:
        warnings.append(f"beta unavailable for {', '.join(sorted(set(missing_beta)))}: assumed 1.0")

    # Correlated market stress (Taylor 2nd-order: beta*dS + 0.5*gamma*(beta*dS)^2 + vega*dIV)
    stress_specs = (
        ("SPY -10% and IV +10 pts", -10.0, 10.0),
        ("SPY -20% and IV +20 pts", -20.0, 20.0),
        ("SPY +10% and IV -5 pts", 10.0, -5.0),
    )
    stress_scenarios: list[dict[str, Any]] = []
    for name, spy_move_pct, iv_pts in stress_specs:
        est_pnl = 0.0
        for row in rows:
            ticker_move_pct = spy_move_pct * row["beta"]
            # delta_dollars * (move%/100) + 0.5 * gamma_dollars_per_1pct * (move%)^2 + vega * dIV
            # Note: gamma_dollars_per_1pct = gamma * mult * S^2 * 0.01, so for a 1% move
            # the 2nd-order P&L term is 0.5 * gamma * mult * (0.01*S)^2 = 0.5 * gamma_1pct * 0.01.
            d_pnl = row["delta_dollars"] * (ticker_move_pct / 100.0)
            g_pnl = 0.5 * (row["gamma_dollars_per_1pct"] * 0.01) * (ticker_move_pct ** 2)
            v_pnl = row["vega_dollars_per_vol_point"] * iv_pts
            est_pnl += d_pnl + g_pnl + v_pnl
        entry: dict[str, Any] = {
            "scenario": name,
            "spy_move_pct": spy_move_pct,
            "iv_shift_points": iv_pts,
            "estimated_pnl_dollars": round(est_pnl, 2),
        }
        if profile is not None:
            entry["estimated_pnl_pct_equity"] = round(est_pnl / profile.equity * 100.0, 2)
        stress_scenarios.append(entry)

    equity = profile.equity if profile is not None else None
    heat_pct = round(total_heat / equity * 100.0, 3) if equity else None
    within_heat = (heat_pct <= profile.max_portfolio_heat_pct) if (heat_pct is not None and profile) else None
    if within_heat is False and profile is not None:
        warnings.append(
            f"portfolio heat {heat_pct:.2f}% exceeds profile limit {profile.max_portfolio_heat_pct:.2f}%: "
            "do not add new risk"
        )

    # Concentration alerts
    denom = equity if equity else (total_notional if total_notional > 0 else 1.0)
    denom_label = "equity" if equity else "total_notional"
    ticker_conc = {k: round(v / denom * 100.0, 2) for k, v in sorted(by_ticker_notional.items())}
    sector_conc = {k: round(v / denom * 100.0, 2) for k, v in sorted(by_sector_notional.items())}
    max_ticker_limit = profile.max_single_ticker_pct if profile is not None else 20.0
    max_sector_limit = profile.max_sector_pct if profile is not None else 35.0
    for tk, pct in ticker_conc.items():
        if pct > max_ticker_limit:
            warnings.append(f"single-ticker concentration: {tk} is {pct:.1f}% of {denom_label} (limit {max_ticker_limit:.0f}%)")
    for sec, pct in sector_conc.items():
        if sec != "Unknown" and pct > max_sector_limit:
            warnings.append(f"sector concentration: {sec} is {pct:.1f}% of {denom_label} (limit {max_sector_limit:.0f}%)")

    # Clustered earnings alerts (same calendar week / date)
    clustered = {d: sorted(set(tks)) for d, tks in sorted(earnings_dates.items()) if len(set(tks)) >= 2}
    for dt, tks in clustered.items():
        warnings.append(f"clustered earnings on {dt}: {', '.join(tks)}")

    bwd_spy_shares = round(total_bwd_dollars / spy_price, 2) if spy_price and spy_price > 0 else None
    theta_vega = round(total_theta / abs(total_vega), 4) if abs(total_vega) > 1e-9 else None

    return {
        "n_positions": len(rows),
        "equity": equity,
        "currency": profile.currency if profile is not None else "USD",
        "spy_price": round(spy_price, 4) if spy_price is not None else None,
        "total_open_heat_dollars": round(total_heat, 2),
        "total_open_heat_pct_equity": heat_pct,
        "max_portfolio_heat_pct": profile.max_portfolio_heat_pct if profile is not None else None,
        "within_heat_limit": within_heat,
        "beta_weighted_delta_dollars": round(total_bwd_dollars, 2),
        "beta_weighted_delta_spy_shares": bwd_spy_shares,
        "net_exposure_pct_equity": round(total_bwd_dollars / equity * 100.0, 2) if equity else None,
        "greeks": {
            "net_delta_dollars": round(total_delta_dollars, 2),
            "gamma_dollars_per_1pct": round(total_gamma_1pct, 2),
            "theta_dollars_per_day": round(total_theta, 2),
            "vega_dollars_per_vol_point": round(total_vega, 2),
            "theta_to_abs_vega": theta_vega,
        },
        "stress_scenarios": stress_scenarios,
        "concentration": {
            "basis": denom_label,
            "by_ticker_pct": ticker_conc,
            "by_sector_pct": sector_conc,
            "clustered_earnings": clustered,
        },
        "positions": rows,
        "warnings": warnings,
    }


# ── Recommendation journal ───────────────────────────────────────────


def append_recommendation(  # pylint: disable=too-many-arguments,too-many-locals
    *,
    ticker: str,
    workflow_type: str,
    action: str,
    instrument: str,
    entry: float | None = None,
    stop: float | None = None,
    target: float | None = None,
    horizon_days: int | None = None,
    data_as_of: str | None = None,
    sources: list[str] | None = None,
    regime: str | None = None,
    validation_status: str = "unvalidated",
    metrics: dict[str, Any] | None = None,
    notes: str = "",
    rec_id: str | None = None,
    outcome: dict[str, Any] | None = None,
    base: Path | None = None,
) -> dict[str, Any]:
    """Append a new recommendation or outcome close event to the private JSONL journal."""
    path = _journal_path(base)
    if path is None:
        raise OSError("persistent data directory unavailable")

    record_id = str(rec_id).strip() if rec_id else f"rec-{uuid.uuid4().hex[:10]}"
    event_kind = "outcome" if outcome is not None else "entry"
    record: dict[str, Any] = {
        "rec_id": record_id,
        "event": event_kind,
        "logged_at": utc_iso(),
        "ticker": str(ticker).strip().upper(),
        "workflow_type": str(workflow_type).strip().upper(),
        "action": str(action).strip().upper(),
        "instrument": str(instrument).strip(),
        "entry": entry,
        "stop": stop,
        "target": target,
        "horizon_days": horizon_days,
        "as_of": data_as_of,
        "sources": list(sources or []),
        "regime": regime,
        "validation_status": validation_status,
        "metrics": dict(metrics or {}),
        "notes": notes,
        "outcome": dict(outcome) if outcome is not None else None,
    }
    line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return {"status": "logged", "journal_path": str(path), "record": record}


def summarize_recommendations(
    *,
    ticker: str | None = None,
    limit: int = 50,
    base: Path | None = None,
) -> dict[str, Any]:
    """Read the recommendation journal and compute R-multiple performance metrics."""
    path = _journal_path(base)
    if path is None or not path.is_file():
        return {
            "total_logged": 0,
            "open_count": 0,
            "closed_count": 0,
            "hit_rate": None,
            "avg_r": None,
            "expectancy_r": None,
            "profit_factor": None,
            "max_losing_streak": 0,
            "sample_significant": False,
            "by_action": {},
            "recent": [],
            "journal_path": str(path) if path is not None else None,
            "warnings": ["no recommendations logged yet"],
        }
    if not is_private(path):
        return {
            "total_logged": 0,
            "open_count": 0,
            "closed_count": 0,
            "sample_significant": False,
            "recent": [],
            "journal_path": str(path),
            "warnings": ["journal file is not private; ignored"],
        }

    filter_ticker = str(ticker).strip().upper() if ticker else None
    entries: dict[str, dict[str, Any]] = {}
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(item, dict) or not item.get("rec_id"):
            continue
        rid = str(item["rec_id"])
        if item.get("event") == "outcome" and rid in entries:
            entries[rid]["outcome"] = item.get("outcome")
            entries[rid]["closed_at"] = item.get("logged_at")
        else:
            entries[rid] = item

    records = list(entries.values())
    if filter_ticker:
        records = [r for r in records if r.get("ticker") == filter_ticker]

    closed: list[dict[str, Any]] = []
    open_recs: list[dict[str, Any]] = []
    by_action: dict[str, int] = {}
    for rec in records:
        act = str(rec.get("action") or "UNKNOWN")
        by_action[act] = by_action.get(act, 0) + 1
        if isinstance(rec.get("outcome"), dict):
            closed.append(rec)
        else:
            open_recs.append(rec)

    r_values: list[float] = []
    wins = 0
    losses = 0
    gross_win = 0.0
    gross_loss = 0.0
    streak = 0
    max_streak = 0

    for rec in closed:
        out = rec["outcome"]
        r_mult = out.get("realized_r")
        if r_mult is None and out.get("exit_price") is not None and rec.get("entry") is not None and rec.get("stop") is not None:
            risk = abs(float(rec["entry"]) - float(rec["stop"]))
            if risk > 0:
                direction = 1.0 if float(rec["entry"]) > float(rec["stop"]) else -1.0
                r_mult = direction * (float(out["exit_price"]) - float(rec["entry"])) / risk
        if r_mult is None:
            continue
        r_val = float(r_mult)
        r_values.append(r_val)
        if r_val > 0:
            wins += 1
            gross_win += r_val
            streak = 0
        elif r_val < 0:
            losses += 1
            gross_loss += abs(r_val)
            streak += 1
            max_streak = max(max_streak, streak)

    n_scored = len(r_values)
    hit_rate = round(wins / n_scored, 4) if n_scored else None
    avg_r = round(sum(r_values) / n_scored, 4) if n_scored else None
    profit_factor = round(gross_win / gross_loss, 3) if gross_loss > 0 else (None if gross_win == 0 else 999.0)
    sample_sig = n_scored >= MIN_SIGNIFICANT_SAMPLE
    warnings: list[str] = []
    if not sample_sig:
        warnings.append(
            f"small sample ({n_scored} closed scored trades < {MIN_SIGNIFICANT_SAMPLE}): "
            "hit rate and expectancy are not statistically significant evidence"
        )

    capped = max(1, min(int(limit), 200))
    return {
        "total_logged": len(records),
        "open_count": len(open_recs),
        "closed_count": len(closed),
        "scored_count": n_scored,
        "wins": wins,
        "losses": losses,
        "hit_rate": hit_rate,
        "avg_r": avg_r,
        "expectancy_r": avg_r,
        "profit_factor": profit_factor,
        "max_losing_streak": max_streak,
        "sample_significant": sample_sig,
        "by_action": by_action,
        "recent": records[-capped:],
        "journal_path": str(path),
        "warnings": warnings,
    }
