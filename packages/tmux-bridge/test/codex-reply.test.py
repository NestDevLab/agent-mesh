#!/usr/bin/env python3
"""A collected Codex reply belongs to the thread and turn of its own send."""

import contextlib
import fcntl
import importlib.util
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

GUARD = Path(os.environ.get("MESH_TEST_BIN") or Path(__file__).resolve().parents[1] / "bin") / "codex-thread-guard.py"
PROMPT = "Do the work\n- and report"
PANE_PID = 100
PANE = ["--pane-pid", str(PANE_PID), "--socket", "unused", "--target", "unused"]
OWN = "01900000-0000-7000-8000-00000000000a"
OTHER = "01900000-0000-7000-9000-00000000000b"
SKILL = Path(__file__).resolve().parents[3] / "skills/agent-tmux/SKILL.md"
TURNS = {}


def turn_id(name, age_ms=0):
    """A UUIDv7 turn id, stable per name within a test."""
    if name not in TURNS:
        digits = f"{time.time_ns() // 1_000_000 - age_ms:012x}7{len(TURNS):019x}"
        TURNS[name] = "-".join([digits[:8], digits[8:12], digits[12:16], digits[16:20], digits[20:]])
    return TURNS[name]


def title(thread):
    """The pane title as Codex shortens it."""
    return thread[:29] + "..."


def line(payload, age_ms=0):
    stamp = datetime.fromtimestamp(time.time() - age_ms / 1000, timezone.utc).isoformat().replace("+00:00", "Z")
    payload["turn_id"] = turn_id(payload["turn_id"], age_ms)
    return json.dumps({"timestamp": stamp, "type": "event_msg", "payload": payload}) + "\n"


def user(turn, prompt=PROMPT, age_ms=0):
    return line({"type": "item_completed", "turn_id": turn,
                 "item": {"type": "UserMessage", "content": [{"type": "text", "text": prompt}]}}, age_ms)


def done(turn, text):
    return line({"type": "task_complete", "turn_id": turn, "last_agent_message": text})


def aborted(turn):
    return line({"type": "turn_aborted", "turn_id": turn})


class CodexReply(unittest.TestCase):
    def setUp(self):
        TURNS.clear()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home, self.proc = self.root / "codex", self.root / "proc"
        (self.home / "sessions").mkdir(parents=True)
        (self.home / "thread-writer-locks").mkdir()
        (self.proc / str(PANE_PID) / "fd").mkdir(parents=True)
        (self.proc / str(PANE_PID) / "status").write_text("PPid:\t1\n")
        with sqlite3.connect(self.home / "state_5.sqlite") as db:
            db.execute("CREATE TABLE threads (id TEXT, cwd TEXT)")
            db.execute("CREATE TABLE thread_spawn_edges (child_thread_id TEXT)")

        self.show("")
        tmux = self.root / "bin/tmux"
        tmux.parent.mkdir()
        tmux.write_text(f"#!/bin/sh\ncat '{self.root}/pane'\n")
        tmux.chmod(0o755)
        self.env = {**os.environ, "CODEX_HOME": str(self.home), "AGENT_WRITER_PROC_ROOT": str(self.proc),
                    "PATH": f"{tmux.parent}:{os.environ['PATH']}"}
        self.env.pop("CODEX_STATE_DB", None)

    def show(self, text, pid=PANE_PID):
        (self.root / "pane").write_text(f"{pid} {text}\n")

    def hold(self, thread, child=False):
        lock = self.home / "thread-writer-locks" / f"{thread}.lock"
        lock.touch()
        fds = self.proc / str(PANE_PID) / "fd"
        (fds / str(len(list(fds.iterdir())))).symlink_to(lock)
        if child:
            with sqlite3.connect(self.home / "state_5.sqlite") as db:
                db.execute("INSERT INTO thread_spawn_edges VALUES (?)", (thread,))

    def release(self):
        for fd in (self.proc / str(PANE_PID) / "fd").iterdir():
            fd.unlink()

    def clear(self):
        for path in (self.home / "sessions").iterdir():
            path.unlink()

    def write(self, thread, *records, part=1):
        with (self.home / "sessions" / f"rollout-2030-01-0{part}-{thread}.jsonl").open("a") as out:
            out.write("".join(records))

    def run_guard(self, *args, stdin=""):
        return subprocess.run([sys.executable, str(GUARD), *args, *PANE],
                              input=stdin, env=self.env, capture_output=True, text=True)

    def remote(self):
        shell = self.proc / str(PANE_PID)
        (shell / "cmdline").write_bytes(b"bash\0")
        (shell / "environ").write_bytes(b"HOME=/different\0")
        child = self.proc / str(PANE_PID + 1)
        child.mkdir()
        (child / "status").write_text(f"PPid:\t{PANE_PID}\n")
        (child / "cmdline").write_bytes(b"/bin/codex\0--remote\0unix://test\0")
        (child / "environ").write_bytes(os.fsencode(f"CODEX_HOME={self.home}\0"))
        return child

    def test_remote_send_identity(self):
        events = self.root / "launches"
        child = self.remote()
        start = dict(event="launch.started", agent="codex", tmuxTarget="unused", launchId="new",
                     launchedAtMs=1, cwd=str(self.root))
        resolution = dict(start, event="launch.thread_resolved", threadId=OWN)

        def check(lines, expected, message="", *args):
            events.write_text(lines)
            result = self.run_guard("send-check", "--launches", str(events), *args)
            self.assertEqual(result.returncode, expected, result.stderr)
            self.assertIn(message, result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            return result.stdout.strip()

        self.show(title(OWN))
        records = json.dumps(start) + "\n" + json.dumps(resolution)
        check(records, 0)
        check("{\nnull\n" + records, 0)
        check(records + "\n{", 7, f"{events}:3; repair")
        check(records + "\n" + json.dumps(dict(start, launchedAtMs=None)), 7, f"{events}:3")
        check(records + "\n{\n" + json.dumps(dict(start, tmuxTarget="another")), 7, f"{events}:3")
        check(records + "\n{\n" + json.dumps(dict(start, launchId="again", threadId=OWN)), 0)
        (child / "environ").write_bytes(b"CODEX_HOME=/different\0")
        check(records, 7, "CODEX_HOME")
        (child / "cmdline").write_bytes(b"codex\0app-server\0")
        check(records, 7, "CODEX_HOME")
        (child / "cmdline").write_bytes(b"codex\0--\0--remote\0")
        self.show("Loading")
        check(records, 0, "no writer lock")
        self.show(OTHER)
        wrappers = (b"codex-0.180.0\0--remote\0", b"node\0/bin/codex.js\0--remote\0",
                    b"node\0--flag\0/bin/codex\0--remote\0")
        for command in wrappers:
            (child / "cmdline").write_bytes(command)
            check(records, 7, "CODEX_HOME")
        (child / "environ").write_bytes(os.fsencode(f"CODEX_HOME={self.home}\0"))
        for command in (*wrappers, b"wrapper\0"):
            (child / "cmdline").write_bytes(command)
            check(records, 4, "another Codex thread")
        self.show(OWN)
        self.assertEqual(check(records, 0, "", "--expected-thread", OWN, "--recheck"), OWN)
        self.show("Loading")
        check(records, 7, "disappeared", "--expected-thread", OWN, "--recheck")
        self.show(OTHER)
        check(records, 4, "", "--expected-thread", OWN, "--recheck")
        self.show(OWN)
        (child / "cmdline").write_bytes(b"codex\0--remote=unix://test\0")
        (child / "environ").write_bytes(os.fsencode(f"CODEX_HOME={self.home}\0"))
        check(json.dumps(dict(start, threadId=OWN.replace("-7000-", "-4000-"))), 7, "relaunch")
        self.show(OTHER)
        check(records, 4, "another Codex thread")
        self.show(OWN, PANE_PID + 1)
        check(records, 7, "pane process")
        self.show(OWN)
        check(records, 7, "changed", "--expected-thread", OTHER)
        check(records + "\n" + json.dumps(dict(resolution, threadId=OTHER)), 7, "conflicting")
        check(records + "\nnull", 7, "incomplete")
        check(records + "\n{", 7, "corrupt")
        check(json.dumps(dict(start, launchedAtMs=None, threadId=OWN)), 7, "launch time")
        check(json.dumps(dict(start, tmuxTarget="another")), 0, "no launch record")
        created = int(OWN[:8] + OWN[9:13], 16)
        fresh = json.dumps(dict(start, launchedAtMs=created))
        self.show(title(OWN))
        with sqlite3.connect(self.home / "state_5.sqlite") as db:
            db.execute("ALTER TABLE threads ADD COLUMN created_at INTEGER")
            db.execute("ALTER TABLE threads ADD COLUMN created_at_ms INTEGER")
        pinned = check(fresh, 0)
        self.assertEqual(pinned, OWN[:29])
        self.assertEqual(check(json.dumps(dict(start, launchedAtMs=created + 600)), 0), pinned)
        for offset in (1001, -60_001):
            check(json.dumps(dict(start, launchedAtMs=created + offset)), 7, "created outside the launch window; relaunch")
        check(fresh + "\n" + json.dumps(dict(resolution, tmuxTarget="another", launchId="old")), 4)
        self.assertEqual(check(records, 0, "", "--expected-thread", pinned), OWN)
        self.show(OTHER)
        check(fresh, 4, "", "--expected-thread", pinned, "--recheck")
        with sqlite3.connect(self.home / "state_5.sqlite") as db:
            db.execute("INSERT INTO threads VALUES (?, ?, 1, ?)", (OWN, str(self.root), created))
        # A different row cannot identify a new thread that has no row yet.
        self.assertEqual(check(fresh, 0), OTHER)
        self.show(title(OWN))
        self.assertEqual(check(fresh, 0), OWN)
        with sqlite3.connect(self.home / "state_5.sqlite") as db:
            db.execute("INSERT INTO threads VALUES (?, ?, 1, ?)", (OTHER, str(self.root), created))
        self.assertEqual(check(fresh, 0), OWN)
        with sqlite3.connect(self.home / "state_5.sqlite") as db:
            db.execute("INSERT INTO threads VALUES (?, ?, 1, ?)", (OWN[:-1] + "c", str(self.root), created))
        check(fresh, 7, "unique")
        self.env["CODEX_STATE_DB"] = str(self.root / "missing.sqlite")
        self.assertEqual(check(fresh, 0, "", "--expected-thread", OWN, "--recheck"), OWN)
        self.assertEqual(check(fresh, 0, "database"), pinned)
        check(fresh + "\n" + json.dumps(resolution), 0, "", "--expected-thread", OWN)
        self.show(OWN[:-1] + "c")
        check(fresh, 4, "another Codex thread", "--expected-thread", OWN, "--recheck")

    def test_unrelated_launch_during_title_lookup(self):
        self.remote()
        self.show(OWN)
        events = self.root / "launches"
        start = dict(event="launch.started", agent="codex", tmuxTarget="unused", launchId="new",
                     launchedAtMs=int(OWN[:8] + OWN[9:13], 16), cwd=str(self.root))
        events.write_text(json.dumps(start) + "\n")
        other = dict(start, tmuxTarget="another", launchId="other")
        (self.root / "bin/tmux").write_text("""#!/bin/sh
echo "$OTHER_START" >> "$EVENTS"
cat "$PANE_FILE"
""")
        self.env.update(EVENTS=str(events), OTHER_START=json.dumps(other), PANE_FILE=str(self.root / "pane"))
        result = self.run_guard("send-check", "--launches", str(events))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), OWN)
        rows = [json.loads(line) for line in events.read_text().splitlines()]
        self.assertEqual([row["launchId"] for row in rows], ["new", "other", "new"])

    def test_same_directory_launches_in_both_orders(self):
        self.remote()
        events = self.root / "events.jsonl"
        created = int(OWN[:8] + OWN[9:13], 16)
        threads = {"a": OWN, "b": "01900000-0001-7000-9000-00000000000b"}
        db_path = self.home / "state_5.sqlite"
        with sqlite3.connect(db_path) as db:
            db.execute("ALTER TABLE threads ADD COLUMN created_at INTEGER")
            db.execute("ALTER TABLE threads ADD COLUMN created_at_ms INTEGER")
        starts = [dict(event="launch.started", agent="codex", tmuxTarget=name, launchId=name,
                       launchedAtMs=created + index, cwd=str(self.root)) for index, name in enumerate(threads)]

        def send(name, shown, expected=0):
            self.show(title(shown))
            result = subprocess.run([sys.executable, str(GUARD), "send-check", "--launches", str(events),
                                     *PANE[:-1], name], env=self.env, capture_output=True, text=True)
            self.assertEqual(result.returncode, expected, result.stderr)
            return result.stdout.strip()

        for order in ("ab", "ba"):
            with self.subTest(order=order), sqlite3.connect(db_path) as db:
                db.execute("DELETE FROM threads")
                db.commit()
                ambiguous = dict(starts[0], event="launch.thread_ambiguous", candidateCount=2)
                events.write_text("".join(json.dumps(row) + "\n" for row in [*starts, ambiguous]))
                for name in order:
                    thread = threads[name]
                    self.assertEqual(send(name, thread), thread[:29])
                    db.execute("INSERT INTO threads VALUES (?, ?, 1, ?)",
                               (thread, str(self.root), created + (name == "b")))
                    db.commit()
                for name in order:
                    self.assertEqual(send(name, threads[name]), threads[name])
                    self.assertEqual(send(name, threads[name]), threads[name])
                rows = [json.loads(line) for line in events.read_text().splitlines()]
                self.assertEqual([row["launchId"] for row in rows if row.get("verifiedPrefix")], list(order))
                self.assertEqual([row["threadId"] for row in rows if row["event"] == "launch.thread_resolved"],
                                 [threads[name] for name in order])
                send("a", "01900000-0002-7000-8000-000000000003", 4)
                send("b", OWN, 4)
                # Re-enter with both rows already present and no earlier pin.
                events.write_text("".join(json.dumps(row) + "\n" for row in [*starts, ambiguous]))
                for name in order:
                    self.assertEqual(send(name, threads[name]), threads[name])

    def test_unpersisted_first_send_pins_title(self):
        self.remote()
        events = self.root / "launches"
        created = int(OWN[:8] + OWN[9:13], 16)
        start = dict(event="launch.started", agent="codex", tmuxTarget="unused", launchId="new",
                     launchedAtMs=created, cwd=str(self.root))
        events.write_text(json.dumps(start) + "\n")
        self.show(title(OWN))
        args = ("send-check", "--launches", str(events))
        self.assertEqual(self.run_guard(*args).stdout.strip(), OWN[:29])
        self.assertEqual(self.run_guard(*args).stdout.strip(), OWN[:29])
        self.assertEqual(len(events.read_text().splitlines()), 2)
        self.show("01900000-0001-7000-8000-00000000000b")
        self.assertEqual(self.run_guard(*args).returncode, 4)
        self.show(OWN)
        self.assertEqual(self.run_guard(*args).stdout.strip(), OWN)
        self.show(title(OWN))
        self.assertEqual(self.run_guard(*args).stdout.strip(), OWN)
        self.assertEqual(len(events.read_text().splitlines()), 3)
        self.show(OWN[:-1] + "c")
        self.assertEqual(self.run_guard(*args).returncode, 4)

    def test_submit_only_records_before_paste_and_checks_approval_after_title(self):
        self.remote()
        events = self.root / "launches"
        start = dict(event="launch.started", agent="codex", tmuxTarget="unused", launchId="new",
                     launchedAtMs=int(OWN[:8] + OWN[9:13], 16), cwd=str(self.root))
        events.write_text(json.dumps(start) + "\n")
        config = self.root / "agents"
        config.mkdir()
        (config / "codex.conf").write_text("""
AGENT_SUBMIT_KEY=Enter
AGENT_ALIVE_PATTERN=Ready
AGENT_APPROVAL_PATTERN=Approval
AGENT_WORKING_PATTERN=Working
AGENT_NONEMPTY_COMPOSER_PATTERN=Draft
""")
        self.env.update(HOME=str(self.root), XDG_RUNTIME_DIR=str(self.root), XDG_STATE_HOME=str(self.root),
                        MESH_COMMS_STATE=str(self.root / "comms"), AGENT_MESH_AGENTS_DIR=str(config),
                        MESH_LAUNCH_RECORD_FILE=str(events))
        (self.root / "bin/tmux").write_text(r"""#!/bin/bash
case "$3" in
    capture-pane)
        if [[ -e "$HOME/submitted" ]]; then echo Working; else echo Ready; fi
        if [[ -e "$HOME/dialog" ]]; then echo Approval; fi
        if [[ -e "$HOME/state" ]]; then cat "$HOME/state"; fi ;;
    display-message)
        if [[ "$*" == *pane_title* ]]; then
            if [[ -e "$HOME/pasted" && -e "$HOME/block" ]]; then touch "$HOME/dialog"; fi
            cat "$HOME/pane"
        else echo 100; fi ;;
    paste-buffer) cp "$MESH_LAUNCH_RECORD_FILE" "$HOME/pasted" ;;
    send-keys) [[ "$*" != *Enter* ]] || touch "$HOME/submitted" ;;
esac
exit 0
""")
        self.show(OWN)

        def submit(prompt, agent="codex", timeout=15):
            return subprocess.run([str(GUARD.parent / "agent-send.sh"), "--agent", agent, "--submit-only",
                                   "unused", prompt], env=self.env, capture_output=True, text=True, timeout=timeout)

        # The global delivery gate must release even while the log stays locked.
        (config / "claude.conf").write_bytes((config / "codex.conf").read_bytes())
        with events.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            refused = submit("busy log", timeout=5)
            self.assertEqual(refused.returncode, 6, refused.stderr)
            self.assertIn("UNVERIFIED_CONVERSATION", refused.stderr)
            self.assertIn("codex queue", refused.stderr)
            self.assertIn("retry", refused.stderr)
            self.assertFalse((self.root / "pasted").exists())
            accepted = submit("other runtime", "claude", timeout=5)
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
        (self.root / "submitted").unlink()
        (self.root / "pasted").unlink()

        for pane, reason in (("Working", "BUSY"), ("Draft", "COMPOSER_OCCUPIED")):
            (self.root / "state").write_text(pane + "\n")
            refused = submit("busy log")
            self.assertEqual(refused.returncode, 6, refused.stderr)
            self.assertIn(reason, refused.stderr)
            self.assertFalse((self.root / "pasted").exists())
        (self.root / "state").unlink()
        retried = submit("busy log")
        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        self.assertTrue((self.root / "submitted").exists())
        (self.root / "submitted").unlink()
        (self.root / "pasted").unlink()
        duplicate = submit("busy log")
        self.assertEqual(duplicate.returncode, 4)
        self.assertEqual(json.loads(duplicate.stdout)["status"], "delivered")
        self.assertFalse((self.root / "pasted").exists())

        (self.root / "block").touch()
        result = submit("test prompt")
        self.assertEqual(result.returncode, 6, result.stderr)
        self.assertIn("APPROVAL", result.stderr)
        self.assertNotIn("codex queue", result.stderr)
        self.assertFalse((self.root / "submitted").exists())
        pasted = (self.root / "pasted").read_text()
        self.assertEqual(json.loads(pasted.splitlines()[1])["threadId"], OWN)
        self.assertEqual(events.read_text(), pasted)
        (self.root / "block").unlink()
        (self.root / "dialog").unlink()
        (self.root / "pasted").unlink()
        uncertain = submit("test prompt")
        self.assertEqual(uncertain.returncode, 78, uncertain.stderr)
        self.assertIn("unknown", uncertain.stderr)
        self.assertFalse((self.root / "pasted").exists())
        result = submit("approved test")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / "submitted").exists())
        (self.root / "submitted").unlink()
        self.show("01900000-0001-7000-8000-00000000000b")
        result = submit("after /new")
        self.assertEqual(result.returncode, 6, result.stderr)
        self.assertIn("WRONG_CONVERSATION", result.stderr)
        self.assertIn("codex queue", result.stderr)
        self.assertFalse((self.root / "submitted").exists())
        self.assertEqual(events.read_text(), pasted)

    def test_send_guard_crash_refuses_without_traceback(self):
        spec = importlib.util.spec_from_file_location("codex_thread_guard", GUARD)
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        error = io.StringIO()
        with mock.patch.object(guard, "check_launch", side_effect=RuntimeError("unexpected")), \
                mock.patch.object(sys, "argv", ["guard", "send-check", "--launches", "unused", *PANE]), \
                contextlib.redirect_stderr(error):
            self.assertEqual(guard.main(), 7)
        self.assertIn("guard failed", error.getvalue())
        self.assertNotIn("Traceback", error.getvalue())

    def cursor(self):
        result = self.run_guard("reply-cursor")
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def assert_no_cursor(self):
        result = self.run_guard("reply-cursor")
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)

    def assert_reply(self, cursor, expected, sent=""):
        result = self.run_guard("reply", "--cursor", cursor, "--sent-title", sent, stdin=PROMPT + "\n")
        self.assertEqual((result.returncode, result.stdout), (0, expected + "\n") if expected else (1, ""), result.stderr)

    def test_reply_of_the_sent_turn(self):
        self.hold("parent")
        cursor = self.cursor()
        self.write("parent", user("1"), done("1", "ANSWER\n\n    indented"), user("2", "Other"), done("2", "LATER"))
        self.assert_reply(cursor, "ANSWER\n\n    indented")

    def test_subagent_never_answers_for_its_parent(self):
        self.hold("parent")
        self.hold("child", child=True)
        cursor = self.cursor()
        self.write("child", user("c"), done("c", "CHILD ANSWER"))
        self.write("parent", user("1"), aborted("1"))
        self.assert_reply(cursor, None)

    def test_several_conversations_are_ambiguous(self):
        self.hold("one")
        self.hold("two")
        self.assert_no_cursor()

    def test_previous_identical_prompt_is_never_the_answer(self):
        for name, records in {
            "nothing recorded": lambda: [],
            "current message cut short": lambda: [user("2")[:-20]],
            "current turn aborted": lambda: [user("2"), aborted("2")],
            "completion cut short": lambda: [user("2"), done("2", "NEW")[:-20]],
            "completion without newline": lambda: [user("2"), done("2", "NEW")[:-1]],
            "unreadable record": lambda: ["{broken\n", user("2"), done("2", "NEW")],
            "prompt received twice": lambda: [user("2"), done("2", "NEW"), user("3"), aborted("3")],
        }.items():
            for part in (1, 2):
                with self.subTest(name, rollout=part):
                    thread = f"{name.replace(' ', '-')}-{part}"
                    TURNS.clear()
                    self.release()
                    self.hold(thread)
                    self.write(thread, user("1"), done("1", "OLD"))
                    cursor = self.cursor()
                    self.write(thread, *records(), part=part)
                    self.assert_reply(cursor, None)

    def test_turn_split_across_rollouts(self):
        self.hold("parent")
        self.write("parent", user("1"), done("1", "OLD"))
        cursor = self.cursor()
        self.write("parent", user("2"))
        self.write("parent", done("2", "NEW"), part=2)
        self.assert_reply(cursor, "NEW")

    def test_shrunken_rollout_is_not_proof(self):
        self.hold("parent")
        self.write("parent", user("0", "x" * 2000), done("0", "OLD"))
        cursor = self.cursor()
        next((self.home / "sessions").iterdir()).write_text(user("1") + done("1", "REWRITTEN"))
        self.assert_reply(cursor, None)

    def test_old_turn_written_after_the_send(self):
        for part in (1, 2):
            with self.subTest(rollout=part):
                TURNS.clear()
                self.release()
                self.hold(f"late-{part}")
                self.write(f"late-{part}", user("0", "Earlier"), done("0", "EARLIER"))
                cursor = self.cursor()
                self.write(f"late-{part}", user("old", age_ms=5000), done("old", "OLD"), part=part)
                self.assert_reply(cursor, None)
                self.write(f"late-{part}", user("new"), done("new", "NEW"), part=part)
                self.assert_reply(cursor, "NEW")

    def test_old_turn_replayed_with_a_new_record_time(self):
        self.hold("parent")
        turn_id("old", age_ms=5000)
        cursor = self.cursor()
        self.write("parent", user("old"), done("old", "OLD"), part=2)
        self.assert_reply(cursor, None)

    def test_title_alone_proves_nothing(self):
        """An app-server pane: even a title naming a real thread may be stale or foreign."""
        self.write(OTHER, user("0"), done("0", "OLD"))
        for shown in ("", "host name", title(OWN), title(OTHER), OTHER):
            with self.subTest(shown):
                self.show(shown)
                self.assert_no_cursor()

    def test_title_after_new_does_not_choose_a_lock(self):
        self.hold(OWN)
        self.hold(OTHER)
        self.show(title(OTHER))
        self.assert_no_cursor()

    def test_title_of_another_thread_rejects_the_lock(self):
        for name, before, sent, after in (
            ("stale before the send", OTHER, OWN, OWN),
            ("changed at the submit", OWN, OTHER, OWN),
            ("changed during the turn", OWN, OWN, OTHER),
            ("first shown at the submit", "", OTHER, OTHER),
        ):
            for shape in (title, str):
                with self.subTest(name, shape=shape.__name__):
                    TURNS.clear()
                    self.clear()
                    self.release()
                    self.hold(OWN)
                    self.show(before and shape(before))
                    if before == OTHER:
                        self.assert_no_cursor()
                        continue
                    cursor = self.cursor()
                    self.write(OWN, user("1"), done("1", "BACKGROUND"))
                    self.show(after and shape(after))
                    self.assert_reply(cursor, None, shape(sent))

    def test_lock_answers_with_its_own_title_or_none(self):
        for shown in ("", "host name", title(OWN), OWN):
            with self.subTest(shown):
                TURNS.clear()
                self.clear()
                self.release()
                self.hold(OWN)
                self.show(shown)
                cursor = self.cursor()
                self.write(OWN, user("1"), done("1", "ANSWER"))
                self.write(OTHER, user("2"), done("2", "COPY"))
                self.assert_reply(cursor, "ANSWER", shown)

    def test_change_while_the_rollout_is_read(self):
        spec = importlib.util.spec_from_file_location("codex_thread_guard", GUARD)
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        read = guard.recorded_reply

        def other_lock():
            self.release()
            self.hold(OTHER)

        for name, change, expected in (
            ("nothing", lambda: None, (0, "ANSWER\n")),
            ("lock", other_lock, (1, "")),
            ("title", lambda: self.show(title(OTHER)), (1, "")),
            ("pane process", lambda: self.show(title(OWN), pid=PANE_PID + 1), (1, "")),
        ):
            with self.subTest(name):
                TURNS.clear()
                self.clear()
                self.release()
                self.hold(OWN)
                self.show(title(OWN))
                cursor = self.cursor()
                self.write(OWN, user("1"), done("1", "ANSWER"))

                def read_then_change(*args):
                    text = read(*args)
                    change()
                    return text

                out = io.StringIO()
                with mock.patch.object(sys, "path", [str(GUARD.parent), *sys.path]), \
                        mock.patch.dict(os.environ, self.env, clear=True), \
                        mock.patch.object(guard, "recorded_reply", read_then_change), \
                        mock.patch.object(sys, "argv", ["guard", "reply", "--cursor", cursor, *PANE]), \
                        mock.patch.object(sys, "stdin", io.StringIO(PROMPT)), contextlib.redirect_stdout(out):
                    status = guard.main()
                self.assertEqual((status, out.getvalue()), expected)

    def test_prompt_with_other_spacing_is_another_prompt(self):
        self.hold(OWN)
        cursor = self.cursor()
        self.write(OWN, user("1", " ".join(PROMPT.split())), done("1", "X"))
        self.assert_reply(cursor, None)

    def test_pane_that_changed_thread_proves_nothing(self):
        for name, after in {"new thread": ["new"], "both held": ["old", "new"], "lock gone": []}.items():
            with self.subTest(name):
                TURNS.clear()
                self.release()
                self.hold("old")
                cursor = self.cursor()
                self.release()
                for thread in after:
                    self.hold(thread)
                self.write("old", user(name), done(name, "OTHER THREAD"))
                self.assert_reply(cursor, None)
                self.clear()

    def test_documented_recovery_reads_several_rollouts(self):
        command = re.search(r"^grep -h .*?last_agent_message$", SKILL.read_text(), re.S | re.M).group()
        for day, text in (("01", "OLD"), ("02", "LAST")):
            folder = self.home / "sessions/2030/01" / day
            folder.mkdir(parents=True)
            (folder / f"rollout-2030-01-{day}-thread.jsonl").write_text(user(day) + done(day, text))
        result = subprocess.run(["bash", "-c", command], capture_output=True, text=True,
                                env={**os.environ, "CODEX_HOME": str(self.home), "THREAD_ID": "thread"})
        self.assertEqual((result.returncode, result.stdout), (0, "LAST\n"), result.stderr)


if __name__ == "__main__":
    unittest.main()
