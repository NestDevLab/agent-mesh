"""Responsible deliveries use only temporary ledgers, groups and injected transports."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import importlib.util
import json
import subprocess
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / 'bin'
sys.path.insert(0, str(BIN))
from mesh_group_store import GroupActor, GroupStore
from mesh_schedule_store import ScheduleStore
from mesh_schedule_dispatch import deliver_one, message, scan_schedules


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, BIN / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


controller = load('controller_delivery_test', 'session-controller.py')
follower = load('follower_delivery_test', 'agent-follow.py')
SENDER = 'codex:11111111-1111-4111-8111-111111111111'
FIRST = 'claude:22222222-2222-4222-8222-222222222222'
SECOND = 'codex:33333333-3333-4333-8333-333333333333'


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = ScheduleStore(self.root / 'schedules')
        self.groups = GroupStore(self.root / 'groups')
        self.admin = GroupActor(manage=True)
        self.group = self.groups.create_group(self.admin, 'Example')['group_id']
        for member in (SENDER, FIRST, SECOND):
            self.groups.add_member(self.admin, self.group, member)
        self.groups.link_ledger(self.admin, self.group, 'work:ITEM-42', lead=True)
        self.config = {'session': SENDER, 'mesh_bin': str(BIN)}
        self.items = {'work:ITEM-42': {'ref': 'work:ITEM-42', 'fields': {}}}
        self.catalog = {'sessions': []}
        for order, session in enumerate((FIRST, SECOND), 1):
            self.catalog['sessions'].append({'sessionId': session, 'status': 'active', 'claims': [{
                'id': 'claim-' + str(order), 'role': 'responsible', 'itemRef': 'work:ITEM-42',
                'order': order, 'session': session, 'status': 'active',
                'expiresAt': datetime.fromtimestamp(10000, timezone.utc).isoformat()}]})
        self.calls = []
        self.outcomes = ['accepted']
        self.add_entry()

    def add_entry(self, identity='entry', **extra):
        self.store.add(dict({'id': identity, 'name': 'Progress check', 'purpose': 'Observe work',
                            'item_ref': 'work:ITEM-42', 'owner': 'operator', 'grace_seconds': 10,
                            'trigger': {'kind': 'interval', 'seconds': 60, 'anchor': 0}}, **extra), now=1)

    def transport(self, destination, correlation, prompt):
        self.calls.append((destination, correlation, prompt))
        return {'outcome': self.outcomes[min(len(self.calls) - 1, len(self.outcomes) - 1)]}

    def send(self, now=60, **kwargs):
        _, states = scan_schedules(self.config, self.store, now, [], reader=lambda ref: self.items[ref])
        return deliver_one(self.config, self.store, self.catalog, now,
                           reader=lambda ref: self.items[ref], groups=self.groups,
                           transport=self.transport, pause_states=states, **kwargs)

    def latest(self, identity='entry'):
        return self.store.show(identity)['runs'][-1]

    def test_first_responsible_only_and_data_message(self):
        result = self.send()
        self.assertEqual(result['status'], 'accepted')
        self.assertEqual([call[0] for call in self.calls], [FIRST])
        run = self.latest()
        self.assertEqual(run['state'], 'delivered')
        self.assertEqual(run['destination'], FIRST)
        self.assertIsNone(run['last_verified_success'])
        for value in ('grants no permission', 'existing mandate', 'work:ITEM-42', 'Progress check',
                      'Observe work', run['run_key'], 'schedule confirm'):
            self.assertIn(value, self.calls[0][2])
        self.assertEqual(json.loads(run['routing'])['destinations'], [FIRST, SECOND])

    def test_first_unavailable_then_second_confirms(self):
        self.outcomes = ['unavailable', 'accepted']
        self.send()
        self.assertEqual([call[0] for call in self.calls], [FIRST, SECOND])
        run = self.latest()
        with self.assertRaises(ValueError):
            self.store.confirm(run['run_key'], FIRST, 'proof:done', now=61)
        result = self.store.confirm(run['run_key'], SECOND, 'proof:done', now=62)
        duplicate = self.store.confirm(run['run_key'], SECOND, 'proof:done', now=63)
        self.assertFalse(result['duplicate'])
        self.assertTrue(duplicate['duplicate'])
        self.assertEqual(duplicate['verified_at'], 62)
        with self.assertRaises(ValueError):
            self.store.confirm(run['run_key'], SECOND, 'proof:different', now=64)

    def test_unknown_held_and_blocked_never_switch(self):
        for outcome in ('unknown', 'held', 'blocked'):
            with self.subTest(outcome=outcome):
                identity = 'entry-' + outcome
                self.store = ScheduleStore(self.root / outcome)
                self.add_entry(identity)
                self.outcomes = [outcome]
                self.calls.clear()
                self.send()
                self.assertEqual(len(self.calls), 1)
                self.assertEqual(self.calls[0][0], FIRST)
                self.calls.clear()
                self.send()
                self.assertFalse(self.calls)
                # The same run never sends again.
                self.assertFalse(self.store.begin_attempt(self.latest(identity)['run_key'], 61))

    def test_zero_one_expired_or_ambiguous_responsibles(self):
        self.catalog['sessions'] = []
        self.assertIn('no responsible', self.send()['reason'])
        self.assertFalse(self.calls)
        session = {'sessionId': FIRST, 'status': 'active', 'claims': [{
            'id': 'claim-only', 'role': 'responsible', 'itemRef': 'work:ITEM-42',
            'order': 1, 'session': FIRST, 'status': 'active',
            'expiresAt': datetime.fromtimestamp(50, timezone.utc).isoformat()}]}
        self.catalog['sessions'] = [session]
        self.assertIn('no responsible', self.send()['reason'])
        session['claims'][0]['expiresAt'] = datetime.fromtimestamp(10000, timezone.utc).isoformat()
        self.assertEqual(self.send()['status'], 'accepted')

    def test_member_removed_no_group_or_two_groups(self):
        self.groups.remove_member(self.admin, self.group, FIRST)
        self.assertIn('group member', self.send()['reason'])
        self.assertFalse(self.calls)
        self.groups.add_member(self.admin, self.group, FIRST)
        with patch.object(self.groups, 'list_groups', return_value=[]):
            self.assertIn('no accessible lead group', self.send()['reason'])
        group = self.groups.get_group(self.admin, self.group)
        with patch.object(self.groups, 'list_groups', return_value=[group, group]):
            self.assertIn('multiple lead groups', self.send()['reason'])
        self.assertFalse(self.calls)

    def test_sender_must_have_membership(self):
        self.groups.remove_member(self.admin, self.group, SENDER)
        self.assertEqual(self.send()['status'], 'pending')
        self.assertFalse(self.calls)

    def test_parent_grandparent_pause_and_parked(self):
        self.items['work:ITEM-42']['fields']['parent'] = 'PARENT'
        self.items['work:PARENT'] = {'ref': 'work:PARENT', 'fields': {'parent': 'ROOT'}}
        self.items['work:ROOT'] = {'ref': 'work:ROOT', 'fields': {'paused': True}}
        self.assertEqual(self.send()['status'], 'quiet')
        self.assertFalse(self.calls)
        self.assertEqual(self.latest()['outcome'], 'suppressed: paused')
        self.add_entry('second')
        self.items['work:ROOT']['fields'] = {'state': 'parked'}
        self.items['work:PARENT']['fields']['paused'] = True
        self.assertEqual(self.send()['status'], 'quiet')
        self.add_entry('third')
        self.items['work:PARENT']['fields']['paused'] = False
        self.assertEqual(self.send()['status'], 'accepted')

    def test_cycle_missing_and_unreadable_ancestry_never_send(self):
        self.items['work:ITEM-42']['fields']['parent'] = 'ITEM-42'
        self.assertIn('ancestry cycle', self.send()['reason'])
        self.items['work:ITEM-42']['fields']['parent'] = 'MISSING'
        self.assertEqual(self.send()['status'], 'pending')
        self.items['work:ITEM-42']['fields'] = {'paused': 'true'}
        self.assertIn('invalid paused', self.send()['reason'])
        self.assertFalse(self.calls)

    def test_paused_chain_still_reports_broken_ancestry(self):
        self.items['work:ITEM-42']['fields'] = {'paused': True, 'parent': 'MISSING'}
        result = self.send()
        self.assertEqual(result['status'], 'pending')
        self.assertFalse(self.calls)
        self.items['work:ITEM-42']['fields']['parent'] = 'ITEM-42'
        self.assertIn('ancestry cycle', self.send()['reason'])

    def test_all_entries_record_inherited_pause_before_delivery_budget(self):
        self.add_entry('second')
        self.items['work:ITEM-42']['fields']['paused'] = True
        self.send()
        self.assertEqual(self.latest()['state'], 'suppressed')
        self.assertEqual(self.latest('second')['state'], 'suppressed')
        self.items['work:ITEM-42']['fields']['paused'] = False
        self.send(now=61)
        self.assertFalse(self.calls)

    def test_proven_unavailable_retries_real_transport_with_same_message(self):
        self.store = ScheduleStore(self.root / 'retry')
        self.add_entry(backoff_seconds=1)
        self.outcomes = ['unavailable', 'unavailable']
        self.send()
        self.assertEqual(len(self.calls), 2)
        self.calls.clear()
        self.outcomes = ['accepted']
        self.assertEqual(self.send(now=61)['status'], 'accepted')
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.latest()['attempts'], 2)
        self.assertEqual(len(self.groups.history(GroupActor(session_id=SENDER), self.group)['messages']), 1)
        self.assertEqual(self.latest()['destination'], FIRST)

    def test_pause_suppresses_existing_occurrence_before_new_trigger(self):
        self.store.scan(60)
        self.items['work:ITEM-42']['fields']['paused'] = True
        scan_schedules(self.config, self.store, 120, [], reader=lambda ref: self.items[ref])
        self.assertEqual([run['state'] for run in self.store.show('entry')['runs']],
                         ['suppressed', 'suppressed'])

    def test_unreadable_ancestry_stays_pending_beyond_catchup(self):
        self.add_entry('overdue', catchup_window=5)
        self.items.clear()
        _, states = scan_schedules(self.config, self.store, 130, [], reader=lambda ref: self.items[ref])
        run = self.latest('overdue')
        self.assertEqual(run['state'], 'pending')
        self.assertIn('undeliverable:', run['outcome'])
        deliver_one(self.config, self.store, self.catalog, 130, pause_states=states,
                    groups=self.groups, transport=self.transport)
        self.assertFalse(self.calls)

    def test_inherited_pause_precedes_catchup_expiry(self):
        self.add_entry('overdue', catchup_window=5)
        self.items['work:ITEM-42']['fields']['paused'] = True
        scan_schedules(self.config, self.store, 130, [], reader=lambda ref: self.items[ref])
        run = self.latest('overdue')
        self.assertEqual(run['state'], 'suppressed')
        self.assertEqual(run['outcome'], 'suppressed: paused')
        with patch('mesh_schedule_store.time.time', return_value=200):
            entry = next(entry for entry in self.store.projection()['entries'] if entry['id'] == 'overdue')
            self.assertFalse(entry['late'])

    def test_pause_is_durable_if_process_dies_after_scan_commit(self):
        self.items['work:ITEM-42']['fields']['paused'] = True
        scan = self.store.scan
        def crash_after_commit(*args, **kwargs):
            scan(*args, **kwargs)
            raise SystemExit('killed after scan commit')
        with patch.object(self.store, 'scan', side_effect=crash_after_commit), self.assertRaises(SystemExit):
            scan_schedules(self.config, self.store, 60, [], reader=lambda ref: self.items[ref])
        restarted = ScheduleStore(self.store.root)
        self.assertEqual(restarted.show('entry')['runs'][-1]['state'], 'suppressed')
        self.items['work:ITEM-42']['fields']['paused'] = False
        _, states = scan_schedules(self.config, restarted, 61, [], reader=lambda ref: self.items[ref])
        result = deliver_one(self.config, restarted, self.catalog, 61, pause_states=states,
                             groups=self.groups, transport=self.transport)
        self.assertEqual(result['status'], 'quiet')
        self.assertFalse(self.calls)

    def test_restart_before_enqueue_and_after_unknown_enqueue(self):
        key = self.store.scan(60)[0]
        self.store.begin_attempt(key, 60)
        restarted = ScheduleStore(self.store.root)
        result = deliver_one(self.config, restarted, self.catalog, 61,
                             reader=lambda ref: self.items[ref], groups=self.groups, transport=self.transport)
        self.assertEqual(result['status'], 'quiet')
        self.assertFalse(self.calls)
        self.assertFalse(restarted.begin_attempt(key, 61))
        self.add_entry('second')
        def crash(*args, **kwargs):
            raise SystemExit('killed after enqueue')
        with patch.object(self.store, 'finish_attempt', side_effect=crash), self.assertRaises(SystemExit):
            self.send()
        count = len(self.calls)
        self.send()
        self.assertEqual(len(self.calls), count)

    def test_two_controllers_admit_once(self):
        self.store.scan(60)
        def transport(*args):
            time.sleep(0.03)
            return self.transport(*args)
        def send(_):
            return deliver_one(self.config, ScheduleStore(self.store.root), self.catalog, 60,
                               reader=lambda ref: self.items[ref], groups=self.groups, transport=transport)
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(send, range(2)))
        self.assertEqual(len(self.calls), 1)

    def test_ten_entries_fair_bound_and_quiet(self):
        for number in range(9):
            self.add_entry('entry-' + str(number))
        results = [self.send() for _ in range(10)]
        self.assertEqual(len({result['run_key'] for result in results}), 10)
        self.assertTrue(all(result['native_calls'] <= 2 for result in results))
        self.assertEqual(len(self.calls), 10)
        self.assertEqual(self.send()['status'], 'quiet')
        self.assertEqual(len(self.calls), 10)

    def test_confirmation_separate_late_and_no_messages(self):
        self.send()
        key = self.latest()['run_key']
        with patch('mesh_schedule_store.time.time', return_value=71):
            self.assertTrue(self.store.projection()['entries'][0]['late'])
        before = self.groups.history(GroupActor(session_id=SENDER), self.group)['messages']
        self.store.confirm(key, FIRST, 'proof:verified', now=72)
        with patch('mesh_schedule_store.time.time', return_value=73):
            self.assertFalse(self.store.projection()['entries'][0]['late'])
        self.assertEqual(self.groups.history(GroupActor(session_id=SENDER), self.group)['messages'], before)
        self.assertEqual(len(self.store.show('entry')['runs']), 1)
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM confirmations').fetchone()[0], 1)
        self.assertEqual(self.store.show('entry')['latest_run']['confirmation']['evidence'], 'proof:verified')
        self.store.scan(120)
        with patch('mesh_schedule_store.time.time', return_value=131):
            self.assertTrue(self.store.projection()['entries'][0]['late'])

    def test_confirmation_cli_binds_the_delivered_session(self):
        self.send()
        key = self.latest()['run_key']
        def cli(session):
            return subprocess.run([sys.executable, str(BIN / 'agent-mesh'), 'schedule', 'confirm', key,
                                   '--session', session, '--evidence', 'proof:cli-check',
                                   '--state', str(self.store.root), '--json'], capture_output=True, text=True)
        self.assertEqual(cli(SECOND).returncode, 2)
        first = cli(FIRST)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertFalse(json.loads(first.stdout)['duplicate'])
        again = cli(FIRST)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertTrue(json.loads(again.stdout)['duplicate'])

    def test_follower_causality_and_controller_do_not_loop(self):
        key = self.store.scan(60)[0]
        prompt = message(self.store.show('entry'), self.latest())
        rows, _ = follower.derive(FIRST, {'mode': 'observe'}, [
            {'kind': 'human_message', 'body': prompt},
            {'kind': 'turn_complete', 'source_event_id': 'event-1', 'reply': 'done'}], {})
        self.assertEqual(rows[0]['schedule_run_key'], key)
        questions, pending = follower.derive(FIRST, {'mode': 'observe'}, [
            {'kind': 'human_message', 'body': prompt},
            {'kind': 'question', 'source_event_id': 'question-1', 'body': 'Question'}], {})
        self.assertEqual(questions[0]['schedule_run_key'], key)
        normal, _ = follower.derive(FIRST, {'mode': 'observe'}, [
            {'kind': 'human_message', 'body': 'Independent human request'},
            {'kind': 'turn_complete', 'source_event_id': 'normal-1', 'reply': 'normal'}], pending)
        self.assertNotIn('schedule_run_key', normal[0])
        director = self.root / 'director.json'
        director.write_text('{}')
        events = self.root / 'events.jsonl'
        events.write_text('')
        project = {'id': 'example', 'event_files': [str(events)], 'director_state': str(director)}
        state = {}
        controller.observe(project, state, 60)
        events.write_text(json.dumps(rows[0]) + '\n')
        controller.observe(project, state, 61)
        self.assertFalse(state.get('pending'))


if __name__ == '__main__':
    unittest.main()
