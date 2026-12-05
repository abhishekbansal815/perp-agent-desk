"""FastAPI backend for the web app. Live updates stream over Server-Sent Events (SSE).

Run:  uvicorn desk.api.app:app --port 8000
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from statistics import quantiles

from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from desk import db
from desk.agents.events import subscribe, unsubscribe
from desk.api.auth import COOKIE, check_password, issue, require_operator, require_user
from desk.common.logging import setup_logging
from desk.config import model_profile, settings, symbols
from desk.data.tools import feed_status
from desk.execution import oms
from desk.risk import control

logger = logging.getLogger(__name__)
_tasks: set[asyncio.Task] = set()


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    await db.migrate()
    # runs left "running" by a crash/restart can never finish: mark them so the UI doesn't wait forever
    await db.execute("UPDATE runs SET status='interrupted', error='server restarted mid-run', finished_at=now() "
                     "WHERE status='running' AND started_at < now() - interval '30 minutes'")
    stop = asyncio.Event()
    if not getattr(app.state, "no_background", False):
        from desk.service import background
        t = asyncio.create_task(background(stop))
        _tasks.add(t)
    yield
    stop.set()
    for t in list(_tasks):
        t.cancel()
    await db.close()


app = FastAPI(title="Perp Desk", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:3000"], allow_credentials=True,
                   allow_methods=["*"], allow_headers=["*"])
User = Depends(require_user)
# Proxies (Next.js rewrites, nginx) must not buffer or gzip an event stream, or events arrive late or never.
SSE_HEADERS = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"}


def _j(x):
    if isinstance(x, Decimal):
        return float(x)
    if isinstance(x, datetime):
        return x.isoformat()
    if isinstance(x, uuid.UUID):
        return str(x)
    return x


def rows(rs: list[dict]) -> list[dict]:
    return [{k: _j(v) for k, v in r.items()} for r in rs]


def spawn(coro) -> None:
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


async def active_model_profile() -> str:
    r = await db.fetchrow("SELECT value FROM desk_settings WHERE key='model_profile'")
    return r["value"] if r else settings().model_profile


# ---------------------------------------------------------------------------------------------- auth
class Login(BaseModel):
    username: str
    password: str


@app.post("/api/login")
async def login(body: Login, response: Response):
    if not check_password(body.username, body.password):
        raise HTTPException(401, "wrong username or password")
    response.set_cookie(COOKIE, issue(body.username), httponly=True, samesite="lax", max_age=12 * 3600)
    return {"ok": True}


@app.post("/api/logout")
async def logout(response: Response):
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.get("/api/health")
async def health():
    return {"ok": True}


# ---------------------------------------------------------------------------------------------- state
@app.get("/api/state")
async def state(user=User):
    net = await control.active_network()
    prof = model_profile(await active_model_profile())
    return {"desk": await control.state(net), "model_profile": {"name": prof.name, "tier": prof.tier,
                                                                "default_model": prof.default_model},
            "feeds": await feed_status(), "symbols": symbols(), "user": user["sub"],
            "pending_approvals": (await db.fetchrow("SELECT count(*) AS n FROM orders WHERE network=%s AND approval='pending' "
                                                    "AND state='intent' AND parent_id IS NULL AND created_at > now() - "
                                                    "make_interval(mins => %s)", net, oms.APPROVAL_TTL_MINUTES))["n"]}


# ---------------------------------------------------------------------------------------------- runs
class RunReq(BaseModel):
    symbol: str
    model_profile: str | None = None


@app.post("/api/runs")
async def start_run(body: RunReq, user=User):
    from desk.service import run_analysis
    sym = body.symbol.upper()
    if sym not in symbols():
        raise HTTPException(400, f"symbol must be one of {symbols()}")
    prof = body.model_profile or await active_model_profile()
    if prof not in ("free", "free_local", "paid", "scripted"):
        raise HTTPException(400, "unknown model profile")
    run_id = str(uuid.uuid4())
    spawn(run_analysis(sym, actor=f"ui:{user['sub']}", model_profile_name=prof, run_id=run_id))
    return {"run_id": run_id}


@app.get("/api/runs")
async def list_runs(limit: int = 50, user=User):
    return rows(await db.fetch(
        "SELECT r.id, r.symbol, r.network, r.model_profile, r.status, r.outcome, r.chop_score, r.tokens_in, r.tokens_out, "
        "r.cost_usd, r.started_at, r.finished_at, d.action FROM runs r LEFT JOIN decisions d ON d.run_id=r.id "
        "ORDER BY r.started_at DESC LIMIT %s", limit))


@app.get("/api/runs/{run_id}")
async def get_run(run_id: str, user=User):
    run = await db.fetchrow("SELECT * FROM runs WHERE id=%s", run_id)
    if not run:
        raise HTTPException(404, "run not found")
    ev = await db.fetch("SELECT id, stage, agent, kind, payload, ts FROM run_events WHERE run_id=%s ORDER BY id", run_id)
    dec = await db.fetchrow("SELECT * FROM decisions WHERE run_id=%s", run_id)
    orders = await db.fetch("SELECT * FROM orders WHERE decision_id=%s ORDER BY created_at", dec["id"]) if dec else []
    return {"run": {k: _j(v) for k, v in run.items()}, "events": rows(ev), "decision": {k: _j(v) for k, v in dec.items()} if dec else None,
            "orders": rows(orders)}


@app.get("/api/runs/{run_id}/stream")
async def stream_run(run_id: str, user=User):
    q = subscribe(run_id)

    async def gen():
        try:
            finished = False
            for e in await db.fetch("SELECT id, stage, agent, kind, payload, ts FROM run_events WHERE run_id=%s ORDER BY id", run_id):
                yield {"event": "run", "data": json.dumps({k: _j(v) for k, v in e.items()})}
                p = e["payload"] or {}
                finished = finished or (e["stage"] == "run" and e["kind"] == "status" and p.get("state") != "running")
            if not finished:            # (bug fix: a finished run's stream used to stay open forever after the replay)
                r = await db.fetchrow("SELECT status FROM runs WHERE id=%s", run_id)
                finished = r is not None and r["status"] != "running"
            while not finished:
                try:
                    e = await asyncio.wait_for(q.get(), timeout=15)
                    yield {"event": "run", "data": json.dumps(e, default=str)}
                    if e["stage"] == "run" and e["kind"] == "status" and e["payload"].get("state") != "running":
                        finished = True
                except asyncio.TimeoutError:
                    yield {"event": "ping", "data": "{}"}
        finally:
            unsubscribe(run_id, q)
    return EventSourceResponse(gen(), headers=SSE_HEADERS)


# ---------------------------------------------------------------------------------------------- desk view
@app.get("/api/desk")
async def desk(user=User):
    net = await control.active_network()
    venue = oms.venue_for(net)
    out: dict = {"network": net}
    try:
        out["account"] = await venue.account()
        vpos = {p.symbol: p for p in await venue.positions()}
    except Exception as e:  # noqa: BLE001
        out["account"] = {"error": str(e)[:200]}
        vpos = {}
    local = await db.fetch("SELECT * FROM positions WHERE network=%s AND size <> 0", net)
    positions = []
    for p in local:
        try:
            mark, mark_ts = await venue.mark(p["symbol"])
        except Exception:  # noqa: BLE001
            mark, mark_ts = None, None
        v = vpos.get(p["symbol"])
        size, entry = float(p["size"]), float(p["entry_price"] or 0)
        positions.append({"symbol": p["symbol"], "size": size, "side": "long" if size > 0 else "short", "entry": entry,
                          "mark": mark, "mark_ts": _j(mark_ts), "notional_usd": abs(size) * (mark or 0),
                          "unrealized_pnl": (mark - entry) * size if mark else None,
                          "liquidation_price": float(v.liquidation_price) if v and v.liquidation_price else None,
                          "funding_paid": float(p["funding_paid"]), "realized_pnl": float(p["realized_pnl"])})
    out["positions"] = positions
    out["open_orders"] = rows(await db.fetch(
        "SELECT id, symbol, side, order_type, size, price, trigger_price, reduce_only, state, created_at FROM orders "
        "WHERE network=%s AND state IN ('submitted','acknowledged','partially_filled') ORDER BY created_at DESC", net))
    out["fills"] = rows(await db.fetch("SELECT id, order_id, symbol, side, price, size, fee_usd, realized_pnl, ts FROM fills "
                                       "WHERE network=%s ORDER BY ts DESC LIMIT 100", net))
    out["reconciliation"] = await db.fetchrow("SELECT ok, diffs, ts FROM reconciliations WHERE network=%s ORDER BY ts DESC LIMIT 1", net)
    if out["reconciliation"]:
        out["reconciliation"] = {k: _j(v) for k, v in out["reconciliation"].items()}
    return out


# ---------------------------------------------------------------------------------------------- approvals
@app.get("/api/approvals")
async def approvals(user=User):
    net = await control.active_network()
    await oms.expire_stale_tickets(net)
    tickets = []
    for o in await db.fetch("SELECT * FROM orders WHERE network=%s AND approval='pending' AND state='intent' ORDER BY created_at", net):
        gate = await oms.preview_gate(str(o["id"]))                      # fresh checks with fresh data
        dec = await db.fetchrow("SELECT intent, pm_reason, evidence, run_id FROM decisions WHERE id=%s", o["decision_id"]) \
            if o["decision_id"] else None
        children = await db.fetch("SELECT order_type, trigger_price FROM orders WHERE parent_id=%s", o["id"])
        tickets.append({"order": {k: _j(v) for k, v in o.items()}, "gate": gate, "children": rows(children),
                        "decision": {k: _j(v) for k, v in dec.items()} if dec else None})
    return tickets


class ApproveReq(BaseModel):
    size: float | None = None
    as_market: bool = False


@app.post("/api/approvals/{order_id}/approve")
async def approve(order_id: str, body: ApproveReq, user=User):
    try:
        return await oms.approve(order_id, actor=f"ui:{user['sub']}",
                                 size=Decimal(str(body.size)) if body.size is not None else None,
                                 as_market=body.as_market)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/approvals/{order_id}/reject")
async def reject(order_id: str, user=User):
    try:
        await oms.reject_ticket(order_id, actor=f"ui:{user['sub']}")
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(400, str(e))


# ---------------------------------------------------------------------------------------------- controls
class KillReq(BaseModel):
    flatten: bool = False


@app.post("/api/kill")
async def kill(body: KillReq, user=User):
    return await control.kill(await control.active_network(), actor=f"ui:{user['sub']}", flatten=body.flatten)


@app.post("/api/rearm")
async def rearm(user=User):
    return await control.rearm(await control.active_network(), actor=f"ui:{user['sub']}")


class ModeReq(BaseModel):
    mode: str


@app.post("/api/mode")
async def mode(body: ModeReq, user=User):
    try:
        return await control.set_mode(await control.active_network(), body.mode, actor=f"ui:{user['sub']}")
    except (ValueError, PermissionError) as e:
        raise HTTPException(400, str(e))


class ReduceReq(BaseModel):
    symbol: str
    fraction: float


@app.post("/api/reduce")
async def reduce(body: ReduceReq, user=User):
    if not 0 < body.fraction <= 1:
        raise HTTPException(400, "fraction must be in (0, 1]")
    return await oms.place_reduce(await control.active_network(), body.symbol.upper(), body.fraction, actor=f"ui:{user['sub']}")


# ---------------------------------------------------------------------------------------------- admin (operator)
class NetworkReq(BaseModel):
    network: str


@app.post("/api/admin/network")
async def admin_network(body: NetworkReq, user=User, op=Depends(require_operator)):
    try:
        return await control.switch_network(body.network, actor=f"admin:{user['sub']}")
    except ValueError as e:
        raise HTTPException(400, str(e))


class UnlockReq(BaseModel):
    confirm: str


@app.post("/api/admin/unlock-mainnet")
async def admin_unlock(body: UnlockReq, user=User, op=Depends(require_operator)):
    try:
        return await control.unlock_mainnet(actor=f"admin:{user['sub']}", confirm=body.confirm)
    except PermissionError as e:
        raise HTTPException(400, str(e))


@app.post("/api/admin/lock-mainnet")
async def admin_lock(user=User, op=Depends(require_operator)):
    return await control.lock_mainnet(actor=f"admin:{user['sub']}")


class ProfileReq(BaseModel):
    profile: str


@app.post("/api/admin/model-profile")
async def admin_model(body: ProfileReq, user=User, op=Depends(require_operator)):
    if body.profile not in ("free", "free_local", "paid", "scripted"):
        raise HTTPException(400, "unknown profile")
    await db.execute("INSERT INTO desk_settings (key, value, updated_by) VALUES ('model_profile', %s, %s) "
                     "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_by=EXCLUDED.updated_by, updated_at=now()",
                     body.profile, f"admin:{user['sub']}")
    return {"model_profile": body.profile}


# ---------------------------------------------------------------------------------------------- history
@app.get("/api/history")
async def history(user=User):
    net = await control.active_network()
    lat = [r["latency_ms"] for r in await db.fetch("SELECT latency_ms FROM orders WHERE network=%s AND latency_ms IS NOT NULL", net)]
    p50 = p95 = None
    if len(lat) >= 2:
        qs = quantiles(lat, n=100)
        p50, p95 = qs[49], qs[94]
    elif lat:
        p50 = p95 = lat[0]
    buckets = [0, 100, 250, 500, 1000, 2000, 5000, 10**9]
    hist = [{"le": b, "count": sum(1 for x in lat if lo < x <= b)} for lo, b in zip([-1] + buckets[:-1], buckets[1:])]
    return {
        "network": net,
        "runs": rows(await db.fetch("SELECT id, symbol, model_profile, status, outcome, cost_usd, tokens_in + tokens_out AS tokens, "
                                    "started_at, finished_at FROM runs WHERE network=%s ORDER BY started_at DESC LIMIT 100", net)),
        "decisions": rows(await db.fetch(
            "SELECT d.id, d.run_id, d.symbol, d.action, d.intent->>'side' AS side, d.intent->>'notional_usd' AS notional, "
            "d.pm_reason, d.created_at, s.net_pnl_usd, s.fees_usd, s.funding_usd FROM decisions d "
            "LEFT JOIN decision_scores s ON s.decision_id=d.id WHERE d.network=%s ORDER BY d.created_at DESC LIMIT 100", net)),
        "orders": rows(await db.fetch("SELECT id, client_order_id, symbol, side, order_type, size, price, trigger_price, state, "
                                      "reject_reason, latency_ms, actor, created_at FROM orders WHERE network=%s "
                                      "ORDER BY created_at DESC LIMIT 200", net)),
        "audit": rows(await db.fetch("SELECT id, ts, actor, event, ref_id, detail FROM audit_log WHERE network=%s "
                                     "ORDER BY id DESC LIMIT 200", net)),
        "latency": {"p50_ms": p50, "p95_ms": p95, "n": len(lat), "histogram": hist},
        "llm_spend_usd": float((await db.fetchrow("SELECT COALESCE(sum(cost_usd),0) AS c FROM runs"))["c"]),
    }


@app.get("/api/fills")
async def fills(hours: int = 24, user=User):
    net = await control.active_network()
    return rows(await db.fetch("SELECT * FROM fills WHERE network=%s AND ts >= %s ORDER BY ts DESC", net,
                               datetime.now(timezone.utc) - timedelta(hours=hours)))


# ---------------------------------------------------------------------------------------------- chat
class ChatReq(BaseModel):
    message: str
    history: list[dict] = []


@app.post("/api/chat")
async def chat_endpoint(body: ChatReq, user=User):
    from desk.chat.copilot import chat
    prof = await active_model_profile()

    async def gen():
        async for ev in chat(body.message[:2000], body.history, profile_name=prof):
            ev = {k: v for k, v in ev.items() if k != "result"}
            yield {"event": ev["type"], "data": json.dumps(ev, default=str)}
    return EventSourceResponse(gen(), headers=SSE_HEADERS)


@app.post("/api/actions/{action_id}/confirm")
async def confirm_action(action_id: str, user=User):
    """The ONLY way a chat-proposed action executes: a click on the confirm card. Writes still pass the risk gate."""
    from desk.service import run_analysis
    a = await db.fetchrow("SELECT * FROM pending_actions WHERE id=%s", action_id)
    if not a or a["status"] != "pending":
        raise HTTPException(400, "action is not pending")
    if a["network"] != await control.active_network():
        raise HTTPException(400, "network changed since this action was proposed")
    await db.execute("UPDATE pending_actions SET status='confirmed', decided_at=now() WHERE id=%s", action_id)
    actor = f"chat:{user['sub']}"
    p = a["params"]
    if a["kind"] == "run_analysis":
        run_id = str(uuid.uuid4())
        spawn(run_analysis(p["symbol"], actor=actor, model_profile_name=await active_model_profile(), run_id=run_id))
        result = {"run_id": run_id}
    elif a["kind"] == "reduce_position":
        result = await oms.place_reduce(a["network"], p["symbol"], float(p["fraction"]), actor=actor)
    elif a["kind"] == "kill":
        result = await control.kill(a["network"], actor=actor, flatten=bool(p.get("flatten")))
    else:
        raise HTTPException(400, "unknown action")
    await db.execute("UPDATE pending_actions SET status='executed', result=%s WHERE id=%s", db.J(result), action_id)
    return {"ok": True, "result": result}


@app.post("/api/actions/{action_id}/cancel")
async def cancel_action(action_id: str, user=User):
    await db.execute("UPDATE pending_actions SET status='cancelled', decided_at=now() WHERE id=%s AND status='pending'", action_id)
    return {"ok": True}
