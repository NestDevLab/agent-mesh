import hashlib
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
from mesh_group_store import GroupActor, GroupStore
from mesh_group_dispatch import DispatchError, PreEnqueueRefusal, dispatch, native_transport


class GroupDispatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = GroupStore(Path(self.tmp.name) / "state")
        self.admin = GroupActor(manage=True)
        self.sender = GroupActor(session_id="codex:11111111-1111-4111-8111-111111111111")
        self.primary, self.reserve = "claude:22222222-2222-4222-8222-222222222222", "codex:33333333-3333-4333-8333-333333333333"
        self.group = self.store.create_group(self.admin, "Example")["group_id"]
        for member in (self.sender.session_id, self.primary, self.reserve):
            self.store.add_member(self.admin, self.group, member)

    def send(self, outcomes, message="hello", msgid="msg-1", destinations=None, retry_unavailable=False, **retry_options):
        calls = []
        def transport(destination, correlation, prompt):
            calls.append((destination, correlation, prompt))
            outcome = outcomes[len(calls) - 1]
            return outcome if isinstance(outcome, dict) else {"outcome": outcome}
        result = dispatch(self.store, self.sender, self.group, msgid, message,
                          destinations or [self.primary, self.reserve], transport, retry_unavailable=retry_unavailable, **retry_options)
        return result, calls

    def test_accepted_once_and_duplicate(self):
        first, calls = self.send(["accepted"])
        self.assertEqual(first["status"], "accepted")
        self.assertEqual(len(calls), 1)
        self.assertFalse(first["read_back"])
        again, calls = self.send(["accepted"])
        self.assertTrue(again["duplicate"])
        self.assertEqual(calls, [])
        self.assertEqual(len(self.store.history(self.sender, self.group)["messages"]), 1)

    def test_only_proven_unavailable_invokes_fallback(self):
        result, calls = self.send(["unavailable", "accepted"])
        self.assertEqual(result["status"], "accepted")
        self.assertEqual([c[0] for c in calls], [self.primary, self.reserve])
        self.assertNotEqual(calls[0][1], calls[1][1])

    def test_unknown_or_held_never_falls_back(self):
        for i, state in enumerate(("unknown", "held", "blocked")):
            result, calls = self.send([state], msgid=f"msg-{i + 2}")
            self.assertEqual(result["status"], state)
            self.assertEqual(len(calls), 1)
            _, repeated = self.send(["accepted"], msgid=f"msg-{i + 2}")
            self.assertEqual(repeated, [])

    def test_changed_content_or_recipients_do_not_retry(self):
        self.send(["accepted"])
        with self.assertRaises(ValueError):
            self.send(["accepted"], message="changed")
        with self.assertRaises(DispatchError):
            self.send(["accepted"], destinations=[self.reserve])

    def test_retry_unavailable_reuses_bound_route_and_single_history_message(self):
        first, calls = self.send(["unavailable", "unavailable"])
        self.assertEqual(first["status"], "unavailable")
        self.assertEqual(first["destination"], self.reserve)
        self.assertEqual(len(calls), 2)
        cached, repeated = self.send(["accepted"])
        self.assertEqual(cached["status"], "unavailable")
        self.assertEqual(cached["destination"], self.reserve)
        self.assertEqual(repeated, [])
        with patch.object(self.store, "append_message", side_effect=AssertionError("history must not be appended again")):
            retried, retried_calls = self.send(["accepted"], retry_unavailable=True)
        self.assertFalse(retried["duplicate"])
        self.assertEqual(retried["status"], "accepted")
        self.assertEqual(retried["destination"], self.primary)
        self.assertEqual(retried_calls[0][0], calls[0][0])
        self.assertEqual(retried_calls[0][2], calls[0][2])
        self.assertEqual(retried_calls[0][1], calls[0][1] + "-attempt-2")
        final, repeated = self.send(["accepted"], retry_unavailable=True)
        self.assertEqual(final["status"], "accepted")
        self.assertEqual(final["destination"], self.primary)
        self.assertEqual(repeated, [])
        self.assertEqual(len(self.store.history(self.sender, self.group)["messages"]), 1)

    def test_retry_unavailable_cannot_change_payload_or_ordered_route(self):
        self.send(["unavailable", "unavailable"])
        for change in ({"message": "changed"}, {"destinations": [self.reserve, self.primary]},
                       {"destinations": [self.reserve]}):
            with self.assertRaises(DispatchError):
                self.send(["accepted"], retry_unavailable=True, **change)
        result, calls = self.send(["unavailable", "accepted"], retry_unavailable=True)
        self.assertEqual(result["destination"], self.reserve)
        self.assertEqual([call[0] for call in calls], [self.primary, self.reserve])

    def test_retry_flag_never_reopens_uncertain_or_other_final_results(self):
        for i, status in enumerate(("unknown", "held", "blocked", "accepted")):
            msgid = f"immutable-{i}"
            self.send([status], msgid=msgid)
            cached, calls = self.send(["accepted"], msgid=msgid, retry_unavailable=True)
            self.assertTrue(cached["duplicate"])
            self.assertEqual(cached["status"], status)
            self.assertEqual(cached["destination"], self.primary)
            self.assertEqual(calls, [])

    def test_retry_admission_is_durable_before_transport_and_excludes_concurrent_callers(self):
        self.send(["unavailable", "unavailable"])
        def transport(*args):
            cached, calls = self.send(["accepted"], retry_unavailable=True)
            self.assertEqual(cached["status"], "unknown")
            self.assertEqual(calls, [])
            raise KeyboardInterrupt("simulated process crash")
        with self.assertRaises(KeyboardInterrupt):
            dispatch(self.store, self.sender, self.group, "msg-1", "hello",
                     [self.primary, self.reserve], transport, retry_unavailable=True)
        cached, calls = self.send(["accepted"], retry_unavailable=True)
        self.assertEqual(cached["status"], "unknown")
        self.assertEqual(calls, [])
        self.assertEqual(len(self.store.history(self.sender, self.group)["messages"]), 1)

    def test_durable_attempt_correlation_with_real_gate_and_mocked_native_receipts(self):
        spec = importlib.util.spec_from_file_location("fixture_comms_gate", Path(__file__).resolve().parents[1] / "bin" / "mesh-comms.py")
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        available, enqueues, calls = False, [], []
        actual_native_run = subprocess.run
        def native_stub(argv, **kwargs):
            correlation = argv[argv.index("--correlation-id") + 1]
            destination = argv[argv.index("--session") + 1]
            message = argv[argv.index("--message") + 1]
            with gate.locked() as (db, _):
                admission = gate.admit(db, {"kind": "native", "runtime": "claude", "destination": destination,
                                          "correlation": correlation, "message": message, "resume": False})
            calls.append((correlation, admission["status"]))
            receipt = {"agent": "claude", "sessionId": destination, "correlationId": correlation}
            if admission["status"] != "send":
                self.assertIn(admission["status"], ("refused", "expired"))
                # Run the real wrapper only against a persisted refusal:
                # its gate returns before it can reach any native session.
                actual = actual_native_run(argv, **kwargs)
                self.assertEqual(actual.returncode, 0, actual.stderr)
                emitted = json.loads(actual.stdout)
                self.assertTrue(emitted["held"])
                self.assertEqual(emitted["status"], admission["status"])
                return actual
            with gate.locked() as (db, _):
                if available:
                    enqueues.append(correlation)
                    db.execute("UPDATE deliveries SET status='delivered' WHERE id=?", (admission["id"],))
                    receipt.update(status="queued")
                    code = 0
                else:
                    db.execute("UPDATE deliveries SET status='refused',payload=NULL WHERE id=?", (admission["id"],))
                    receipt.update(status="blocked", delivery={"attempted": False},
                                   ownership={"state": "free", "writers": [], "discovery": {"complete": True}})
                    code = 78
                db.commit()
            return SimpleNamespace(returncode=code, stdout=json.dumps(receipt))
        env = {"MESH_COMMS_STATE": str(Path(self.tmp.name) / "comms"),
               "AGENT_FALLBACK_STATE": str(Path(self.tmp.name) / "fallback"),
               "PROJECT_DIRECTOR_GUARD_PID": "", "PROJECT_DIRECTOR_GUARD_CLAIM": "",
               "CLAUDE_BIN": str(Path(self.tmp.name) / "no-provider")}
        with patch.dict(os.environ, env), patch("mesh_group_dispatch.subprocess.run", side_effect=native_stub):
            os.environ.pop("MESH_COMMS_REPLAY_FD", None)
            first = dispatch(self.store, self.sender, self.group, "gate-retry", "hello", [self.primary])
            self.assertEqual(first["status"], "unavailable")
            original = "group-" + hashlib.sha256((self.group + "\0gate-retry\0" + self.primary).encode()).hexdigest()[:32]
            self.assertEqual(calls, [(original, "send")])
            available = True
            # Reproduce the old correlation's cached refusal, mapped by the
            # real native_transport receipt parser; no enqueue has occurred.
            self.assertEqual(native_transport(self.primary, original, f"[Agent Mesh group {self.group}; message gate-retry; from {self.sender.session_id}]\nUse the group history for shared context; post replies to the group history.\nhello")["outcome"], "gate_refused")
            self.assertEqual(calls[-1], (original, "refused"))
            self.assertEqual(enqueues, [])
            retried = dispatch(self.store, self.sender, self.group, "gate-retry", "hello", [self.primary], retry_unavailable=True)
            self.assertEqual(retried["status"], "accepted")
            self.assertEqual(enqueues, [original + "-attempt-2"])
            self.assertEqual(calls[-1], (original + "-attempt-2", "send"))
            cached = dispatch(self.store, self.sender, self.group, "gate-retry", "hello", [self.primary], retry_unavailable=True)
            self.assertEqual(cached["status"], "accepted")
            self.assertEqual(len(enqueues), 1)
        self.assertEqual(len(self.store.history(self.sender, self.group)["messages"]), 1)
        with sqlite3.connect(self.store.state_dir / "group-delivery.sqlite3") as db:
            self.assertEqual(db.execute("SELECT attempt FROM deliveries").fetchone()[0], 2)

    def test_migrates_legacy_delivery_table_and_persists_retry_attempt_before_crash(self):
        path = self.store.state_dir / "group-delivery.sqlite3"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE deliveries (group_id TEXT, message_id TEXT, digest TEXT NOT NULL, state TEXT NOT NULL, position INTEGER NOT NULL, receipt TEXT, PRIMARY KEY(group_id, message_id))")
        path.chmod(0o600)
        _, calls = self.send(["unavailable", "unavailable"])
        _, retry = self.send(["unavailable", "unavailable"], retry_unavailable=True)
        self.assertEqual([call[1] for call in retry], [call[1] + "-attempt-2" for call in calls])
        seen = []
        def crash(destination, correlation, prompt):
            seen.append(correlation)
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT state, attempt FROM deliveries").fetchone(), ("dispatching", 3))
            raise KeyboardInterrupt("simulated transport crash")
        with self.assertRaises(KeyboardInterrupt):
            dispatch(self.store, self.sender, self.group, "msg-1", "hello", [self.primary, self.reserve], crash, retry_unavailable=True)
        self.assertEqual(seen, [calls[0][1] + "-attempt-3"])
        _, repeated = self.send(["accepted"], retry_unavailable=True)
        self.assertEqual(repeated, [])
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("SELECT attempt FROM deliveries").fetchone()[0], 3)

    def test_concurrent_dispatches_migrate_legacy_attempt_column_once(self):
        path = self.store.state_dir / "group-delivery.sqlite3"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE deliveries (group_id TEXT, message_id TEXT, digest TEXT NOT NULL, state TEXT NOT NULL, position INTEGER NOT NULL, receipt TEXT, PRIMARY KEY(group_id, message_id))")
        path.chmod(0o600)
        ready = Barrier(2)
        def send(index):
            ready.wait(timeout=5)
            return self.send(["accepted"], msgid=f"migration-{index}")[0]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(send, range(2)))
        self.assertEqual([result["status"] for result in results], ["accepted", "accepted"])
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("SELECT attempt FROM deliveries").fetchall(), [(1,), (1,)])

    def test_pre_enqueue_refusal_never_falls_back_and_requires_proof_for_retry(self):
        refusal = {"outcome": "pre_enqueue_refused", "proven_pre_enqueue": True, "reason": "not ready"}
        result, calls = self.send([refusal])
        self.assertEqual(result["status"], "pre_enqueue_refused")
        self.assertEqual([call[0] for call in calls], [self.primary])
        cached, calls = self.send(["accepted"], retry_unavailable=True)
        self.assertEqual(cached["status"], "pre_enqueue_refused")
        self.assertFalse(calls)
        retried, calls = self.send(["accepted"], retry_pre_enqueue=True)
        self.assertEqual(retried["status"], "accepted")
        self.assertTrue(calls[0][1].endswith("-attempt-2"))
        unproven, _ = self.send([{"outcome": "pre_enqueue_refused"}], msgid="unproven")
        self.assertEqual(unproven["status"], "unknown")
        _, calls = self.send(["accepted"], msgid="unproven", retry_pre_enqueue=True)
        self.assertFalse(calls)

    def test_proven_refusal_or_unavailability_can_rebind_only_the_route(self):
        for status in ("unavailable", "pre_enqueue_refused"):
            with self.subTest(status=status):
                identity = "route-" + status
                first, old_calls = self.send([{"outcome": status, "proven_pre_enqueue": True}],
                                            msgid=identity, destinations=[self.primary])
                self.assertEqual(first["status"], status)
                for options in ({"message": "changed", "previous_destinations": [self.primary]},
                                {"previous_destinations": [self.reserve]}, {}):
                    with self.assertRaises(DispatchError):
                        self.send(["accepted"], msgid=identity, destinations=[self.reserve],
                                  retry_pre_enqueue=True, **options)
                other_actor = GroupActor(session_id=self.primary)
                with self.assertRaises(DispatchError):
                    dispatch(self.store, other_actor, self.group, identity, "hello", [self.reserve],
                             retry_pre_enqueue=True, previous_destinations=[self.primary])
                result, calls = self.send(["accepted"], msgid=identity, destinations=[self.reserve],
                                          retry_pre_enqueue=True, previous_destinations=[self.primary])
                self.assertEqual(result["status"], "accepted")
                self.assertEqual(result["destination"], self.reserve)
                self.assertNotEqual(calls[0][1], old_calls[0][1])
                self.assertTrue(calls[0][1].endswith("-attempt-2"))
                self.assertEqual(calls[0][2], old_calls[0][2])
                with self.assertRaises(DispatchError):
                    self.send(["accepted"], msgid=identity, destinations=[self.primary],
                              retry_pre_enqueue=True, previous_destinations=[self.reserve])
                _, repeated = self.send(["accepted"], msgid=identity, destinations=[self.reserve], retry_pre_enqueue=True)
                self.assertFalse(repeated)
        self.assertEqual(len(self.store.history(self.sender, self.group)["messages"]), 2)

    def test_uncertain_accepted_held_and_gate_outcomes_never_rebind_or_retry(self):
        for status in ("unknown", "accepted", "held", "gate_refused", "gate_expired"):
            with self.subTest(status=status):
                identity = "terminal-" + status
                self.send([status], msgid=identity, destinations=[self.primary])
                with self.assertRaises(DispatchError):
                    self.send(["accepted"], msgid=identity, destinations=[self.reserve],
                              retry_pre_enqueue=True, previous_destinations=[self.primary])
                cached, calls = self.send(["accepted"], msgid=identity, destinations=[self.primary], retry_pre_enqueue=True)
                self.assertEqual(cached["status"], status)
                self.assertFalse(calls)

    def test_membership_changed_before_first_enqueue_is_proven_non_delivery(self):
        group = self.store.get_group(self.sender, self.group)
        removed = {**group, "members": [member for member in group["members"] if member["session_id"] != self.primary]}
        with patch.object(self.store, "get_group", side_effect=[group, removed]):
            result, calls = self.send(["accepted"])
        self.assertEqual(result["status"], "pre_enqueue_refused")
        self.assertTrue(result["receipt"]["proven_pre_enqueue"])
        self.assertFalse(calls)
        self.assertEqual(len(self.store.history(self.sender, self.group)["messages"]), 1)
        result, calls = self.send(["accepted"], retry_pre_enqueue=True)
        self.assertEqual(result["status"], "accepted")
        self.assertTrue(calls[0][1].endswith("-attempt-2"))

    def test_membership_admission_error_is_typed_and_precedes_history(self):
        self.store.remove_member(self.admin, self.group, self.primary)
        with self.assertRaises(PreEnqueueRefusal):
            self.send(["accepted"])
        self.assertFalse(self.store.history(self.sender, self.group)["messages"])

    def test_real_native_wrapper_cached_gate_decisions_are_terminal_without_enqueue(self):
        spec = importlib.util.spec_from_file_location("fixture_terminal_gate", Path(__file__).resolve().parents[1] / "bin" / "mesh-comms.py")
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        env = {"MESH_COMMS_STATE": str(Path(self.tmp.name) / "terminal-comms"),
               "AGENT_FALLBACK_STATE": str(Path(self.tmp.name) / "fallback"),
               "PROJECT_DIRECTOR_GUARD_PID": "", "PROJECT_DIRECTOR_GUARD_CLAIM": "",
               "CLAUDE_BIN": str(Path(self.tmp.name) / "no-provider")}
        with patch.dict(os.environ, env):
            os.environ.pop("MESH_COMMS_REPLAY_FD", None)
            for status in ("refused", "expired"):
                with self.subTest(status=status):
                    identity = "cached-" + status
                    prompt = f"[Agent Mesh group {self.group}; message {identity}; from {self.sender.session_id}]\nUse the group history for shared context; post replies to the group history.\nhello"
                    correlation = "group-" + hashlib.sha256((self.group + "\0" + identity + "\0" + self.primary).encode()).hexdigest()[:32]
                    with gate.locked() as (db, _):
                        admission = gate.admit(db, {"kind": "native", "runtime": "claude", "destination": self.primary.split(":")[1],
                                                  "correlation": correlation, "message": prompt, "resume": False})
                        db.execute("UPDATE deliveries SET status=?,payload=NULL WHERE id=?", (status, admission["id"]))
                        db.commit()
                    result = dispatch(self.store, self.sender, self.group, identity, "hello", [self.primary])
                    self.assertEqual(result["status"], "gate_" + status)
                    with patch("mesh_group_dispatch.native_transport", side_effect=AssertionError("must not enqueue")) as transport:
                        # Explicit transport catches any accidental retry despite
                        # the default function binding at definition time.
                        repeated = dispatch(self.store, self.sender, self.group, identity, "hello", [self.primary],
                                            transport, retry_pre_enqueue=True)
                    self.assertEqual(repeated["status"], "gate_" + status)
                    transport.assert_not_called()

    def test_non_member_cannot_receive(self):
        with self.assertRaises(DispatchError):
            self.send(["accepted"], destinations=["codex:other"])

    def test_missing_inbox_is_proven_refusal_but_not_unavailability(self):
        receipt = '{"status":"blocked","agent":"claude","sessionId":"22222222-2222-4222-8222-222222222222",' \
                  '"correlationId":"c1","reason":"claude_managed_inbox_missing",' \
                  '"delivery":{"attempted":false}}'
        result = SimpleNamespace(returncode=78, stdout=receipt)
        with patch("mesh_group_dispatch.subprocess.run", return_value=result):
            outcome = native_transport("claude:22222222-2222-4222-8222-222222222222", "c1", "hi")
            self.assertEqual(outcome["outcome"], "pre_enqueue_refused")
            self.assertTrue(outcome["proven_pre_enqueue"])

    def test_held_native_gate_receipts_require_a_real_queued_or_delivered_status(self):
        for status, expected in (("refused", "gate_refused"), ("expired", "gate_expired"),
                                 ("unknown", "unknown"), ("send", "unknown"),
                                 ("unexpected", "unknown"), (None, "unknown"),
                                 ("queued", "held"), ("delivered", "held")):
            with self.subTest(status=status):
                receipt = {"held": True, "status": status, "agent": "claude",
                           "sessionId": self.primary.split(":")[1], "correlationId": "held-test"}
                with patch("mesh_group_dispatch.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=json.dumps(receipt))):
                    self.assertEqual(native_transport(self.primary, "held-test", "hello")["outcome"], expected)

    def test_bad_receipt_is_never_treated_as_proof(self):
        receipt = '{"status":"blocked","agent":"claude","sessionId":"other",' \
                  '"correlationId":"c1","delivery":{"attempted":false}}'
        result = SimpleNamespace(returncode=78, stdout=receipt)
        with patch("mesh_group_dispatch.subprocess.run", return_value=result):
            self.assertEqual(native_transport("claude:22222222-2222-4222-8222-222222222222", "c1", "hi")["outcome"], "unknown")

    def test_complete_free_ownership_and_refusal_allows_fallback(self):
        receipt = '{"status":"blocked","agent":"claude","sessionId":"22222222-2222-4222-8222-222222222222",' \
                  '"correlationId":"c1","delivery":{"attempted":false},' \
                  '"ownership":{"state":"free","writers":[],"discovery":{"complete":true}}}'
        with patch("mesh_group_dispatch.subprocess.run", return_value=SimpleNamespace(returncode=78, stdout=receipt)):
            self.assertEqual(native_transport("claude:22222222-2222-4222-8222-222222222222", "c1", "hi")["outcome"], "unavailable")

    def test_removed_fallback_is_not_sent_to(self):
        calls = []
        def transport(destination, correlation, prompt):
            calls.append(destination)
            self.store.remove_member(self.admin, self.group, self.reserve)
            return {"outcome": "unavailable"}
        result = dispatch(self.store, self.sender, self.group, "remove-test", "hello",
                          [self.primary, self.reserve], transport)
        self.assertEqual(result["status"], "pre_enqueue_refused")
        self.assertTrue(result["receipt"]["proven_pre_enqueue"])
        self.assertEqual(result["receipt"]["reason"], "membership_changed")
        self.assertEqual(calls, [self.primary])
        self.assertEqual(result["destination"], self.reserve)
        self.store.add_member(self.admin, self.group, self.reserve)
        cached, repeated = self.send(["accepted"], msgid="remove-test")
        self.assertFalse(repeated)
        self.assertEqual(cached["status"], "pre_enqueue_refused")
        self.assertEqual(cached["destination"], self.reserve)

    def test_intent_precedes_history_and_binds_destinations(self):
        with patch.object(self.store, "append_message", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.send(["accepted"], msgid="crash-test")
        with self.assertRaises(DispatchError):
            self.send(["accepted"], msgid="crash-test", destinations=[self.reserve])
        result, calls = self.send(["accepted"], msgid="crash-test", retry_unavailable=True)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(calls, [])

    def test_preexisting_message_is_not_sent_without_intent(self):
        self.store.append_message(self.sender, self.group, "hello", message_id="existing")
        with self.assertRaises(DispatchError):
            self.send(["accepted"], msgid="existing")

    def test_invalid_message_does_not_reserve_its_id(self):
        with self.assertRaises(DispatchError):
            self.send(["accepted"], message=" ", msgid="validation")
        result, calls = self.send(["accepted"], msgid="validation")
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(len(calls), 1)

    def test_malformed_nested_receipt_is_unknown(self):
        receipt = '{"status":"blocked","agent":"claude","sessionId":"22222222-2222-4222-8222-222222222222",' \
                  '"correlationId":"c1","delivery":[]}'
        with patch("mesh_group_dispatch.subprocess.run", return_value=SimpleNamespace(returncode=78, stdout=receipt)):
            self.assertEqual(native_transport("claude:22222222-2222-4222-8222-222222222222", "c1", "hi")["outcome"], "unknown")

    def test_invalid_destination_does_not_reserve_message_id(self):
        self.store.add_member(self.admin, self.group, "codex:not-a-uuid")
        with self.assertRaises(DispatchError):
            self.send(["accepted"], msgid="bad-target", destinations=["codex:not-a-uuid"])
        result, _ = self.send(["accepted"], msgid="bad-target")
        self.assertEqual(result["status"], "accepted")

    def test_manager_who_is_not_a_member_cannot_reserve(self):
        outsider = GroupActor(session_id="codex:44444444-4444-4444-8444-444444444444", manage=True)
        with self.assertRaises(DispatchError):
            dispatch(self.store, outsider, self.group, "outsider", "hello", [self.primary], lambda *x: None)
        result, _ = self.send(["accepted"], msgid="outsider")
        self.assertEqual(result["status"], "accepted")

    def test_invalid_unicode_does_not_reserve_id(self):
        with self.assertRaises(DispatchError):
            self.send(["accepted"], message="\ud800", msgid="invalid-unicode")
        result, _ = self.send(["accepted"], msgid="invalid-unicode")
        self.assertEqual(result["status"], "accepted")


if __name__ == "__main__":
    unittest.main()
