"""Tests for the hermes-fail-guard plugin (DESIGN.md v1.6, A2).

Stdlib only. The plugin is loaded from the parent directory by path, because
the project directory name contains a hyphen. Every test runs against a temp
store; the real events.jsonl is never touched.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

try:
    import msvcrt
except ImportError:  # pragma: no cover
    msvcrt = None

PLUGIN_DIR = Path(__file__).resolve().parent.parent
INIT_PY = PLUGIN_DIR / "__init__.py"
WHITELIST = {"job_id", "task_id", "profile", "session_id", "tool_name", "status",
             "outcome", "exit_code", "error_type", "heartbeat_stale", "retry_status",
             "invalid_lines", "dropped_min"}
QUELLEN = {"cron_exec", "kanban_run", "hook_tool", "hook_kanban", "hook_dropped"}


def load_plugin():
    spec = importlib.util.spec_from_file_location("hermes_fail_guard_under_test", INIT_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def event_id(quelle: str, referenz: str, ts: str, text: str) -> str:
    return hashlib.sha256(f"{quelle}|{referenz}|{ts}|{text}".encode("utf-8")).hexdigest()[:32]


class FakeCtx:
    def __init__(self):
        self.hooks = {}

    def register_hook(self, name, callback):
        self.hooks[name] = callback


@unittest.skipIf(msvcrt is None, "Windows lock (msvcrt) required")
class FailGuardPluginTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_plugin()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.events = self.tmp / "events.jsonl"
        self.counter = self.tmp / "hook_dropped.counter"
        self.lock_path = self.tmp / "events.jsonl.lock"
        self.mod._EVENTS_PATH = self.events
        self.mod._ZAEHLER.clear()

    def tearDown(self):
        self._tmp.cleanup()

    # --- helpers -----------------------------------------------------------
    def lines(self, path=None):
        p = path or self.events
        if not p.is_file():
            return []
        return [json.loads(z) for z in p.read_text(encoding="utf-8").splitlines() if z.strip()]

    def hold_lock(self):
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR)
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        return fd

    def release_lock(self, fd):
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        os.close(fd)

    def failed_call(self, **extra):
        kwargs = {"tool_name": "terminal", "args": {"command": "echo SECRET_ARGS"},
                  "result": "RESULT_SECRET", "status": "error", "error_type": "tool_error",
                  "error_message": "command failed", "task_id": "task-1",
                  "session_id": "sess-1", "tool_call_id": None}
        kwargs.update(extra)
        return self.mod._on_post_tool_call(**kwargs)

    def assert_schema(self, ev):
        self.assertEqual(ev["v"], 1)
        self.assertRegex(ev["event_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(len(ev["event_id"]), 32)
        self.assertIn(ev["quelle"], QUELLEN)
        datetime.fromisoformat(ev["ts"])  # parses, offset present
        self.assertIsInstance(ev["referenz"], str)
        self.assertIsInstance(ev["objekt"], str)
        self.assertIsInstance(ev["klassen_hinweis"], str)
        self.assertIsInstance(ev["text"], str)
        self.assertIsInstance(ev["meta"], dict)
        self.assertLessEqual(set(ev["meta"]), WHITELIST)
        self.assertLessEqual(len(ev["text"]), 500)
        self.assertEqual(ev["event_id"],
                         event_id(ev["quelle"], ev["referenz"], ev["ts"], ev["text"]))

    # --- registration ------------------------------------------------------
    def test_register_registers_exactly_three_hooks(self):
        ctx = FakeCtx()
        self.mod.register(ctx)
        self.assertEqual(set(ctx.hooks), {"post_tool_call", "on_kanban_worker_exited",
                                          "on_kanban_worker_stale_claim"})
        for cb in ctx.hooks.values():
            self.assertTrue(callable(cb))

    def test_register_is_fail_open(self):
        class BrokenCtx:
            def register_hook(self, name, callback):
                raise RuntimeError("boom")
        self.mod.register(BrokenCtx())  # must not raise

    # --- post_tool_call ----------------------------------------------------
    def test_ok_status_writes_nothing(self):
        self.failed_call(status="ok", error_message=None)
        self.assertFalse(self.events.exists())

    def test_failed_call_writes_schema_event(self):
        self.failed_call(error_message="permission denied on /x")
        evs = self.lines()
        self.assertEqual(len(evs), 1)
        ev = evs[0]
        self.assert_schema(ev)
        self.assertEqual(ev["quelle"], "hook_tool")
        self.assertEqual(ev["objekt"], "task-1")
        self.assertEqual(ev["klassen_hinweis"], "error")
        self.assertEqual(ev["text"], "permission denied on /x")
        self.assertEqual(ev["meta"]["tool_name"], "terminal")
        self.assertEqual(ev["meta"]["status"], "error")
        self.assertEqual(ev["meta"]["error_type"], "tool_error")
        self.assertEqual(ev["meta"]["session_id"], "sess-1")
        self.assertEqual(ev["meta"]["task_id"], "task-1")
        self.assertEqual(ev["referenz"], "sess-1#1")

    def test_blocked_status_counts_as_failure(self):
        self.failed_call(status="blocked", error_message="policy block")
        evs = self.lines()
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["klassen_hinweis"], "blocked")

    def test_status_none_still_writes_event(self):
        self.failed_call(status=None, error_message="no status given")
        evs = self.lines()
        self.assertEqual(len(evs), 1)
        ev = evs[0]
        self.assert_schema(ev)
        self.assertEqual(ev["quelle"], "hook_tool")
        self.assertEqual(ev["klassen_hinweis"], "")
        self.assertEqual(ev["meta"]["status"], "")
        self.assertEqual(ev["text"], "no status given")

    def test_status_empty_still_writes_event(self):
        self.failed_call(status="", error_message="empty status")
        evs = self.lines()
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["klassen_hinweis"], "")
        self.assertEqual(evs[0]["meta"]["status"], "")

    def test_status_missing_still_writes_event(self):
        self.mod._on_post_tool_call(tool_name="terminal", error_message="no status key",
                                    session_id="sess-1", tool_call_id=None)
        evs = self.lines()
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["meta"]["status"], "")
        self.assertEqual(evs[0]["klassen_hinweis"], "")

    def test_tool_call_id_used_as_referenz(self):
        self.failed_call(tool_call_id="call_abc123")
        self.assertEqual(self.lines()[0]["referenz"], "call_abc123")

    def test_same_second_without_tool_call_id_gets_distinct_event_ids(self):
        self.failed_call(error_message="same text")
        self.failed_call(error_message="same text")
        evs = self.lines()
        self.assertEqual(len(evs), 2)
        self.assertEqual(evs[0]["referenz"], "sess-1#1")
        self.assertEqual(evs[1]["referenz"], "sess-1#2")
        self.assertNotEqual(evs[0]["event_id"], evs[1]["event_id"])

    def test_drop_record_and_normal_event_collide_free_in_one_call(self):
        fd = self.hold_lock()
        try:
            self.failed_call(tool_call_id="drop-1", error_message="dropped")
        finally:
            self.release_lock(fd)
        self.assertEqual(self.mod._drop_zaehler_lesen(self.counter), 1)
        # one call: hook_dropped record + normal event, same session, no tool_call_id
        self.failed_call(error_message="after release")
        evs = self.lines()
        self.assertEqual([e["quelle"] for e in evs], ["hook_dropped", "hook_tool"])
        refs = [e["referenz"] for e in evs]
        self.assertEqual(sorted(refs), ["sess-1#1", "sess-1#2"])
        self.assertEqual(len(set(refs)), 2)
        self.assertNotEqual(evs[0]["event_id"], evs[1]["event_id"])

    # --- redaction / truncation / privacy ----------------------------------
    def test_redaction_and_truncation(self):
        jwt = "aaaabbbbcc.ddddeeeeff.gggghhhhii"
        bear = "Bearer " + "tok_geheimwert"
        mail = "kunde" + "@" + "firma" + ".de"
        key = "api_key" + "=" + "wert_geheim"
        message = ("Authorization: " + bear + " " + key + " jwt " + jwt
                   + " mail " + mail + " " + ("x" * 900))
        self.failed_call(error_message=message)
        ev = self.lines()[0]
        text = ev["text"]
        self.assertLessEqual(len(text), 500)
        self.assertNotIn("tok_geheimwert", text)
        self.assertNotIn("wert_geheim", text)
        self.assertNotIn(mail, text)
        self.assertNotIn(jwt, text)
        self.assertIn("<REDACTED>", text)
        self.assertIn("<MAIL>", text)
        self.assertNotIn("\n", text)
        self.assertNotIn("\r", text)
        self.assertEqual(len(text), 500)  # truncated to exactly the cap

    def test_redaction_idempotent(self):
        mail = "kunde" + "@" + "firma" + ".de"
        roh = "Authorization: " + "Bearer " + "tok_geheimwert" + " token=abc mail " + mail
        once = self.mod._saeubern(roh)
        twice = self.mod._saeubern(once)
        self.assertEqual(once, twice)
        self.assertIn("<REDACTED>", once)
        self.assertIn("<MAIL>", once)
        self.assertNotIn("tok_geheimwert", once)

    def test_args_and_result_never_in_event(self):
        result_token = "Bearer " + "arg_result_token"
        self.failed_call(args={"command": "cat /etc/SECRET_ARGS_VALUE"},
                         result="RESULT_SECRET_VALUE " + result_token)
        raw = self.events.read_text(encoding="utf-8")
        self.assertNotIn("SECRET_ARGS_VALUE", raw)
        self.assertNotIn("RESULT_SECRET_VALUE", raw)
        self.assertNotIn("arg_result_token", raw)

    # --- kanban hooks ------------------------------------------------------
    def test_kanban_worker_exited_event(self):
        self.mod._on_kanban_worker_exited(
            task_id="t-9", profile_name="worker", board="main", assignee="worker",
            run_id=4711, worker_pid=4321, exit_kind="crashed", exit_code=137,
            outcome="crashed", retry_status="queued")
        evs = self.lines()
        self.assertEqual(len(evs), 1)
        ev = evs[0]
        self.assert_schema(ev)
        self.assertEqual(ev["quelle"], "hook_kanban")
        self.assertEqual(ev["referenz"], "4711")
        self.assertEqual(ev["objekt"], "t-9")
        self.assertEqual(ev["klassen_hinweis"], "crashed")
        self.assertEqual(ev["meta"]["task_id"], "t-9")
        self.assertEqual(ev["meta"]["outcome"], "crashed")
        self.assertEqual(ev["meta"]["exit_code"], 137)
        self.assertIn("crashed", ev["text"])
        self.assertIn("137", ev["text"])
        self.assertIn("4321", ev["text"])
        self.assertNotIn("retry_status", ev["meta"])

    def test_kanban_worker_exited_without_run_id_uses_counter(self):
        self.mod._on_kanban_worker_exited(task_id="t-9", outcome="crashed",
                                          exit_kind="crashed", exit_code=None,
                                          worker_pid=None, run_id=None)
        self.assertEqual(self.lines()[0]["referenz"], "t-9#1")

    def test_kanban_worker_stale_claim_event(self):
        self.mod._on_kanban_worker_stale_claim(
            task_id="t-7", profile_name="worker", board="main", assignee="worker",
            run_id=555, worker_pid=777, heartbeat_stale=True, retry_status="queued")
        evs = self.lines()
        self.assertEqual(len(evs), 1)
        ev = evs[0]
        self.assert_schema(ev)
        self.assertEqual(ev["quelle"], "hook_kanban")
        self.assertEqual(ev["referenz"], "555")
        self.assertEqual(ev["objekt"], "t-7")
        self.assertEqual(ev["klassen_hinweis"], "queued")
        self.assertEqual(ev["meta"], {"task_id": "t-7", "heartbeat_stale": True,
                                      "retry_status": "queued"})

    def test_kanban_meta_value_types(self):
        self.mod._on_kanban_worker_exited(task_id="t-1", outcome="crashed",
                                          exit_kind="crashed", exit_code=137,
                                          worker_pid=4321, run_id=1)
        self.mod._on_kanban_worker_stale_claim(task_id="t-1", heartbeat_stale=True,
                                               retry_status="queued", run_id=2)
        self.mod._on_kanban_worker_stale_claim(task_id="t-2", heartbeat_stale=False,
                                               retry_status="queued", run_id=3)
        evs = self.lines()
        self.assertEqual(len(evs), 3)
        exit_code = evs[0]["meta"]["exit_code"]
        self.assertIs(type(exit_code), int)          # int, not str/bool
        self.assertEqual(exit_code, 137)
        self.assertNotIn("exit_kind", evs[0]["meta"])    # text only
        self.assertNotIn("worker_pid", evs[0]["meta"])   # text only
        self.assertIn("exit_kind=crashed", evs[0]["text"])
        self.assertIn("worker_pid=4321", evs[0]["text"])
        stale_true = evs[1]["meta"]["heartbeat_stale"]
        self.assertIs(type(stale_true), bool)
        self.assertIs(stale_true, True)
        stale_false = evs[2]["meta"]["heartbeat_stale"]
        self.assertIs(type(stale_false), bool)
        self.assertIs(stale_false, False)

    # --- Integration: Plugin-Events -> analyze (nur lesend) ----------------
    def test_integration_analyze_reads_plugin_and_hook_dropped_events(self):
        analyze = PLUGIN_DIR / "scripts" / "fail_guard_analyze.py"
        if not analyze.is_file():
            analyze = PLUGIN_DIR.parent / "scripts" / "fail_guard_analyze.py"
        if not analyze.is_file():
            self.skipTest(f"fail_guard_analyze.py not found next to the plugin: {analyze}")
        fd = self.hold_lock()
        try:
            self.failed_call(tool_call_id="int-1", error_message="permission denied on /x")
        finally:
            self.release_lock(fd)
        self.assertEqual(self.mod._drop_zaehler_lesen(self.counter), 1)
        self.failed_call(tool_call_id="int-2", error_message="permission denied on /x")
        evs = self.lines()
        self.assertEqual([e["quelle"] for e in evs], ["hook_dropped", "hook_tool"])
        before = self.events.read_bytes()
        out_dir = self.tmp / "reports"
        proc = subprocess.run(
            [sys.executable, str(analyze), "--events", str(self.events),
             "--out-dir", str(out_dir), "--json"],
            capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        bericht = json.loads(proc.stdout)
        self.assertEqual(bericht["totals"]["invalid_lines"], 0)
        self.assertEqual(bericht["quellen"]["hook_dropped"], 1)
        self.assertEqual(bericht["quellen"]["hook_tool"], 1)
        self.assertEqual(bericht["totals"]["events"], 1)
        self.assertEqual(bericht["totals"]["dropped_min"], 1)
        self.assertEqual(self.events.read_bytes(), before)  # analyze only reads
        self.assertTrue(list(out_dir.glob("fail_guard_*.json")))

    # --- Konkurrenztest (§6), zweigeteilt ----------------------------------
    def test_concurrency_collect_holds_lock_then_releases(self):
        old_line = ('{"v":1,"event_id":"' + "0" * 32 + '","ts":"2026-12-01T10:00:00+01:00",'
                    '"quelle":"hook_tool","referenz":"old-1","objekt":"","klassen_hinweis":"error",'
                    '"text":"old","meta":{}}')
        kept_line = ('{"v":1,"event_id":"' + "1" * 32 + '","ts":"2026-12-26T10:00:00+01:00",'
                     '"quelle":"hook_tool","referenz":"kept-1","objekt":"","klassen_hinweis":"error",'
                     '"text":"kept","meta":{}}')
        self.events.write_text(old_line + "\n", encoding="utf-8", newline="\n")
        before = self.events.read_bytes()

        # (i) collect holds the lock: the hook must not write the old file.
        fd = self.hold_lock()
        try:
            self.failed_call(tool_call_id="race-1", error_message="first attempt")
            self.assertEqual(self.events.read_bytes(), before)  # byte-identical
            self.assertEqual(self.mod._drop_zaehler_lesen(self.counter), 1)
            # collect (2)-(4) under the same lock: cleaned content via tmp + replace.
            tmp = self.tmp / "events.jsonl.tmp"
            tmp.write_text(kept_line + "\n", encoding="utf-8", newline="\n")
            os.replace(tmp, self.events)
        finally:
            self.release_lock(fd)

        # (ii) after release: hook append lands in the NEW file.
        self.failed_call(tool_call_id="race-2", error_message="second attempt")
        evs = self.lines()
        self.assertEqual([e["referenz"] for e in evs], ["kept-1", "sess-1#1", "race-2"])
        self.assertEqual(evs[1]["quelle"], "hook_dropped")
        self.assertEqual(evs[1]["meta"], {"dropped_min": 1})
        self.assertEqual(evs[2]["text"], "second attempt")
        self.assertNotIn("old-1", self.events.read_text(encoding="utf-8"))
        self.assertEqual(self.mod._drop_zaehler_lesen(self.counter), 0)

    # --- Drop-Zähler: n drops -> exactly one special record ----------------
    def test_drop_counter_produces_exactly_one_special_event_and_resets(self):
        fd = self.hold_lock()
        try:
            for i in range(3):
                self.failed_call(tool_call_id=f"d-{i}", error_message="dropped")
        finally:
            self.release_lock(fd)
        self.assertEqual(self.events.exists(), False)  # nothing written while locked
        self.assertEqual(self.mod._drop_zaehler_lesen(self.counter), 3)

        self.failed_call(tool_call_id="ok-1", error_message="after release")
        evs = self.lines()
        self.assertEqual(len(evs), 2)
        special, normal = evs
        self.assert_schema(special)
        self.assertEqual(special["quelle"], "hook_dropped")
        self.assertEqual(special["objekt"], "")
        self.assertEqual(special["klassen_hinweis"], "")
        self.assertEqual(special["text"], "")
        self.assertEqual(special["meta"], {"dropped_min": 3})
        self.assertEqual(special["referenz"], "sess-1#1")
        self.assertEqual(normal["quelle"], "hook_tool")
        self.assertEqual(normal["referenz"], "ok-1")
        self.assertEqual(self.mod._drop_zaehler_lesen(self.counter), 0)

        # the next event must not emit a second hook_dropped record
        self.failed_call(tool_call_id="ok-2", error_message="later")
        evs = self.lines()
        self.assertEqual([e["quelle"] for e in evs], ["hook_dropped", "hook_tool", "hook_tool"])

    def test_counter_persists_seit_and_is_read_tolerantly(self):
        self.counter.write_text('{"n": 2, "seit": "2026-12-26T09:00:00+01:00"}\n', encoding="utf-8")
        self.assertEqual(self.mod._drop_zaehler_lesen(self.counter), 2)
        self.failed_call(tool_call_id="ok-3", error_message="x")
        evs = self.lines()
        self.assertEqual(evs[0]["meta"], {"dropped_min": 2})
        # broken counter file reads as 0, never raises
        self.counter.write_text("not json", encoding="utf-8")
        self.assertEqual(self.mod._drop_zaehler_lesen(self.counter), 0)

    # --- fail-open ---------------------------------------------------------
    def test_fail_open_on_write_error(self):
        def boom(path, events):
            raise OSError("disk full")
        self.mod._append = boom
        self.assertIsNone(self.failed_call(error_message="x"))
        self.assertEqual(self.mod._drop_zaehler_lesen(self.counter), 1)

    def test_fail_open_on_broken_builder(self):
        def boom():
            raise RuntimeError("clock broken")
        self.mod._jetzt = boom
        self.assertIsNone(self.failed_call(error_message="x"))
        self.assertIsNone(self.mod._on_kanban_worker_exited(task_id="t"))
        self.assertIsNone(self.mod._on_kanban_worker_stale_claim(task_id="t"))

    def test_fail_open_when_lock_raises(self):
        class BoomLock:
            def __init__(self, pfad):
                pass

            def __enter__(self):
                raise RuntimeError("locks gone")

            def __exit__(self, *exc):
                return False
        self.mod._HookLock = BoomLock
        self.assertIsNone(self.failed_call(error_message="x"))
        self.assertEqual(self.mod._drop_zaehler_lesen(self.counter), 1)

    # --- statische Sicherung: Hook-Pfad nutzt den Lock ---------------------
    def test_static_hook_path_uses_single_lock_call(self):
        import ast
        src = INIT_PY.read_text(encoding="utf-8")
        tree = ast.parse(src)
        locking_calls = [n for n in ast.walk(tree)
                         if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                         and n.func.attr == "locking"
                         and getattr(n.func.value, "id", "") == "msvcrt"]
        self.assertEqual(len(locking_calls), 2)  # lock + unlock only
        self.assertIn("msvcrt.LK_NBLCK", src)
        self.assertIn("msvcrt.LK_UNLCK", src)
        self.assertNotIn("time.sleep", src)          # hook: no retry, no sleep
        self.assertNotIn("Connection(", src)
        self.assertNotIn("LK_LOCK", src)
        self.assertIn("O_APPEND", src)
        self.assertIn("O_BINARY", src)
        self.assertIn('events_pfad.name + ".lock"', src)  # same lock name as collect

    def test_static_single_lock_call_lives_in_hooklock_enter(self):
        import ast
        tree = ast.parse(INIT_PY.read_text(encoding="utf-8"))
        cls = next(n for n in tree.body
                   if isinstance(n, ast.ClassDef) and n.name == "_HookLock")
        methods = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}

        def locking_calls(fn):
            return [n for n in ast.walk(fn)
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr == "locking"
                    and getattr(n.func.value, "id", "") == "msvcrt"]

        enter_calls = locking_calls(methods["__enter__"])
        exit_calls = locking_calls(methods["__exit__"])
        self.assertEqual(len(enter_calls), 1)  # exactly one lock attempt
        self.assertEqual(len(exit_calls), 1)   # unlock only
        self.assertEqual(getattr(enter_calls[0].args[1], "attr", ""), "LK_NBLCK")
        self.assertEqual(getattr(exit_calls[0].args[1], "attr", ""), "LK_UNLCK")
        # no loop around the lock call: one attempt, no retry
        loops = [n for n in ast.walk(methods["__enter__"])
                 if isinstance(n, (ast.For, ast.While))]
        self.assertEqual(loops, [])
        # and no msvcrt.locking call anywhere else in the module
        total = [n for n in ast.walk(tree)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr == "locking"
                 and getattr(n.func.value, "id", "") == "msvcrt"]
        self.assertEqual(len(total), 2)

    def test_static_every_append_goes_through_hook_lock(self):
        import ast
        tree = ast.parse(INIT_PY.read_text(encoding="utf-8"))
        fn = next(n for n in tree.body
                  if isinstance(n, ast.FunctionDef) and n.name == "_hook_append")
        lock_ranges = []
        for node in ast.walk(fn):
            if isinstance(node, ast.With):
                ctx = node.items[0].context_expr
                if isinstance(ctx, ast.Call) and getattr(ctx.func, "id", "") == "_HookLock":
                    lock_ranges.append((node.lineno, node.end_lineno))
        self.assertTrue(lock_ranges, "_hook_append must hold _HookLock")
        append_calls = [n for n in ast.walk(fn)
                        if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_append"]
        self.assertGreaterEqual(len(append_calls), 2)
        for call in append_calls:
            self.assertTrue(any(lo <= call.lineno <= hi for lo, hi in lock_ranges),
                            f"_append at line {call.lineno} is outside the lock")

    def test_static_plugin_hooks_never_read_args_or_result(self):
        src = INIT_PY.read_text(encoding="utf-8")
        self.assertNotIn('kwargs.get("args")', src)
        self.assertNotIn('kwargs.get("result")', src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
