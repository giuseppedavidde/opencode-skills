"""MCP tool registration: account profile, sizing, portfolio risk, journal, health."""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from trading_mcp import observability
from trading_mcp.analysis.risk_desk import (
    append_recommendation,
    compute_portfolio_risk,
    load_account_profile,
    save_account_profile,
    size_position_calc,
    summarize_recommendations,
)
from trading_mcp.responses import error_payload, typed
from trading_mcp.responses_risk import (
    AccountProfileResponse,
    HealthResponse,
    PortfolioRiskResponse,
    RecommendationLogResponse,
    RecommendationReviewResponse,
    SizePositionResponse,
)
from trading_mcp.timeutil import utc_iso


def register_risk_tools(mcp_server: FastMCP) -> None:
    """Register risk-desk, journal and health tools with the MCP server."""

    @mcp_server.tool()
    @typed(AccountProfileResponse)
    def get_account_profile() -> AccountProfileResponse:
        """Read saved account profile (equity, risk limits, margin type, PDT status)."""
        result = load_account_profile()
        result["as_of"] = (result.get("profile") or {}).get("updated_at")
        return result

    @mcp_server.tool()
    @typed(AccountProfileResponse)
    def set_account_profile(
        equity: float,
        currency: str = "USD",
        risk_per_trade_pct: float = 1.0,
        max_portfolio_heat_pct: float = 6.0,
        max_stress_loss_pct: float = 3.0,
        margin_type: str = "reg_t",
        allow_undefined_risk: bool = False,
        max_single_ticker_pct: float = 20.0,
        max_sector_pct: float = 35.0,
    ) -> AccountProfileResponse:
        """Save account profile after user confirmation (margin_type: cash|reg_t|portfolio_margin)."""
        try:
            result = save_account_profile(
                equity=equity,
                currency=currency,
                risk_per_trade_pct=risk_per_trade_pct,
                max_portfolio_heat_pct=max_portfolio_heat_pct,
                max_stress_loss_pct=max_stress_loss_pct,
                margin_type=margin_type,
                allow_undefined_risk=allow_undefined_risk,
                max_single_ticker_pct=max_single_ticker_pct,
                max_sector_pct=max_sector_pct,
            )
            result["as_of"] = (result.get("profile") or {}).get("updated_at")
            return result
        except (ValueError, OSError) as exc:
            return error_payload(str(exc), data_source="account_profile")

    @mcp_server.tool()
    @typed(SizePositionResponse)
    def size_position(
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
    ) -> SizePositionResponse:
        """Deterministic US equity/options sizer (instrument: stock|defined_risk_option|cash_secured_put|naked_option)."""
        return size_position_calc(
            ticker=ticker,
            instrument=instrument,
            entry_price=entry_price,
            stop_price=stop_price,
            max_loss_per_contract=max_loss_per_contract,
            stress_loss_per_contract=stress_loss_per_contract,
            strike=strike,
            spot=spot,
            credit_per_share=credit_per_share,
            option_type=option_type,
            current_open_heat_dollars=current_open_heat_dollars,
            regime_window=regime_window,
            earnings_gap_pct=earnings_gap_pct,
            contract_multiplier=contract_multiplier,
        )

    @mcp_server.tool()
    @typed(PortfolioRiskResponse)
    def portfolio_risk(
        positions: list[dict[str, Any]],
        spy_price: float | None = None,
        fetch_market: bool = True,
    ) -> PortfolioRiskResponse:
        """Aggregate open heat, SPY beta-weighted delta, net Greeks, correlated stress and concentration."""
        return compute_portfolio_risk(
            positions,
            spy_price=spy_price,
            fetch_market=fetch_market,
        )

    @mcp_server.tool()
    @typed(RecommendationLogResponse)
    def log_recommendation(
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
    ) -> RecommendationLogResponse:
        """Record a recommendation or close an existing rec_id with outcome (exit_price, realized_r)."""
        try:
            result = append_recommendation(
                ticker=ticker,
                workflow_type=workflow_type,
                action=action,
                instrument=instrument,
                entry=entry,
                stop=stop,
                target=target,
                horizon_days=horizon_days,
                data_as_of=data_as_of,
                sources=sources,
                regime=regime,
                validation_status=validation_status,
                metrics=metrics,
                notes=notes,
                rec_id=rec_id,
                outcome=outcome,
            )
            result["as_of"] = data_as_of or result["record"].get("logged_at")
            return result
        except OSError as exc:
            return error_payload(str(exc), data_source="recommendation_journal")

    @mcp_server.tool()
    @typed(RecommendationReviewResponse)
    def review_recommendations(
        ticker: str | None = None,
        limit: int = 50,
    ) -> RecommendationReviewResponse:
        """Review logged recommendations: hit rate, average R, expectancy, profit factor, sample size."""
        result = summarize_recommendations(ticker=ticker, limit=limit)
        result["as_of"] = utc_iso()
        return result

    @mcp_server.tool()
    @typed(HealthResponse)
    def health() -> HealthResponse:
        """Server health: upstream feed status, data ages, cache hit rates, lockfile drift, last error."""
        upstreams = observability.upstream_status()
        lock = observability.lockfile_drift()
        snapshot = observability.STATE.snapshot()
        warnings: list[str] = []
        degraded = False
        for row in upstreams:
            if row["status"] in ("failing", "rate_limited"):
                degraded = True
                warnings.append(f"upstream {row['name']} is {row['status']}: {row.get('last_error')}")
        if not lock.get("found"):
            warnings.append("requirements.lock not found")
        elif lock.get("drift") or lock.get("missing"):
            warnings.append(
                f"lockfile drift: {len(lock.get('drift') or [])} mismatched, "
                f"{len(lock.get('missing') or [])} missing"
            )
        return {
            "status": "degraded" if degraded else "ok",
            "as_of": utc_iso(),
            "degraded": degraded,
            "warnings": warnings,
            "started_at": observability.STATE.started_at,
            "uptime_s": observability.STATE.uptime_s(),
            "upstreams": upstreams,
            "data_ages": observability.data_ages(),
            "caches": observability.cache_overview(),
            "lockfile": lock,
            "versions": observability.package_versions(),
            "last_error": snapshot["last_error"],
        }
