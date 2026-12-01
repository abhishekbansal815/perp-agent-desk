# Decisions

## Architecture

```
Lighter WS/REST ─► data layer (Postgres, point-in-time) ─► agent pipeline ─► decision
                                                                  │
         UI approval ticket ◄── approval mode ── OMS ◄────────────┘
                                                │
                              risk gate (pure code, per-network limits, append-only audit)
                                                │
                     venue interface: paper │ Lighter testnet │ Lighter mainnet (locked)
                                                │
                     fills / acks ─► local book ─► reconcile on restart (report, never overwrite)
Chat copilot ─► read tools / propose_* tools ─► pending action ─► confirm card ─► same OMS + gate
```

One Python process runs the API, the live feed, the order-sync loop and the scorer; Postgres is the only state.
The web app talks only to the API (same origin via a Next.js rewrite), so keys never reach the browser.

## Where the agent design departs from the reference, and why

- **The Trader does not write prices.** It chooses bounded parameters (size fraction, ATR multiples, limit offset);
  code turns them into entry, stop and take-profit from the stored mark and ATR. Every price traces to a row, and a
  hallucinated number cannot reach the venue.
- **Analyst tools are called by code, not by the model.** Each analyst gets its own data (market: candles, ATR,
  book; derivatives: funding, OI, chop score; news: headlines). This makes runs reproducible and works on free
  models with weak tool calling. The chat copilot, where open-ended questions need it, does use a tool loop.
- **Risk debate is one call returning three voices.** Three separate calls tripled cost without changing outcomes
  in testing; the three views are still distinct, validated objects. Configurable if needed.
- **Research Manager cannot default to "no view".** `no_trade` must carry a reason from a fixed list
  (`chop_risk_high`, `data_missing`, `evidence_balanced`); anything else fails schema validation and is retried.
- **Debate stopping rule:** at most 2 rounds; stop as soon as one side concedes.
- **No agent framework.** A ~300-line async pipeline is easier to test, trace and explain than a graph library.

## The score from C2 ("chop score")

Hunch: *"We keep getting chopped up when funding is extreme and open interest is still climbing."*

`chop = 100 × F × (0.5 + 0.5·O) × (0.5 + 0.5·C)`, where
- **F** = percentile of |current funding| within the last 30 days (0..1),
- **O** = clamp(OI change over the window / 5 %, 0, 1), rising OI only; missing OI → 0.5 and flagged,
- **C** = 1 − efficiency ratio of the last 24 hourly closes (|net move| / Σ|moves|).

It is a conjunction on purpose: extreme funding with falling OI is deleveraging, not crowding. Bands: <35 low,
35–60 elevated, >60 high. It is stored on every run and shown to the Derivatives Analyst, Research Manager, Trader
and PM. The risk gate does not use it: the gate is limits only.

## Trade-offs

- **Plain SQL over an ORM:** fewer layers, readable queries, explicit transactions for the state machine.
- **Idempotency key = Lighter `client_order_index`,** generated and persisted before sending; on timeout we look it
  up before any retry.
- **Fills on live venues are derived from changes in the order's filled size and average price,** keyed by order +
  cumulative size so re-reads never double-count. A fills WebSocket would be lower latency; polling was simpler to
  make correct.
- **Reconciliation auto-resolves only our own uncertainty** (orders we crashed while sending). Position and
  open-order mismatches are reported for a person.
- **Mainnet is a separate profile** with its own endpoints, keys, limits and records, arrives locked, and is pinned
  to approval mode.

## What I cut

Stretch goals; a fills/account WebSocket; a richer paper fill model; per-agent tracing UI; roles. With more time:
roles first, then a replay harness.

## Roles (how I would add viewer / trader / admin)

Put `role` in the JWT (from a `users` table with hashed passwords). A FastAPI dependency `require_role("trader")`
on write endpoints, `require_role("admin")` on `/api/admin/*` (replacing the shared operator token), viewers get
GETs only. The UI hides controls by role, but the API is the enforcement point. Every audit entry already records
the actor.

## Before unlocking mainnet with real size

1. Run testnet in auto mode for a week: zero unexplained reconciliation diffs, stops always resting on venue.
2. Verify Lighter rule handling against live markets (tick, lot, min notional, nonce errors after restart).
3. Confirm the funding-rate unit assumption (percent vs fraction) against the exchange UI for each symbol.
4. Load and chaos tests: kill the process mid-order at random points; network partitions; LLM provider down.
5. Separate machine or secret store for the mainnet key; a dedicated sub-account holding only the risk budget.
6. Independent review of the gate and mainnet limits; an alert channel watched by a person; the kill switch rehearsed.
