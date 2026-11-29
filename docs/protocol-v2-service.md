# BeeCurious service: protocol v2, reliability model and limits (btr-7nf.12)

Implements the service half of `BeeTrapCoordination/protocol-v2-contract.txt`. The Java client
follows in the next game milestone. `GET /health` and session-create replies advertise
`protocol_version: 2` and `capabilities: [event_idempotency, async_events, reconcile,
execution_epoch]`. The game must treat a missing/different value as a visible configuration
failure (no endless retries).

## Endpoints

| Route | Notes |
| --- | --- |
| `POST /v1/sessions` | 201; 429 `session_capacity` when the session cap is full. |
| `DELETE /v1/sessions/{id}` | Marks the session **closed first** (all commit gates shut), then removes it. 204 / 404. |
| `POST /v1/sessions/{id}/events` | Tagged v2 envelope (below) -> async. Untagged body -> legacy v1 synchronous path (unchanged shape). |
| `GET /v1/sessions/{id}/events/{event_id}?execution_epoch=N` | Polls the same job. Never generates. 404 unknown/evicted, 409 epoch mismatch. |
| `POST /v1/sessions/{id}/reconcile` | Fast, model-free status reconciliation. |
| `POST /v1/sessions/{id}/execution/cancel` | Unchanged. |
| `GET /v1/sessions/{id}/logs` | Unchanged (Loki adapters are no-ops). |

### Tagged event request

`{protocol_version:2, execution_epoch, event_id:UUID, sequence, budget_ms (1..20000), event, context}`

A v2 request is recognised by any of `protocol_version`, `event_id`, `sequence`. Validation errors
are HTTP 400 `invalid_envelope` / `unsupported_protocol_version`.

### Response

Always echoes `protocol_version, execution_epoch, event_id, sequence, status, commands`.

| status | HTTP | Meaning |
| --- | --- | --- |
| `pending` / `running` | 202 | `commands: []`. Accepted, ordered, not finished. |
| `completed` | 200 | `commands` with the original stable ids. May carry `interaction_id`, `degraded` (see below), `lost_command_ids`. |
| `failed` | 200 | `commands: []`, `error:{code,retryable}`. Never a fabricated answer. |
| `cancelled` | 200 | Epoch replaced / execution cancelled / session closed / stale epoch. `error.code` says why. |
| `rejected` | 429 / 409 | Never recorded. 429 `busy` (retryable), 409 `event_id_conflict`, 409 `sequence_not_increasing`. |

`retryable` means "submit again as a **new** event id". A duplicate id always returns the stored
result; it is never regenerated.

Failure codes: `deadline_exceeded` (retryable only before any commands were issued), `provider_timeout`, `provider_unavailable`,
`provider_rate_limited`, `provider_server_error`, `invalid_model_output`, `incomplete_output`,
`empty_model_output`, `provider_failed`, `provider_error` (all retryable); `model_refusal`,
`provider_auth_failed`, `provider_request_rejected`, `provider_response_too_large`,
`generation_failed` (not); `service_shutdown` (retryable). Codes never contain provider bodies,
prompts or player text.

### Idempotency and ordering

* Same `event_id` + same semantic content (epoch, sequence, event, context) -> same pending status or
  stored terminal result with the original command ids. `budget_ms` is not part of the identity: a
  retry may send a smaller remaining budget but keeps the original deadline.
* Same id, different content -> 409 `event_id_conflict`.
* A new id must have `sequence` greater than every accepted sequence in that epoch (per-epoch
  counter). An *unknown* id with an old sequence (for example after terminal eviction) is 409,
  not regenerated.
* One active generation per session, at most **4 waiting** turns behind it (FIFO). A 6th concurrent
  turn is rejected with 429 **before** being accepted/recorded.
* Terminal results are retained for the last **256** events per session; pending/running are never
  evicted. **This ledger is in memory only.** Exactly-once playback is *not* promised across a
  service crash/restart: after a restart the game must not replay ambiguous, possibly-executed
  speech into a new server session (the contract's reconnect rule).
* Inline (instant, provider-free) work such as a plain heartbeat or scripted beat on an idle
  session completes synchronously inside the POST (HTTP 200 `completed`); an `agent_tick` carrying
  beats/reactions while earlier turns are pending is queued behind them, so a later tutorial beat
  never overtakes an earlier pending turn.

### Reconcile

`POST .../reconcile {protocol_version:2, execution_epoch, snapshot, execution}` records the snapshot
and delivery statuses and returns
`{protocol_version, execution_epoch, status:"ok", commands:<outstanding unacknowledged>,
pending_events:[{event_id,sequence,status}], pending_turns[, lost_command_ids, recovery:"queue_lost"]}`.

It never calls the model, runs prepared beats, or issues the stationary nudge, and it does **not**
process `snapshot.game_events` - semantic game events must travel the ordered `/events` `agent_tick`
lane. A stale epoch returns `status:"cancelled"`. A newer epoch cancels the old game's jobs and
commands but keeps committed conversation memory.

`execution` accepts the v1 keys plus `cancelled_command_ids` and `text_only_command_ids`.
If a batched tick fails after issuing a prefix, its still-issued commands are cancelled, while
already scheduled/terminal commands keep their execution reports. The failure carries
`partial_execution:true` and `retryable:false`; do not regenerate that tick as a new event.
Command states: `issued -> scheduled -> completed | failed | cancelled | text_only | lost`.
`completed` for `say` means audible playback finished; `text_only` means shown as text and must not
be reported as audio. A command that was `scheduled` and is then neither current/queued nor terminal
is `lost`: it is **not re-sent** (it may already have been spoken), and is reported in
`lost_command_ids`. Never-scheduled `issued` commands are still re-sent until acknowledged.
Java must therefore put a command's terminal id in the **same** execution snapshot in which it stops
being current/queued.

## Reserve / generate / commit

* One short re-entrant state lock per session (`execution_lock` is an alias). It is never held across
  a provider call or any wait.
* Reserve (lock): gate check, build the prompt, snapshot `previous_response_id` and confirmed memory.
  Generate: on a fixed pool of **2** provider workers, no lock. Commit (lock): re-check the gate, then
  advance the response chain, fold memory and issue commands atomically.
* Commit gate = session open, job gate open, epoch current and not retired, job is the active token,
  `clock < deadline`. It is closed atomically by new epoch, `/execution/cancel`, session delete / idle
  expiry / shutdown, and deadline expiry (observed on poll, reconcile, submit, sweep and at commit).
  A provider thread that returns later is discarded.
* One provider call per session at a time. A cancelled/expired job keeps the session's provider slot
  until its provider thread really returns (bounded by the 15 s model timeout), so a restarting client
  cannot pile blocked calls onto the two workers. Consequence: the first turn after a restart that
  happens while an old call is still hanging can wait for it, within its own budget.
* The service cannot stop a running provider call or provider billing; it only stops waiting for it
  and discards its result.

### Failure behaviour

* Generic chat failure -> `failed` + code. Nothing is invented. (Legacy untagged path still raises ->
  HTTP 500 as before.)
* Improv activity beat failure -> the same beat's **existing** prepared lines and choreography
  (`say_before`, `fly_to`, `say`, `give_clocks`) are issued, `origin:"scripted"`, and the result carries
  `degraded:[{code, source:"improv_beat", beat, fallback:"prepared_lines"}]`. No new persona text.
* Legacy reactive (`activity_narration`/`activity_context`) failure -> no commands, recorded under
  `degraded` with `source:"reactive_event"`.
* If the gate is closed no fallback is committed either.

## Delivery-aware scripted memory (btr-7nf.8)

Scripted beat lines are tracked on their command. Only a line whose command is reported `completed`
or `text_only` moves to `heard_scripted` and is injected as a prior assistant turn on the next model
call. Issuance is never memory. `failed`, `cancelled`, `lost` and never-confirmed lines are dropped.
`heard_scripted` is retained across a game restart (epoch change) and a failed provider call; it is
folded (removed) only on a current commit, and lines heard *during* generation stay for the next call.
`scripted_lines_pending` is a deprecated compatibility list: nothing writes it, direct writers still
work, it is cleared on restart. Model-generated text remains in the provider's response chain
once its turn commits; the separate `execution_delivery` facts clarify its acknowledged or
uncertain delivery without rewriting that response chain.

## Limits (defaults; `Settings`/env)

| Limit | Default | Env |
| --- | --- | --- |
| provider workers (global) | 2 | `BEECURIOUS_PROVIDER_WORKERS` |
| waiting turns per session | 4 (+1 active) | - |
| model request wall deadline (DNS wait, connect, TLS, headers and body) | 15 s | `BEECURIOUS_MODEL_TIMEOUT_S` |
| isolated OS DNS calls | 2, no waiting backlog | - |
| model response size | 2 MiB | - |
| nonterminal commands before admission rejects | 1000 | - |
| terminal command history | 500 | - |
| terminal event retention | 256 | - |
| HTTP body | 1 MiB (413) | `BEECURIOUS_MAX_BODY_BYTES` |
| body read deadline | 2 s (408) | `BEECURIOUS_BODY_READ_TIMEOUT_S` |
| total request line + header deadline | 5 s | handler `header_timeout_s` |
| concurrent handlers | 16 (extra -> 503 `server_busy`) | `BEECURIOUS_MAX_HANDLERS` |
| sessions | 16 (429 `session_capacity`) | `BEECURIOUS_MAX_SESSIONS` |
| idle session TTL | 30 min (never with a turn in flight) | `BEECURIOUS_SESSION_IDLE_TTL_S` |

Binds `127.0.0.1` by default. Shutdown (`SIGINT`/`SIGTERM`/`close_service`) closes every session gate,
stops workers, flushes diagnostics. Model output is validated strictly: any malformed or
non-allowlisted command (`say`/`fly_to`/`done`) rejects the **whole** response; refusals,
`incomplete`/`failed` statuses, empty output and malformed JSON are explicit failures.

The provider uses a per-request urllib opener, preserving standard proxy and certificate handling.
One watchdog owns sockets before connect and before the TLS handshake, and every resolved
address shares the remaining wall budget. OS name resolution itself cannot be cancelled:
at most two daemon lookups may outlive a timed-out request. Model workers stop waiting on time;
while both resolver slots are occupied, new lookups fail promptly until capacity returns.
No global opener or socket default is changed. Loopback regressions cover DNS stalls, multiple
addresses, silent/trickled response headers, a stalled TLS handshake, slow body and trailers.

## Local diagnostics

`logs/beecurious-diagnostics.jsonl` (override/disable with `BEECURIOUS_DIAGNOSTICS=<path>|off`),
rotated at 2 MB x 2 backups, written by a daemon thread behind a 1000-record queue (a full queue,
disabled log or disk error drops records and never blocks). Fields are ids and numbers only
(`session`, `event_id`, `seq`, `epoch`, `job`, `phase`, `dur_ms`, `queue_ms`, `code`, `route`, `status`);
transcripts, prompts, commands and credentials are never written. Phases: `event_accepted`,
`event_duplicate`, `event_rejected`, `job_start` (queue wait), `provider` (duration + code), `commit`
(committed/rejected + reason), `gate_closed`, `job_end` (total), `reconcile`, `execution_cancelled`,
`session_closed`, `http`. Loki is not used.

## Contract notes / proposals for the coordinator

1. **Stationary nudge**: the old heartbeat issued a scripted "You've been still a while" line.
   `/reconcile` must not generate, so v2 issues it only from an `agent_tick` on the ordered `/events`
   lane (and only when no earlier turn is pending). If Java moves *all* heartbeats to `/reconcile`
   the nudge stops firing. Proposal: Java sends an `/events` `agent_tick` at a low rate (for example
   every ~20 s) or we add an optional `allow_nudge` flag to reconcile (idle sessions only). Not
   implemented: needs a decision.
2. **Lost-command detection** assumes the terminal id appears in the same snapshot in which the command
   leaves current/queued (see Reconcile). If Java reports terminals one tick late, switch the service
   to "missing in two consecutive reconciles" (one-line change, `_reconcile_execution`).
3. `failed`/`cancelled` event results are HTTP 200 (they are a valid answer about the job); only
   `rejected` uses 4xx.

## Delivery facts and bounded output

The generated response chain is retained across restart. Generation alone is not evidence that
a line was played: each provider event includes at most 20 recent `execution_delivery` facts
when available, carrying command identity, epoch, exact text, acknowledged outcome and
`audio_confirmed`. Service-cancelled replies without a final client acknowledgement use
`cancelled_unconfirmed`: some or all audio may have reached the player before the last report.
An acknowledged cancellation remains `cancelled`. Text-only delivery does
not imply audio completion. These are structured execution facts; persona prompts are unchanged.
Only confirmed prepared lines are folded into scripted assistant memory. Failed/stale provider
calls cannot advance the chain or consume pending confirmed memory.

Strict live model validation rejects the whole result above 32 commands or a say argument above
2,000 characters. HTTP diagnostics distinguish reserve/commit lock wait from provider duration.
Oversized bodies are rejected with a bounded discard so Windows does not hide a small 413 reply
behind a connection reset; this never parses or retains the rejected content.
