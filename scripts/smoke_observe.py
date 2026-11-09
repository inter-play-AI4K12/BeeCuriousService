"""Explicit live HTTP smoke test. Uses synthetic state and disables research telemetry."""
import json
from pathlib import Path
import time
from urllib.request import Request, urlopen
from uuid import uuid4

from beecurious_service.config import Settings, load_dotenv


def main():
    load_dotenv()
    settings = Settings.from_environment()
    base = f"http://{settings.host}:{settings.port}"

    def call(path, payload=None, method=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = Request(base + path, data=data, headers={"Content-Type": "application/json"},
                      method=method)
        with urlopen(req, timeout=8) as response:
            raw = response.read()
            return json.loads(raw) if raw else {}

    assert call("/health")["status"] == "ok"
    session = call("/v1/sessions", {
        "game_session_id": "observe-smoke-" + str(uuid4()), "logging_consent": False,
    })
    path = "/v1/sessions/" + session["agent_session_id"]
    state = {
        "game_tick": 100, "current_diversity": 412.5, "game_events": [],
        "player": {"position": [0, 64, 0]}, "agent": {"position": [0, 65, 0]},
        "flowers": {"count": 1, "items": [{
            "id": 7, "color": "Purple", "withered": False,
            "traits": {"color": 5.0, "smell_strength": 2.1, "nectar_sweetness": 5.8,
                       "water_needed": 4.0, "sunlight_needed": 0.1},
        }]},
        "observe": {"stage_run_id": "smoke-run", "revision": 0,
                    "target_flower_id": 7, "introduced": True},
    }
    execution = {"current_command_id": None, "queued_command_ids": [],
                 "completed_command_ids": [], "failed_command_ids": []}
    transcript = []
    try:
        for text in (None, "What does water needed mean"):
            if text:
                state["game_tick"] = 120
                state["observe"]["revision"] = 1
                state["game_events"] = [{
                    "event_type": "observe_utterance", "game_tick": 120,
                    "details": {"stage_run_id": "smoke-run", "revision": 1, "text": text},
                }]
            started = time.monotonic()
            reply = call(path + "/events", {
                "event": {"event_type": "agent_tick", "snapshot": state, "execution": execution},
            })
            assert reply["observe"]["complete"] is False
            assert reply["observe"]["completed_goals"] == []
            assert all(c.get("stage_run_id") == "smoke-run" for c in reply["commands"])
            transcript.append({
                "kid": text, "bip": [c["args"][0] for c in reply["commands"] if c["type"] == "say"],
                "latency_ms": round((time.monotonic() - started) * 1000),
                "goal_skipped": False,
            })
    finally:
        call(path, method="DELETE")
    Path("logs").mkdir(exist_ok=True)
    Path("logs/observe-live-smoke.json").write_text(json.dumps(transcript, indent=2), encoding="utf-8")
    print(json.dumps(transcript, indent=2))


if __name__ == "__main__":
    main()
