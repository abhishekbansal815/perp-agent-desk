"""Typed contracts between pipeline stages. Every LLM output is validated against one of these."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class AnalystReport(BaseModel):
    stance: Literal["bullish", "bearish", "neutral"]
    confidence: float = Field(ge=0, le=1)
    key_points: list[str] = Field(min_length=1, max_length=6)
    risks: list[str] = Field(default_factory=list, max_length=4)
    data_quality: Literal["ok", "partial", "missing"] = "ok"

    @field_validator("key_points", "risks", mode="before")
    @classmethod
    def _strings(cls, v):
        return [str(x)[:300] for x in v] if isinstance(v, list) else v


class DebateTurn(BaseModel):
    argument: str = Field(max_length=1500)
    strongest_evidence: list[str] = Field(min_length=1, max_length=4)
    concede: bool = False            # True = this side gives up (stopping rule)
    conviction: float = Field(ge=0, le=1)


class ResearchVerdict(BaseModel):
    stance: Literal["long", "short", "no_trade"]
    conviction: float = Field(ge=0, le=1)
    reasoning: str = Field(max_length=1500)
    # "no_trade" must name a concrete reason so the manager cannot default to "no view"
    no_trade_reason: Literal["chop_risk_high", "data_missing", "evidence_balanced", "none"] = "none"

    @model_validator(mode="after")
    def _no_lazy_no_trade(self):
        if self.stance == "no_trade" and self.no_trade_reason == "none":
            raise ValueError("no_trade requires no_trade_reason (chop_risk_high | data_missing | evidence_balanced)")
        if self.stance != "no_trade" and self.no_trade_reason != "none":
            self.no_trade_reason = "none"
        return self


class TraderPlan(BaseModel):
    """What the Trader LLM decides. Prices are NOT chosen by the LLM: code derives them from mark and ATR."""
    trade: bool
    side: Literal["long", "short"] | None = None
    size_fraction: float = Field(default=0.0, ge=0, le=1, description="fraction of max order notional")
    order_type: Literal["market", "limit"] = "limit"
    limit_offset_bps: float = Field(default=5, ge=0, le=50, description="limit distance from mark, towards a better fill")
    stop_atr_multiple: float = Field(default=1.5, ge=0.5, le=5)
    take_profit_atr_multiple: float = Field(default=3.0, ge=0.5, le=10)
    leverage: float = Field(default=2, ge=1, le=20)
    time_in_force: Literal["gtc", "ioc", "post_only"] = "gtc"
    thesis: str = Field(default="", max_length=600)
    invalidation: str = Field(default="", max_length=400)

    @model_validator(mode="after")
    def _side_if_trade(self):
        if self.trade and self.side is None:
            raise ValueError("side is required when trade=true")
        if self.trade and self.size_fraction <= 0:
            raise ValueError("size_fraction must be > 0 when trade=true")
        return self


class OrderIntent(BaseModel):
    """The typed order the desk may send. Produced by code from a TraderPlan + stored data."""
    symbol: str
    side: Literal["long", "short"]
    notional_usd: float = Field(gt=0)
    order_type: Literal["market", "limit"]
    limit_price: float | None = None
    leverage: float = Field(ge=1)
    stop_loss: float | None = None
    take_profit: float | None = None
    reduce_only: bool = False
    time_in_force: Literal["gtc", "ioc", "post_only"] = "gtc"
    thesis: str
    invalidation: str
    mark_at_intent: float
    mark_ts: str                       # timestamp of the market-data row the levels came from
    atr: float | None = None
    evidence: dict = Field(default_factory=dict)


class RiskView(BaseModel):
    voice: Literal["aggressive", "neutral", "conservative"]
    recommendation: Literal["approve", "resize", "reject"]
    size_multiplier: float = Field(default=1.0, ge=0, le=1.5)
    reason: str = Field(max_length=600)


class RiskDebate(BaseModel):
    views: list[RiskView] = Field(min_length=3, max_length=3)


class PMDecision(BaseModel):
    action: Literal["approve", "resize", "reject"]
    size_multiplier: float = Field(default=1.0, ge=0, le=1)
    reason: str = Field(max_length=800)

    @model_validator(mode="after")
    def _resize_has_multiplier(self):
        if self.action == "resize" and not (0 < self.size_multiplier < 1):
            raise ValueError("resize needs 0 < size_multiplier < 1")
        return self
