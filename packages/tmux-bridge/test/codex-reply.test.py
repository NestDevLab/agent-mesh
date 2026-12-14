#!/usr/bin/env python3
"""A collected Codex reply belongs to the thread and turn of its own send."""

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

GUARD = Path(os.environ.get("MESH_TEST_BIN") or Path(__file__).resolve().parents[1] / "bin") / "codex-thread-guard.py"
PROMPT = "Do the work\n- and report"
PANE_PID = 100
TOKEN = "0123456789abcdef"
TOKEN_PROMPT = f"[MESH:{TOKEN}] Use the result protocol\n{PROMPT}"
SKILL = Path(__file__).resolve().parents[3] / "skills/agent-tmux/SKILL.md"
TURNS = {}


def turn_id(name, age_ms=0):
    """A UUIDv7 turn id, stable per name within a test."""
    if name not in TURNS:
        digits = f"{time.time_ns() // 1_000_000 - age_ms:012x}7{len(TURNS):019x}"
        TURNS[name] = "-".join([digits[:8], digits[8:12], digits[12:16], digits[16:20], digits[20:]])
    return TURNS[name]


def thread_id(number):
    return f"00000000-0000-7000-8000-{number:012d}"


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

    def know(self, *threads, child=False):
        with sqlite3.connect(self.home / "state_5.sqlite") as db:
            for thread in threads:
                db.execute("INSERT INTO threads VALUES (?, '/work')", (thread,))
                if child:
                    db.execute("INSERT INTO thread_spawn_edges VALUES (?)", (thread,))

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

    def write(self, thread, *records, part=1):
        with (self.home / "sessions" / f"rollout-2030-01-0{part}-{thread}.jsonl").open("a") as out:
            out.write("".join(records))

    def run_guard(self, *args, stdin=""):
        env = {**os.environ, "CODEX_HOME": str(self.home), "AGENT_WRITER_PROC_ROOT": str(self.proc)}
        env.pop("CODEX_STATE_DB", None)
        return subprocess.run([sys.executable, str(GUARD), *args, "--pane-pid", str(PANE_PID)],
                              input=stdin, env=env, capture_output=True, text=True)

    def cursor(self, token=None):
        result = self.run_guard("reply-cursor", *(["--result-token", token] if token else []))
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def assert_no_cursor(self):
        result = self.run_guard("reply-cursor")
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)

    def assert_reply(self, cursor, expected, prompt=PROMPT):
        result = self.run_guard("reply", "--cursor", cursor, stdin=prompt + "\n")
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

    def test_app_server_pane_proves_no_thread(self):
        self.write("elsewhere", user("1"), done("1", "OTHER THREAD"))
        self.assert_no_cursor()

    def test_result_token_proves_an_app_server_reply(self):
        own, other = thread_id(1), thread_id(2)
        self.know(own, other)
        self.write(own, user("0", "Earlier"), done("0", "EARLIER"))
        cursor = self.cursor(TOKEN)
        self.assertIsNone(json.loads(cursor)["thread"])
        self.write(other, user("a"), done("a", "OTHER THREAD"),
                   user("b", f"Seen in a log: {TOKEN_PROMPT}"), done("b", "QUOTED TOKEN"))
        self.assert_reply(cursor, None, TOKEN_PROMPT)
        self.write(own, user("1", TOKEN_PROMPT))
        self.write(own, done("1", "ANSWER"), part=2)
        self.assert_reply(cursor, "ANSWER", TOKEN_PROMPT)

    def test_result_token_in_a_long_rollout(self):
        own = thread_id(1)
        self.know(own)
        self.write(own, *[user(f"old{n}", "x" * 300_000, age_ms=5000) for n in range(12)])
        cursor = self.cursor(TOKEN)
        self.write(own, user("1", TOKEN_PROMPT), user("2", "y" * 3_000_000), done("1", "ANSWER"))
        self.assert_reply(cursor, "ANSWER", TOKEN_PROMPT)

    def test_result_token_handed_to_a_subagent(self):
        own, child = thread_id(1), thread_id(2)
        self.know(own)
        self.know(child, child=True)
        cursor = self.cursor(TOKEN)
        self.write(own, user("1", TOKEN_PROMPT), aborted("1"))
        self.write(child, user("c", TOKEN_PROMPT), done("c", "CHILD ANSWER"))
        self.assert_reply(cursor, None, TOKEN_PROMPT)
        self.write(own, done("1", "ANSWER"))
        self.assert_reply(cursor, "ANSWER", TOKEN_PROMPT)

    def test_result_token_that_proves_nothing(self):
        own, other = thread_id(1), thread_id(2)
        cases = {
            "thread unknown to Codex": ([], lambda: [(own, user("1", TOKEN_PROMPT), done("1", "X"))]),
            "forwarded to another thread": ([own, other], lambda: [
                (own, user("1", TOKEN_PROMPT), done("1", "X")), (other, user("2", TOKEN_PROMPT), aborted("2"))]),
            "turn older than the send": ([own], lambda: [
                (own, user("1", TOKEN_PROMPT, age_ms=5000), done("1", "X"))]),
            "turn not finished": ([own], lambda: [(own, user("1", TOKEN_PROMPT))]),
            "completion cut short": ([own], lambda: [(own, user("1", TOKEN_PROMPT), done("1", "X")[:-9])]),
        }
        for name, (known, records) in cases.items():
            with self.subTest(name):
                TURNS.clear()
                for path in (self.home / "sessions").iterdir():
                    path.unlink()
                with sqlite3.connect(self.home / "state_5.sqlite") as db:
                    db.execute("DELETE FROM threads")
                self.know(*known)
                cursor = self.cursor(TOKEN)
                for thread, *lines in records():
                    self.write(thread, *lines)
                self.assert_reply(cursor, None, TOKEN_PROMPT)

    def test_token_missing_from_the_prompt(self):
        self.know(thread_id(1))
        cursor = self.cursor(TOKEN)
        self.write(thread_id(1), user("1"), done("1", "X"), user("2", f"Quotes {TOKEN}"))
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
                for path in (self.home / "sessions").iterdir():
                    path.unlink()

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
