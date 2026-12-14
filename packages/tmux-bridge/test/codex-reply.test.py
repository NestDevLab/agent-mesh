#!/usr/bin/env python3
"""A collected Codex reply belongs to the thread and turn of its own send."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

GUARD = Path(os.environ.get("MESH_TEST_BIN") or Path(__file__).resolve().parents[1] / "bin") / "codex-thread-guard.py"
PROMPT = "Do the work\n- and report"
PANE_PID = 100


def line(payload, kind="event_msg"):
    stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return json.dumps({"timestamp": stamp, "type": kind, "payload": payload}) + "\n"


def user(turn, prompt=PROMPT):
    return line({"type": "item_completed", "turn_id": turn,
                 "item": {"type": "UserMessage", "content": [{"type": "text", "text": prompt}]}})


def done(turn, text):
    return line({"type": "task_complete", "turn_id": turn, "last_agent_message": text})


def aborted(turn):
    return line({"type": "turn_aborted", "turn_id": turn})


class CodexReply(unittest.TestCase):
    def setUp(self):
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
        self.launches = self.root / "launches.jsonl"
        self.launches.write_text("")

    def hold(self, thread, child=False):
        lock = self.home / "thread-writer-locks" / f"{thread}.lock"
        lock.touch()
        fds = self.proc / str(PANE_PID) / "fd"
        (fds / str(len(list(fds.iterdir())))).symlink_to(lock)
        if child:
            with sqlite3.connect(self.home / "state_5.sqlite") as db:
                db.execute("INSERT INTO thread_spawn_edges VALUES (?)", (thread,))

    def launch(self, thread=None):
        events = [{"agent": "codex", "event": "launch.started", "launchId": "a", "tmuxTarget": "t"}]
        if thread:
            events.append({"agent": "codex", "event": "launch.thread_resolved", "launchId": "a",
                           "tmuxTarget": "t", "threadId": thread})
        self.launches.write_text("".join(json.dumps(event) + "\n" for event in events))

    def write(self, thread, *records, part=1):
        with (self.home / "sessions" / f"rollout-2030-01-0{part}-{thread}.jsonl").open("a") as out:
            out.write("".join(records))

    def run_guard(self, *args, stdin=""):
        env = {**os.environ, "CODEX_HOME": str(self.home), "AGENT_WRITER_PROC_ROOT": str(self.proc)}
        env.pop("CODEX_STATE_DB", None)
        return subprocess.run([sys.executable, str(GUARD), *args, "--target", "t", "--launches", str(self.launches)],
                              input=stdin, env=env, capture_output=True, text=True)

    def cursor(self):
        result = self.run_guard("reply-cursor", "--pane-pid", str(PANE_PID))
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def assert_reply(self, cursor, expected):
        result = self.run_guard("reply", "--cursor", cursor, stdin=PROMPT + "\n")
        self.assertEqual((result.returncode, result.stdout), (0, expected + "\n") if expected else (1, ""), result.stderr)

    def test_reply_of_the_sent_turn(self):
        self.hold("parent")
        cursor = self.cursor()
        self.write("parent", user("1"), done("1", "ANSWER\n\n    indented"), user("2", "Other"), done("2", "LATER"))
        self.assert_reply(cursor, "ANSWER\n\n    indented")

    def test_subagent_never_answers_for_its_parent(self):
        self.hold("parent")
        self.hold("child", child=True)
        self.launch("parent")
        cursor = self.cursor()
        self.write("child", user("c"), done("c", "CHILD ANSWER"))
        self.write("parent", user("1"), aborted("1"))
        self.assert_reply(cursor, None)

    def test_several_conversations_are_ambiguous(self):
        self.hold("one")
        self.hold("two")
        self.launch("one")
        self.assertEqual(self.run_guard("reply-cursor", "--pane-pid", str(PANE_PID)).returncode, 1)

    def test_previous_identical_prompt_is_never_the_answer(self):
        for name, records in {
            "nothing recorded": [],
            "current message cut short": [user("2")[:-20]],
            "current turn aborted": [user("2"), aborted("2")],
            "completion cut short": [user("2"), done("2", "NEW")[:-20]],
            "completion without newline": [user("2"), done("2", "NEW")[:-1]],
            "unreadable record": ["{broken\n", user("2"), done("2", "NEW")],
            "prompt received twice": [user("2"), done("2", "NEW"), user("3"), aborted("3")],
        }.items():
            for part in (1, 2):
                with self.subTest(name, rollout=part):
                    thread = f"{name.replace(' ', '-')}-{part}"
                    self.launch(thread)
                    self.write(thread, user("1"), done("1", "OLD"))
                    cursor = self.cursor()
                    self.write(thread, *records, part=part)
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

    def test_app_server_thread_named_after_the_send(self):
        self.launch()
        cursor = self.cursor()
        self.assertIsNone(json.loads(cursor)["thread"])
        self.write("new", user("1"), done("1", "FIRST"))
        self.assert_reply(cursor, None)
        self.launch("new")
        self.assert_reply(cursor, "FIRST")

    def test_app_server_thread_with_earlier_turns(self):
        self.launch()
        self.write("busy", user("1"), done("1", "OLD"))
        cursor = self.cursor()
        self.launch("busy")
        self.assert_reply(cursor, None)


if __name__ == "__main__":
    unittest.main()
