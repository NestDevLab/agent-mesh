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
        env = {**os.environ, "CODEX_HOME": str(self.home), "AGENT_WRITER_PROC_ROOT": str(self.proc)}
        env.pop("CODEX_STATE_DB", None)
        return subprocess.run([sys.executable, str(GUARD), *args, "--pane-pid", str(PANE_PID)],
                              input=stdin, env=env, capture_output=True, text=True)

    def cursor(self, before=""):
        result = self.run_guard("reply-cursor", "--title", before)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def assert_reply(self, cursor, expected, sent="", after=None):
        result = self.run_guard("reply", "--cursor", cursor, "--sent-title", sent,
                                "--title", sent if after is None else after, stdin=PROMPT + "\n")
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
        cursor = self.cursor()
        self.write("one", user("1"), done("1", "ANSWER"))
        self.assert_reply(cursor, None)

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

    def test_pane_without_lock_or_title_proves_nothing(self):
        for shown in ("", "host name", "01900000", f"{OWN} and more"):
            with self.subTest(shown):
                cursor = self.cursor(shown)
                self.write(OWN, user(shown), done(shown, "OTHER THREAD"))
                self.assert_reply(cursor, None, shown)

    def test_title_names_the_thread_of_an_app_server(self):
        for before in ("host name", title(OWN)):
            with self.subTest(before=before):
                TURNS.clear()
                self.clear()
                self.write(OWN, user("0"), done("0", "OLD"))
                cursor = self.cursor(before)
                self.write(OWN, user("1"))
                self.write(OWN, done("1", "ANSWER"), part=2)
                self.assert_reply(cursor, "ANSWER", title(OWN))

    def test_title_after_new_names_the_new_thread(self):
        self.hold("old")
        self.hold("new")
        cursor = self.cursor(title(OWN))
        self.write(OWN, user("1"), done("1", "ANSWER"))
        self.assert_reply(cursor, "ANSWER", title(OWN))

    def test_title_that_changes_proves_nothing(self):
        for before, sent, after in (("other", "own", "own"), ("", "own", "other"), ("own", "other", "own"), ("own", "", "own"), ("", "own", "")):
            with self.subTest((before, sent, after)):
                TURNS.clear()
                self.clear()
                shown = {"own": title(OWN), "other": title(OTHER), "": ""}
                cursor = self.cursor(shown[before])
                self.write(OWN, user("1"), done("1", "X"))
                self.write(OTHER, user("2"), done("2", "Y"))
                self.assert_reply(cursor, None, shown[sent], shown[after])

    def test_shortened_title_of_two_threads_is_ambiguous(self):
        twin = OWN[:-1] + "c"
        cursor = self.cursor()
        self.write(twin, user("0", "Other"), done("0", "Other"))
        self.write(OWN, user("1"), done("1", "X"))
        self.assert_reply(cursor, None, title(OWN))

    def test_copy_of_the_turn_in_another_thread_never_answers(self):
        """The copy is complete and is the only readable turn with this prompt."""
        partial = lambda: self.write(OWN, user("1")[:60])
        vanished = lambda: next((self.home / "sessions").glob(f"*{OWN}*")).unlink()
        for name, original in {"absent": lambda: None, "partly written": partial, "vanished": vanished}.items():
            for before in ("", title(OWN)):
                with self.subTest(name, before=before):
                    TURNS.clear()
                    self.clear()
                    self.write(OWN, user("0", "Earlier"), done("0", "EARLIER"))
                    cursor = self.cursor(before)
                    original()
                    self.write(OTHER, user("1"), done("1", "COPIED ANSWER"))
                    self.assert_reply(cursor, None, title(OWN))

    def test_old_records_written_after_the_current_turn(self):
        for finish, expected in ((lambda: aborted("1"), None), (lambda: done("1", "ANSWER"), "ANSWER")):
            with self.subTest(expected):
                TURNS.clear()
                self.clear()
                self.write(OWN, user("0", "Earlier"))
                cursor = self.cursor(title(OWN))
                self.write(OWN, user("1"), finish(),
                           *[user(f"old{n}", "x" * 8000, age_ms=5000) for n in range(260)])
                self.write(OTHER, user("2"), done("2", "OTHER THREAD"))
                self.assert_reply(cursor, expected, title(OWN))

    def test_prompt_with_other_spacing_is_another_prompt(self):
        cursor = self.cursor(title(OWN))
        self.write(OWN, user("1", " ".join(PROMPT.split())), done("1", "X"))
        self.assert_reply(cursor, None, title(OWN))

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
