# Multi-Agent Perp DEX Trading Desk (Lighter)

A small perp trading desk built from an empty repo. AI agents propose trades, a plain-code risk gate can
say no, orders go to **Lighter** (paper / testnet / mainnet behind one interface), and a Next.js web app
with a chat copilot runs it. The same build runs on a **free or paid LLM** and on **testnet or mainnet**
by changing a setting, with no code change.

- **Venue:** Lighter (testnet faucet is free; mainnet profile starts locked)
- **Symbols:** BTC, ETH, SOL
- **Stack:** Python 3.12 (agents, data, execution, FastAPI) · TypeScript + Next.js 15 (web) · PostgreSQL 16
- **Status:** all six core requirements implemented; known gaps listed at the bottom. No stretch goals.

```
                 ┌──────────── market data (WS live + REST history, point-in-time, Postgres) ◄─────────┐
                 ▼                                                                                     │
  Analysts (market | derivatives | news, parallel) → Bull vs Bear → Research Mgr → Trader (OrderIntent) │
                                     chop score (code) ──┘                              │              │
                                                         Risk debate → Portfolio Mgr ◄──┘ (scored past decisions)
                                                                              │
                                     approval ticket (UI)  ◄── approval mode ─┤
                                                                              ▼
                         RISK GATE (plain code, config limits per network, audit log) ── reject → audit + alert
                                                                              │ pass
                                                         OMS (state machine, client ids, reconcile)
                                                                              ▼
                                              Venue: paper │ Lighter testnet │ Lighter mainnet (locked)
```

## Setup (under 10 minutes)

Requirements: Docker (Docker Desktop, or Docker Engine inside WSL2 on Windows), `git`, `make`.

```bash
git clone https://github.com/abhishekbansal815/perp-agent-desk.git && cd perp-agent-desk
cp .env.example .env            # edit DESK_PASSWORD / JWT_SECRET / OPERATOR_TOKEN
make up                         # db + api + web (paper venue, free local model)
make backfill                   # 30 days of candles + funding for BTC, ETH, SOL
open http://localhost:3000      # login with DESK_USERNAME / DESK_PASSWORD
```

`docker compose up` alone works too: paper venue, free model (Ollama, downloaded on first start), **no paid key
and no venue key**. Live market data starts flowing immediately (Lighter public WebSocket).

**Faster free model (recommended):** create a free Groq key at <https://console.groq.com/keys> (no card), put
`GROQ_API_KEY=...` in `.env`, set `MODEL_PROFILE=free`, then `make up` again.

### Switching profiles (no code change)

| What | How | Who |
|---|---|---|
| Model profile | `MODEL_PROFILE=free\|free_local\|paid\|scripted` in `.env`, or Admin screen, or per run in the Runs page | operator |
| Per-role models | `config/models.yaml` → `roles:` | operator |
| Network | `NETWORK_PROFILE=paper\|testnet\|mainnet` in `.env`, or Admin screen (operator token), or `desk network testnet` | operator only |
| Mainnet trading | `desk unlock-mainnet` (type the confirmation phrase) or Admin screen | operator only |
| Order mode | Admin screen or `desk mode approval\|auto` (mainnet pinned to approval) | trader |

Agents and the chat copilot have **no tool** that can switch network, unlock mainnet, change limits or read keys.

### Testnet (free)

```bash
make setup-testnet              # throwaway wallet → faucet (free test USDC) → trade-only API key → .env.testnet.local
# copy the three LIGHTER_TESTNET_* lines into .env, set NETWORK_PROFILE=testnet
make up && make account         # proves keys + connectivity and shows the testnet account
```

The wallet key never leaves `.env.testnet.local` on your machine (git-ignored). The desk signs with a
**trade-only API key**, not the wallet key. Testnet and mainnet keys are separate and never loaded together.

### Paper mode, tests and evals

```bash
make test                       # gate, state machine, rounding, idempotency, backfill, pipeline, API (50 tests)
make eval                       # chat evals on the free AND paid tiers (paid is reported SKIPPED without a key)
make eval-offline               # same suite with a deterministic scripted model (also runs in CI)
make kill FLATTEN=1             # kill switch from the CLI (works with the LLM provider down)
```

Without Docker: `cd backend && python -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]"`, point
`DATABASE_URL` at any Postgres 16, run `uvicorn desk.api.app:app`, and `cd web && npm ci && npm run dev`.

## How each requirement is met

| Req | Where | Proof |
|---|---|---|
| **C1** market data | `backend/desk/data/` | `tests/test_backfill.py`: backfill twice → identical counts; kill midway → resume, no gaps; as-of yesterday 12:00 reads nothing later |
| **C2** agents | `backend/desk/agents/`, `desk/llm/` | `tests/test_pipeline.py`: OrderIntent or explicit no-trade, numbers trace to stored rows, schema repair, budget stop, scoring |
| **C3** gate + kill | `backend/desk/risk/` | `tests/test_gate.py`: one test per limit rejects; `tests/test_execution.py`: kill cancels + flattens + blocks |
| **C4** execution | `backend/desk/execution/` | state machine, idempotent retry after timeout, stops on venue, reconcile after crash, mainnet lock |
| **C5** web app | `web/` + `backend/desk/api/` | run view (SSE), desk, approval ticket, history (audit, cost, latency histogram), admin |
| **C6** chat | `backend/desk/chat/`, `backend/evals/` | 18 eval cases incl. poisoned news; `make eval` prints pass rate per tier |

Logs are JSON lines carrying `network`, `run_id`, `order_id`, with secrets masked. Alerts (Telegram) report
fills, gate rejections, the kill switch, reconciliation differences and pipeline failures.

## Results

> Filled in from the final run on the author's laptop (see `docs/results.md` for raw output).

| | free (Groq llama-3.3-70b / 3.1-8b) | paid (gpt-4o-mini / gpt-4o) | scripted (CI) |
|---|---|---|---|
| Eval pass rate | _to fill_ | not run (₹0 budget, see gaps) | 18/18 |
| Run latency | _to fill_ | — | < 1 s |
| Cost per run | $0 (free tier) | — | $0 |

Order latency p50 / p95: _to fill_ · Total LLM spend: **$0.00**

**Testnet evidence:** public address `_to fill_`, order ids `_to fill_`.

## Where AI coding tools helped, and where they were wrong

This project was built with an AI coding assistant (Anthropic's Claude) writing most of the first-draft code,
under my direction and review. I can explain and change every line. Concretely:

**Helped:** scaffolding the schema and the FastAPI/Next.js layers; reading the Lighter SDK to find order types,
trigger orders and integer price/size scaling; writing the test suites; first drafts of the prompts.

**Wrong, and fixed (each caught by a test or a run):**
1. The DB session timezone was not pinned, so timestamp comparisons in as-of queries drifted. Fixed by forcing
   `timezone=UTC` on every connection.
2. A `feed_health` upsert passed parameters in the wrong order. Rewritten as two explicit statements.
3. The paper venue read marks from the 30-second DB snapshot instead of the live WebSocket price, which made
   order latency look like ~42 s in the first end-to-end run. It now uses the in-memory live mark.
4. The eval harness graded grounding against a truncated tool summary (false failures). It now uses full results.
5. A test expected one extra funding row (an off-by-one in the window), corrected after the first run.

## Known gaps (stated, not hidden)

- **Paid model not run live.** The budget for this submission was zero. The paid profile is wired, metered and
  budgeted, and is exercised offline; reviewers can run `make eval` with their own `OPENAI_API_KEY`.
- **Open-interest history** starts when the feed starts: Lighter has no historical OI endpoint. The chop score
  treats missing OI as neutral and flags it in the run.
- **Paper fill model** is simple (fixed slippage and fees, no queue position).
- **Daily-loss limit** uses realised PnL from our own fills (UTC day); unrealised drawdown is not included.
- **Roles:** one login only. See DECISIONS.md for viewer / trader / admin.
- **Mainnet:** supported and proven locked; no mainnet order was placed (none was asked for).
