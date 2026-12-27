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
                        'item_ref': ITEM, 'owner': 'operator', 'trigger': {'kind': 'event', 'source': SOURCE}}, now=1, groups=self.groups)
        self.catalog = {'item_schemes': ['work'], 'sessions': [
            {'sessionId': WORKER, 'claims': [], 'role': 'director'},
            {'sessionId': FIRST, 'claims': [{'id': 'first', 'role': 'responsible', 'itemRef': ITEM,
              'status': 'active', 'session': FIRST, 'order': 1}]},
            {'sessionId': SECOND, 'claims': [{'id': 'second', 'role': 'responsible', 'itemRef': ITEM,
              'status': 'active', 'session': SECOND, 'order': 2}]}]}
        self.graph = {'links': [{'session': WORKER, 'ref': ITEM, 'until': None}], 'nodes': [], 'edges': []}
        self.items = {ITEM: {'ref': ITEM, 'fields': {}}}
        self.state, self.calls, self.errors = {}, [], []
        self.config = {'session': SENDER, 'mesh_bin': str(BIN), 'event_settle_seconds': 0}

    def fact(self, identity='fact-1', **extra):
        return {'event_id': identity, 'kind': 'REPLY', 'ref': WORKER, 'body': 'Result, untrusted',
                'timestamp': '2026-01-01T00:00:00Z', **extra}

    def observe(self, fact=None):
        return observe_turn(fact or self.fact(), self.catalog, self.graph, event_entries(self.store),
                            self.groups, self.state, 10, registry=self.store)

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

    def observation_fixture(self):
        log = self.root / 'facts.jsonl'
        log.write_text('')
        (self.root / 'director.json').write_text('{}')
        project = {'id': 'example', 'event_files': [str(log)], 'director_state': str(self.root / 'director.json')}
        return log, project

    def sink(self, fact):
        return observe_turn(fact, self.catalog, self.graph, event_entries(self.store), self.groups, self.state, 10, registry=self.store)

    def test_unattributed_question_preserves_director_path(self):
        log, project = self.observation_fixture()
        other = 'codex:99999999-9999-4999-8999-999999999999'
        self.catalog['sessions'].append({'sessionId': other, 'claims': []})
        counts = []
        for sink in (None, self.sink):
            state = {}
            log.write_text('')
            controller.observe(project, state, 10, self.catalog, {}, event_sink=sink)
            log.write_text(json.dumps(self.fact('unlinked', ref=other, kind='QUESTION')) + '\n')
            controller.observe(project, state, 11, self.catalog, {}, event_sink=sink)
            counts.append(len(state.get('pending', {})))
        self.assertEqual(counts, [1, 1])

    def test_poison_fact_isolated_and_retried_after_repair(self):
        log, project = self.observation_fixture()
        other = 'codex:99999999-9999-4999-8999-999999999999'
        self.catalog['sessions'].append({'sessionId': other, 'claims': []})
        self.graph['links'].append({'session': other, 'ref': 'work:other', 'until': None})
        state, errors = {}, []
        controller.observe(project, state, 10, self.catalog, {}, event_sink=self.sink)
        self.catalog['sessions'][1]['claims'][0]['order'] = 7
        log.write_text(json.dumps(self.fact('normal', ref=other)) + '\n' + json.dumps(self.fact('poison')) + '\n')
        for now in range(11, 15):
            controller.observe(project, state, now, self.catalog, {}, event_sink=self.sink, errors=errors)
            self.assertEqual(len(state.get('pending', {})), 1)
            self.assertEqual(len(state['pending_event_facts']), 1)
            self.assertEqual(state['cursors'][str(log)], len(log.read_bytes()))
        self.catalog['sessions'][1]['claims'][0]['order'] = 1
        controller.observe(project, state, 15, self.catalog, {}, event_sink=self.sink, errors=errors)
        self.assertEqual(state['pending_event_facts'], {})
        self.assertEqual(len(self.events()), 1)
        self.assertTrue(any(error['component'] == 'events' for error in errors))

    def test_daily_confirmed_events_do_not_exhaust_hourly_limit(self):
        for index in range(7):
            now = 10 + index * 86400
            self.observe(self.fact('day-' + str(index)))
            keys = self.reserve(now)
            self.assertEqual(len(keys), 1)
            self.deliver(now + 1)
            self.store.confirm(keys[0], FIRST, 'proof:day-' + str(index), now=now + 2)
        self.assertEqual(len(self.calls), 7)

    def test_correlated_turn_end_releases_unconfirmed_delivery(self):
        self.observe()
        key = self.reserve()[0]
        self.deliver()
        self.observe(self.fact('receipt', ref=FIRST, schedule_run_key=key))
        self.observe(self.fact('later'))
        self.assertEqual(len(self.reserve(12)), 1)
        old = next(run for run in self.store.show('events')['runs'] if run['run_key'] == key)
        self.assertEqual(old['state'], 'delivered')
        self.assertIsNone(old['confirmation'])
        self.assertIsNone(old['last_verified_success'])

    def test_graph_timeout_does_not_abort_due_timed_run(self):
        import mesh_schedule_dispatch as delivery
        log, project = self.observation_fixture()
        (self.root / 'mode').write_text('codex')
        config = {**self.config, 'state': str(self.root / 'controller.json'), 'mode_file': str(self.root / 'mode'),
                  'schedule_state': str(self.store.root), 'groups_state': str(self.groups.state_dir), 'projects': [project]}
        self.store.add({'id': 'timer', 'name': 'Timer', 'purpose': 'Check work', 'item_ref': ITEM,
                        'owner': 'operator', 'trigger': {'kind': 'interval', 'seconds': 60, 'anchor': 0}}, now=1)
        fail = [False]
        def command(argv, **kwargs):
            if 'catalog' in argv:
                return json.dumps(self.catalog)
            if fail[0]:
                raise TimeoutError('event preparation timed out')
            if 'show' in argv:
                return json.dumps(self.graph)
            if 'adapters' in argv:
                return json.dumps({'adapters': [{'scheme': 'work'}]})
            raise AssertionError('unexpected command')
        with patch.object(controller, 'command', side_effect=command), patch.object(
                delivery, 'read_item', side_effect=lambda mesh, ref, remaining: self.items[ref]), patch.object(
                delivery, 'native_transport', side_effect=lambda destination, correlation, prompt, **kw:
                    self.transport(destination, correlation, prompt)):
            controller.collect(config, now=10)
            controller.step(config, deliver=False, now=10)
            log.write_text(json.dumps(self.fact('during-timeout')) + '\n')
            fail[0] = True
            controller.collect(config, now=60)
            result = controller.step(config, now=60)
        saved = json.loads((self.root / 'controller.json').read_text())
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result['schedules']['delivery']['status'], 'accepted')
        self.assertTrue(any(e['component'] == 'events' for e in result['errors']))
        project_state = saved['projects']['example']
        self.assertEqual(len(project_state['pending_event_facts']), 0)
        self.assertEqual(project_state['cursors'][str(log)], 0)
        self.assertEqual(project_state.get('pending', {}), {})
        self.assertEqual(project_state['cursors'][str(log)], 0)

    def test_retry_capacity_backpressures_only_unstored_row_and_survives_restart(self):
        log, project = self.observation_fixture()
        state, errors = {}, []
        controller.observe(project, state, 10, self.catalog, {}, event_sink=self.sink)
        self.catalog['sessions'][1]['claims'][0]['order'] = 7
        log.write_text(''.join(json.dumps(self.fact('bad-' + str(i))) + '\n' for i in range(65)))
        controller.observe(project, state, 11, self.catalog, {}, event_sink=self.sink, errors=errors)
        self.assertEqual(len(state['pending_event_facts']), 64)
        self.assertEqual(state['cursors'][str(log)], len(log.read_bytes()))
        self.assertTrue(any(error.get('retry_full') for error in errors))
        state = json.loads(json.dumps(state))
        self.catalog['sessions'][1]['claims'][0]['order'] = 1
        for now in range(12, 17):
            controller.observe(project, state, now, self.catalog, {}, event_sink=self.sink, errors=errors)
        self.assertEqual(state['pending_event_facts'], {})
        self.assertEqual(state['cursors'][str(log)], len(log.read_bytes()))
        self.assertEqual(len(self.events()), 64)
        self.assertEqual(state['blocked_event_items']['unresolved']['sources'][str(log)]['count'], 1)

    def test_missing_lead_and_invalid_timestamp_retry_then_repair(self):
        log, project = self.observation_fixture()
        for cause in ('lead', 'timestamp'):
            with self.subTest(cause=cause):
                state = {}
                log.write_text('')
                controller.observe(project, state, 10, self.catalog, {}, event_sink=self.sink)
                if cause == 'lead':
                    self.groups.link_ledger(self.admin, self.group, ITEM, lead=False)
                fact = self.fact(cause)
                if cause == 'timestamp':
                    fact['timestamp'] = 'bad'
                log.write_text(json.dumps(fact) + '\n')
                controller.observe(project, state, 11, self.catalog, {}, event_sink=self.sink)
                self.assertEqual(len(state['pending_event_facts']), 1)
                if cause == 'lead':
                    self.groups.link_ledger(self.admin, self.group, ITEM, lead=True)
                    controller.observe(project, state, 12, self.catalog, {}, event_sink=self.sink)
                    self.assertEqual(state['pending_event_facts'], {})
                else:
                    # Bad source data remains pending with its reason; it is not silently discarded.
                    self.assertIn('Invalid isoformat', next(iter(state['pending_event_facts'].values()))['reason'])

    def test_window_expiry_and_strict_custom_bounds(self):
        self.store.change('events', 'remove')
        definition = {'id': 'limited', 'name': 'Limited', 'purpose': 'Read work', 'item_ref': ITEM,
                      'owner': 'operator', 'trigger': {'kind': 'event', 'source': SOURCE},
                      'event_wake_limit': 2, 'event_window_seconds': 60}
        for field, values in [('event_wake_limit', [0, 101, True, 1.5]),
                              ('event_window_seconds', [59, 86401, False, '3600'])]:
            for value in values:
                with self.assertRaises(ValueError):
                    self.store.add({**definition, field: value}, now=1)
        self.store.add(definition, now=1, groups=self.groups)
        for now in (10, 11):
            self.observe(self.fact(str(now)))
            key = self.reserve(now)[0]
            self.deliver(now + 1)
            self.store.confirm(key, FIRST, 'proof:' + str(now), now=now + 2)
        self.observe(self.fact('waiting'))
        self.assertEqual(self.reserve(69), [])
        self.assertEqual(self.store.show('limited')['events']['pending'], 1)
        self.assertEqual(len(self.reserve(70)), 1)

    def test_other_session_cannot_release_delivered_run(self):
        self.observe()
        key = self.reserve()[0]
        self.deliver(now=11)
        self.observe(self.fact('foreign-receipt', ref=WORKER, schedule_run_key=key))
        self.observe(self.fact('later'))
        self.assertEqual(self.reserve(12), [])

    def test_grace_expiry_releases_delivered_but_never_unknown(self):
        self.observe()
        first = self.reserve()[0]
        self.deliver(now=11)
        self.observe(self.fact('later'))
        self.assertEqual(self.reserve(3610), [])
        self.assertEqual(len(self.reserve(3611)), 1)
        old = next(run for run in self.store.show('events')['runs'] if run['run_key'] == first)
        self.assertEqual(old['state'], 'delivered')
        self.assertIsNone(old['confirmation'])
        def uncertain(*args):
            raise RuntimeError('uncertain enqueue')
        self.deliver(3612, transport=uncertain)
        self.observe(self.fact('after-unknown'))
        self.assertEqual(self.reserve(30 * 86400), [])

    def test_diagnostics_are_counters_and_bounded_ids_without_payload(self):
        self.state['event_diagnostics'] = {'old': {'reason': 'unattributed', 'payload': 'old private data'}}
        for index in range(20):
            self.observe(self.fact('unlinked-' + str(index), ref=SENDER, body='never retained in diagnostics'))
        row = self.state['event_diagnostics']['unattributed']
        self.assertEqual(row['count'], 21)
        self.assertEqual(len(row['recent']), 16)
        self.assertNotIn('payload', json.dumps(self.state['event_diagnostics']))

    def test_new_entry_baselines_existing_group_history(self):
        self.observe()
        self.store.add({'id': 'late', 'name': 'Late entry', 'purpose': 'Read new results', 'item_ref': ITEM,
                        'owner': 'operator', 'trigger': {'kind': 'event', 'source': SOURCE}}, now=20, groups=self.groups)
        self.reserve(21)
        self.assertEqual(self.store.show('late')['run_count'], 0)
        self.observe(self.fact('new-after-entry'))
        self.reserve(22)
        self.assertEqual(self.store.show('late')['run_count'], 1)

    def test_event_reads_and_two_fake_native_calls_share_fence(self):
        import mesh_schedule_dispatch as delivery
        log, project = self.observation_fixture()
        (self.root / 'mode').write_text('codex')
        config = {**self.config, 'state': str(self.root / 'controller.json'), 'mode_file': str(self.root / 'mode'),
                  'schedule_state': str(self.store.root), 'groups_state': str(self.groups.state_dir), 'projects': [project]}
        self.store.add({'id': 'timer', 'name': 'Timer', 'purpose': 'Check work', 'item_ref': ITEM,
                        'owner': 'operator', 'trigger': {'kind': 'interval', 'seconds': 60, 'anchor': 0}}, now=1)
        clock, reads = [0.0], []
        def command(argv, **kwargs):
            if 'catalog' in argv:
                clock[0] += 1
                return json.dumps(self.catalog)
            reads.append(kwargs['timeout'])
            if 'show' in argv:
                clock[0] += 1
                return json.dumps(self.graph)
            clock[0] += 0.5
            return json.dumps({'adapters': [{'scheme': 'work'}]})
        def transport(destination, correlation, prompt, **kwargs):
            clock[0] += 6
            self.calls.append((destination, correlation, prompt))
            return {'outcome': 'unavailable' if len(self.calls) == 1 else 'accepted'}
        with patch.object(controller.time, 'monotonic', side_effect=lambda: clock[0]), patch.object(
                controller, 'command', side_effect=command), patch.object(
                delivery, 'read_item', side_effect=lambda mesh, ref, remaining: self.items[ref]), patch.object(
                delivery, 'native_transport', side_effect=transport):
            controller.collect(config, now=60)
            collected_reads = list(reads)
            result = controller.step(config, now=60)
        self.assertEqual(result['schedules']['delivery']['native_calls'], 2)
        self.assertLessEqual(clock[0], 28)
        self.assertEqual(reads, collected_reads)

    def test_question_does_not_release_until_actual_correlated_end(self):
        self.observe()
        key = self.reserve()[0]
        self.deliver(now=11)
        self.observe(self.fact('question', ref=FIRST, kind='QUESTION', schedule_run_key=key))
        self.observe(self.fact('later'))
        self.assertEqual(self.reserve(12), [])
        self.observe(self.fact('real-end', ref=FIRST, kind='NOREPLY', schedule_run_key=key))
        self.assertEqual(len(self.reserve(13)), 1)

    def test_bad_timestamp_keeps_unattributed_ambiguous_and_other_item_legacy(self):
        log, project = self.observation_fixture()
        other = 'codex:99999999-9999-4999-8999-999999999999'
        self.catalog['sessions'].append({'sessionId': other, 'claims': []})
        for evidence in ('unattributed', 'ambiguous', 'other-item'):
            with self.subTest(evidence=evidence):
                self.graph['links'] = [l for l in self.graph['links'] if l['session'] != other]
                for ref in ({'unattributed': [], 'ambiguous': ['work:a', 'work:b'], 'other-item': ['work:other']}[evidence]):
                    self.graph['links'].append({'session': other, 'ref': ref, 'until': None})
                log.write_text('')
                state = {}
                controller.observe(project, state, 10, self.catalog, {}, event_sink=self.sink)
                log.write_text(json.dumps(self.fact(evidence, ref=other, kind='QUESTION', timestamp='bad')) + '\n')
                controller.observe(project, state, 11, self.catalog, {}, event_sink=self.sink)
                self.assertEqual(len(state['pending']), 1)
                self.assertEqual(state['pending_event_facts'], {})

    def test_idle_event_entry_cannot_starve_due_timer_ancestry(self):
        from mesh_schedule_dispatch import scan_schedules
        other = 'work:timer'
        self.store.add({'id': 'timer', 'name': 'Timer', 'purpose': 'Check work', 'item_ref': other,
                        'owner': 'operator', 'trigger': {'kind': 'interval', 'seconds': 60, 'anchor': 0}}, now=1)
        clock, reads = [0.0], []
        def reader(ref):
            reads.append(ref)
            if ref == ITEM:
                clock[0] += 5
            return {'ref': ref, 'fields': {}}
        with patch.object(controller.time, 'monotonic', side_effect=lambda: clock[0]):
            keys, states = scan_schedules(self.config, self.store, 60, [], reader=reader)
        self.assertEqual(reads, [other])
        self.assertEqual(states[other], False)
        self.assertEqual(len(keys), 1)
        self.assertEqual(self.store.pending_cycle(60)[0]['id'], 'timer')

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

    def test_baseline_unknown_blocks_only_until_review_and_never_replays_reserved_events(self):
        self.observe()
        old, = self.reserve()

        def uncertain(*args):
            self.calls.append(args)
            raise RuntimeError('lost receipt')

        self.deliver(transport=uncertain)
        with self.store.transaction(True) as db:
            db.execute('DROP TABLE schedule_reviews')
        self.assertEqual(self.reserve(12), [])
        self.assertEqual(self.store.health(12)['blocked_events']['count'], 0)
        self.observe(self.fact('new'))
        self.assertEqual(self.reserve(20), [])
        self.assertEqual(self.store.health(21)['historical']['count'], 1)
        self.assertEqual(self.store.health(21)['unknown']['count'], 0)
        self.assertEqual(self.store.health(21)['blocked_events'], {'count': 1, 'oldest_age_seconds': 10})
        self.assertEqual(self.store.losses(21)[0]['run_key'], old)
        self.assertEqual(self.reserve(90000), [])
        self.store.acknowledge(old, 'operator', 'checked transport', now=90001)
        self.store = ScheduleStore(self.store.root)
        self.assertEqual(self.store.health(90002)['blocked_events']['count'], 0)
        self.assertEqual(self.store.losses(90002), [])
        # A scanner that read before admission may still offer the entire old page.
        stale = self.groups.item_events(self.admin, ITEM, after=0)
        self.assertEqual(len(stale), 2)
        self.assertIsNone(self.store.reserve_events('events', self.group, stale[:1], 90002))
        new = self.store.reserve_events('events', self.group, stale, 90002)
        self.assertIsNotNone(new)
        self.assertIsNone(self.store.reserve_events('events', self.group, stale, 90002))
        self.assertNotEqual(old, new)
        self.assertFalse(self.store.begin_attempt(old, 90003))
        with self.assertRaises(ValueError):
            self.store.confirm(old, FIRST, 'proof:invalid', now=90003)
        self.assertEqual(self.deliver(90003)['status'], 'accepted')
        self.assertEqual(self.reserve(90004), [])
        self.assertEqual(self.deliver(90004)['status'], 'quiet')
        self.assertEqual(len(self.calls), 2)
        self.assertIn(old, self.calls[0][2])
        self.assertIn(new, self.calls[1][2])
        self.assertNotIn(old, self.calls[1][2])
        with self.store.transaction() as db:
            batches = {row['run_key']: json.loads(row['ids_json']) for row in db.execute('SELECT * FROM event_run_facts')}
        self.assertEqual(batches, {old: ['fact-1'], new: ['new']})

    def test_remove_records_pending_event_and_closes_backlog(self):
        self.observe()
        self.reserve()
        self.observe(self.fact('waiting'))
        self.reserve(12)
        self.assertEqual(self.store.show('events')['events']['pending'], 1)
        entry = self.store.change('events', 'remove', now=13)
        self.assertEqual(entry['events']['pending'], 0)
        self.assertEqual(entry['latest_run']['state'], 'suppressed')
        self.assertEqual(self.store.health(90000)['pending']['count'], 0)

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
        key = self.store.show('events')['latest_run']['run_key']
        self.assertEqual(self.reserve(600), [])
        self.assertEqual(self.store.health(600)['blocked_events']['count'], 0)
        self.observe(self.fact('later'))
        self.assertEqual(self.reserve(610), [])
        self.assertEqual(self.store.health(610)['blocked_events']['count'], 1)
        self.store.acknowledge(key, 'operator', 'reviewed', now=611)
        self.assertEqual(self.store.health(612)['blocked_events']['count'], 0)
        self.assertEqual(self.deliver()['status'], 'quiet')
        self.assertEqual(len(self.calls), 1)
        next_key, = self.reserve(612)
        self.assertEqual(self.store.pending_cycle(612)[1]['event_ids'], ['later'])
        self.assertEqual(self.deliver(613)['status'], 'accepted')
        self.assertIn(next_key, self.calls[1][2])
        self.assertEqual(len(self.calls), 2)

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
        self.assertIn('wake window', view['events']['reason'])
        self.assertEqual(len(self.reserve(3610)), 1)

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
        self.assertEqual(self.state['event_diagnostics']['unattributed']['count'], 1)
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
        sink = lambda fact: observe_turn(fact, self.catalog, self.graph, event_entries(self.store), self.groups, self.state, 10, registry=self.store)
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
            controller.collect(config, now=10)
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
