"""Local diagnostic JSONL: bounded, content-free, never blocks."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from beecurious_service.agents.registry import create_agent_registry
from beecurious_service.diagnostics import DiagnosticLog
from beecurious_service.models import AgentCommand
from beecurious_service.providers import ProviderResult
from beecurious_service.sessions import SessionStore
from beecurious_service.telemetry import LokiTelemetry

PRIVATE_TEXT = "private-player-sentence-should-never-be-logged"
SPOKEN = "private-model-reply-should-never-be-logged"


class QuickProvider:
    def generate(self, **kwargs):
        return ProviderResult([AgentCommand("say", [SPOKEN])], response_id="r", model="fake")


def read_lines(path: Path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


class DiagnosticLogTest(unittest.TestCase):
    def test_records_ids_and_durations_but_drops_content_keys(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "diag.jsonl"
            log = DiagnosticLog(path)
            log.record("provider", game_session_id="g1", agent_session_id="a1",
                       execution_epoch=4, generation_id="gen-1", dur_ms=12, code="ok",
                       text=PRIVATE_TEXT, message=PRIVATE_TEXT, context=PRIVATE_TEXT,
                       nested={"a": 1}, listy=[1])
            self.assertTrue(log.flush(2))
            log.close()
            [entry] = read_lines(path)
        self.assertEqual((entry["phase"], entry["game_session_id"], entry["agent_session_id"],
                          entry["execution_epoch"], entry["generation_id"], entry["dur_ms"],
                          entry["code"]), ("provider", "g1", "a1", 4, "gen-1", 12, "ok"))
        self.assertIn("mono_ms", entry)
        for forbidden in ("text", "message", "context", "nested", "listy"):
            self.assertNotIn(forbidden, entry)

    def test_unknown_and_secret_like_keys_are_never_written(self):
        secret = "sk-live-SECRET-VALUE"
        with TemporaryDirectory() as folder:
            path = Path(folder) / "diag.jsonl"
            log = DiagnosticLog(path)
            log.record("x", code="ok", note=PRIVATE_TEXT, api_key=secret, apikey=secret,
                       password=secret, authorization=secret, label=PRIVATE_TEXT,
                       free_text=PRIVATE_TEXT, error_message=PRIVATE_TEXT, session="s", job=3,
                       transcript=PRIVATE_TEXT, anything_else=12345)
            log.flush(2)
            log.close()
            raw = path.read_text(encoding="utf-8")
            [entry] = read_lines(path)
        self.assertNotIn(secret, raw)
        self.assertNotIn(PRIVATE_TEXT, raw)
        self.assertEqual(set(entry), {"ts", "mono_ms", "phase", "code"})

    def test_allowed_keys_with_free_text_values_are_dropped(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "diag.jsonl"
            log = DiagnosticLog(path)
            log.record("x", code="the player said hello there", reason="free text, with spaces",
                       input_id="has spaces and text", event_id="y" * 500, dur_ms="12",
                       execution_epoch=True, queue_ms=float("nan"), command_ids="c1,c2",
                       model="gpt-test", result="committed")
            log.flush(2)
            log.close()
            [entry] = read_lines(path)
        self.assertEqual({k: v for k, v in entry.items() if k not in ("ts", "mono_ms")},
                         {"phase": "x", "command_ids": "c1,c2", "model": "gpt-test",
                          "result": "committed"})

    def test_phase_must_be_a_code(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "diag.jsonl"
            log = DiagnosticLog(path)
            log.record("free text phase " + PRIVATE_TEXT)
            log.flush(2)
            log.close()
            self.assertEqual(read_lines(path)[0]["phase"], "invalid")

    def test_file_is_bounded_by_rotation(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "diag.jsonl"
            log = DiagnosticLog(path, max_bytes=2048, backups=1)
            for index in range(200):
                log.record("tick", dur_ms=index, code="padding-padding-padding")
                if index % 20 == 0:
                    log.flush(2)
            log.flush(3)
            log.close()
            files = sorted(p.name for p in Path(folder).iterdir())
            self.assertLessEqual(len(files), 2, files)
            self.assertLessEqual(path.stat().st_size, 2048)

    def test_disabled_log_writes_nothing_and_never_blocks(self):
        log = DiagnosticLog(None)
        started = time.monotonic()
        for index in range(1000):
            log.record("x", n=index)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertFalse(log.enabled)
        log.close()

    def test_unwritable_path_drops_records_without_raising(self):
        with TemporaryDirectory() as folder:
            log = DiagnosticLog(Path(folder))  # a directory cannot be opened for append
            log.record("x", n=1)
            log.flush(1)
            log.close()  # must not raise or hang

    def test_full_queue_drops_instead_of_blocking(self):
        with TemporaryDirectory() as folder:
            log = DiagnosticLog(Path(folder) / "d.jsonl", queue_size=2)
            gate = threading.Event()
            original = log._ensure_thread
            log._ensure_thread = lambda: None  # no writer: the queue can only fill up
            started = time.monotonic()
            for index in range(50):
                log.record("x", n=index)
            self.assertLess(time.monotonic() - started, 1.0)
            self.assertGreaterEqual(log.dropped, 48)
            log._ensure_thread = original
            gate.set()
            log.close(0.2)


class SessionSpanCorrelationTest(unittest.TestCase):
    def test_turn_phases_are_correlated_and_contain_no_content(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "diag.jsonl"
            log = DiagnosticLog(path)
            store = SessionStore(QuickProvider(), create_agent_registry(), "bip", "1.0",
                                 LokiTelemetry(None, None, None), diagnostics=log)
            session = store.create({"game_session_id": "diag"})
            event_id = "00000000-0000-0000-0000-000000000001"
            session.submit_event({
                "protocol_version": 2, "execution_epoch": 1, "event_id": event_id, "sequence": 1,
                "budget_ms": 5000, "event": {"event_type": "chat", "message": PRIVATE_TEXT},
                "context": PRIVATE_TEXT})
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and session.poll_event(event_id, 1)[1]["status"] in (
                    "pending", "running"):
                time.sleep(0.01)
            store.close_all()
            log.flush(2)
            log.close()
            raw = path.read_text(encoding="utf-8")
            entries = read_lines(path)
        phases = [entry["phase"] for entry in entries]
        for expected in ("event_accepted", "job_start", "provider", "commit", "job_end"):
            self.assertIn(expected, phases)
        correlated = [e for e in entries if e.get("event_id") == event_id]
        self.assertTrue({"event_accepted", "provider", "commit"} <= {e["phase"] for e in correlated})
        self.assertTrue(all(e.get("seq") == 1 for e in correlated))
        provider_span = next(e for e in correlated if e["phase"] == "provider")
        self.assertEqual(provider_span["code"], "ok")
        # explicit study/service join keys on every correlated span
        for span in correlated:
            self.assertEqual(span["game_session_id"], "diag")
            self.assertEqual(span["agent_session_id"], session.agent_session_id)
            self.assertEqual(span["execution_epoch"], 1)
            self.assertTrue(span["generation_id"])
        commit = next(e for e in correlated if e["phase"] == "commit")
        self.assertEqual(commit["command_count"], 1)
        self.assertTrue(commit["command_ids"])
        self.assertIn("dur_ms", provider_span)
        self.assertNotIn(PRIVATE_TEXT, raw)
        self.assertNotIn(SPOKEN, raw)


if __name__ == "__main__":
    unittest.main()
