"""Turn events use temporary stores, exact evidence and a fake native transport."""
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / 'bin'
sys.path.insert(0, str(BIN))
from mesh_event_dispatch import SOURCE, attribution, event_entries, identities, observe_turn, scan_events
from mesh_group_store import GroupActor, GroupStore
from mesh_schedule_store import ScheduleStore
from mesh_schedule_dispatch import deliver_one

spec = importlib.util.spec_from_file_location('event_controller', BIN / 'session-controller.py')
controller = importlib.util.module_from_spec(spec)
spec.loader.exec_module(controller)
SENDER = 'codex:11111111-1111-4111-8111-111111111111'
WORKER = 'codex:22222222-2222-4222-8222-222222222222'
FIRST = 'claude:33333333-3333-4333-8333-333333333333'
SECOND = 'codex:44444444-4444-4444-8444-444444444444'
ITEM = 'work:ITEM-42'


class TurnEvents(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = ScheduleStore(self.root / 'schedules')
        self.groups = GroupStore(self.root / 'groups')
        self.admin = GroupActor(manage=True)
        self.group = self.groups.create_group(self.admin, 'Example')['group_id']
        for member in (SENDER, WORKER, FIRST, SECOND):
            self.groups.add_member(self.admin, self.group, member)
        self.groups.link_ledger(self.admin, self.group, ITEM, lead=True)
        self.store.add({'id': 'events', 'name': 'Worker results', 'purpose': 'Read worker results',
                        'item_ref': ITEM, 'owner': 'operator', 'trigger': {'kind': 'event', 'source': SOURCE}}, now=1)
        self.catalog = {'item_schemes': ['work'], 'sessions': [
            {'sessionId': WORKER, 'claims': [], 'role': 'director'},
            {'sessionId': FIRST, 'claims': [{'id': 'first', 'role': 'responsible', 'itemRef': ITEM,
              'status': 'active', 'session': FIRST, 'order': 1}]},
            {'sessionId': SECOND, 'claims': [{'id': 'second', 'role': 'responsible', 'itemRef': ITEM,
              'status': 'active', 'session': SECOND, 'order': 2}]}]}
        self.graph = {'links': [{'session': WORKER, 'ref': ITEM, 'until': None}], 'nodes': [], 'edges': []}
        self.items = {ITEM: {'ref': ITEM, 'fields': {}}}
        self.state, self.calls, self.errors = {}, [], []
        self.config = {'session': SENDER, 'mesh_bin': str(BIN)}

    def fact(self, identity='fact-1', **extra):
        return {'event_id': identity, 'kind': 'REPLY', 'ref': WORKER, 'body': 'Result, untrusted',
                'timestamp': '2026-01-01T00:00:00Z', **extra}

    def observe(self, fact=None):
        return observe_turn(fact or self.fact(), self.catalog, self.graph, event_entries(self.store),
                            self.groups, self.state, 10)

    def reserve(self, now=10):
        return scan_events(self.config, self.store, event_entries(self.store), self.groups, now,
                           self.errors, lambda ref: self.items[ref])

    def transport(self, destination, correlation, message):
        self.calls.append((destination, correlation, message))
        return {'outcome': 'accepted'}

    def deliver(self, now=11, **kwargs):
        return deliver_one(self.config, self.store, self.catalog, now, groups=self.groups,
                           reader=lambda ref: self.items[ref], transport=kwargs.get('transport', self.transport))

    def events(self):
        return self.groups.events(self.admin, self.group)

    def test_worker_end_wakes_one_of_two_responsibles(self):
        self.observe()
        keys = self.reserve()
        self.assertEqual(len(keys), 1)
        self.assertEqual(self.deliver()['status'], 'accepted')
        self.assertEqual([c[0] for c in self.calls], [FIRST])
        self.assertIn('unread-events', self.calls[0][2])
        self.assertEqual(self.reserve(), [])
        self.assertEqual(self.store.show('events')['latest_run']['origin'], 'event')

    def test_duplicate_fact_and_append_crash_replay(self):
        self.observe()
        # Source cursor not saved yet: replay the same observation after restart.
        self.state = {}
        self.observe()
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(len(self.reserve()), 1)
        self.assertEqual(self.reserve(), [])

    def test_replay_preserves_original_event_after_responsibility_change(self):
        self.observe()
        original = self.events()[0]['event']
        self.catalog['sessions'][0]['claims'] = [{
            'id': 'new-owner', 'role': 'responsible', 'itemRef': ITEM,
            'status': 'active', 'session': WORKER, 'order': 1}]
        self.catalog['sessions'][1]['claims'] = []
        self.graph['links'] = []
        self.state = {}
        self.observe()
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.events()[0]['event'], original)
        self.assertFalse(original['receipt'])
        self.assertEqual(len(self.reserve()), 1)
        with self.assertRaises(ValueError):
            self.observe(self.fact(body='Changed source data'))

    def test_ended_parent_edge_never_attributes_or_wakes(self):
        self.graph['nodes'] = [
            {'id': 'parent', 'agent': 'codex', 'runtimeUuid': WORKER.split(':')[1]},
            {'id': 'child', 'agent': 'codex', 'runtimeUuid': SECOND.split(':')[1]}]
        self.graph['edges'] = [{'type': 'spawned-by', 'from': 'parent', 'to': 'child',
                                'endedAt': '2026-01-01T00:00:00Z'}]
        self.catalog['sessions'][2]['claims'] = []
        self.assertEqual(attribution(SECOND, self.catalog, self.graph, {ITEM}), (None, 'unattributed'))
        self.observe(self.fact(ref=SECOND))
        self.assertEqual(self.events(), [])
        self.assertEqual(self.reserve(), [])

    def test_crash_after_reservation_before_delivery(self):
        self.observe()
        key = self.reserve()[0]
        self.store = ScheduleStore(self.root / 'schedules')
        self.assertEqual(self.reserve(), [])
        self.assertEqual(self.deliver()['status'], 'accepted')
        self.assertIn(key, self.calls[0][2])

    def test_crash_after_enqueue_is_fenced(self):
        self.observe()
        self.reserve()
        def crash(*args):
            self.calls.append(args)
            raise RuntimeError('simulated crash after enqueue')
        self.deliver(transport=crash)
        self.assertEqual(self.store.show('events')['latest_run']['state'], 'unknown')
        self.assertEqual(self.reserve(), [])
        self.assertEqual(self.deliver()['status'], 'quiet')
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.events()), 1)

    def test_crash_inside_reservation_rolls_back_bookmark(self):
        self.observe()
        original = self.store._create_run
        def crash(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError('crash before commit')
        with patch.object(self.store, '_create_run', side_effect=crash):
            self.assertEqual(self.reserve(), [])
        self.assertEqual(self.store.show('events')['run_count'], 0)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(len(self.reserve()), 1)

    def test_process_death_after_enqueue_leaves_dispatching_fence(self):
        self.observe()
        self.reserve()
        def die(*args):
            self.calls.append(args)
            raise SystemExit('process died')
        with self.assertRaises(SystemExit):
            self.deliver(transport=die)
        self.assertEqual(self.store.show('events')['latest_run']['state'], 'dispatching')
        self.assertEqual(self.reserve(), [])
        self.assertEqual(self.deliver()['status'], 'quiet')
        self.assertEqual(len(self.calls), 1)

    def test_run_key_and_responsible_turns_are_receipts(self):
        self.observe(self.fact(ref=FIRST))
        self.observe(self.fact('caused', schedule_run_key='a' * 64))
        self.assertTrue(all(row['event']['receipt'] for row in self.events()))
        self.assertEqual(self.reserve(), [])

    def test_events_during_open_run_wait_next_batch(self):
        self.observe()
        key = self.reserve()[0]
        self.deliver()
        self.observe(self.fact('next'))
        self.assertEqual(self.reserve(), [])
        self.assertEqual(self.store.show('events')['events']['pending'], 1)
        self.store.confirm(key, FIRST, 'proof:done', now=12)
        self.assertEqual(len(self.reserve(13)), 1)
        self.assertEqual(len(self.events()), 2)

    def test_ping_pong_without_run_key_stops_at_limit_without_loss(self):
        self.catalog['sessions'].append({'sessionId': WORKER + '-peer', 'claims': []})
        self.graph['links'].append({'session': WORKER + '-peer', 'ref': ITEM, 'until': None})
        for index in range(7):
            self.observe(self.fact('fact-' + str(index), ref=WORKER + ('-peer' if index % 2 else '')))
            keys = self.reserve(10 + index)
            if keys:
                self.deliver(20 + index)
                self.store.confirm(keys[0], FIRST, 'proof:done-' + str(index), now=30 + index)
        view = self.store.show('events')
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(len(self.events()), 7)
        self.assertEqual(view['events']['pending'], 2)
        self.assertIn('wake limit', view['events']['reason'])
        self.store.reset_event_limit('events')
        self.assertEqual(len(self.reserve(40)), 1)

    def test_pause_resume_coalesces(self):
        self.items[ITEM]['fields']['paused'] = True
        self.observe()
        self.observe(self.fact('second'))
        self.assertEqual(self.reserve(), [])
        self.assertEqual(self.store.show('events')['events']['pending'], 2)
        self.items[ITEM]['fields']['paused'] = False
        self.assertEqual(len(self.reserve()), 1)
        self.assertEqual(self.deliver()['status'], 'accepted')
        self.assertEqual(len(self.calls), 1)

    def test_entry_pause_and_pending_pause_preserve_events(self):
        self.observe()
        self.store.change('events', 'pause', now=10)
        self.assertEqual(self.reserve(), [])
        self.store.change('events', 'resume', now=11)
        key = self.reserve()[0]
        self.items[ITEM]['fields']['paused'] = True
        self.assertEqual(self.deliver()['status'], 'suppressed')
        self.assertEqual(self.store.show('events')['latest_run']['state'], 'pending')
        self.items[ITEM]['fields']['paused'] = False
        self.assertEqual(self.deliver()['status'], 'accepted')
        self.assertIn(key, self.calls[0][2])

    def test_broken_ancestry_blocks(self):
        self.items[ITEM]['fields']['parent'] = 'work:missing'
        self.observe()
        self.assertEqual(self.reserve(), [])
        self.assertIn('undeliverable', self.store.show('events')['events']['reason'])
        self.assertEqual(len(self.events()), 1)

    def test_no_responsible_preserves_pending(self):
        self.catalog['sessions'] = self.catalog['sessions'][:1]
        self.observe()
        self.reserve()
        self.assertIn('no responsible', self.deliver()['reason'])
        self.assertEqual(self.store.show('events')['latest_run']['state'], 'pending')

    def test_unattributed_and_ambiguous_are_recorded_never_routed(self):
        self.observe(self.fact(ref=SENDER))
        self.graph['links'].extend([{'session': WORKER, 'ref': 'work:other', 'until': None},
                                    {'session': WORKER, 'ref': 'work:third', 'until': None}])
        # One configured item disambiguates.
        self.assertEqual(attribution(WORKER, self.catalog, self.graph, {ITEM})[0], ITEM)
        self.assertEqual(attribution(WORKER, self.catalog, self.graph, set()), (None, 'ambiguous'))
        self.assertEqual(self.state['event_diagnostics']['fact-1']['reason'], 'unattributed')
        self.assertEqual(self.events(), [])
        self.assertEqual(self.reserve(), [])

    def test_claim_precedes_link_parent_one_level_only(self):
        worker = self.catalog['sessions'][0]
        worker['claims'] = [{'itemRef': 'work:claimed', 'session': WORKER, 'status': 'active'}]
        self.assertEqual(attribution(WORKER, self.catalog, self.graph, {ITEM}), ('work:claimed', 'claim'))
        worker['claims'] = []
        self.graph['nodes'] = [{'id': 'parent', 'agent': 'codex', 'runtimeUuid': WORKER.split(':')[1]},
                               {'id': 'child', 'agent': 'codex', 'runtimeUuid': SECOND.split(':')[1]}]
        self.graph['edges'] = [{'type': 'spawned-by', 'from': 'parent', 'to': 'child', 'until': None}]
        self.catalog['sessions'][2]['claims'] = []
        self.assertEqual(attribution(SECOND, self.catalog, self.graph, {ITEM}), (ITEM, 'parent'))
        self.graph['nodes'].append({'id': 'grandchild', 'agent': 'claude', 'runtimeUuid': FIRST.split(':')[1]})
        self.graph['edges'].append({'type': 'spawned-by', 'from': 'child', 'to': 'grandchild', 'until': None})
        self.catalog['sessions'][1]['claims'] = []
        self.assertEqual(attribution(FIRST, self.catalog, self.graph, {ITEM}), (None, 'unattributed'))

    def test_plain_message_cannot_forge_typed_event(self):
        self.groups.append_message(GroupActor(session_id=WORKER), self.group, json.dumps(self.fact()))
        self.assertEqual(self.events(), [])
        self.assertEqual(self.reserve(), [])
        self.observe()
        with self.assertRaises(ValueError):
            self.groups.append_event(GroupActor(session_id=WORKER), self.group, self.events()[0]['event'])

    def test_ack_is_monotonic_recipient_bound_and_restart_safe(self):
        self.observe()
        seq = self.events()[0]['seq']
        first = GroupActor(session_id=FIRST)
        self.assertEqual(len(self.groups.events(first, self.group, unread=True)), 1)
        self.groups.acknowledge(first, self.group, seq)
        self.groups = GroupStore(self.root / 'groups')
        self.assertEqual(self.groups.events(first, self.group, unread=True), [])
        self.assertEqual(len(self.groups.events(GroupActor(session_id=SECOND), self.group, unread=True)), 1)
        with self.assertRaises(ValueError):
            self.groups.acknowledge(first, self.group, 0)
        with self.assertRaises(ValueError):
            self.groups.acknowledge(self.admin, self.group, seq)
        with self.assertRaises(TypeError):
            self.groups.acknowledge(first, self.group, seq, session=SECOND)
        self.assertEqual(self.store.show('events')['run_count'], 0)

    def test_unread_and_ack_cli(self):
        self.observe()
        common = ['--state', str(self.groups.state_dir), '--as-session', FIRST]
        p = subprocess.run([sys.executable, str(BIN / 'mesh-groups.py'), 'unread-events', self.group, *common],
                           capture_output=True, text=True, check=True)
        seq = json.loads(p.stdout)['events'][0]['seq']
        subprocess.run([sys.executable, str(BIN / 'mesh-groups.py'), 'ack-events', self.group, str(seq), *common], check=True, capture_output=True)
        self.assertEqual(self.groups.events(GroupActor(session_id=FIRST), self.group, unread=True), [])

    def test_controller_item_event_precedes_director_exclusion(self):
        log = self.root / 'facts.jsonl'
        log.write_text('')
        project = {'id': 'example', 'event_files': [str(log)], 'director_state': str(self.root / 'director.json')}
        (self.root / 'director.json').write_text('{}')
        state = {}
        sink = lambda fact: observe_turn(fact, self.catalog, self.graph, event_entries(self.store), self.groups, self.state, 10)
        controller.observe(project, state, 10, self.catalog, {}, event_sink=sink)
        log.write_text(json.dumps(self.fact()) + '\n')
        controller.observe(project, state, 11, self.catalog, {}, event_sink=sink)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(state.get('pending', {}), {})

    def test_controller_cycles_append_reserve_then_fake_delivery(self):
        import mesh_schedule_dispatch as delivery
        log = self.root / 'facts.jsonl'
        log.write_text('')
        (self.root / 'director.json').write_text('{}')
        (self.root / 'mode').write_text('codex')
        config = {**self.config, 'state': str(self.root / 'controller.json'),
                  'mode_file': str(self.root / 'mode'), 'schedule_state': str(self.store.root),
                  'groups_state': str(self.groups.state_dir), 'projects': [{
                    'id': 'example', 'event_files': [str(log)], 'director_state': str(self.root / 'director.json')}]}
        def command(argv, **kwargs):
            if 'catalog' in argv:
                return json.dumps(self.catalog)
            if 'adapters' in argv:
                return json.dumps({'adapters': [{'scheme': 'work'}]})
            if 'show' in argv:
                return json.dumps(self.graph)
            raise AssertionError('unexpected command')
        with patch.object(controller, 'command', side_effect=command), patch.object(
                delivery, 'read_item', side_effect=lambda mesh, ref, remaining: self.items[ref]), patch.object(
                delivery, 'native_transport', side_effect=lambda destination, correlation, prompt, **kw:
                    self.transport(destination, correlation, prompt)):
            controller.step(config, now=10)
            log.write_text(json.dumps(self.fact()) + '\n')
            observed = controller.step(config, now=11)
            self.assertEqual(len(observed['events']['reserved']), 1)
            self.assertEqual(len(self.calls), 0)
            controller.step(config, now=12)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0], FIRST)
        self.assertEqual(len(self.events()), 1)

    def test_no_entry_preserves_old_controller_observation(self):
        self.store.change('events', 'remove')
        self.assertEqual(event_entries(self.store), [])
        self.assertEqual(self.groups.events(self.admin, self.group), [])


if __name__ == '__main__':
    unittest.main()
