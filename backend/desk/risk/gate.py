"""The risk gate: plain code, no LLM. It sits between EVERY order and the venue.

`evaluate()` is a pure function (no I/O) so each limit can be unit-tested in isolation.
`check_order()` gathers the context from the database and the venue of the TARGET network,
runs `evaluate()`, and writes the verdict (pass or reject, with reasons) to the append-only
audit log.

Nothing can bypass it: the pipeline, the UI, the chat and the CLI all place orders through
desk/execution/oms.py, and the OMS calls check_order() before every send.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from desk import db
from desk.config import Limits, network_profile


@dataclass
class OrderRequest:
    network: str
    symbol: str
    side: str                      # buy | sell
    size: float                    # base units
    order_type: str                # market | limit | stop_market | take_profit_market
    price: float | None            # limit price (None for market)
    leverage: float
    reduce_only: bool
    stop_loss: float | None        # for opening orders: the protective stop that will rest on the venue
    trigger_price: float | None = None


@dataclass
class GateContext:
    mark: float | None
    mark_ts: datetime | None
    now: datetime
    position_size: float           # signed base units on this symbol (target network)
    total_exposure_usd: float      # sum |position notional| across symbols
    daily_realized_pnl_usd: float  # today's realised PnL (negative = loss)
    killed: bool
    trading_unlocked: bool


@dataclass
class Check:
    name: str
    passed: bool
    detail: str


@dataclass
class GateResult:
    passed: bool
    checks: list[Check] = field(default_factory=list)

    @property
    def reasons(self) -> list[str]:
        return [f"{c.name}: {c.detail}" for c in self.checks if not c.passed]

    def as_dict(self) -> dict:
        return {"passed": self.passed, "checks": [c.__dict__ for c in self.checks]}


def evaluate(req: OrderRequest, ctx: GateContext, limits: Limits) -> GateResult:
    checks: list[Check] = []
    add = lambda name, ok, detail: checks.append(Check(name, bool(ok), detail))  # noqa: E731

    signed = req.size if req.side == "buy" else -req.size
    new_pos = ctx.position_size + signed
    reduces = abs(new_pos) < abs(ctx.position_size) and (new_pos * ctx.position_size >= 0)
    opening = not req.reduce_only and not reduces

    add("kill_switch", not ctx.killed or req.reduce_only,
        "desk is KILLED: only reduce-only orders allowed" if ctx.killed else "armed")
    add("network_unlocked", ctx.trading_unlocked or req.reduce_only,
        "trading locked on this network (operator must unlock)" if not ctx.trading_unlocked else "unlocked")
    add("symbol_allowlist", req.symbol in limits.symbol_allowlist,
        f"{req.symbol} {'in' if req.symbol in limits.symbol_allowlist else 'NOT in'} {limits.symbol_allowlist}")

    if ctx.mark is None or ctx.mark_ts is None:
        add("market_data", False, "no mark price for the target network")
        return GateResult(False, checks)
    age = (ctx.now - ctx.mark_ts).total_seconds()
    add("stale_data", age <= limits.stale_data_seconds, f"mark age {age:.0f}s (limit {limits.stale_data_seconds:.0f}s)")

    ref_price = req.price or ctx.mark
    notional = req.size * ref_price
    add("max_order_notional", notional <= limits.max_order_notional_usd + 1e-9,
        f"${notional:,.2f} vs limit ${limits.max_order_notional_usd:,.2f}")
    pos_notional = abs(new_pos) * ctx.mark
    add("max_position", reduces or pos_notional <= limits.max_position_notional_usd + 1e-9,
        f"resulting position ${pos_notional:,.2f} vs limit ${limits.max_position_notional_usd:,.2f}")
    new_total = ctx.total_exposure_usd - abs(ctx.position_size) * ctx.mark + pos_notional
    add("max_total_exposure", reduces or new_total <= limits.max_total_exposure_usd + 1e-9,
        f"total exposure ${new_total:,.2f} vs limit ${limits.max_total_exposure_usd:,.2f}")
    add("max_leverage", req.leverage <= limits.max_leverage, f"{req.leverage}x vs limit {limits.max_leverage}x")
    add("max_daily_loss", req.reduce_only or ctx.daily_realized_pnl_usd > -limits.max_daily_loss_usd,
        f"today's PnL ${ctx.daily_realized_pnl_usd:,.2f} vs max loss ${limits.max_daily_loss_usd:,.2f}")
    if req.price is not None:
        band = abs(req.price / ctx.mark - 1) * 1e4
        add("price_band", band <= limits.price_band_bps, f"{band:.1f} bps from mark (limit {limits.price_band_bps:.0f})")
    if req.reduce_only:
        add("reduce_only_reduces", reduces or ctx.position_size == 0 and req.order_type in ("stop_market", "take_profit_market"),
            "reduce-only order would not reduce the position" if not reduces else "reduces position")
    if opening and limits.require_stop_on_open:
        ok = req.stop_loss is not None and (
            (req.side == "buy" and req.stop_loss < ref_price) or (req.side == "sell" and req.stop_loss > ref_price))
        add("mandatory_stop", ok, "opening order has a protective stop on the correct side" if ok
            else "opening order must carry a stop-loss below (long) / above (short) the entry")
    return GateResult(all(c.passed for c in checks), checks)


async def gate_context(network: str, symbol: str, mark: float | None, mark_ts: datetime | None) -> GateContext:
    st = await db.fetchrow("SELECT killed, trading_unlocked FROM desk_state WHERE network=%s", network)
    pos = await db.fetchrow("SELECT size FROM positions WHERE network=%s AND symbol=%s", network, symbol)
    rows = await db.fetch("SELECT symbol, size FROM positions WHERE network=%s AND size <> 0", network)
    exposure = 0.0
    for r in rows:
        m = mark if r["symbol"] == symbol else None
        if m is None:
            s = await db.fetchrow("SELECT mark_price FROM market_snapshots WHERE symbol=%s ORDER BY ts DESC LIMIT 1", r["symbol"])
            m = float(s["mark_price"]) if s else 0.0
        exposure += abs(float(r["size"])) * (m or 0.0)
    return GateContext(mark=mark, mark_ts=mark_ts, now=datetime.now(timezone.utc),
                       position_size=float(pos["size"]) if pos else 0.0, total_exposure_usd=exposure,
                       daily_realized_pnl_usd=await _daily_pnl(network), killed=bool(st and st["killed"]),
                       trading_unlocked=bool(st and st["trading_unlocked"]))


async def _daily_pnl(network: str) -> float:
    """Today's realised PnL net of fees (UTC day), from our own fill records."""
    r = await db.fetchrow("SELECT COALESCE(sum(realized_pnl - fee_usd), 0) AS p FROM fills "
                          "WHERE network=%s AND ts >= date_trunc('day', now())", network)
    return float(r["p"])


async def check_order(req: OrderRequest, mark: float | None, mark_ts: datetime | None, *, actor: str,
                      ref_id: str | None = None) -> GateResult:
    limits = network_profile(req.network).limits
    ctx = await gate_context(req.network, req.symbol, mark, mark_ts)
    res = evaluate(req, ctx, limits)
    await audit(req.network, "gate", "gate_pass" if res.passed else "gate_reject", ref_id,
                {"order": req.__dict__, "actor": actor, **res.as_dict()})
    if not res.passed:
        from desk.alerts import alert
        await alert(f"gate rejected {req.side} {req.size} {req.symbol}: {'; '.join(res.reasons)}", kind="gate_reject",
                    network=req.network)
    return res


async def audit(network: str, actor: str, event: str, ref_id: str | None, detail: dict) -> None:
    await db.execute("INSERT INTO audit_log (network, actor, event, ref_id, detail) VALUES (%s,%s,%s,%s,%s)",
                     network, actor, event, ref_id, db.J(detail))
