#!/usr/bin/env python3
"""Hermetic pending-queue, dedupe, and fail-safe checks for agent-waker.py."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch, Mock

SCRIPT = Path(__file__).resolve().parents[1] / "bin" / "agent-waker.py"
spec = importlib.util.spec_from_file_location("agent_waker", SCRIPT)
waker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(waker)

SESSION = "00000000-0000-4000-8000-000000000001"


class ResumeFlagTest(unittest.TestCase):
    def test_native_resume_is_opt_in_and_codex_only(self):
        with patch.object(waker.subprocess, 'run', return_value=Mock(returncode=0, stdout='{"status":"queued"}')) as run:
            waker.deliver('codex', SESSION, 'test', 'message', None, True, resume=True)
            self.assertIn('--resume', run.call_args[0][0])
            waker.deliver('codex', SESSION, 'test', 'message', None, True)
            self.assertNotIn('--resume', run.call_args[0][0])
            with self.assertRaises(ValueError):
                waker.deliver('claude', SESSION, 'test', 'message', None, resume=True)


class NativeReceiptTest(unittest.TestCase):
    def test_zero_exit_holds_and_invalid_receipts_keep_durable_pending(self):
        for receipt in ({'status': 'queued', 'held': True}, {'status': 'refused', 'held': True},
                        {'status': 'refused'}, None):
            with self.subTest(receipt=receipt), tempfile.TemporaryDirectory() as directory:
                state = Path(directory) / 'state.json'
                args = SimpleNamespace(state=str(state), job='observer', producer=['fixture'], producer_timeout=1,
                                       agent='codex', session=SESSION, managed_inbox_root=None,
                                       delivery_only=True, resume=True)
                with patch.object(waker, 'run_producer', return_value=([{'event': 'one'}], [])), \
                     patch.object(waker, 'record'), \
                     patch.object(waker.subprocess, 'run', return_value=Mock(returncode=0, stdout=json.dumps(receipt))), \
                     contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(waker.run(args), 3)
                saved = json.loads(state.read_text())
                self.assertEqual(len(saved['pending']), 1)
                self.assertNotIn('lastDelivery', saved)

    def test_queued_receipt_requires_every_recipient_and_correlation_binding(self):
        base = {'status': 'queued', 'agent': 'codex', 'sessionId': SESSION, 'correlationId': 'flight'}
        for key in ('agent', 'sessionId', 'correlationId'):
            for invalid in ({k: v for k, v in base.items() if k != key}, {**base, key: 'wrong'}):
                with self.subTest(key=key, invalid=invalid), patch.object(waker.subprocess, 'run',
                        return_value=Mock(returncode=0, stdout=json.dumps(invalid))):
                    self.assertEqual(waker.deliver('codex', SESSION, 'flight', 'message', None, True), 78)
        with patch.object(waker.subprocess, 'run', return_value=Mock(returncode=0, stdout=json.dumps(base))):
            self.assertEqual(waker.deliver('codex', SESSION, 'flight', 'message', None, True), 0)

    def test_result_mode_preserves_legal_json_body_with_queue_status(self):
        with patch.object(waker.subprocess, 'run', return_value=Mock(returncode=0, stdout='{"status":"queued"}')):
            self.assertEqual(waker.deliver('codex', SESSION, 'result', 'message', None), 0)
            self.assertEqual(waker.deliver('codex', SESSION, 'delivery', 'message', None, True), 78)

    def test_result_mode_preserves_plain_result_exit_contract(self):
        with patch.object(waker.subprocess, 'run', return_value=Mock(returncode=124, stdout='ordinary result')):
            self.assertEqual(waker.deliver('codex', SESSION, 'result', 'message', None), 124)
            self.assertEqual(waker.deliver('codex', SESSION, 'delivery', 'message', None, True), 78)


class InFlightTest(unittest.TestCase):
    def test_hold_restart_reuses_exact_envelope_and_delivered_ack_only_its_batch(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'state.json'
            # Existing pre-flight state upgrades without losing pending items.
            state.write_text(json.dumps({'schema': waker.SCHEMA, 'pending': [], 'errorSignature': None}))
            args = SimpleNamespace(state=str(state), job='observer', producer=['fixture'], producer_timeout=1,
                                   agent='codex', session=SESSION, managed_inbox_root=None,
                                   delivery_only=True, resume=True)
            calls = []
            def native(command, **kwargs):
                values = {command[i]: command[i+1] for i in range(len(command)-1) if command[i] in
                          ('--correlation-id', '--message', '--agent', '--session')}
                calls.append(values)
                return Mock(returncode=0, stdout=json.dumps({'held': True,
                    'status': 'delivered' if len(calls) == 3 else 'queued',
                    'agent': values['--agent'], 'sessionId': values['--session'],
                    'correlationId': values['--correlation-id']}))
            with patch.object(waker, 'record'), patch.object(waker.subprocess, 'run', side_effect=native), \
                 contextlib.redirect_stdout(io.StringIO()):
                for item in ({'id': 'first'}, {'id': 'later'}, {'id': 'later'}):
                    with patch.object(waker, 'run_producer', return_value=([item], [])):
                        code = waker.run(args)  # reloads disk each call, as after restart
            self.assertEqual(code, 0)
            self.assertEqual(calls[0], calls[1])
            self.assertEqual(calls[1], calls[2])
            saved = json.loads(state.read_text())
            self.assertEqual(saved['lastDelivery']['itemKeys'], [waker.item_key({'id': 'first'})])
            self.assertEqual([entry['item'] for entry in saved['pending']], [{'id': 'later'}])
            self.assertNotIn('inFlight', saved)

    def test_delivered_receipt_must_match_frozen_recipient_and_correlation(self):
        base = {'held': True, 'status': 'delivered', 'agent': 'codex', 'sessionId': SESSION, 'correlationId': 'flight'}
        for key in ('agent', 'sessionId', 'correlationId'):
            with self.subTest(key=key), patch.object(waker.subprocess, 'run',
                    return_value=Mock(returncode=0, stdout=json.dumps({**base, key: 'wrong'}))):
                self.assertEqual(waker.deliver('codex', SESSION, 'flight', 'message', None, True), 78)

    def test_terminal_flight_is_retired_and_next_run_sends_a_new_correlation(self):
        for status in ('expired', 'refused'):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                state = Path(directory) / 'state.json'
                args = SimpleNamespace(state=str(state), job='observer', producer=['fixture'], producer_timeout=1,
                                       agent='codex', session=SESSION, managed_inbox_root=None,
                                       delivery_only=True, resume=True)
                correlations = []
                def native(command, **kwargs):
                    correlation = command[command.index('--correlation-id') + 1]
                    correlations.append(correlation)
                    receipt = {'agent': 'codex', 'sessionId': SESSION, 'correlationId': correlation}
                    if len(correlations) == 1:
                        return Mock(returncode=0, stdout=json.dumps({**receipt, 'held': True, 'status': status}))
                    return Mock(returncode=0, stdout=json.dumps({**receipt, 'status': 'queued'}))
                with patch.object(waker, 'record'), patch.object(waker.subprocess, 'run', side_effect=native), \
                     contextlib.redirect_stdout(io.StringIO()):
                    with patch.object(waker, 'run_producer', return_value=([{'id': 'first'}], [])):
                        self.assertEqual(waker.run(args), 3)
                    saved = json.loads(state.read_text())
                    self.assertNotIn('inFlight', saved)
                    self.assertEqual(len(saved['pending']), 1)
                    with patch.object(waker, 'run_producer', return_value=([{'id': 'later'}], [])):
                        self.assertEqual(waker.run(args), 0)
                self.assertNotEqual(correlations[0], correlations[1])
                saved = json.loads(state.read_text())
                self.assertEqual(saved['pending'], [])
                self.assertEqual(len(saved['lastDelivery']['itemKeys']), 2)

    def test_terminal_error_only_flight_is_noop_once_the_error_clears(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'state.json'
            args = SimpleNamespace(state=str(state), job='observer', producer=['fixture'], producer_timeout=1,
                                   agent='codex', session=SESSION, managed_inbox_root=None,
                                   delivery_only=True, resume=True)
            def native(command, **kwargs):
                return Mock(returncode=0, stdout=json.dumps({'held': True, 'status': 'expired', 'agent': 'codex',
                    'sessionId': SESSION, 'correlationId': command[command.index('--correlation-id') + 1]}))
            with patch.object(waker, 'record'), patch.object(waker.subprocess, 'run', side_effect=native) as call, \
                 contextlib.redirect_stdout(io.StringIO()):
                with patch.object(waker, 'run_producer', return_value=([], [{'source': 'mail', 'error': 'down'}])):
                    self.assertEqual(waker.run(args), 3)
                with patch.object(waker, 'run_producer', return_value=([], [])):
                    self.assertEqual(waker.run(args), 0)
            self.assertEqual(call.call_count, 1)
            self.assertNotIn('inFlight', json.loads(state.read_text()))

    def test_terminal_receipt_must_match_frozen_recipient_and_correlation(self):
        base = {'held': True, 'status': 'expired', 'agent': 'codex', 'sessionId': SESSION, 'correlationId': 'flight'}
        with patch.object(waker.subprocess, 'run', return_value=Mock(returncode=0, stdout=json.dumps(base))):
            self.assertEqual(waker.deliver('codex', SESSION, 'flight', 'message', None, True), waker.DEAD_FLIGHT)
        for key in ('agent', 'sessionId', 'correlationId'):
            with self.subTest(key=key), patch.object(waker.subprocess, 'run',
                    return_value=Mock(returncode=0, stdout=json.dumps({**base, key: 'wrong'}))):
                self.assertEqual(waker.deliver('codex', SESSION, 'flight', 'message', None, True), 78)


class ManagedInboxTest(unittest.TestCase):
    def test_bundle_matches_executable_source(self):
        bundled = SCRIPT.parents[3] / "skills/agent-tmux/bin/agent-waker.py"
        self.assertEqual(SCRIPT.read_bytes(), bundled.read_bytes())
        for script in (SCRIPT, bundled):
            self.assertEqual(script.stat().st_mode & 0o111, 0o111)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "state.json"
        self.dead = self.root / f"{SESSION}.jsonl.unconfirmed.jsonl"
        self.transcript = self.root / "project" / f"{SESSION}.jsonl"
        self.transcript.parent.mkdir()
        env = patch.dict(os.environ, {"CLAUDE_SESSION_ROOT": str(self.root),
                                      "AGENT_RUNS_DIR": str(self.root / "runs")})
        env.start()
        self.addCleanup(env.stop)
        self.sent = []
        self.exit = 0
        fake = patch.object(waker, "deliver", side_effect=self.queue)
        fake.start()
        self.addCleanup(fake.stop)

    def queue(self, agent, session, correlation, message, root, delivery_only):
        self.sent.append({"schema": "agent-mesh.monitor-inbox.v1", "deliveryId": correlation,
                          "meshId": correlation, "prompt": message, "commsPermit": "fixture"})
        return self.exit

    def tick(self, *items, session=SESSION, code=0, errors=()):
        out = io.StringIO()
        with patch.object(waker, "run_producer", return_value=(list(items), list(errors))), contextlib.redirect_stdout(out):
            result = waker.main(["run", "--job", "observer", "--session", session, "--state", str(self.state),
                                 "--managed-inbox-root", str(self.root), "--delivery-only", "--", "fixture"])
        self.assertEqual(result, code)
        receipts = "".join(p.read_text() for p in (self.root / "runs").glob("*.jsonl"))
        for marker in ("private-item", "private-error"):
            self.assertNotIn(marker, out.getvalue() + receipts)
        return json.loads(out.getvalue())

    def dead_letter(self, *records):
        batch = ["AGENT_MESH_INBOX " + json.dumps(record) for record in records]
        with self.dead.open("a") as stream:
            print(json.dumps({"schema": "agent-mesh.inbox-unconfirmed.v1", "batch": batch}), file=stream)
        return batch

    def test_dead_letter_queues_one_cautious_alert_and_preserves_ack(self):
        self.tick("private-item", "other")
        original, = self.sent
        ack = json.loads(self.state.read_text())["lastDelivery"]
        self.tick()
        self.assertEqual(len(self.sent), 1)
        self.dead_letter({**original, "deliveryId": "unrelated", "meshId": "unrelated"})
        self.tick()
        self.assertEqual(len(self.sent), 1)
        self.dead_letter(original)
        self.assertEqual(self.tick()["outcome"], "acted")
        self.tick()
        self.assertEqual(len(self.sent), 2)
        alert = self.sent[1]
        self.assertNotEqual(alert["deliveryId"], original["deliveryId"])
        self.assertIn(original["deliveryId"], alert["prompt"])
        self.assertIn("may not have arrived", alert["prompt"])
        self.assertIn("already handled", alert["prompt"])
        self.assertIn('NEW "private-item"\nNEW "other"', alert["prompt"])
        self.assertNotIn("Act on these", alert["prompt"])
        self.assertEqual(json.loads(self.state.read_text())["lastDelivery"], ack)
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)

    def test_late_enqueue_of_full_batch_suppresses_alert(self):
        self.tick("private-item")
        batch = self.dead_letter({"prompt": "other"}, self.sent[0])
        message = waker.inbox.delivery_message(SESSION, batch)
        self.transcript.write_text(json.dumps({"type": "queue-operation", "operation": "enqueue",
                                               "content": "<wrapper>" + message + "</wrapper>"}) + "\n")
        self.assertEqual(self.tick()["outcome"], "noop")
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(json.loads(self.state.read_text())["recentDeliveries"])

    def test_partial_record_and_unrelated_enqueue_do_not_confirm(self):
        self.tick("private-item")
        self.dead.write_text('broken\n{"batch":null}\n')
        batch = self.dead_letter(self.sent[0])
        self.transcript.write_text(json.dumps({"type": "queue-operation", "operation": "enqueue",
                                               "content": batch[0]}) + "\n")
        self.tick()
        self.assertEqual(len(self.sent), 2)

    def test_history_evicts_oldest_delivery(self):
        with patch.object(waker, "record"):
            for index in range(waker.MAX_RECENT + 1):
                self.tick(index)
        recent = json.loads(self.state.read_text())["recentDeliveries"]
        self.assertEqual(len(recent), waker.MAX_RECENT)
        self.assertNotIn(self.sent[0]["deliveryId"], recent)
        self.assertIn(self.sent[-1]["deliveryId"], recent)

    def test_dead_lettered_alert_fails_once_without_loop(self):
        self.tick("private-item")
        self.dead_letter(self.sent[0])
        self.tick()
        self.dead_letter(self.sent[1])
        self.assertEqual(self.tick(code=4)["outcome"], "alert-unconfirmed")
        runs = next((self.root / "runs").glob("*.jsonl"))
        self.assertEqual(json.loads(runs.read_text().splitlines()[-1])["outcome"], "failed")
        self.assertEqual(self.tick()["outcome"], "noop")
        self.assertEqual(len(self.sent), 2)

    def test_old_state_and_second_wake_before_dead_letter(self):
        self.state.write_text(json.dumps({"schema": waker.SCHEMA, "pending": [],
                                          "lastDelivery": {"correlationId": "legacy"}}))
        self.tick("first")
        self.tick("second")
        self.dead_letter(self.sent[0])
        self.tick(session="00000000-0000-4000-8000-000000000002")
        self.assertEqual(len(self.sent), 2)
        self.tick()
        self.assertIn('NEW "first"', self.sent[2]["prompt"])
        self.assertNotIn('NEW "second"', self.sent[2]["prompt"])
        self.dead_letter(self.sent[1])
        self.tick()
        self.assertIn('NEW "second"', self.sent[3]["prompt"])

    def test_held_alert_reuses_id_and_leaves_new_work_pending(self):
        self.tick("first")
        self.dead_letter(self.sent[0])
        self.exit = 78
        self.tick("later", code=3)
        self.exit = 0
        self.tick()
        self.assertEqual(self.sent[1], self.sent[2])
        self.tick()
        self.assertIn('NEW "later"', self.sent[3]["prompt"])
        self.assertEqual(len(self.sent), 4)

    def test_terminal_alert_rotates_only_id_until_accepted_once(self):
        self.tick("private-item")
        original, = self.sent
        ack = json.loads(self.state.read_text())["lastDelivery"]
        self.dead_letter(original)
        self.exit = 78
        self.tick(code=3)
        self.exit = 79
        self.tick(code=3)
        self.assertEqual(self.sent[1], self.sent[2])
        self.exit = 0
        self.assertEqual(self.tick()["outcome"], "acted")
        self.assertEqual(self.tick()["outcome"], "noop")
        self.assertEqual(len(self.sent), 4)
        self.assertEqual(self.sent[1]["prompt"], self.sent[3]["prompt"])
        self.assertNotEqual(self.sent[1]["deliveryId"], self.sent[3]["deliveryId"])
        saved = json.loads(self.state.read_text())
        self.assertEqual(saved["lastDelivery"], ack)
        self.assertEqual(list(saved["recentDeliveries"]), [self.sent[3]["deliveryId"]])
        self.assertNotIn("inFlight", saved)

    def test_repeated_terminal_alerts_keep_one_frozen_message(self):
        self.tick("private-item")
        self.dead_letter(self.sent[0])
        self.exit = 79
        for _ in range(5):
            self.tick(code=3)
            saved = json.loads(self.state.read_text())
            self.assertFalse(saved["recentDeliveries"])
            flight = saved["inFlight"]
            self.assertEqual(flight["alertFor"], self.sent[0]["deliveryId"])
            self.assertEqual(flight["message"], self.sent[1]["prompt"])
            self.assertNotIn(flight["correlationId"], {r["deliveryId"] for r in self.sent})
        self.assertEqual(len({r["deliveryId"] for r in self.sent}), 6)

    def test_receipt_after_freeze_does_not_cancel_held_alert(self):
        self.tick("private-item")
        batch = self.dead_letter(self.sent[0])
        self.exit = 78
        self.tick(code=3)
        self.transcript.write_text(json.dumps({"type": "queue-operation", "operation": "enqueue",
                                               "content": waker.inbox.delivery_message(SESSION, batch)}))
        self.exit = 0
        self.tick()
        self.assertEqual(self.sent[1], self.sent[2])
        self.assertEqual(self.tick()["outcome"], "noop")

    def test_error_only_and_mixed_alerts_preserve_error_lines_once(self):
        for items in ((), ("private-item",)):
            with self.subTest(items=items):
                self.tick(*items, errors=["private-error"])
                original = self.sent[-1]
                self.dead_letter(original)
                self.assertEqual(self.tick()["outcome"], "acted")
                alert = self.sent[-1]["prompt"]
                self.assertIn(original["deliveryId"], alert)
                self.assertEqual(alert.count('ERROR "private-error"'), 1)
                self.assertEqual('NEW "private-item"' in alert, bool(items))
                self.assertEqual(self.tick()["outcome"], "noop")

    def test_transient_errors_survive_alert_and_exit_four(self):
        self.tick("private-item")
        self.dead_letter(self.sent[0])
        self.tick(errors=["private-error-a"])
        self.dead_letter(self.sent[1])
        self.tick(errors=["private-error-b"], code=4)
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        for _ in range(2):
            self.tick()
        prompts = "\n".join(record["prompt"] for record in self.sent[2:])
        for suffix in ("a", "b"):
            self.assertEqual(prompts.count(f'ERROR "private-error-{suffix}"'), 1)
        self.assertEqual(self.tick()["outcome"], "noop")
        self.assertNotIn("private-error", self.state.read_text())

    def test_held_alert_deduplicates_deferred_error_until_accepted(self):
        self.tick("private-item")
        self.dead_letter(self.sent[0])
        self.exit = 78
        for _ in range(3):
            self.tick(errors=["private-error"], code=3)
            self.assertNotIn("private-error", self.sent[-1]["prompt"])
            self.assertEqual(self.state.read_text().count("private-error"), 1)
        self.exit = 0
        self.tick()
        self.tick("later")
        self.assertIn('ERROR "private-error"', self.sent[-1]["prompt"])
        self.assertIn('NEW "later"', self.sent[-1]["prompt"])
        self.assertEqual(self.tick()["outcome"], "noop")

    def test_deferred_errors_are_bounded_and_report_overflow(self):
        self.tick("private-item")
        self.dead_letter(self.sent[0])
        self.exit = 78
        with patch.object(waker, "MAX_RECENT", 1), patch.object(waker, "MAX_LISTED", 1):
            self.tick(errors=["private-error" * 100, "extra"], code=3)
            self.tick(errors=["second"], code=3)
            self.tick(errors=["third"], code=3)
        queued = json.loads(self.state.read_text())["pendingErrors"]
        self.assertEqual(len(queued), 2)
        self.exit = 0
        self.tick()
        self.tick()
        self.assertIn("1 additional source errors omitted", self.sent[-1]["prompt"])
        self.assertEqual(len(self.sent[-1]["prompt"].splitlines()[1]), len("ERROR ") + waker.MAX_LINE)
        self.tick()
        self.assertIn("exceeded the queue limit", self.sent[-1]["prompt"])
        self.assertEqual(self.tick()["outcome"], "noop")

    def test_unreadable_dead_letters_do_not_block_new_items(self):
        self.tick("first")
        self.dead.mkdir()
        summary = self.tick("private-item")
        self.assertEqual(summary["outcome"], "acted")
        self.assertTrue(summary["detectionFailed"])
        self.assertIn('NEW "private-item"', self.sent[-1]["prompt"])
        self.assertEqual(len(json.loads(self.state.read_text())["recentDeliveries"]), 2)

    def test_invalid_transcript_does_not_block_normal_delivery(self):
        self.tick("first")
        self.dead_letter(self.sent[0])
        self.transcript.write_bytes(b"\xff")
        summary = self.tick("private-item")
        self.assertTrue(summary["detectionFailed"])
        self.assertIn('NEW "private-item"', self.sent[-1]["prompt"])
        self.transcript.write_text("")
        self.tick()
        self.assertIn(self.sent[0]["deliveryId"], self.sent[-1]["prompt"])


class AgentWakerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "state.json"
        environment = patch.dict(os.environ, {"AGENT_RUNS_DIR": str(self.root / "runs")})
        environment.start()
        self.addCleanup(environment.stop)
        self.sent = []
        self.delivery_exit = 124
        deliver = patch.object(waker, "deliver", side_effect=self.fake_deliver)
        deliver.start()
        self.addCleanup(deliver.stop)

    def fake_deliver(self, agent, session, correlation, message, inbox_root, delivery_only=False):
        self.sent.append(message)
        return self.delivery_exit

    def tick(self, report=None, raw=None):
        body = raw if raw is not None else json.dumps(report)
        producer = [sys.executable, "-c", f"print({body!r})"]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = waker.main(["run", "--job", "daily", "--session", SESSION, "--state", str(self.state),
                               "--", *producer])
        return code, json.loads(out.getvalue())

    def receipts(self):
        return [json.loads(line)["outcome"] for path in sorted((self.root / "runs").glob("*.jsonl"))
                for line in path.read_text().splitlines()]

    def test_nothing_new_does_not_wake(self):
        code, result = self.tick({"new": [], "errors": []})
        self.assertEqual((code, result["outcome"], self.sent), (0, "noop", []))
        self.assertEqual(self.receipts(), ["noop"])

    def test_new_item_wakes_once_and_clears_pending(self):
        item = {"source": "email:work", "id": "m1"}
        code, result = self.tick({"new": [item], "errors": []})
        self.assertEqual((code, result["outcome"], len(self.sent)), (0, "acted", 1))
        self.assertIn('"id": "m1"', self.sent[0])
        self.assertEqual(json.loads(self.state.read_text())["pending"], [])
        self.assertTrue(json.loads(self.state.read_text())["lastDelivery"]["itemKeys"])
        self.tick({"new": [], "errors": []})
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.receipts(), ["acted", "noop"])

    def test_refused_delivery_keeps_items_for_next_run(self):
        self.delivery_exit = 78
        code, result = self.tick({"new": [{"id": "m1"}], "errors": []})
        self.assertEqual((code, result["outcome"]), (3, "blocked"))
        self.delivery_exit = 0
        code, result = self.tick({"new": [{"id": "m2"}, {"id": "m1"}], "errors": []})
        self.assertEqual((result["outcome"], result["pending"]), ("acted", 2))
        self.assertIn('"id": "m1"', self.sent[-1])
        self.assertNotIn('"id": "m2"', self.sent[-1])
        self.assertEqual(len(json.loads(self.state.read_text())["pending"]), 1)
        self.tick({"new": [], "errors": []})
        self.assertIn('"id": "m2"', self.sent[-1])

    def test_items_past_the_listing_limit_stay_pending_for_the_next_wake(self):
        items = [{"id": f"m{index}"} for index in range(waker.MAX_LISTED + 5)]
        code, result = self.tick({"new": items, "errors": []})
        self.assertEqual((code, result["outcome"]), (0, "acted"))
        self.assertIn(f'"id": "m{waker.MAX_LISTED - 1}"', self.sent[0])
        self.assertNotIn(f'"id": "m{waker.MAX_LISTED}"', self.sent[0])
        self.assertNotIn("--peek", self.sent[0])
        saved = json.loads(self.state.read_text())
        self.assertEqual(len(saved["pending"]), 5)
        self.assertEqual(len(saved["lastDelivery"]["itemKeys"]), waker.MAX_LISTED)
        self.tick({"new": [], "errors": []})
        self.assertIn(f'"id": "m{waker.MAX_LISTED + 4}"', self.sent[1])
        self.assertEqual(json.loads(self.state.read_text())["pending"], [])

    def test_same_error_wakes_only_once_until_it_changes(self):
        error = {"source": "linkedin", "error": "login redirect"}
        self.tick({"new": [], "errors": [error]})
        self.tick({"new": [], "errors": [error]})
        self.assertEqual(len(self.sent), 1)
        self.tick({"new": [], "errors": []})
        self.tick({"new": [], "errors": [error]})
        self.assertEqual(len(self.sent), 2)

    def test_broken_producer_is_delivered_not_dropped(self):
        code, result = self.tick(raw="not json")
        self.assertEqual((code, result["outcome"]), (0, "acted"))
        self.assertIn("producer", self.sent[0])

    def test_unreadable_state_wakes_and_resets(self):
        self.state.write_text("{broken")
        code, result = self.tick({"new": [], "errors": []})
        self.assertEqual(result["outcome"], "acted")
        self.assertIn("waker-state", self.sent[0])
        self.assertEqual(json.loads(self.state.read_text())["pending"], [])


class RetireTest(unittest.TestCase):
    OLD = {"agent": "claude", "session": SESSION, "inboxRoot": None, "deliveryOnly": True, "resume": False}

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "job.json"
        self.backup = self.root / "backup.json"
        environment = patch.dict(os.environ, {"AGENT_RUNS_DIR": str(self.root / "runs"),
                                              "XDG_STATE_HOME": str(self.root / "xdg")})
        environment.start()
        self.addCleanup(environment.stop)

    def seed(self, flight=None, **extra):
        items = [{"id": "old-1"}, {"id": "old-2"}]
        pending = [{"key": waker.item_key(item), "item": item} for item in items]
        state = {"schema": waker.SCHEMA, "pending": pending, "errorSignature": None, "pendingErrors": {},
                 "lastDelivery": {"correlationId": "earlier", "at": 1, "itemKeys": ["k"]},
                 "recentDeliveries": {"earlier": {"recipient": self.OLD, "alertFor": None}},
                 "inFlight": {"correlationId": "waker-job-old", "recipient": self.OLD, "errorSignature": None,
                              "message": waker.compose("job", pending[:1], []),
                              "itemKeys": [pending[0]["key"]], **(flight or {})}, **extra}
        self.state.write_text(json.dumps(state))
        return state

    def digest(self):
        return hashlib.sha256(self.state.read_bytes()).hexdigest()

    def files(self):
        return {str(path): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

    def call(self, *extra):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), \
             patch.object(waker, "deliver", side_effect=AssertionError("delivered")), \
             patch.object(waker, "run_producer", side_effect=AssertionError("producer ran")):
            code = waker.main(["retire", "--job", "job", "--state", str(self.state), *extra])
        return code, json.loads(output.getvalue())

    def apply(self, *extra, digest=None):
        return self.call("--expect-sha256", digest or self.digest(), "--reason", "recipient is gone",
                         "--backup", str(self.backup), "--apply", *extra)

    def assert_refused(self, reason, *extra, digest=None, code=3):
        before = self.state.read_bytes()
        actual, result = self.apply(*extra, digest=digest)
        self.assertEqual(actual, code)
        self.assertIn(reason, " ".join(result["reasons"]))
        self.assertEqual(self.state.read_bytes(), before)
        self.assertFalse((self.root / "runs").exists())
        return result

    def test_dry_run_reports_everything_and_writes_nothing(self):
        state = self.seed()
        before = self.files()
        code, result = self.call()
        self.assertEqual((code, result["outcome"], result["wouldRefuse"]), (0, "dry-run", []))
        self.assertEqual((result["sha256"], result["pending"]), (self.digest(), 2))
        self.assertEqual((result["correlationId"], result["recipient"]), ("waker-job-old", self.OLD))
        self.assertEqual(result["wouldRemove"], {"items": state["pending"], "inFlight": state["inFlight"]})
        self.assertEqual(self.files(), before)

    def test_apply_backs_up_then_removes_only_the_queue(self):
        state = self.seed()
        old, raw = self.digest(), self.state.read_bytes()
        self.addCleanup(os.umask, os.umask(0))
        code, result = self.apply()
        self.assertEqual((code, result["outcome"], result["note"]), (0, "retired", "retired, not delivered"))
        self.assertEqual((result["oldSha256"], result["newSha256"]), (old, self.digest()))
        self.assertEqual((result["correlationId"], result["backup"]), ("waker-job-old", str(self.backup)))
        self.assertEqual(self.backup.read_bytes(), raw)
        self.assertEqual(self.backup.stat().st_mode & 0o777, 0o600)
        saved = json.loads(self.state.read_text())
        del state["inFlight"]
        self.assertEqual(saved, {**state, "pending": []})
        receipts = [json.loads(line) for path in (self.root / "runs").glob("*.jsonl")
                    for line in path.read_text().splitlines()]
        self.assertEqual([(row["job"], row["outcome"], row["trigger"], row["session"]) for row in receipts],
                         [("job.retire", "acted", "manual", SESSION)])
        prefix = "retired, not delivered: 2 item(s) "
        self.assertTrue(receipts[0]["note"].startswith(prefix))
        self.assertEqual(json.loads(receipts[0]["note"].removeprefix(prefix)), {
            "flight": "waker-job-old", "oldSha256": old, "newSha256": self.digest(),
            "backup": str(self.backup), "acknowledgedErrors": [], "reason": "recipient is gone"})
        self.assertEqual(result["receipt"], "recorded")

    def test_missing_receipt_helper_is_refused_before_the_backup(self):
        self.seed()
        with patch.object(waker, "RECEIPT_HELPER", self.root / "absent.py"):
            self.assertIn("receipt helper is missing", self.call()[1]["wouldRefuse"][0])
            self.assert_refused("receipt helper is missing")
        self.assertFalse(self.backup.exists())

    def test_failed_receipt_after_retirement_is_reported(self):
        def unusable():
            (self.root / "runs").write_text("not a folder")
            return contextlib.nullcontext()

        for name, broken in (("helper fails", unusable),
                             ("helper cannot start", lambda: patch.object(
                                 waker.subprocess, "run", side_effect=OSError("no process")))):
            with self.subTest(name):
                self.backup.unlink(missing_ok=True)
                self.seed()
                old = self.digest()
                with broken():
                    code, result = self.apply()
                self.assertEqual((code, result["outcome"], result["receipt"]), (4, "retired", "failed"))
                self.assertEqual((result["oldSha256"], result["newSha256"]), (old, self.digest()))
                self.assertNotEqual(old, self.digest())
                self.assertEqual(result["backup"], str(self.backup))
                self.assertEqual(json.loads(self.state.read_text())["pending"], [])

    def test_symlinked_backup_folder_is_refused(self):
        self.seed()
        real = self.root / "real"
        real.mkdir()
        (self.root / "link").symlink_to(real)
        self.backup = self.root / "link" / "backup.json"
        self.assert_refused("backup folder is a symlink")
        with patch.object(waker.Path, "is_symlink", return_value=False):
            self.assert_refused("backup failed", code=4)
        self.assertEqual(list(real.iterdir()), [])

    def test_apply_requires_digest_reason_and_backup(self):
        self.seed()
        before = self.files()
        complete = {"--expect-sha256": self.digest(), "--reason": "why", "--backup": str(self.backup)}
        for missing in complete:
            for blank in ([], [missing, ""]):
                options = [part for pair in complete.items() if pair[0] != missing for part in pair] + blank
                with self.subTest(missing=missing, blank=blank), contextlib.redirect_stderr(io.StringIO()), \
                     self.assertRaises(SystemExit):
                    self.call("--apply", *options)
        self.assertEqual(self.files(), before)

    def test_wrong_digest_is_refused_before_a_backup(self):
        self.seed()
        self.assert_refused("digest differs", digest="0" * 64)
        self.assertFalse(self.backup.exists())

    def test_state_changed_while_taking_the_lock_is_refused(self):
        self.seed()
        reviewed, real = self.digest(), waker.locked

        @contextlib.contextmanager
        def late(path):
            with real(path) as acquired:
                self.seed(errorSignature="changed")
                yield acquired

        with patch.object(waker, "locked", late):
            code, result = self.apply(digest=reviewed)
        self.assertEqual(code, 3)
        self.assertIn("digest differs", result["reasons"][0])
        self.assertEqual(len(json.loads(self.state.read_text())["pending"]), 2)
        self.assertFalse(self.backup.exists())

    def test_busy_lock_is_refused(self):
        self.seed()
        with waker.locked(self.state) as acquired:
            self.assertTrue(acquired)
            self.assert_refused("holds the lock")
        self.assertFalse(self.backup.exists())

    def test_existing_or_symlinked_backup_is_refused(self):
        self.seed()
        self.backup.write_text("keep")
        self.assert_refused("backup path already exists")
        self.assertEqual(self.backup.read_text(), "keep")
        self.backup.unlink()
        self.backup.symlink_to(self.root / "elsewhere.json")
        self.assert_refused("backup path already exists")
        self.assertFalse((self.root / "elsewhere.json").exists())

    def test_backup_created_after_the_check_is_not_overwritten(self):
        self.seed()
        self.backup.symlink_to(self.root / "elsewhere.json")
        with patch.object(waker.os.path, "lexists", return_value=False):
            self.assert_refused("backup path already exists")
        self.assertTrue(self.backup.is_symlink())
        self.assertFalse((self.root / "elsewhere.json").exists())

    def test_missing_or_malformed_state_is_refused_untouched(self):
        code, result = self.apply(digest="0" * 64)
        self.assertEqual((code, self.files()), (3, {}))
        good = self.seed()
        flight = good["inFlight"]
        for raw in ("{broken", "[]", b"\xff", *(json.dumps({**good, **change}) for change in (
                {"schema": "agent-mesh.waker-state.v2"}, {"schema": None}, {"pending": {}}, {"pending": ["x"]},
                {"pendingErrors": []}, {"pendingErrors": {"sig": "text"}}, {"inFlight": []}, {"inFlight": {}},
                {"inFlight": {**flight, "recipient": None}}, {"inFlight": {**flight, "errorSignature": 1}}))):
            with self.subTest(raw=raw):
                self.state.write_bytes(raw if isinstance(raw, bytes) else raw.encode())
                self.assert_refused("unreadable state")
                self.assertFalse(self.backup.exists())

    def test_queue_of_stale_items_and_one_flight_ends_with_nothing_set(self):
        self.seed()
        self.assertEqual(self.apply()[0], 0)
        saved = json.loads(self.state.read_text())
        self.assertEqual(saved["pending"], [])
        self.assertNotIn("inFlight", saved)
        for field in ("outbox", "blocked", "awaitingReceipt", "errorSignature", "pendingErrors"):
            self.assertFalse(saved.get(field), field)

    def test_unknown_fields_are_refused_and_named(self):
        for field in ("outbox", "blocked", "awaitingReceipt", "somethingNew"):
            for value in ({"id": "unread"}, {}, None):
                with self.subTest(field=field, value=value):
                    self.seed(**{field: value})
                    self.assert_refused(f"unknown to this version: {field}")
                    self.assertFalse(self.backup.exists())
        self.seed(flight={"requireReceipt": True})
        self.assert_refused("unknown to this version: inFlight.requireReceipt")

    def test_delivered_error_signature_is_reported_and_kept(self):
        self.seed(errorSignature="seen")
        code, result = self.apply()
        self.assertEqual((code, result["errorSignature"]), (0, "seen"))
        self.assertEqual(json.loads(self.state.read_text())["errorSignature"], "seen")

    def test_empty_queue_is_refused(self):
        self.seed(pending=[], inFlight=None)
        self.assert_refused("nothing to retire")

    def test_pending_errors_must_be_named_and_are_kept(self):
        errors = {"sig-a": ["ERROR a"], "sig-b": ["ERROR b"]}
        self.seed(pendingErrors=errors)
        self.assertIn("sig-a, sig-b", self.call()[1]["wouldRefuse"][0])
        self.assert_refused("sig-b", "--acknowledge-error", "sig-a")
        self.assert_refused("not in the state: typo", "--acknowledge-error", "sig-a",
                            "--acknowledge-error", "sig-b", "--acknowledge-error", "typo")
        code, result = self.apply("--acknowledge-error", "sig-a", "--acknowledge-error", "sig-b")
        self.assertEqual((code, result["keptErrors"], result["flightError"]), (0, ["sig-a", "sig-b"], None))
        self.assertEqual(json.loads(self.state.read_text())["pendingErrors"], errors)

    def test_error_carried_by_the_flight_must_be_named(self):
        for flight, name in (({"errorSignature": "sig"}, "sig"),
                             ({"alertFor": "original", "itemKeys": [], "message": "alert\nERROR lost"}, "original")):
            with self.subTest(name=name):
                self.backup.unlink(missing_ok=True)
                self.seed(flight=flight)
                self.assertEqual(self.call()[1]["flightError"], name)
                before = self.state.read_bytes()
                code, result = self.apply()
                self.assertEqual((code, self.state.read_bytes()), (3, before))
                self.assertIn(name, result["reasons"][0])
                code, result = self.apply("--acknowledge-error", name)
                self.assertEqual((code, result["flightError"]), (0, name))
                receipt = next((self.root / "runs").glob("*.jsonl")).read_text().splitlines()[-1]
                self.assertIn(f'"acknowledgedErrors": ["{name}"]', json.loads(receipt)["note"])

    def test_failed_backup_leaves_the_state_unchanged_and_no_partial_file(self):
        self.seed()
        with patch.object(waker.os, "fsync", side_effect=OSError("disk full")):
            self.assert_refused("backup failed", code=4)
        self.assertFalse(self.backup.exists())
        self.backup = self.root / "missing" / "backup.json"
        self.assert_refused("backup failed", code=4)

    def test_failed_state_write_reports_the_backup(self):
        self.seed()
        raw = self.state.read_bytes()
        with patch.object(waker, "save_state", side_effect=OSError("disk full")):
            result = self.assert_refused("state write failed", code=4)
        self.assertEqual(result["backup"], str(self.backup))
        self.assertEqual(self.backup.read_bytes(), raw)

    def test_new_recipient_is_blocked_before_and_gets_only_new_items_after(self):
        self.seed()
        replacement = "00000000-0000-4000-8000-000000000002"
        args = SimpleNamespace(state=str(self.state), job="job", producer=["fixture"], producer_timeout=1,
                               agent="claude", session=replacement, managed_inbox_root=None,
                               delivery_only=True, resume=False)

        def run(new):
            with patch.object(waker, "run_producer", return_value=(new, [])), \
                 patch.object(waker, "deliver", return_value=0) as deliver, \
                 contextlib.redirect_stdout(io.StringIO()):
                return waker.run(args), deliver

        code, deliver = run([])
        self.assertEqual(code, 3)
        deliver.assert_not_called()
        self.assertEqual(self.apply()[0], 0)
        code, deliver = run([{"id": "new"}])
        self.assertEqual(code, 0)
        self.assertEqual(deliver.call_args[0][1], replacement)
        self.assertIn('"id": "new"', deliver.call_args[0][3])
        self.assertNotIn("old-", deliver.call_args[0][3])


if __name__ == "__main__":
    unittest.main()
