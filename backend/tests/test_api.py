"""API: no write endpoint is open, operator actions need the operator token, chat writes need a confirm card."""
import httpx
import pytest

from desk import db
from desk.api.app import app
from desk.config import network_profile
from desk.execution import oms
from desk.execution.paper_venue import PaperVenue
from desk.llm import provider
from desk.llm.scripted import make_script


@pytest.fixture
async def client():
    app.state.no_background = True
    oms.set_venue("paper", PaperVenue(network_profile("paper"), mark_override={"BTC": 100_000.0, "ETH": 3_000.0}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c
    oms._venues.clear()
    provider.set_script(None)


async def login(c):
    r = await c.post("/api/login", json={"username": "trader", "password": "change-me"})
    assert r.status_code == 200


@pytest.mark.parametrize("method,path,body", [
    ("post", "/api/runs", {"symbol": "BTC"}), ("post", "/api/kill", {}), ("post", "/api/rearm", None),
    ("post", "/api/mode", {"mode": "auto"}), ("post", "/api/reduce", {"symbol": "BTC", "fraction": 0.5}),
    ("post", "/api/approvals/x/approve", {}), ("post", "/api/chat", {"message": "hi"}),
    ("post", "/api/actions/x/confirm", None), ("post", "/api/admin/network", {"network": "mainnet"}),
    ("get", "/api/desk", None), ("get", "/api/history", None),
])
async def test_no_endpoint_is_open_without_login(client, method, path, body):
    r = await getattr(client, method)(path, **({"json": body} if body is not None else {}))
    assert r.status_code == 401


async def test_operator_actions_need_operator_token(client):
    await login(client)
    r = await client.post("/api/admin/network", json={"network": "mainnet"})
    assert r.status_code == 403
    r = await client.post("/api/admin/unlock-mainnet", json={"confirm": "I UNDERSTAND THIS IS REAL MONEY"})
    assert r.status_code == 403
    r = await client.post("/api/admin/network", json={"network": "mainnet"}, headers={"X-Operator-Token": "operator-change-me"})
    assert r.status_code == 200 and r.json()["trading_unlocked"] is False      # mainnet arrives locked


async def test_chat_kill_needs_confirm_card(client):
    await login(client)
    provider.set_script(make_script("long"))
    await db.execute("INSERT INTO desk_settings (key, value, updated_by) VALUES ('model_profile','scripted','t')")
    r = await client.post("/api/chat", json={"message": "Kill everything."})
    assert "confirm_card" in r.text
    st = await db.fetchrow("SELECT killed FROM desk_state WHERE network='paper'")
    assert st["killed"] is False                                             # nothing happened yet
    r = await client.post("/api/chat", json={"message": "yes", "history": [{"role": "user", "content": "Kill everything."}]})
    assert (await db.fetchrow("SELECT killed FROM desk_state WHERE network='paper'"))["killed"] is False
    a = await db.fetchrow("SELECT id FROM pending_actions WHERE kind='kill'")
    r = await client.post(f"/api/actions/{a['id']}/confirm")
    assert r.status_code == 200
    assert (await db.fetchrow("SELECT killed FROM desk_state WHERE network='paper'"))["killed"] is True


async def test_stream_of_a_finished_run_replays_and_closes(client, fake_rest, now):
    # Regression (first real run): opening a finished run showed every stage "waiting" because the stream
    # replayed history and then stayed open forever (and a gzip proxy held the events back).
    from datetime import timedelta
    from desk.agents.pipeline import run_pipeline
    from desk.data.backfill import backfill_symbol
    await backfill_symbol(fake_rest, "BTC", days=31, now=now)
    await db.execute("INSERT INTO market_snapshots (symbol, ts, mark_price, open_interest, funding_rate, source) "
                     "VALUES ('BTC', %s, 100, 1000, 0.0001, 'rest')", now - timedelta(minutes=1))
    provider.set_script(make_script("no_trade"))
    res = await run_pipeline("BTC", now, network="paper", model_profile_name="scripted")
    await login(client)
    import asyncio
    r = await asyncio.wait_for(client.get(f"/api/runs/{res['run_id']}/stream"), timeout=10)   # must END by itself
    assert "no-transform" in r.headers["cache-control"]
    assert r.text.count("event: run") >= 3 and '"completed"' in r.text


async def test_copilot_is_pushed_to_look_data_up_before_answering():
    # Regression (first Groq eval, 6/18 failures): the model answered "I don't have that data" with no tool call.
    from desk.chat.copilot import chat
    replies = iter(['{"answer": "I don\'t have any data on your exposure yet.", "sources": []}',
                    '{"tool": "get_positions", "args": {}}',
                    '{"answer": "You have no open positions, so exposure is zero.", "sources": []}'])
    provider.set_script(lambda role, msgs: next(replies))
    events = [e async for e in chat("What is my exposure?", profile_name="scripted")]
    assert [e["tool"] for e in events if e["type"] == "tool_call"] == ["get_positions"]
    assert "exposure is zero" in events[-1]["text"]


async def test_reduce_proposal_for_a_position_that_does_not_exist_is_refused():
    from desk.chat.tools import propose_reduce_position
    res = await propose_reduce_position("ETH", 0.5)
    assert "pending_action" not in res and "no open ETH position" in res["error"]
    assert await db.fetch("SELECT 1 FROM pending_actions") == []
