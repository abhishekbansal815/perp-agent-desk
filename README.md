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
cp .env.example .env            # set GROQ_API_KEY, MODEL_PROFILE=free, DESK_PASSWORD / JWT_SECRET / OPERATOR_TOKEN
make up                         # db + api + web (paper venue)
make backfill                   # 30 days of candles + funding for BTC, ETH, SOL
open http://localhost:3000      # login with DESK_USERNAME / DESK_PASSWORD
```

**Free model:** create a free Groq key at <https://console.groq.com/keys> (no card) and put it in `.env` with
`MODEL_PROFILE=free` (Groq `openai/gpt-oss-120b`, analysts on `openai/gpt-oss-20b`). **No key at all?** Set
`MODEL_PROFILE=free_local` and run `make up LOCAL=1`, which also starts Ollama (~2 GB model download).
Either way there is **no paid key and no venue key**. Live market data starts flowing immediately (Lighter public WebSocket).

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
make setup-testnet              # throwaway wallet (saved first) → faucet → wait for account → trade-only API key
# not finished yet? run it again later: it resumes with the same wallet and never re-requests the faucet
# when it finishes: copy the three LIGHTER_TESTNET_* lines into .env, set NETWORK_PROFILE=testnet
make up && make account         # proves keys + connectivity and shows the testnet account
```

**How the testnet faucet really behaves (found on the first run):** `GET /api/v1/faucet` answers `ok` immediately,
but the account does not exist yet. Lighter's relayer later calls its Faucet contract on Ethereum Sepolia, which
deposits 10,000 test USDC into the ZkLighter contract for your address, and the account appears only after that
deposit is processed. We saw that take from minutes to many hours, so the script saves the wallet before
anything can wait and resumes on the next run.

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

| | free (Groq gpt-oss-120b / gpt-oss-20b) | paid (gpt-4o-mini / gpt-4o) | scripted (CI) |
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

**Found on the first real run on my laptop (Dec 2026), each now covered by a test or a config change:**
6. Unpinned dependencies: the first Docker install pulled newer packages that broke the API at startup.
   Every dependency is now pinned to the versions the test suite passes with.
7. The Groq model names I had configured (Llama 3.x) were no longer offered. Moved to `openai/gpt-oss-120b`
   and `-20b`; because models are config, no code changed.
8. A run whose LLM calls failed with an error type the pipeline didn't list was saved as **"completed"** with
   0 tokens and no decision. Runs now start as "failed" and only become "completed" on a real result
   (`test_unexpected_error_is_recorded_as_failed_not_completed`).
9. Opening a finished run showed every stage as "waiting": the event stream replayed history and then stayed
   open forever, and the Next.js proxy gzip-buffered it. The stream now closes after the replay, sends
   `Cache-Control: no-transform`, gzip is off, and the page also loads saved events (`test_stream_of_a_finished_run_replays_and_closes`).
10. Lighter moved its testnet host (`testnet.zklighter.elliot.ai` now returns 502) to `api.testnet.lighter.xyz`,
    and the faucet turned out to be asynchronous (see Testnet above). The setup script lost the wallet when the
    account didn't appear within a minute; it now saves the wallet first and resumes.
11. The first Groq eval crashed with `400 json_validate_failed`: gpt-oss is a reasoning model and sometimes used
    its whole token budget thinking, returning empty content that Groq's JSON mode rejects. The free profile now
    sends `reasoning_effort: low`, and on that error the client retries once without JSON mode and with more
    room; other 4xx errors become a clean "model unavailable" message (`tests/test_provider.py`).
12. An approval ticket sat for hours while BTC moved 2.7–4.4%, so it could never pass `price_band`. That was the
    gate doing its job, but a stale ticket should not wait to be approved: tickets now expire after 15 minutes
    (`test_stale_approval_ticket_expires_instead_of_being_approved`).

## Known gaps (stated, not hidden)

- **Paid model not run live.** The budget for this submission was zero. The paid profile is wired, metered and
  budgeted, and is exercised offline; reviewers can run `make eval` with their own `OPENAI_API_KEY`.
- **Open-interest history** starts when the feed starts: Lighter has no historical OI endpoint. The chop score
  treats missing OI as neutral and flags it in the run.
- **Paper fill model** is simple (fixed slippage and fees, no queue position).
- **Daily-loss limit** uses realised PnL from our own fills (UTC day); unrealised drawdown is not included.
- **Roles:** one login only. See DECISIONS.md for viewer / trader / admin.
- **Mainnet:** supported and proven locked; no mainnet order was placed (none was asked for).
