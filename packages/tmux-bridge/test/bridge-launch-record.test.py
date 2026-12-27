#!/usr/bin/env python3

import fcntl
import importlib.util
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin" / "bridge-launch-record.py"


class BridgeLaunchRecordTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("records", BIN)
        cls.records = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.records)

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.events = self.root / "launches" / "events.jsonl"
        self.db = self.root / "state_5.sqlite"
        with sqlite3.connect(self.db) as connection:
            connection.executescript(
                """
                CREATE TABLE threads (
                    id TEXT PRIMARY KEY, cwd TEXT NOT NULL,
                    created_at INTEGER NOT NULL, created_at_ms INTEGER
                );
                CREATE TABLE thread_spawn_edges (
                    parent_thread_id TEXT NOT NULL,
                    child_thread_id TEXT NOT NULL PRIMARY KEY,
                    status TEXT NOT NULL
                );
                """
            )

    def tearDown(self):
        self.tempdir.cleanup()

    def run_record(self, *args):
        return subprocess.run(
            ["python3", str(BIN), "--state", str(self.events), *args],
            check=True,
            text=True,
            capture_output=True,
        )

    def read_events(self):
        return [json.loads(line) for line in self.events.read_text().splitlines()]

    def start(self, target="mesh-codex-test", launched_at="1000"):
        route = json.dumps({"nativeModel": "gpt-test", "effort": "medium"})
        self.run_record(
            "start", "--agent", "codex", "--target", target,
            "--cwd", "/workspace", "--profile", "developer",
            "--route-json", route, "--route-status", "routed",
            "--caller", "caller-thread", "--launched-at-ms", launched_at,
        )

    def test_start_writes_extensible_attribution_record(self):
        self.start()
        event = self.read_events()[0]
        self.assertEqual(event["schema"], "agent-mesh.bridge-launch-event.v1")
        self.assertEqual(event["origin"], "tmux-bridge")
        self.assertEqual(event["profile"], "developer")
        self.assertEqual(event["model"], "gpt-test")
        self.assertEqual(event["effort"], "medium")
        self.assertEqual(event["cwd"], "/workspace")
        self.assertEqual(event["caller"], "caller-thread")
        self.assertIsNone(event["threadId"])

    def test_reconcile_records_one_exact_non_child_thread(self):
        self.start()
        with sqlite3.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO threads(id, cwd, created_at, created_at_ms) VALUES(?, ?, ?, ?)",
                ("11111111-1111-4111-8111-111111111111", "/workspace", 2, 2000),
            )
            connection.execute(
                "INSERT INTO threads(id, cwd, created_at, created_at_ms) VALUES(?, ?, ?, ?)",
                ("22222222-2222-4222-8222-222222222222", "/workspace", 3, 3000),
            )
            connection.execute(
                "INSERT INTO thread_spawn_edges(parent_thread_id, child_thread_id, status) VALUES(?, ?, ?)",
                ("11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222", "active"),
            )
        result = self.run_record(
            "reconcile", "--agent", "codex", "--target", "mesh-codex-test",
            "--codex-db", str(self.db), "--attempts", "1",
        )
        self.assertEqual(result.stdout.strip(), "11111111-1111-4111-8111-111111111111")
        event = self.read_events()[-1]
        self.assertEqual(event["event"], "launch.thread_resolved")
        self.assertEqual(event["candidateCount"], 1)
        repeated = self.run_record(
            "reconcile", "--agent", "codex", "--target", "mesh-codex-test",
            "--codex-db", str(self.db), "--attempts", "1",
        )
        self.assertEqual(repeated.stdout.strip(), result.stdout.strip())
        self.assertEqual(len(self.read_events()), 2)

    def test_busy_log_never_writes_or_reconciles_without_the_lock(self):
        records = self.records
        self.start()
        before = self.events.read_bytes()
        with self.events.with_suffix(".jsonl.lock").open("a") as lock, patch.object(records, "LOCK_TIMEOUT", 0.05):
            fcntl.flock(lock, fcntl.LOCK_SH)
            with self.assertRaisesRegex(ValueError, "retry"):
                records.append_event(self.events, self.read_events()[0])
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaisesRegex(ValueError, "retry"):
                records.reconcile(records.parser().parse_args([
                    "--state", str(self.events), "reconcile", "--agent", "codex", "--target", "mesh-codex-test",
                    "--codex-db", str(self.db)]))
        self.assertEqual(self.events.read_bytes(), before)

    def test_guard_snapshot_uses_the_log_lock_and_rejects_stale_appends(self):
        records = self.records
        self.start()
        with patch.object(fcntl, "flock", wraps=fcntl.flock) as lock:
            snapshot = records.read_lines(self.events)
            self.assertEqual(lock.call_args.args[1], fcntl.LOCK_SH | fcntl.LOCK_NB)
        self.start()
        with self.assertRaisesRegex(ValueError, "retry"):
            records.append_event(self.events, {}, snapshot)
        self.assertEqual(len(self.read_events()), 2)
        self.events.write_bytes(b'{"unfinished":')
        self.start()
        self.assertEqual(records.read_events(self.events)[0]["event"], "launch.started")

    def test_unrelated_append_does_not_invalidate_guard_or_reconcile(self):
        records = self.records
        self.start()
        first = self.read_events()[0]
        thread = "01900000-0000-7000-8000-000000000001"
        event = records.thread_event(first, thread, 1, "pane_title")
        snapshot = records.read_lines(self.events)
        self.start("other")
        self.start("later", "90000")
        fallback = dict(event, reason="exact_match")
        with self.assertRaisesRegex(ValueError, "retry"):
            records.append_event(self.events, fallback, snapshot)
        records.append_event(self.events, event, snapshot)
        self.assertEqual(self.read_events()[-1], event)
        self.events.write_bytes(b"".join(snapshot))
        self.start("later", "90000")
        records.append_event(self.events, fallback, snapshot)
        self.assertEqual(self.read_events()[-1], fallback)
        for change in (dict(first, launchId="replacement"),
                       dict(event, tmuxTarget="other", launchId="another"),
                       dict(event, threadId=thread[:-1] + "2")):
            with self.subTest(change=change):
                self.events.write_bytes(b"".join(snapshot))
                records.append_event(self.events, change)
                with self.assertRaisesRegex(ValueError, "retry"):
                    records.append_event(self.events, event, snapshot)

    def test_undated_peer_cannot_rule_out_overlap(self):
        launch = dict(event="launch.started", agent="codex", launchId="one", cwd="/workspace")
        self.assertTrue(self.records.overlaps(dict(launch, launchedAtMs=123), dict(launch, launchId="two")))

    def test_reconcile_waits_for_the_right_pane(self):
        created = int("019000000000", 16)
        self.start("a", str(created))
        self.start("b", str(created + 1))
        own = "01900000-0000-7000-8000-000000000001"
        other = "01900000-0001-7000-8000-000000000002"
        args = ("reconcile", "--agent", "codex", "--target", "a", "--codex-db", str(self.db), "--attempts", "1")
        with sqlite3.connect(self.db) as db:
            db.execute("INSERT INTO threads VALUES (?, ?, 1, ?)", (other, "/workspace", created + 1))
        self.assertEqual(self.run_record(*args).stdout, "")
        self.assertEqual(self.read_events()[-1]["event"], "launch.thread_ambiguous")
        self.assertEqual(self.read_events()[-1]["reason"], "overlapping_launches")
        # The target-session and post-send paths use the same tmux wrapper.
        shell = r"""
            source "$1"
            fake_title="$2"
            mtmux() { printf '%s\n' "$fake_title"; }
            mesh_launch_record_reconcile codex a
        """
        result = subprocess.run(["bash", "-c", shell, "test", str(BIN.parent / "_mesh-launch-record.sh"),
                                 own[:29] + "..."], check=True, text=True, capture_output=True, timeout=5,
                                env={"PATH": os.environ["PATH"], "MESH_LAUNCH_RECORD_FILE": str(self.events),
                                     "CODEX_STATE_DB": str(self.db), "MESH_LAUNCH_RECORD_BIN": str(BIN)})
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.read_events()[-1]["verifiedPrefix"], own[:29])
        with sqlite3.connect(self.db) as db:
            db.execute("INSERT INTO threads VALUES (?, ?, 1, ?)", (own, "/workspace", created))
        self.assertEqual(self.run_record(*args).stdout.strip(), own)
        self.assertEqual(self.run_record(*args, "--pane-title", other).stdout, "")
        args_b = (*args[:4], "b", *args[5:])
        self.assertEqual(self.run_record(*args_b, "--pane-title", own).stdout, "")
        self.assertEqual(self.read_events()[-1]["reason"], "claimed_by_another_target")
        self.assertEqual(self.run_record(*args_b, "--pane-title", other).stdout.strip(), other)

    def test_reconcile_only_completes_the_verified_prefix(self):
        self.start()
        first = self.read_events()[0]
        thread = "01900000-0000-7000-8000-000000000001"
        prefix = dict(first, event="launch.thread_ambiguous", verifiedPrefix=thread[:29], threadId=None)
        with self.events.open("a") as out:
            out.write(json.dumps(prefix) + "\n")
        args = ("reconcile", "--agent", "codex", "--target", first["tmuxTarget"],
                "--codex-db", str(self.db), "--attempts", "1")
        with sqlite3.connect(self.db) as db:
            db.execute("INSERT INTO threads VALUES (?, ?, 2, 2000)",
                       ("01900000-0001-7000-8000-000000000002", first["cwd"]))
        self.assertEqual(self.run_record(*args).stdout, "")
        self.assertEqual(len(self.read_events()), 2)
        with sqlite3.connect(self.db) as db:
            db.execute("INSERT INTO threads VALUES (?, ?, 2, 2000)", (thread, first["cwd"]))
        self.assertEqual(self.run_record(*args).stdout.strip(), thread)
        self.assertEqual(self.run_record(*args).stdout.strip(), thread)
        self.assertEqual(len(self.read_events()), 3)

    def test_reconcile_marks_multiple_candidates_ambiguous(self):
        self.start()
        with sqlite3.connect(self.db) as connection:
            connection.executemany(
                "INSERT INTO threads(id, cwd, created_at, created_at_ms) VALUES(?, ?, ?, ?)",
                [
                    ("11111111-1111-4111-8111-111111111111", "/workspace", 2, 2000),
                    ("33333333-3333-4333-8333-333333333333", "/workspace", 3, 3000),
                ],
            )
        result = self.run_record(
            "reconcile", "--agent", "codex", "--target", "mesh-codex-test",
            "--codex-db", str(self.db), "--attempts", "1",
        )
        self.assertEqual(result.stdout, "")
        event = self.read_events()[-1]
        self.assertEqual(event["event"], "launch.thread_ambiguous")
        self.assertEqual(event["candidateCount"], 2)
        self.assertIsNone(event["threadId"])


if __name__ == "__main__":
    unittest.main()
