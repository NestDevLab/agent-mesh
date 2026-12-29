#!/usr/bin/env python3
"""Hermetic pending-queue, dedupe, and fail-safe checks for agent-waker.py."""
import contextlib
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
                with patch.object(waker, 'run_producer', return_value=([{'event': 'one'}], [], None)), \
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
                    with patch.object(waker, 'run_producer', return_value=([item], [], None)):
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
                    with patch.object(waker, 'run_producer', return_value=([{'id': 'first'}], [], None)):
                        self.assertEqual(waker.run(args), 3)
                    saved = json.loads(state.read_text())
                    self.assertNotIn('inFlight', saved)
                    self.assertEqual(len(saved['pending']), 1)
                    with patch.object(waker, 'run_producer', return_value=([{'id': 'later'}], [], None)):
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
                with patch.object(waker, 'run_producer', return_value=([], [{'source': 'mail', 'error': 'down'}], None)):
                    self.assertEqual(waker.run(args), 3)
                with patch.object(waker, 'run_producer', return_value=([], [], None)):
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

    def tick(self, *items, session=SESSION, code=0, errors=(), require=False):
        out = io.StringIO()
        with patch.object(waker, "run_producer", return_value=(list(items), list(errors), None)), contextlib.redirect_stdout(out):
            result = waker.main(["run", "--job", "observer", "--session", session, "--state", str(self.state),
                                 "--managed-inbox-root", str(self.root), "--delivery-only", *(["--require-inbox-receipt"] if require else []), "--", "fixture"])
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

    def test_timeout_remains_observable_across_session_change_and_new_wakes(self):
        with patch.object(waker, "MAX_RECENT", 1):
            self.tick({"id":"one","source":"list"}, require=True)
            self.tick({"id":"two","source":"list"}, require=True)
            self.assertEqual(len(json.loads(self.state.read_text())["awaitingReceipt"]), 2)
        with patch.object(waker.time, "time", return_value=waker.time.time()+700):
            result = self.tick(session="00000000-0000-4000-8000-000000000002", require=True, code=4)
        self.assertEqual(result["outcome"], "receipt-overdue")
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(len(json.loads(self.state.read_text())["awaitingReceipt"]), 2)

    def test_removing_receipt_mode_with_outstanding_work_fails_visibly(self):
        self.tick("private-item", require=True)
        before = self.state.read_bytes()
        self.assert_receipt_guard()
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(len(self.sent), 1)
        self.enqueue(self.sent[0])
        self.tick(require=True)
        self.tick()
        self.assertEqual(len(self.sent), 1)

    def assert_receipt_guard(self):
        with patch.object(waker, "run_producer") as producer, contextlib.redirect_stdout(io.StringIO()):
            code = waker.main(["run", "--job", "observer", "--session", SESSION, "--state", str(self.state),
                               "--managed-inbox-root", str(self.root), "--delivery-only", "--", "fixture"])
        self.assertEqual(code, 4)
        producer.assert_not_called()

    def test_receipt_only_frozen_flight_prevents_legacy_producer(self):
        self.exit = 3
        self.tick("private-item", require=True, code=3)
        before = self.state.read_bytes()
        frozen = json.loads(before)
        self.assertFalse(frozen.get("awaitingReceipt"))
        self.assertTrue(frozen["inFlight"]["requireReceipt"])
        self.assert_receipt_guard()
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(len(self.sent), 1)

    def test_unreadable_receipt_state_cannot_advance_producer(self):
        for raw in ("{", "[]", '{"pending":[],"awaitingReceipt":42}'):
            self.state.write_text(raw)
            with patch.object(waker, "run_producer") as produce, contextlib.redirect_stdout(io.StringIO()):
                code = waker.main(["run","--job","observer","--session",SESSION,"--state",str(self.state),
                                   "--managed-inbox-root",str(self.root),"--delivery-only","--require-inbox-receipt",
                                   "--","fixture"])
                self.assertEqual(code,4)
                produce.assert_not_called()
            self.assertEqual(self.state.read_text(),raw)
        self.assertFalse(self.sent)

    def test_batch_ack_means_durable_custody_even_when_transport_refuses(self):
        self.exit = 3
        with patch.object(waker, "run_producer", return_value=([{"id":"one"}], [], "report-id")), \
             contextlib.redirect_stdout(io.StringIO()):
            code = waker.main(["run","--job","observer","--session",SESSION,"--state",str(self.state),
                               "--managed-inbox-root",str(self.root),"--delivery-only","--require-inbox-receipt",
                               "--","fixture"])
        state = json.loads(self.state.read_text())
        self.assertEqual(code,3)
        self.assertEqual(state["producerAck"], "report-id")
        self.assertEqual(state["pending"][0]["item"], {"id":"one"})
        self.assertNotIn("lastReceipt",state)

    def test_distinct_observations_and_long_payload_survive_until_receipt(self):
        item = {"source":"list", "preview":"z" * 800, "id":"ref", "observationId":"first"}
        later = {**item,"observationId":"second"}
        self.tick(item, require=True)
        self.tick(item, later, require=True)
        self.tick(later, require=True)
        self.assertEqual(len(self.sent), 2)
        waiting = json.loads(self.state.read_text())["awaitingReceipt"]
        for sent, expected in zip(self.sent, (item, later)):
            self.assertEqual(waiting[sent["deliveryId"]]["items"], [expected])
            row = next(line for line in sent["prompt"].splitlines() if line.startswith("NEW "))
            ref = json.loads(row[4:])
            self.assertEqual(ref["version"], waker.item_key(expected))
            self.assertEqual(ref["observationId"], expected["observationId"])
            self.assertEqual(ref["id"], "ref")

    def test_durable_receipts_require_the_exact_enqueued_batch(self):
        item = {"source": "mail", "mailbox": "a", "id": "1"}
        self.tick(item, require=True)
        self.tick(item, require=True)
        first, = self.sent
        batch = self.dead_letter(first)
        self.tick(require=True)
        retry = self.sent[1]
        self.dead_letter(retry)
        self.tick(require=True)
        self.assertEqual(len(self.sent), 2)
        original = first["deliveryId"]
        state = json.loads(self.state.read_text())
        self.assertIn(original, state["awaitingReceipt"])
        self.assertNotIn("sourceReceipts", state)
        message = waker.inbox.delivery_message(SESSION, batch)
        def observe(content):
            self.transcript.write_text(json.dumps({"type": "queue-operation", "operation": "enqueue",
                                                  "content": content}) + "\n")
            self.tick(require=True)
            return json.loads(self.state.read_text())
        self.assertIn(original, observe(batch[0])["awaitingReceipt"])
        self.assertIn(original, observe(message.replace('"id": "1"', '"id": "2"').replace("mail", "test"))["awaitingReceipt"])
        confirmed = observe(message)
        self.assertFalse(confirmed["awaitingReceipt"])
        self.assertEqual(confirmed["sourceReceipts"]["mail:a"]["via"], original)
        self.assertEqual(len(self.sent), 2)

    def retry_alert(self, original, alert, session=SESSION, code=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), patch.object(waker, "run_producer") as producer:
            result = waker.main(["retry-alert", "--job", "observer", "--state", str(self.state),
                                 "--session", session, "--original", original, "--alert", alert])
        producer.assert_not_called()
        self.assertEqual(result, code)
        self.assertNotIn("private-item", out.getvalue())
        return json.loads(out.getvalue())

    def lost_pair(self):
        self.tick("private-item", require=True)
        self.dead_letter(self.sent[0])
        self.tick(require=True)
        self.dead_letter(self.sent[1])
        return [row["deliveryId"] for row in self.sent]

    def test_operator_retry_is_serial_per_job_and_session(self):
        first, alert = self.lost_pair()
        self.tick("second", require=True)
        self.dead_letter(self.sent[2])
        self.tick(require=True)
        second, other = [row["deliveryId"] for row in self.sent[2:]]
        now = waker.time.time() + 700
        with patch.object(waker.time, "time", return_value=now):
            self.retry_alert(first, alert)
            self.retry_alert(second, other, code=3)
            self.tick(require=True)
            self.assertEqual(len(self.sent), 5)
            self.retry_alert(second, other, code=3)
            self.enqueue(self.sent[4])
            self.tick(require=True, code=4)
            self.retry_alert(second, other, code=3)
        with patch.object(waker.time, "time", return_value=now + 600):
            self.retry_alert(second, other)
            self.tick(require=True)
            self.assertEqual(len(self.sent), 6)

    def test_handled_missing_alert_and_previous_session_can_be_reconciled_without_receipt(self):
        self.tick("private-item", require=True)
        original = self.sent[0]["deliveryId"]
        later = "00000000-0000-4000-8000-000000000002"
        cmd = ["reconcile-wake", "--job", "observer", "--state", str(self.state),
               "--original", original, "--session", SESSION, "--confirm-handled"]
        with patch.object(waker, "run_producer") as producer, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(waker.main(cmd), 3)
            producer.assert_not_called()
        for owner in [SESSION, later]:
            with self.subTest(owner=owner):
                before = self.state.read_bytes()
                with patch.object(waker.time, "time", return_value=waker.time.time()+700):
                    result = self.tick(require=True, session=owner, code=4)
                    self.assertEqual(result["reconcileOriginal"], original)
                    self.assertEqual(result["reconcileSession"], SESSION)
                    self.assertIsNone(result["reconcileAlert"])
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(waker.main(cmd + ["--alert","stale"]), 3)
                        self.assertEqual(waker.main([*cmd[:-2], later, "--confirm-handled"]), 3)
                    self.assertEqual(self.state.read_bytes(), before)
        with patch.object(waker.time, "time", return_value=waker.time.time()+700):
            with patch.object(waker, "run_producer") as producer, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(waker.main(cmd), 0)
                self.assertEqual(waker.main(cmd), 3)
                producer.assert_not_called()
            self.assertEqual(self.tick(session=later, require=True)["outcome"], "noop")
        state = json.loads(self.state.read_text())
        self.assertFalse(state["awaitingReceipt"])
        self.assertEqual(state["operatorHandled"][original]["items"], ["private-item"])
        self.assertNotIn("lastReceipt", state)
        self.assertNotIn("sourceReceipts", state)
        self.assertEqual(len(self.sent), 1)

    def test_reconciliation_requires_current_alert_and_retains_payload(self):
        original, alert = self.lost_pair()
        cmd = ["reconcile-wake", "--job", "observer", "--state", str(self.state),
               "--original", original, "--session", SESSION, "--confirm-handled"]
        with patch.object(waker.time, "time", return_value=waker.time.time()+700):
            self.retry_alert(original, alert)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(waker.main(cmd), 3)
                self.assertEqual(waker.main(cmd+["--alert", alert]), 0)
            self.tick(require=True)
        self.assertEqual(len(self.sent), 2)
        state = json.loads(self.state.read_text())
        self.assertEqual(state["operatorHandled"][original]["alert"], alert)
        self.assertNotIn("lastReceipt", state)

    def test_operator_retry_only_settles_after_receiver_enqueue(self):
        original, alert = self.lost_pair()
        with patch.object(waker.time, "time", return_value=waker.time.time() + 700):
            self.assertEqual(self.tick(require=True, code=4)["outcome"], "receipt-overdue")
            self.retry_alert(original, alert)
            self.assertEqual(len(self.sent), 2)
            self.tick(require=True)
            self.assertEqual(len(self.sent), 3)
            self.assertEqual(self.sent[2]["prompt"], self.sent[1]["prompt"])
            self.assertNotEqual(self.sent[2]["deliveryId"], alert)
            self.retry_alert(original, alert, code=3)
            self.tick(require=True, code=4)
            self.assertEqual(len(self.sent), 3)
            state = json.loads(self.state.read_text())
            self.assertEqual(state["awaitingReceipt"][original]["items"], ["private-item"])
            self.assertNotIn("lastReceipt", state)
            self.enqueue(self.sent[2])
            self.assertEqual(self.tick(require=True)["outcome"], "noop")
            state = json.loads(self.state.read_text())
            self.assertEqual(state["lastReceipt"]["correlationId"], original)
            self.assertFalse(state["awaitingReceipt"])

    def enqueue(self, row):
        batch = ["AGENT_MESH_INBOX " + json.dumps(row)]
        message = waker.inbox.delivery_message(SESSION, batch)
        self.transcript.write_text(json.dumps({"type":"queue-operation", "operation":"enqueue",
                                               "content":message}) + "\n")

    def test_retry_guards_and_late_receipt_before_next_run(self):
        original, alert = self.lost_pair()
        before = self.state.read_bytes()
        self.retry_alert(original, alert, code=3)
        with patch.object(waker.time, "time", return_value=waker.time.time() + 700):
            self.retry_alert(original, alert, session="00000000-0000-4000-8000-000000000002", code=3)
            self.retry_alert(original, "stale", code=3)
            self.retry_alert("missing", alert, code=3)
            with waker.locked(self.state):
                self.retry_alert(original, alert, code=3)
            self.assertEqual(before, self.state.read_bytes())
            self.retry_alert(original, alert)
            self.retry_alert(original, alert, code=3)
            self.enqueue(self.sent[1])
            self.tick(require=True)
            self.assertEqual(len(self.sent), 2)
            self.assertFalse(json.loads(self.state.read_text())["awaitingReceipt"])

    def test_pre_upgrade_alert_waits_from_first_observation_and_is_visible(self):
        original, alert = self.lost_pair()
        state = json.loads(self.state.read_text())
        waiting = state["awaitingReceipt"]
        waiting[original].pop("alertAt")
        waiting[original]["at"] -= 3600
        waiting["older"] = {**waiting[original], "session": "other", "at": waiting[original]["at"] - 100}
        self.state.write_text(json.dumps(state))
        self.retry_alert(original, alert, code=3)
        now = waker.time.time()
        with patch.object(waker.time, "time", return_value=now):
            summary = self.tick(require=True, code=4)
            self.assertEqual(summary["overdueCount"], 2)
            self.assertEqual(summary["correlationId"], original)
            self.assertEqual(summary["alert"], alert)
            self.assertEqual(summary["retryAfter"], now + 600)
        with patch.object(waker.time, "time", return_value=now + 599):
            self.tick(require=True, code=4)
            self.retry_alert(original, alert, code=3)
        with patch.object(waker.time, "time", return_value=now + 600):
            self.retry_alert(original, alert)
            self.tick(require=True)
            self.assertEqual(len(self.sent), 3)

    def test_late_previous_alert_still_settles_after_retry(self):
        original, alert = self.lost_pair()
        with patch.object(waker.time, "time", return_value=waker.time.time() + 700):
            self.retry_alert(original, alert)
            self.tick(require=True)
            self.enqueue(self.sent[1])
            self.tick(require=True)
            self.assertEqual(json.loads(self.state.read_text())["lastReceipt"]["via"], alert)

    def test_alert_receipt_recovers_original_item_keys(self):
        self.tick({"source": "example", "id": "x"}, require=True)
        self.dead_letter(self.sent[0])
        self.tick(require=True)
        self.enqueue(self.sent[1])
        self.tick(require=True)
        state = json.loads(self.state.read_text())
        self.assertEqual(state["lastReceipt"]["itemKeys"], state["lastDelivery"]["itemKeys"])
        self.assertEqual(state["lastReceipt"]["via"], self.sent[1]["deliveryId"])
        self.assertFalse(state["awaitingReceipt"])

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


if __name__ == "__main__":
    unittest.main()
