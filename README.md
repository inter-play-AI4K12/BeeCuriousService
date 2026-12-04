> Repair contract: see `docs/protocol-v2-service.md` and the paired game's
> `docs/REPAIR_RELEASE.md`. Unit tests use fake providers; starting a configured real provider
> is a separate gameplay action. Original code and Son branches remain untouched.

# BeeCuriousService

Python service that owns Bip's prompt, conversation state, model calls, and command generation.
The Fabric mod sends game events and world context to this service, then executes the returned
Minecraft commands.

## Running the paired repair branches (Base 2)

This branch serves Bip 4.0, who runs the whole BeetrapMC game: the intro, the four tutorial
stages and the real game. Pair it with the matching **protocol 2 repaired game**. The original Son checkout is a
preserved baseline and does not implement this transport.

```bash
python -m pip install -e .
PYTHONPATH=src python -m beecurious_service
```

Fill in your own `OPENAI_API_KEY` in `.env`, and keep `BEECURIOUS_DEFAULT_AGENT=bip` with
`BEECURIOUS_DEFAULT_AGENT_VERSION=4.0`. The example matches the local `son-base2` configuration:
provider `openai`, model `gpt-6-luna`, port `13161`. Choose a model your account can access.
For key-free scripted play, set `BEECURIOUS_AGENT_PROVIDER=mock`; chat replies will be placeholders.
Keep the service running while you play.

On Windows PowerShell, run from this folder:

```powershell
Copy-Item .env.example .env
python -m pip install -e .
$env:PYTHONPATH='src'
python -m beecurious_service
```

Pair this with BeetrapMC's `.env.example`, copied to `BeetrapMC/run/.env`; its
`BEECURIOUS_SERVICE_URL=http://127.0.0.1:13161` must match this service's `BEECURIOUS_PORT`.
The actual `.env` is ignored by Git. A pull does not update an existing `.env`: compare it with
the example and restart the service after changes. API keys and other credentials stay local.

### Where Bip's lines live

- `src/beecurious_service/activities.py`: every scripted line, one table per stage (`intro`,
  `observe`, `pollinate`, `recommend`, `diversify`, `actual`, plus `flow` for portals). The mod
  only decides *when* a line plays; it sends the line's name and the service sends back the words.
- `src/beecurious_service/agents/bip_v4/prompts.py`: Bip's persona, his knowledge of the garden,
  and his stance per stage (teacher buddy, guide, bubble breaker, garden buddy) for chat replies.
- `tests/test_activities.py` checks every scripted line against the voice rules (16 words or
  fewer, no long dashes or semicolons, at most one "!", no classroom phrasing).

## Run locally

The default provider is deterministic and does not require an API key:

```bash
PYTHONPATH=src python3 -m beecurious_service
```

The code default is `http://127.0.0.1:8765`; the Son `.env.example` selects port `13161` to match
the local Base 2 setup.
After installing the project, the `beecurious-service` command is also available.
Configuration is loaded from `BeeCuriousService/.env` when present. Service output is written
to both the terminal and `logs/beecurious-service.log`.

## Agent profiles

The service selects an immutable agent profile when a session is created. Configure the
Python-side default without rebuilding Fabric:

```dotenv
BEECURIOUS_DEFAULT_AGENT=bip
BEECURIOUS_DEFAULT_AGENT_VERSION=4.0
```

Fabric includes `game_session_id` and `logging_consent` when it creates a session. Tests or
experiments may also explicitly request a profile. Unknown profiles are rejected rather than
silently replaced. The session response and logs report the resolved profile.

New behavior versions should be added under `src/beecurious_service/agents/` and registered in
`agents/registry.py`. Existing study profiles should remain immutable.

Available profiles:

- `bip@1.0`: minimal friendly baseline with only the command contract
- `bip@2.0`: full spatially engaged Bip prompt
- `bip@3.0`: Bip 1.0 plus an in-memory stationary-player check; after one minute
  at the same heartbeat position, Bip suggests exploring
- `bip@4.0` (default on this branch): beat-driven Bip for the Base 2 game. Scripted lines come
  from `activities.py`; chat replies see the full game state and change stance per stage

## OpenAI provider

```bash
export BEECURIOUS_AGENT_PROVIDER=openai
export OPENAI_API_KEY=...
export OPENAI_BASE_URL=https://api.openai.com/v1
export BEECURIOUS_MODEL=gpt-5.2
PYTHONPATH=src python3 -m beecurious_service
```

Optional OpenAI settings are `OPENAI_ORG_ID` and `OPENAI_PROJECT_ID`.
Install the project dependencies first with `python3 -m pip install -e .`. HTTPS verification
uses the `certifi` CA bundle. A managed network can override it with `SSL_CERT_FILE`.

## Loki telemetry

Set `LOKI_PASSWORD` to enable asynchronous structured telemetry. `LOKI_URL` and `LOKI_USER`
default to the BeeTrap Loki deployment. Telemetry remains disabled when the session request has
`"logging_consent": false`, even if the service has Loki credentials.

Each record keeps `game_session_id` and `agent_session_id` separate. The session-creation response
uses the explicit `agent_session_id` field. Agent inputs, context, and
generated commands are JSON fields in the log body, not Loki labels. Do not put participant names
in `participant_id`; use the study's pseudonymous participant code.

## API

- `GET /health`
- `POST /v1/sessions` with `game_session_id`, `logging_consent`, and optional `participant_id`
- `POST /v1/sessions/{agent_session_id}/events`
- `POST /v1/sessions/{agent_session_id}/execution/cancel` with `execution_epoch`
- `GET /v1/sessions/{agent_session_id}/logs` with optional `event_type`,
  `interaction_id`, `hours`, and `limit` query parameters
- `DELETE /v1/sessions/{agent_session_id}`
- Protocol v2 (repair branches): tagged idempotent async `POST .../events`,
  `GET .../events/{event_id}?execution_epoch=N` polling, and model-free `POST .../reconcile`.
  See [docs/protocol-v2-service.md](docs/protocol-v2-service.md) for the contract, locking model,
  limits, retention window and diagnostics. Untagged v1 event requests still work synchronously.

On the repair branches, each Fabric agent instance sends a positive, process-monotonic
`execution_epoch` at the top level of every event request. The service echoes that integer in
its response. A greater epoch retires the previous game's commands, snapshots, pending scripted
lines, and activity state while keeping the committed conversation response chain. Lower epochs
and requests without an epoch cannot re-enter a session once it is bound to a repaired client.
Legacy untagged sessions still work until their first tagged event.

The cancellation endpoint retires an epoch without deleting its session or waiting for an active
model call. Cancellation is idempotent; a delayed cancellation of an older epoch cannot stop a
newer game. Model work may keep running until its existing timeout, but results from retired
execution cannot commit commands or advance the conversation response chain. Keep this service
update paired with the game repair: the repaired client rejects responses without a matching
integer epoch. This protocol is for restarts inside one Minecraft process; session carry-over
across different Minecraft processes is not supported by the monotonic counter.

The logs endpoint only accepts an active `agent_session_id`. Returned Loki records must match
both that agent session and its associated `game_session_id`, preventing the two identifiers from
being treated interchangeably.

Fabric sends `agent_tick` once per second with a compact world snapshot and command queue IDs.
Heartbeats update bounded in-memory session history and normally return no commands. Python assigns
each new command a `command_id`, retains its body, and resends only commands Fabric has not
acknowledged. Fabric logs each heartbeat to Loki as one `game_state` event containing the same
`snapshot` and `execution` objects sent to the agent service.

The snapshot includes `current_diversity` and a `game_events` array buffered since the previous
successful heartbeat. Fabric currently reports agent movement, agent-player collisions, player attacks
on the agent, pollination start/end, bud rankings, and beehive movement with event-specific details.
All Loki `event_type` values use lowercase `snake_case` across Fabric and Python.

Run tests with:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
```
