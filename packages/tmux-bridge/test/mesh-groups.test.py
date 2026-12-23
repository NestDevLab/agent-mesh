"""Exercise the group CLI and independent connections to the canonical store."""

from concurrent.futures import ThreadPoolExecutor
import fcntl
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Event, get_ident
import unittest
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.dont_write_bytecode = True
sys.path.insert(0, str(BIN))
from mesh_group_store import GroupAccessError, GroupActor, GroupConflictError, GroupStore


class MeshGroupsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "groups"
        self.store = GroupStore(self.state)
        self.admin = GroupActor(manage=True)
        self.first = GroupActor(session_id="runtime-a:session-1")
        self.second = GroupActor(session_id="runtime-b:session-2")

    def assignment(self, session="codex:root", *, apply=True, sessions=None, links=None, items=None):
        return self.store.ensure_membership(self.admin, session, sessions or {session: {}},
                                            links or [], items or {}, apply=apply)

    def test_mandatory_cli_inputs_filter_nonledger_refs_and_read_native_children(self):
        spec = importlib.util.spec_from_file_location("groups_cli_test", BIN / "mesh-groups.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        root, child = "codex:root", "codex:child"
        graph = {"nodes": [{"id": "root", "agent": "codex", "runtimeUuid": "root", "domains": ["release"]},
                           {"id": "child", "agent": "codex", "runtimeUuid": "child"},
                           {"id": "pending", "agent": "codex", "runtimeUuid": None}],
                 "links": [{"session": root, "ref": ref, "role": "owns", "until": None}
                           for ref in ["tracker:ITEM-42", "thread:other"]]}
        native = Path(self.tmp.name) / "native.sqlite"
        with sqlite3.connect(native) as db:
            db.execute("CREATE TABLE thread_spawn_edges(parent_thread_id, child_thread_id)")
            db.execute("INSERT INTO thread_spawn_edges VALUES ('root', 'child')")
        responses = [graph, {"sessions": [{"sessionId": root}, {"sessionId": child}]},
                     {"adapters": [{"scheme": "tracker"}]},
                     {"items": [{"ref": "tracker:ITEM-42", "title": "Release", "status": "open"}], "errors": []}]
        def run(command, **kwargs):
            if "query" in command:
                self.assertNotIn("thread:other", command)
            return subprocess.CompletedProcess(command, 0, json.dumps(responses.pop(0)), "")
        with patch.object(cli.subprocess, "run", side_effect=run), patch.dict(os.environ, {"CODEX_STATE_DB": str(native)}):
            sessions, links, items = cli.assignment_inputs()
        self.assertEqual(sessions[child]["parent"], root)
        self.assertEqual(sessions[root]["domains"], ["release"])
        result = self.store.reconcile_membership(self.admin, sessions, links, items, apply=True)
        self.assertEqual(result["counts"], {"practice": 1, "covered": 1})
        # Covered item metadata is not queried again; unknown schemes still
        # need classification before deciding whether there is a new item.
        responses[:] = [graph, {"sessions": [{"sessionId": root}, {"sessionId": child}]},
                        {"adapters": [{"scheme": "tracker"}]}]
        with patch.object(cli.subprocess, "run", side_effect=run), patch.dict(os.environ, {"CODEX_STATE_DB": str(native)}):
            _, _, items = cli.assignment_inputs(store=self.store)
        self.assertEqual(items, {})
        self.assertEqual(responses, [])

    def test_mandatory_session_start_dispatch_is_detached_and_fail_open(self):
        spec = importlib.util.spec_from_file_location("group_hook_test", BIN / "agent-session-inbox.py")
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        for agent in ["codex", "claude"]:
            with patch.object(sys, "argv", ["hook", "hook", "--agent", agent]), \
                 patch.object(sys, "stdin", io.StringIO(json.dumps({"session_id": "example", "hook_event_name": "SessionStart"}))), \
                 patch.dict(os.environ, {"AGENT_MESH_INBOX_DISABLED": "1"}), \
                 patch.object(hook.subprocess, "Popen", side_effect=OSError("unavailable")) as execute:
                hook.main()
            self.assertIn(agent + ":example", execute.call_args.args[0])
            self.assertIn("--apply", execute.call_args.args[0])
            self.assertTrue(execute.call_args.kwargs["start_new_session"])
        with patch.object(sys, "argv", ["hook", "hook", "--agent", "codex"]), \
             patch.object(sys, "stdin", io.StringIO(json.dumps({"session_id": "example", "hook_event_name": "Stop"}))), \
             patch.object(hook.subprocess, "Popen") as execute:
            hook.main()
            execute.assert_not_called()

    def test_mandatory_triage_preview_and_idempotency(self):
        preview = self.assignment(apply=False)
        self.assertEqual(preview["strategy"], "triage")
        self.assertFalse(self.state.exists())
        first = self.assignment()
        self.assertEqual(first["strategy"], "triage")
        self.assertEqual(self.assignment()["strategy"], "covered")
        self.assertEqual(len(self.store.list_groups(self.admin)), 1)
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: self.assignment(), range(3)))
        self.assertEqual(len(self.store.list_groups(self.admin)[0]["members"]), 1)

    def test_mandatory_practice_uses_exact_ref_and_truncates_title(self):
        ref = "tracker:ITEM-42"
        links = [{"session": "codex:root", "ref": ref, "role": "owns", "until": None}]
        result = self.assignment(links=links, items={ref: {"title": "x" * 90, "status": "open"}})
        self.assertEqual(result["strategy"], "practice")
        group = self.store.list_groups(self.admin)[0]
        self.assertEqual(group["name"], "📌 ITEM-42: " + "x" * 70)
        self.assertEqual(group["role_key"], ref.lower())
        self.assertEqual(group["ledger_links"], [{"ref": ref, "lead": True}])
        self.assertEqual(self.assignment(links=links)["strategy"], "covered")

    def test_reconcile_trims_title_at_character_boundary_and_isolates_invalid_titles(self):
        titles = {"blank": "   ", "control": "bad\x00title", "space": "a" * 69 + " more",
                  "unicode": "b" * 69 + "🌱more"}
        sessions = {"codex:" + key: {} for key in titles}
        links = [{"session": "codex:" + key, "ref": "tracker:" + key, "role": "owns"} for key in titles]
        items = {"tracker:" + key: {"title": title, "status": "open"} for key, title in titles.items()}

        result = self.store.reconcile_membership(self.admin, sessions, links, items, apply=True)

        self.assertEqual(result["uncovered_sessions_after"], ["codex:blank", "codex:control"])
        self.assertEqual(result["errors"], [{"session_id": session, "error": "invalid group name"}
                                            for session in ("codex:blank", "codex:control")])
        self.assertCountEqual([group["name"] for group in self.store.list_groups(self.admin)],
                              ["📌 space: " + "a" * 69, "📌 unicode: " + "b" * 69 + "🌱"])

    def test_late_practice_assignment_preserves_existing_memberships(self):
        ref = "tracker:ITEM-42"
        for fallback in ("triage", "area", "manual"):
            with self.subTest(fallback=fallback):
                session = "codex:" + fallback
                sessions = {session: {"domains": ["release"]}}
                if fallback == "triage":
                    initial = self.assignment(session, sessions=sessions)["groups"]
                else:
                    group = self.store.create_group(self.admin, fallback)["group_id"]
                    if fallback == "area":
                        self.store.link_ledger(self.admin, group, "area:release", lead=True)
                        initial = self.assignment(session, sessions=sessions)["groups"]
                    else:
                        self.store.add_member(self.admin, group, session)
                        initial = [group]
                links = [{"session": session, "ref": ref, "role": "works-on", "until": None}]
                items = {ref: {"title": "Release", "status": "active"}}
                preview = self.assignment(session, sessions=sessions, links=links, items=items, apply=False)
                self.assertEqual(preview["strategy"], "practice")
                self.assertEqual(self.assignment(session, sessions=sessions)["groups"], initial)
                applied = self.assignment(session, sessions=sessions, links=links, items=items)
                self.assertEqual(applied["strategy"], "practice")
                self.assertTrue(set(initial).issubset(applied["groups"]))
                practice = self.store.list_groups(self.admin, ledger_ref=ref)[0]
                self.assertIn(session, [member["session_id"] for member in practice["members"]])
                self.assertFalse(self.assignment(session, sessions=sessions, links=links, items=items)["changed"])

    def test_cli_loads_late_practice_metadata_for_triage_covered_session(self):
        spec = importlib.util.spec_from_file_location("groups_cli_late_test", BIN / "mesh-groups.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        session, ref = "codex:root", "tracker:ITEM-42"
        self.assignment(session)
        graph = {"nodes": [], "links": [{"session": session, "ref": ref, "role": "owns", "until": None}]}
        responses = [graph, {"sessions": [{"sessionId": session}]},
                     {"adapters": [{"scheme": "tracker"}]},
                     {"items": [{"ref": ref, "title": "Release", "status": "open"}], "errors": []}]
        def run(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, json.dumps(responses.pop(0)), "")
        with patch.object(cli.subprocess, "run", side_effect=run), \
             patch.dict(os.environ, {"CODEX_STATE_DB": str(Path(self.tmp.name) / "absent.sqlite")}):
            sessions, links, items = cli.assignment_inputs(store=self.store)
        self.assertIn(ref, items)
        self.assertEqual(responses, [])
        self.assertEqual(self.store.ensure_membership(self.admin, session, sessions, links, items, apply=True)["strategy"], "practice")

    def test_child_practice_preserves_current_and_future_root_coverage(self):
        root, child = "codex:root", "codex:child"
        sessions = {root: {}, child: {"parent": root}}
        inherited = self.assignment(root, sessions=sessions)["groups"]
        ref = "tracker:CHILD-42"
        links = [{"session": child, "ref": ref, "role": "owns", "until": None}]
        items = {ref: {"title": "Child work", "status": "open"}}
        result = self.assignment(child, sessions=sessions, links=links, items=items)
        self.assertTrue(set(inherited).issubset(result["groups"]))
        practice = self.store.list_groups(self.admin, ledger_ref=ref)[0]
        self.assertIn(practice["group_id"], result["groups"])
        later = self.store.create_group(self.admin, "Later root group")["group_id"]
        self.store.add_member(self.admin, later, root)
        again = self.assignment(child, sessions=sessions, links=links, items=items)
        self.assertFalse(again["changed"])
        self.assertEqual(set(again["groups"]), set(inherited + [practice["group_id"], later]))
        self.assertNotIn(child, [member["session_id"] for member in self.store.get_group(self.admin, later)["members"]])

    def test_mandatory_practice_reuses_linked_group_and_preserves_lead(self):
        lead = self.store.create_group(self.admin, "Lead")["group_id"]
        other = self.store.create_group(self.admin, "Other")["group_id"]
        self.store.link_ledger(self.admin, other, "tracker:release")
        self.store.link_ledger(self.admin, lead, "tracker:release", lead=True)
        links = [{"session": "codex:root", "ref": "tracker:release", "role": "works-on", "until": None}]
        result = self.assignment(links=links, items={"tracker:release": {"title": "Release", "status": "active"}})
        self.assertEqual(result["groups"], [lead])
        self.assertTrue(self.store.get_group(self.admin, lead)["ledger_links"][0]["lead"])
        self.assertFalse(self.store.get_group(self.admin, other)["ledger_links"][0]["lead"])

    def test_mandatory_area_skips_closed_items_and_closed_links(self):
        area = self.store.create_group(self.admin, "Area")["group_id"]
        self.store.link_ledger(self.admin, area, "area:release", lead=True)
        links = [{"session": "codex:root", "ref": "tracker:done", "role": "owns", "until": None},
                 {"session": "codex:root", "ref": "tracker:old", "role": "works-on", "until": "ended"}]
        result = self.assignment(sessions={"codex:root": {"domains": ["release"]}}, links=links,
                                 items={"tracker:done": {"title": "Done", "status": "done"},
                                        "tracker:old": {"title": "Old", "status": "open"}})
        self.assertEqual((result["strategy"], result["groups"]), ("area", [area]))

    def test_mandatory_child_inherits_root_without_joining(self):
        sessions = {"codex:a-child": {"parent": "codex:middle"},
                    "codex:middle": {"parent": "codex:z-root"}, "codex:z-root": {},
                    "claude:child": {"parent": "codex:z-root"}, "codex:archived": {"archived": True}}
        preview = self.store.reconcile_membership(self.admin, sessions, [], [], apply=False)
        self.assertEqual(preview["uncovered_before"], 4)
        self.assertEqual(preview["uncovered_after"], 4)
        self.assertEqual(preview["projected_uncovered_after"], 0)
        self.assertEqual(preview["triage_size"], 0)
        self.assertEqual(preview["projected_triage_size"], 2)
        self.assertFalse(self.state.exists())
        result = self.store.reconcile_membership(self.admin, sessions, [], {}, apply=True)
        self.assertEqual(result["uncovered_after"], 0)
        self.assertEqual(result["counts"], {"triage": 2, "covered": 2})
        self.assertEqual(result["triage_size"], 2)
        members = self.store.list_groups(self.admin)[0]["members"]
        self.assertEqual({row["session_id"] for row in members}, {"codex:z-root", "claude:child"})
        inherited = self.assignment("codex:a-child", sessions=sessions)
        self.assertEqual(inherited["root_session_id"], "codex:z-root")
        again = self.store.reconcile_membership(self.admin, sessions, [], {}, apply=True)
        self.assertEqual(again["counts"], {"covered": 4})

    def test_mandatory_invalid_role_rolls_back_and_reports_error(self):
        sessions = {"codex:root": {}, "codex:other": {}}
        links = [{"session": "codex:root", "ref": "tracker:bad+role", "role": "owns", "until": None}]
        result = self.store.reconcile_membership(self.admin, sessions, links,
                  {"tracker:bad+role": {"title": "Invalid", "status": "open"}}, apply=True)
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(result["uncovered_after"], 1)
        self.assertEqual(len(self.store.list_groups(self.admin)), 1)

    def test_mandatory_all_practices_and_areas_and_role_reuse(self):
        role = self.store.create_group(self.admin, "Existing", role_key="tracker:a")["group_id"]
        links = [{"session": "codex:root", "ref": ref, "role": "works-on", "until": None}
                 for ref in ["tracker:A", "tracker:B"]]
        items = {ref: {"title": ref, "status": "open"} for ref in ["tracker:A", "tracker:B"]}
        result = self.assignment(links=links, items=items)
        self.assertEqual(len(result["groups"]), 2)
        self.assertIn(role, result["groups"])
        self.assertEqual(self.store.get_group(self.admin, role)["ledger_links"], [{"ref": "tracker:A", "lead": True}])
        for domain in ["alpha", "beta"]:
            key = self.store.create_group(self.admin, domain)["group_id"]
            self.store.link_ledger(self.admin, key, "area:" + domain, lead=True)
        result = self.assignment("claude:area", sessions={"claude:area": {"domains": ["alpha", "beta"]}})
        self.assertEqual(result["strategy"], "area")
        self.assertEqual(len(result["groups"]), 2)

    def cli(self, *args, message=None, success=True):
        result = subprocess.run([sys.executable, str(BIN / "agent-mesh"), "group", *args, "--json"],
                                input=message, text=True, capture_output=True, timeout=10,
                                env={**os.environ, "MESH_GROUPS_STATE": str(self.state)})
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "")
        return result.stderr

    def test_cli_uses_a_persistent_store_and_current_membership(self):
        self.assertEqual(self.cli("list"), {"groups": []})
        self.assertFalse(self.state.exists())
        created = self.cli("create", "Release planning", "--role", "release:coordinator")
        group = created["group_id"]
        self.assertIn("already assigned", self.cli("create", "Competing role", "--role",
                                                  "release:coordinator", success=False))
        other = self.cli("create", "Release planning")["group_id"]
        self.assertNotEqual(group, other)
        self.assertTrue(self.cli("add", group, self.first.session_id)["changed"])
        self.assertFalse(self.cli("add", group, self.first.session_id)["changed"])
        self.assertEqual(self.cli("get", group)["role_key"], "release:coordinator")
        self.assertEqual([g["group_id"] for g in self.cli("list", "--as-session", self.first.session_id)["groups"]], [group])
        self.assertIn("not available", self.cli("history", group, success=False))
        self.assertIn("not available", self.cli("get", other, "--as-session", self.first.session_id, success=False))
        self.assertIn("not authorized", self.cli("add", group, self.second.session_id,
                                                 "--as-session", self.first.session_id, success=False))
        text = "Planning has started.\nCheck the shared notes."
        appended = self.cli("append", group, "--as-session", self.first.session_id, "--message-id", "planning-note", message=text)
        self.assertFalse(appended["duplicate"])
        self.assertEqual(appended["message"]["message"], text)
        self.assertEqual(appended["message"]["author_session_id"], self.first.session_id)
        self.cli("add", group, self.second.session_id)
        self.cli("remove", group, self.first.session_id)
        self.assertIn("not available", self.cli("history", group, "--as-session", self.first.session_id, success=False))
        self.assertIn("not available", self.cli("append", group, "--as-session", self.first.session_id, message="stale", success=False))
        self.assertEqual(self.cli("history", group, "--as-session", self.second.session_id)["messages"], [appended["message"]])
        self.assertEqual(self.store.get_group(self.admin, group)["role_key"], "release:coordinator")
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)

    def test_one_lead_per_ref_and_transfer_checks_the_current_group(self):
        first, second, third = (self.store.create_group(self.admin, name)["group_id"] for name in ("One", "Two", "Three"))
        self.store.add_member(self.admin, first, self.first.session_id)
        self.assertTrue(self.cli("link", first, "tracker:release", "--lead")["lead"])
        self.assertFalse(self.cli("link", second, "tracker:release")["lead"])
        self.assertFalse(self.cli("link", third, "tracker:release")["lead"])
        self.assertTrue(self.cli("link", first, "tracker:handoff", "--lead")["lead"])
        self.assertFalse(self.cli("link", first, "tracker:release")["changed"])
        self.assertIn("already has a lead", self.cli("link", second, "tracker:release", "--lead", success=False))
        self.assertIn("clear or transfer", self.cli("unlink", first, "tracker:release", success=False))
        self.assertEqual(len(self.cli("list", "--ledger-ref", "tracker:release")["groups"]), 3)
        self.assertEqual(len(self.cli("list", "--ledger-ref", "tracker:release", "--as-session", self.first.session_id)["groups"]), 1)
        self.assertTrue(self.cli("remove", first, self.first.session_id)["changed"])
        self.assertTrue(self.cli("get", first)["ledger_links"][1]["lead"])

        def transfer(target):
            try:
                return GroupStore(self.state).transfer_ledger_lead(self.admin, "tracker:release", from_group_id=first, to_group_id=target)
            except GroupConflictError as exc:
                return str(exc)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(transfer, (second, third)))
        winners = [result["group_id"] for result in results if isinstance(result, dict)]
        self.assertEqual(len(winners), 1)
        self.assertIn("expected ledger lead is no longer current", results)
        groups = self.store.list_groups(self.admin, ledger_ref="tracker:release")
        self.assertEqual([g["group_id"] for g in groups if {"ref": "tracker:release", "lead": True} in g["ledger_links"]], winners)
        self.assertTrue(self.cli("link", winners[0], "tracker:release", "--clear-lead")["changed"])
        self.assertTrue(self.cli("unlink", winners[0], "tracker:release")["changed"])
        self.assertEqual(len(self.store.list_groups(self.admin, ledger_ref="tracker:release")), 2)

    def test_concurrent_history_append_is_ordered_and_retry_safe(self):
        group = self.store.create_group(self.admin, "Conversation")["group_id"]
        for actor in (self.first, self.second):
            self.store.add_member(self.admin, group, actor.session_id)

        def append(message_id):
            return self.cli("append", group, "--as-session", self.first.session_id,
                            "--message-id", message_id, message=f"Message {message_id}")

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(append, ["retry"] * 6 + ["separate-a", "separate-b"]))
        self.assertEqual(sum(not result["duplicate"] for result in results), 3)
        self.assertTrue(all(result["message"] == results[0]["message"] for result in results[:6]))
        with self.assertRaises(GroupConflictError):
            self.store.append_message(self.second, group, "Message retry", message_id="retry")
        with self.assertRaises(GroupConflictError):
            self.store.append_message(self.first, group, "Changed payload", message_id="retry")
        page = self.store.history(self.second, group, limit=2)
        self.assertTrue(page["has_more"])
        self.assertEqual([msg["seq"] for msg in page["messages"]], [1, 2])
        rest = self.store.history(self.second, group, after=page["next_after"])
        self.assertFalse(rest["has_more"])
        self.assertEqual([msg["seq"] for msg in rest["messages"]], [3])
        with self.assertRaises(GroupAccessError):
            self.store.history(self.admin, group)

    def test_private_state_rejects_symlink_and_untrusted_permissions(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir(mode=0o700)
        self.state.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "private and owned"):
            self.store.create_group(self.admin, "Group")
        self.assertEqual(list(outside.iterdir()), [])
        self.state.unlink()
        self.state.mkdir(mode=0o700)
        self.state.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "private and owned"):
            self.store.list_groups(self.admin)

    def test_group_creation_cannot_drop_another_connection_write_lock(self):
        self.store.create_group(self.admin, "Initial")
        ready, resume = Event(), Event()
        connect = sqlite3.connect

        def pause_before_connect(*args, **kwargs):
            ready.set()
            if not resume.wait(10):
                raise TimeoutError("group creator was not resumed")
            return connect(*args, **kwargs)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.store._transaction(write=True):
                with patch.object(sqlite3, "connect", side_effect=pause_before_connect):
                    future = pool.submit(GroupStore(self.state).create_group, self.admin, "Next")
                    try:
                        self.assertTrue(ready.wait(5), "creator did not reach SQLite connection")
                        # A process outside this interpreter observes the actual
                        # kernel lock, independent of SQLite's process bookkeeping.
                        probe = subprocess.run([sys.executable, "-c", """
import sqlite3, sys
with sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None) as db:
    try:
        db.execute('BEGIN IMMEDIATE')
    except sqlite3.OperationalError as exc:
        if str(exc) != 'database is locked':
            raise
        print('busy')
    else:
        print('acquired')
""", str(self.store.path)], check=True, capture_output=True, text=True, timeout=5)
                        self.assertEqual(probe.stdout.strip(), "busy")
                    finally:
                        resume.set()
            self.assertEqual(future.result(timeout=5)["name"], "Next")

    def test_bootstrap_keeps_other_connections_out_until_creation_descriptor_closes(self):
        opened, resume, waiting, connected = Event(), Event(), Event(), Event()
        first = {}
        open_file, close_file, flock, connect = os.open, os.close, fcntl.flock, sqlite3.connect

        def observe_creation(path, flags, *args, **kwargs):
            fd = open_file(path, flags, *args, **kwargs)
            if path == self.store.path.name and flags & os.O_CREAT:
                first.update(fd=fd, thread=get_ident())
            return fd

        def pause_before_close(fd):
            if fd == first.get("fd") and not opened.is_set():
                opened.set()
                if not resume.wait(10):
                    close_file(fd)
                    raise TimeoutError("initial descriptor was not released")
            close_file(fd)

        def observe_lock(*args):
            if opened.is_set() and get_ident() != first["thread"]:
                waiting.set()
            return flock(*args)

        def observe_connect(*args, **kwargs):
            if get_ident() != first["thread"]:
                connected.set()
            return connect(*args, **kwargs)

        with ThreadPoolExecutor(max_workers=2) as pool, \
                patch.object(os, "open", side_effect=observe_creation), \
                patch.object(os, "close", side_effect=pause_before_close), \
                patch.object(fcntl, "flock", side_effect=observe_lock), \
                patch.object(sqlite3, "connect", side_effect=observe_connect):
            initial = pool.submit(self.store.create_group, self.admin, "Initial")
            try:
                self.assertTrue(opened.wait(5), "initial descriptor was not opened")
                second = pool.submit(GroupStore(self.state).create_group, self.admin, "Concurrent")
                self.assertTrue(waiting.wait(5), "second creator did not reach the bootstrap lock")
                self.assertFalse(connected.wait(0.2), "second creator reached SQLite before the raw descriptor closed")
            finally:
                resume.set()
            self.assertEqual(initial.result(timeout=5)["name"], "Initial")
            self.assertEqual(second.result(timeout=5)["name"], "Concurrent")
        self.assertEqual({group["name"] for group in self.store.list_groups(self.admin)}, {"Initial", "Concurrent"})

    @staticmethod
    def graph_snapshot():
        first = "codex:deadc0de-a1b2-4433-8b5c-baddfacecafe"
        second = "claude:feedcafe-c2d3-4312-a2e9-deadbeefcafe"

        def link(ref, role, session, until=None, evidence=()):
            return {"ref": ref, "role": role, "session": session, "until": until, "evidence": list(evidence)}

        links = [
            link("group:release-director", "discusses", first, evidence=("area:release",)),
            link("group:release-director", "discusses", second),
            link("area:release", "owns", first, evidence=("group:release-director",)),
            link("area:release", "owns", second, evidence=("group:release-director",)),
            link("area:release-director", "owns", second),
            link("group:handoff", "discusses", second),
            link("group:handoff", "discusses", first, "2026-01-01T00:00:00Z"),
            link("tracker:unrelated", "works-on", first),
        ]
        return {"schema": "agent-mesh.session-graph.v1", "migrated": True, "lastSeq": 20,
                "links": [{**item, "id": f"link-00000000-0000-4000-8000-{index:012x}"}
                          for index, item in enumerate(links, 1)]}

    def test_graph_import_is_explicit_stable_and_preserves_original_graph(self):
        snapshot = self.graph_snapshot()
        path = Path(self.tmp.name) / "snapshot.json"
        role_map = Path(self.tmp.name) / "roles.json"
        bindings = {"group:release-director": "release:director"}
        role_map.write_text(json.dumps(bindings))
        original = json.dumps(snapshot).encode()
        path.write_bytes(original)
        args = ("import-graph", "--snapshot", str(path), "--source", "legacy", "--role-map", str(role_map))
        preview = self.cli(*args)
        self.assertEqual(preview["status"], "ready")
        self.assertFalse(self.state.exists())
        digest = preview["plan_digest"]
        reverse = {**snapshot, "links": list(reversed(snapshot["links"]))}
        self.assertEqual(self.store.import_graph(self.admin, reverse, "legacy", role_bindings=bindings)["plan_digest"], digest)
        self.assertIn("does not match", self.cli(*args, "--apply", "--plan-digest", "wrong", success=False))
        self.assertFalse(self.state.exists())
        self.assertEqual(self.cli(*args, "--apply", "--plan-digest", digest)["status"], "imported")
        release = self.cli("list", "--source-ref", "group:release-director")["groups"][0]
        proposed = next(group for group in preview["groups"] if group["source_ref"] == "group:release-director")
        self.assertEqual(release["group_id"], proposed["group_id"])
        self.assertEqual(release["ledger_links"], [{"ref": "area:release", "lead": True}])
        self.assertEqual(len(proposed["area_owners"]["area:release"]), 2)
        self.assertEqual(release["role_key"], "release:director")
        self.assertEqual(self.cli("list", "--ledger-ref", "tracker:unrelated")["groups"], [])
        self.cli("remove", release["group_id"], release["members"][0]["session_id"])
        self.assertEqual(self.cli(*args, "--apply", "--plan-digest", digest)["status"], "already_imported")
        reread = self.cli("get", release["group_id"])
        self.assertEqual(len(reread["members"]), 1)
        self.assertEqual(reread["role_key"], "release:director")
        self.assertEqual(path.read_bytes(), original)

    def test_graph_import_rejects_ambiguity_and_rolls_back_on_late_failure(self):
        snapshot = self.graph_snapshot()
        ambiguous = {**snapshot, "links": [*snapshot["links"],
                     {"ref": "group:release-director", "role": "discusses", "session": "pending:unresolved", "until": None}]}
        self.assertEqual(self.store.import_graph(self.admin, ambiguous, "legacy")["status"], "conflict")
        current = self.store.create_group(self.admin, "Current")
        self.store.link_ledger(self.admin, current["group_id"], "area:release", lead=True)
        blocked = self.store.import_graph(self.admin, snapshot, "legacy")
        self.assertEqual(blocked["destination_conflicts"], ["ledger reference area:release already has a lead"])
        with self.assertRaises(GroupConflictError):
            self.store.import_graph(self.admin, snapshot, "legacy", expected_digest=blocked["plan_digest"])
        self.store.link_ledger(self.admin, current["group_id"], "area:release", lead=False)

        connect = self.store._connect

        def deny_receipt(**kwargs):
            db = connect(**kwargs)
            db.set_authorizer(lambda action, table, *_: sqlite3.SQLITE_DENY
                              if action == sqlite3.SQLITE_INSERT and table == "graph_imports" else sqlite3.SQLITE_OK)
            return db

        with patch.object(self.store, "_connect", side_effect=deny_receipt), self.assertRaises(sqlite3.DatabaseError):
            self.store.import_graph(self.admin, snapshot, "legacy", expected_digest=blocked["plan_digest"])
        self.assertEqual([row["name"] for row in self.store.list_groups(self.admin)], ["Current"])
        self.assertEqual(self.store.import_graph(self.admin, snapshot, "legacy",
                                               expected_digest=blocked["plan_digest"])["status"], "imported")

    def test_graph_import_selects_groups_but_checks_full_graph(self):
        snapshot = self.graph_snapshot()
        selected = ["group:release-director"]
        plan = self.store.import_graph(self.admin, snapshot, "legacy", include_groups=selected)
        self.assertEqual(plan["status"], "ready")
        self.assertEqual([g["source_ref"] for g in plan["groups"]], selected)
        self.assertEqual(plan["included_groups"], selected)
        removed_other = {**snapshot, "links": [link for link in snapshot["links"]
                                              if link["ref"] != "group:handoff"]}
        other_plan = self.store.import_graph(self.admin, removed_other, "legacy", include_groups=selected)
        self.assertNotEqual(plan["plan_digest"], other_plan["plan_digest"])
        changed_selection = self.store.import_graph(self.admin, snapshot, "legacy", include_groups=["group:handoff"])
        self.assertNotEqual(plan["plan_digest"], changed_selection["plan_digest"])
        with self.assertRaisesRegex(GroupConflictError, "digest does not match"):
            self.store.import_graph(self.admin, snapshot, "legacy", include_groups=["group:handoff"],
                                    expected_digest=plan["plan_digest"])
        conflict = {**snapshot, "links": [
            {**link, "evidence": [*link["evidence"], "group:handoff"]} if link["ref"] == "area:release" else
            {**link, "evidence": ["area:release"]} if link["ref"] == "group:handoff" else link
            for link in snapshot["links"]
        ]}
        blocked = self.store.import_graph(self.admin, conflict, "legacy", include_groups=selected)
        self.assertEqual(blocked["status"], "conflict")
        self.assertTrue(any("more than one group" in c for c in blocked["conflicts"]))
        self.assertEqual(self.store.import_graph(self.admin, snapshot, "legacy", include_groups=["group:missing"])["status"], "conflict")
        imported = self.store.import_graph(self.admin, snapshot, "legacy", include_groups=selected,
                                           expected_digest=plan["plan_digest"])
        self.assertEqual(imported["status"], "imported")
        self.assertEqual([g["source_ref"] for g in self.store.list_groups(self.admin)], selected)

    def test_graph_import_rejects_nonreciprocal_evidence_and_competing_roles(self):
        snapshot = self.graph_snapshot()
        one_way = {**snapshot, "links": [{**link, "evidence": []} if link["ref"] == "area:release" else link
                                        for link in snapshot["links"]]}
        invalid = self.store.import_graph(self.admin, one_way, "legacy")
        self.assertEqual(invalid["status"], "conflict")
        self.assertIn("nonreciprocal group/area evidence: group:release-director and area:release", invalid["conflicts"])

        competing = {**snapshot, "links": [
            {**link, "evidence": [*link["evidence"], "group:handoff"]} if link["ref"] == "area:release" else
            {**link, "evidence": ["area:release"]} if link["ref"] == "group:handoff" else link
            for link in snapshot["links"]
        ]}
        invalid = self.store.import_graph(self.admin, competing, "legacy")
        self.assertEqual(invalid["status"], "conflict")
        self.assertTrue(any("more than one group" in conflict for conflict in invalid["conflicts"]))
        invalid = self.store.import_graph(self.admin, snapshot, "legacy", role_bindings={
            "group:release-director": "release:director", "group:handoff": "release:director"})
        self.assertEqual(invalid["status"], "conflict")
        self.assertTrue(any("bound to more than one group" in conflict for conflict in invalid["conflicts"]))
        self.assertFalse(self.state.exists())

        self.store.create_group(self.admin, "Existing", role_key="release:director")
        invalid = self.store.import_graph(self.admin, snapshot, "legacy",
                                          role_bindings={"group:release-director": "release:director"})
        self.assertEqual(invalid["destination_conflicts"], ["role release:director already belongs to a group"])

    def test_graph_import_requires_numbered_coverage_and_binds_exact_witnesses(self):
        snapshot = self.graph_snapshot()
        with self.assertRaisesRegex(ValueError, "complete link coverage"):
            self.store.import_graph(self.admin, {**snapshot, "unnumbered": True}, "legacy")
        with self.assertRaisesRegex(ValueError, "numbered graph"):
            self.store.import_graph(self.admin, {**snapshot, "lastSeq": 0}, "legacy")
        plan = self.store.import_graph(self.admin, snapshot, "legacy")
        self.assertEqual(plan["observed_source_seq"], 20)
        replacement = {**snapshot, "lastSeq": 21, "links": [
            {**link, "id": "link-00000000-0000-4000-8000-00000000000f"} if index == 2 else link
            for index, link in enumerate(snapshot["links"])
        ]}
        revised = self.store.import_graph(self.admin, replacement, "legacy")
        self.assertEqual(revised["groups"], plan["groups"])
        self.assertNotEqual(revised["plan_digest"], plan["plan_digest"])
        with self.assertRaisesRegex(GroupConflictError, "digest does not match"):
            self.store.import_graph(self.admin, replacement, "legacy", expected_digest=plan["plan_digest"])
        moved_evidence = {**snapshot, "links": [
            {**link, "evidence": ([] if index == 0 else ["area:release"])} if index < 2 else link
            for index, link in enumerate(snapshot["links"])
        ]}
        revised = self.store.import_graph(self.admin, moved_evidence, "legacy")
        self.assertEqual(revised["groups"], plan["groups"])
        self.assertNotEqual(revised["plan_digest"], plan["plan_digest"])
        self.assertFalse(self.state.exists())


if __name__ == "__main__":
    unittest.main()
