"""Wire models of the risk-desk, recommendation-journal and health tools."""

from __future__ import annotations

from typing import Any

from pydantic import Field

from trading_mcp.responses import ToolResponse


class AccountProfileResponse(ToolResponse):
    """Output of ``get_account_profile`` and ``set_account_profile``."""

    data_source: str = "account_profile"
    data_quality: str = "user_configured"

    configured: bool = False
    profile: dict[str, Any] | None = None
    pdt_restricted: bool | None = None
    missing_fields: list[str] = Field(default_factory=list)
    profile_path: str | None = None


class SizePositionResponse(ToolResponse):
    """Output of ``size_position``."""

    data_source: str = "risk_desk"
    data_quality: str = "deterministic"

    ticker: str
    instrument: str | None = None
    unit: str | None = None
    configured: bool = False
    recommended_qty: int | None = None
    limiting_constraint: str | None = None
    risk_per_unit: float | None = None
    stress_loss_per_unit: float | None = None
    buying_power_per_unit: float | None = None
    total_risk_dollars: float | None = None
    total_risk_pct_equity: float | None = None
    total_stress_loss_dollars: float | None = None
    portfolio_heat_after_pct: float | None = None


class PortfolioRiskResponse(ToolResponse):
    """Output of ``portfolio_risk``."""

    data_source: str = "risk_desk"
    data_quality: str = "derived"

    n_positions: int | None = None
    equity: float | None = None
    spy_price: float | None = None
    total_open_heat_dollars: float | None = None
    total_open_heat_pct_equity: float | None = None
    within_heat_limit: bool | None = None
    beta_weighted_delta_dollars: float | None = None
    beta_weighted_delta_spy_shares: float | None = None
    greeks: dict[str, Any] = Field(default_factory=dict)
    stress_scenarios: list[dict[str, Any]] = Field(default_factory=list)
    concentration: dict[str, Any] = Field(default_factory=dict)
    positions: list[dict[str, Any]] = Field(default_factory=list)


class RecommendationLogResponse(ToolResponse):
    """Output of ``log_recommendation``."""

    data_source: str = "recommendation_journal"
    data_quality: str = "recorded"

    status: str = "logged"
    journal_path: str | None = None
    record: dict[str, Any] = Field(default_factory=dict)


class RecommendationReviewResponse(ToolResponse):
    """Output of ``review_recommendations``."""

    data_source: str = "recommendation_journal"
    data_quality: str = "recorded"

    total_logged: int | None = None
    open_count: int | None = None
    closed_count: int | None = None
    hit_rate: float | None = None
    avg_r: float | None = None
    expectancy_r: float | None = None
    profit_factor: float | None = None
    max_losing_streak: int | None = None
    sample_significant: bool = False
    by_action: dict[str, int] = Field(default_factory=dict)
    recent: list[dict[str, Any]] = Field(default_factory=list)


class HealthResponse(ToolResponse):
    """Output of ``health``."""

    data_source: str = "server"
    data_quality: str = "live"

    status: str = "ok"
    started_at: str | None = None
    uptime_s: float | None = None
    upstreams: list[dict[str, Any]] = Field(default_factory=list)
    data_ages: list[dict[str, Any]] = Field(default_factory=list)
    caches: dict[str, Any] = Field(default_factory=dict)
    lockfile: dict[str, Any] = Field(default_factory=dict)
    versions: dict[str, str | None] = Field(default_factory=dict)
    last_error: dict[str, Any] | None = None
