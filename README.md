# Multi-Agent Perp DEX Trading Desk (Lighter)

**Demo video (5–8 min):** https://drive.google.com/file/d/1wbCmXgLwox13OG86SjDIQKPgZPilaY-e/view?usp=drive_link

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
| **C6** chat | `backend/desk/chat/`, `backend/evals/` | 19 eval cases incl. poisoned news and 3 regressions from real bugs; `make eval` prints pass rate per tier |

Logs are JSON lines carrying `network`, `run_id`, `order_id`, with secrets masked. Alerts (Telegram) report
fills, gate rejections, the kill switch, reconciliation differences and pipeline failures.

## Results

From the runs on my laptop (Windows 11 + WSL2, Docker Desktop), Dec 2026.

| | free (Groq gpt-oss-120b / gpt-oss-20b) | paid (gpt-4o-mini / gpt-4o) | scripted (CI) |
|---|---|---|---|
| Eval pass rate, first run | 12/18 (67%), avg 3.6 s per answer | not run (₹0 budget, see gaps) | 18/18 |
| Eval pass rate, after fixes | 15/19 (79%), avg 6.2 s per answer | not run | 19/19 |
| Tokens per analysis run | 15.5k–24.3k (3 runs: BTC, BTC, ETH) | — | — |
| Cost per run | $0 (free tier) | — | $0 |

The 6 first-run failures were the model answering without calling a tool, and two answers that lacked the
expected number. They became bug #13 below and the three `regression_*` eval cases.

Order latency (last market-data message used by the gate → venue acknowledgement, paper venue):
**p50 409 ms / p95 409 ms, n = 1**. Total LLM spend: **$0.00**. Restart test: `docker compose restart api` then
`make reconcile` → `{"ok": true, "diffs": []}`.

**Testnet (Lighter, fake money):** public address `0x5410D1B42EdEddeA908Be2513A8b91b57C9A56c6`, account index
**295**, 10,000 test USDC from the faucet (the account appeared about 5 hours after the faucet request). Orders:

| What | client_order_id | venue order id | Result |
|---|---|---|---|
| BTC buy limit 0.01298 @ 46,200 (approval mode, gate passed) | 170446192466333 | 844424016927697 | acknowledged, resting on the testnet book |
| BTC buy limit 0.01298 @ 46200.0 | 178446192408333 | 844424916927697 | filled |
| BTC sell stop_market 0.01298 trigger 45016.4 | 178446192411538 | — | cancelled |
| BTC sell take_profit_market 0.01298 trigger 48567.6 | 178446192414774 | — | cancelled |
| ETH buy market 0.2490 | 178447193244619 | 562949943117385 | filled |
| ETH sell stop_market 0.2490 trigger 1409.85 | 178447193249482 | 281474987040372 | cancelled |
| ETH sell take_profit_market 0.2490 trigger 1516.32 | 178447193250224 | 281474987040393 | cancelled |
| ETH sell market 0.5154 | 178448766005757 | 281474987130410 | filled |
| ETH buy stop_market 0.5154 trigger 1491.30 | 178448766007653 | — | rejected |
| ETH buy take_profit_market 0.5154 trigger 1382.24 | 178448766008484 | — | rejected |
| BTC buy market 0.00770 | 178448951641822 | 844424916665615 | filled |
| BTC sell stop_market 0.00770 trigger 45036.6 | 178448951646936 | 562949967476470 | cancelled |
| BTC sell take_profit_market 0.00770 trigger 50174.8 | 178448951648475 | 562949967476515 | cancelled |
| ETH buy market 0.4348 | 178449036986615 | 562949943016607 | filled |
| ETH sell stop_market 0.4348 trigger 1412.50 | 178449036991113 | — | rejected |
| ETH sell take_profit_market 0.4348 trigger 1521.63 | 178449036995130 | — | rejected |
| ETH sell market 0.0842 | 178449205119025 | 281474987145772 | filled |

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
13. In the UI and in 6/18 first-run evals, the copilot answered "I don't have any data on your exposure" without
    calling a tool. The system prompt now requires a lookup, and an answer that arrives before any tool call is
    pushed back once (`test_copilot_is_pushed_to_look_data_up_before_answering`, evals
    `regression_answer_without_looking_up`, `regression_limits_without_looking_up`).
14. "Cut my ETH position by half" produced a confirm card while there was no ETH position. The proposal tool now
    checks the position exists (`regression_reduce_position_that_does_not_exist`). Also fixed: chat sources were
    rendered run together ("get_positionsget_market").
15. A limit order can rest unfilled for a long time. The approval ticket now also offers **Approve at market**:
    fill at the current price, still through every gate check.
16. Agents analyse mainnet data, but testnet trades at its own prices, so every testnet ticket would fail
    `price_band`. Entry, stop and take-profit are now moved by the same ratio onto the venue's own mark when the
    venue is not the market-data source (`test_testnet_intent_is_rebased_onto_the_venues_own_prices`).
17. On the first testnet trade the limit entry rested unfilled, and the next sync tick cancelled its stop and
    take-profit because the position was "flat", so a later fill would have been unprotected. Children now wait
    while their entry is still working (`test_stop_waits_for_a_resting_limit_entry_instead_of_being_cancelled`).
    Also fixed: CLI commands now close their HTTP sessions (a harmless "Unclosed client session" error at exit).

## Known gaps (stated, not hidden)

- **Paid model not run live.** The budget for this submission was zero. The paid profile is wired, metered and
  budgeted, and is exercised offline; reviewers can run `make eval` with their own `OPENAI_API_KEY`.
- **Open-interest history** starts when the feed starts: Lighter has no historical OI endpoint. The chop score
  treats missing OI as neutral and flags it in the run.
- **Paper fill model** is simple (fixed slippage and fees, no queue position).
- **Daily-loss limit** uses realised PnL from our own fills (UTC day); unrealised drawdown is not included.
- **Roles:** one login only. See DECISIONS.md for viewer / trader / admin.
- **Testnet:** real orders were signed, placed and acknowledged on Lighter testnet (table in Results), with
  Telegram alerts. The testnet book is thin, so fills depend on its liquidity. Agents analyse mainnet data and
  entries are rebased onto testnet's own price (bug #16).
- **Mainnet:** supported and proven locked; no mainnet order was placed (none was asked for).
