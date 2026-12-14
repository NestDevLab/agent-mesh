"""Activation safety: temporary stores and fake transports; no live collection."""
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location('event_fixture', HERE / 'turn-events.test.py')
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
c = fixture.controller


class EventSafety(unittest.TestCase):
    def setUp(self):
        self.b = fixture.TurnEvents('test_duplicate_fact_and_append_crash_replay')
        self.b.setUp()
        self.addCleanup(self.b.doCleanups)

    def config(self):
        b = self.b
        log, project = b.observation_fixture()
        (b.root / 'mode').write_text('codex')
        return log, {**b.config, 'state': str(b.root / 'controller.json'), 'mode_file': str(b.root / 'mode'),
                     'schedule_state': str(b.store.root), 'groups_state': str(b.groups.state_dir), 'projects': [project]}

    def context(self, config, at=10):
        b = self.b
        from mesh_event_dispatch import reduced_graph
        c.save(b.root / 'event-snapshot.json', {'schema': 'agent-mesh.event-context.v1', 'created_at': at,
               'graph': reduced_graph(b.graph, ['work']), 'item_schemes': ['work']})

    def test_per_item_overflow_keeps_other_item_wake_and_recoverable_source(self):
        from mesh_event_dispatch import attribution, event_entries, scan_events
        b = self.b
        other, worker = 'work:other', fixture.WORKER + '-other'
        b.groups.link_ledger(b.admin, b.group, other, lead=True)
        b.store.add({'id': 'other', 'name': 'Other', 'purpose': 'Read work', 'item_ref': other,
                     'owner': 'operator', 'trigger': {'kind': 'event', 'source': fixture.SOURCE}}, now=1, groups=b.groups)
        b.items[other] = {'ref': other, 'fields': {}}
        b.catalog['sessions'].append({'sessionId': worker, 'claims': []})
        b.catalog['sessions'][1]['claims'].append({'id': 'other-owner', 'role': 'responsible', 'itemRef': other,
            'status': 'active', 'session': fixture.FIRST, 'order': 1})
        b.graph['links'].append({'session': worker, 'ref': other, 'until': None})
        log, project = b.observation_fixture()
        state, errors = {}, []
        scope = lambda fact: attribution(fact.get('ref'), b.catalog, b.graph, {fixture.ITEM, other})[0]
        c.observe(project, state, 10, b.catalog, {}, event_sink=b.sink, event_scope=scope)
        b.catalog['sessions'][1]['claims'][0]['order'] = 7
        facts = [b.fact('bad-' + str(i)) for i in range(70)]
        facts.insert(67, b.fact('healthy', ref=worker))
        log.write_text(''.join(json.dumps(fact) + '\n' for fact in facts))
        c.observe(project, state, 11, b.catalog, {}, event_sink=b.sink, event_scope=scope, errors=errors)
        self.assertEqual(len(state['pending_event_facts']), 64)
        self.assertEqual(state['cursors'][str(log)], len(log.read_bytes()))
        block = state['blocked_event_items'][fixture.ITEM]
        span = block['sources'][str(log)]
        self.assertEqual(span['count'], 6)
        source = log.read_bytes()[span['start']:span['through']]
        recoverable = {r['event_id'] for r in map(json.loads, source.splitlines()) if scope(r) == fixture.ITEM}
        self.assertEqual(recoverable, {'bad-' + str(i) for i in range(64, 70)})
        state = json.loads(json.dumps(state))  # restart retains block and source locations
        keys = scan_events(b.config, b.store, event_entries(b.store), b.groups, 12, errors,
                           lambda ref: b.items[ref], blocked_items={fixture.ITEM: 'event retry overflow'})
        self.assertEqual(len(keys), 1)
        self.assertEqual(b.deliver(13)['status'], 'accepted')
        self.assertIn(other, b.calls[0][2])
        self.assertEqual(b.store.show('events')['events']['reason'], 'event retry overflow')

    def test_retry_quotas_are_per_item(self):
        b = self.b
        log, project = b.observation_fixture()
        state = {}
        def sink(fact):
            raise ValueError('bad item configuration')
        scope = lambda fact: fact['item_ref']
        c.observe(project, state, 10, b.catalog, {}, event_sink=sink, event_scope=scope)
        log.write_text(''.join(json.dumps(b.fact(str(i), item_ref='work:' + ('a' if i < 64 else 'b'))) + '\n'
                               for i in range(128)))
        c.observe(project, state, 11, b.catalog, {}, event_sink=sink, event_scope=scope)
        self.assertEqual(len(state['pending_event_facts']), 128)
        self.assertEqual(state['blocked_event_items'], {})
        # Repair one item: its retries advance despite another item's persistent failures.
        def partial(fact):
            if fact['item_ref'] == 'work:a':
                raise ValueError('still broken')
            return True
        c.observe(project, state, 12, b.catalog, {}, event_sink=partial, event_scope=scope)
        self.assertLess(sum(r['item_ref'] == 'work:b' for r in state['pending_event_facts'].values()), 64)

    def test_invalid_utf8_fact_is_lossless_retry_not_a_file_block(self):
        b = self.b
        log, config = self.config()
        self.context(config)
        invalid = b'{"event_id":"bad","body":"\xff"}\n'
        with patch.object(c, 'command', return_value=json.dumps(b.catalog)), patch(
                'mesh_schedule_dispatch.read_item', side_effect=lambda mesh, ref, remaining: b.items[ref]):
            c.step(config, deliver=False, now=10)
            log.write_bytes(invalid + (json.dumps(b.fact('healthy')) + '\n').encode())
            c.step(config, deliver=False, now=11)
            state = c.read(config['state'])['projects']['example']
            row = next(iter(state['pending_event_facts'].values()))
            self.assertEqual(row['raw'].encode('utf-8', 'surrogateescape'), invalid)
            self.assertEqual(state['cursors'][str(log)], len(log.read_bytes()))
            c.step(config, deliver=False, now=12)
        state = c.read(config['state'])['projects']['example']
        self.assertEqual(len(state['pending_event_facts']), 1)
        self.assertEqual(len(b.events()), 1)

    def test_earlier_reattributed_retry_expands_overflow_span(self):
        b = self.b
        log, project = b.observation_fixture()
        state = {}
        scope = lambda fact: fact.get('item_ref')
        def fail(fact):
            raise ValueError('broken')
        c.observe(project, state, 10, b.catalog, {}, event_sink=fail, event_scope=scope)
        facts = [b.fact('early')] + [b.fact(str(i), item_ref='work:a') for i in range(90)]
        log.write_text(''.join(json.dumps(f) + '\n' for f in facts))
        c.observe(project, state, 11, b.catalog, {}, event_sink=fail, event_scope=scope)
        c.observe(project, state, 12, b.catalog, {}, event_sink=fail, event_scope=lambda fact: 'work:a')
        span = state['blocked_event_items']['work:a']['sources'][str(log)]
        self.assertEqual(span['start'], 0)
        self.assertEqual(span.get('replayed_through', 0), 0)
        # Rotate the diagnostic ID tail; source spans still retain the early ID.
        with log.open('a') as out:
            out.writelines(json.dumps(b.fact('later-' + str(i), item_ref='work:a')) + '\n' for i in range(20))
        c.observe(project, state, 13, b.catalog, {}, event_sink=fail, event_scope=lambda fact: 'work:a')
        self.assertNotIn('early', span['recent_ids'])
        recovered = [json.loads(row)['event_id'] for row in log.read_bytes()[span['start']:span['through']].splitlines()]
        self.assertIn('early', recovered)

    def test_retry_rotation_survives_real_step_save_and_reload(self):
        b = self.b
        log, config = self.config()
        self.context(config)
        original = c.observe
        for same_item in (False, True):
            with self.subTest(same_item=same_item):
                c.save(config['state'], {'projects': {}, 'version': 1})
                accepted = []
                facts = [b.fact(str(i), item_ref='work:a' if same_item else 'work:' + str(i).zfill(2)) for i in range(17)]
                healthy = max(facts, key=lambda f: c.key([str(log), json.dumps(f) + '\n']))['event_id']
                repaired = False
                def sink(fact):
                    if repaired and fact['event_id'] == healthy:
                        accepted.append(healthy)
                        return True
                    raise ValueError('broken')
                def observe(*args, **kwargs):
                    kwargs.update(event_sink=sink, event_scope=lambda f: f['item_ref'])
                    return original(*args, **kwargs)
                log.write_text('')
                with patch.object(c, 'observe', side_effect=observe), patch.object(c, 'command', return_value=json.dumps(b.catalog)), patch(
                        'mesh_schedule_dispatch.read_item', side_effect=lambda mesh, ref, remaining: b.items[ref]):
                    c.step(config, deliver=False, now=10)
                    log.write_text(''.join(json.dumps(f) + '\n' for f in facts))
                    c.step(config, deliver=False, now=11)
                    repaired = True
                    for at in (12, 13, 14):
                        c.step(config, deliver=False, now=at)
                self.assertEqual(accepted, [healthy])

    def test_source_group_prompt_reports_omitted_groups(self):
        from mesh_schedule_dispatch import message
        text = message({'id': 'events', 'item_ref': 'work:item', 'name': 'Events', 'purpose': 'Read'},
                       {'occurrence': 1, 'run_key': 'key', 'origin': 'event', 'event_group': 'lead',
                        'source_groups': ['group-' + str(i) for i in range(20)]})
        self.assertIn('Omitted source groups: 4', text)
        self.assertIn('agent-mesh schedule show events', text)

    def cycle(self, config, at, **kwargs):
        b = self.b
        with patch.object(c, 'command', return_value=json.dumps(b.catalog)), patch(
                'mesh_schedule_dispatch.read_item', side_effect=lambda mesh, ref, remaining: b.items[ref]):
            return c.step(config, now=at, **kwargs)

    def test_snapshot_outage_holds_100_questions_without_quarantine(self):
        b = self.b
        log, config = self.config()
        other = 'codex:99999999-9999-4999-8999-999999999999'
        b.catalog['sessions'].append({'sessionId': other, 'claims': []})
        self.context(config)
        self.cycle(config, 10, deliver=False)
        log.write_text(json.dumps({'kind': [], 'ref': fixture.WORKER}) + '\n' + ''.join(json.dumps(b.fact('q' + str(i), ref=other, kind='QUESTION')) + '\n' for i in range(100)))
        c.save(b.root / 'event-snapshot.json', {'schema': 'agent-mesh.event-context.v1', 'created_at': 11, 'error': 'outage'})
        (b.root / 'director.json').write_text(json.dumps({'threads': {'due': {'wait': {'until': 1}}}}))
        report = self.cycle(config, 11, deliver=False)
        state = c.read(config['state'])['projects']['example']
        self.assertEqual(state['cursors'][str(log)], 0)
        self.assertFalse(state['pending_event_facts'])
        self.assertFalse(state['blocked_event_items'])
        self.assertEqual(len(state['pending']), 1)  # unrelated deadline still observed
        self.assertIn('event preparation unavailable', str(report['errors']))
        self.context(config, 12)
        self.cycle(config, 12, deliver=False)
        state = c.read(config['state'])['projects']['example']
        self.assertEqual(len(state['pending']), 101)
        self.assertEqual(state['cursors'][str(log)], len(log.read_bytes()))
        self.assertFalse(state['blocked_event_items'])

    def blocked_fixture(self):
        b = self.b
        log, config = self.config()
        self.context(config)
        self.cycle(config, 10, deliver=False)
        b.catalog['sessions'][1]['claims'][0]['order'] = 7
        log.write_text(''.join(json.dumps(b.fact('w' + str(i))) + '\n' for i in range(70)))
        self.cycle(config, 11, deliver=False)
        return log, config

    def test_repaired_item_automatically_replays_overflow_and_new_fact(self):
        b = self.b
        log, config = self.blocked_fixture()
        b.catalog['sessions'][1]['claims'][0]['order'] = 1
        # Put a duplicate typed event into the overflow span: replay remains idempotent.
        with log.open('a') as out:
            out.write(json.dumps(b.fact('w64')) + '\n')
            out.write(json.dumps(b.fact('after-repair')) + '\n')
        counts = []
        for at in range(12, 24):
            self.context(config, at)
            self.cycle(config, at, deliver=False)
            counts.append(len(b.events()))
        self.assertEqual(len(b.events()), 71)
        self.assertTrue(all(b - a <= 32 for a, b in zip([0] + counts, counts)))
        state = c.read(config['state'])['projects']['example']
        self.assertFalse(state['pending_event_facts'])
        self.assertFalse(state['blocked_event_items'])
        self.assertIsNotNone(b.store.show('events')['latest_run'])
        with log.open('a') as out:
            out.write(json.dumps(b.fact('fresh')) + '\n')
        self.cycle(config, 24, deliver=False)
        self.assertEqual(len(b.events()), 72)

    def test_missing_or_changed_source_requires_recorded_loss_acceptance(self):
        b = self.b
        log, config = self.blocked_fixture()
        state = c.read(config['state'])
        ps = state['projects']['example']
        ps['pending_event_facts'] = {}  # isolate recovery after retained retries drain
        c.save(config['state'], state)
        original = log.read_bytes()
        for changed in (True, False):
            with self.subTest(changed=changed):
                if changed:
                    log.write_bytes(original.replace(b'w64', b'x64'))
                else:
                    log.unlink()
                # No new-source observation is needed to validate a saved recovery span.
                errors = []
                c.replay_event_spans(ps, b.sink, lambda f: fixture.ITEM, errors)
                self.assertTrue(ps['blocked_event_items'][fixture.ITEM]['source_error'])
                self.assertIn('blocked', str(errors))
                self.assertFalse(b.events())
                log.write_bytes(original)
        c.save(config['state'], state)
        with self.assertRaises(ValueError):
            c.accept_event_loss(config, 'example', fixture.ITEM, '')
        c.accept_event_loss(config, 'example', fixture.ITEM, 'Operator accepts unavailable source')
        ps = c.read(config['state'])['projects']['example']
        self.assertFalse(ps['blocked_event_items'])
        receipt = ps['accepted_event_losses'][0]
        self.assertEqual(receipt['session'], config['session'])
        self.assertEqual(receipt['item_ref'], fixture.ITEM)
        self.assertIn('sources', receipt['block'])

    def test_truncated_source_stays_blocked_in_real_step_with_loss_command(self):
        b = self.b
        log, config = self.blocked_fixture()
        state = c.read(config['state'])
        state['projects']['example']['pending_event_facts'] = {}
        c.save(config['state'], state)
        log.write_text('')
        report = self.cycle(config, 12, deliver=False)
        state = c.read(config['state'])['projects']['example']
        self.assertIn('source', state['blocked_event_items'][fixture.ITEM]['source_error'])
        self.assertIn('--accept-event-loss example', str(report['errors']))

    def test_accepting_truncation_allows_future_facts_without_discarding_others(self):
        b = self.b
        log, config = self.blocked_fixture()
        state = c.read(config['state'])
        state['projects']['example']['pending_event_facts'] = {}
        c.save(config['state'], state)
        b.catalog['sessions'][1]['claims'][0]['order'] = 1
        log.write_text('')
        self.cycle(config, 12, deliver=False)
        c.accept_event_loss(config, 'example', fixture.ITEM, 'Accept truncated item source')
        log.write_text(json.dumps(b.fact('fresh-after-loss')) + '\n')
        self.cycle(config, 13, deliver=False)
        self.assertEqual([e['event_id'] for e in b.events()], ['fresh-after-loss'])
        receipt = c.read(config['state'])['projects']['example']['accepted_event_losses'][0]
        self.assertEqual(receipt['cursor_resets'][str(log)]['to'], 0)

    def test_overflow_replay_is_bounded_and_checkpointed_across_saves(self):
        b = self.b
        log, config = self.blocked_fixture()
        state = c.read(config['state'])
        ps = state['projects']['example']
        ps['pending_event_facts'] = {}
        span = ps['blocked_event_items'][fixture.ITEM]['sources'][str(log)]
        span['start'] = 0
        stat = log.stat()
        span['proof'] = c.source_proof(0, span['through'], log.read_bytes(), [stat.st_dev, stat.st_ino])
        b.catalog['sessions'][1]['claims'][0]['order'] = 1
        scope = lambda f: fixture.ITEM
        for expected in (16, 32, 48, 64, 70):
            c.replay_event_spans(ps, b.sink, scope, [])
            c.save(config['state'], state)
            state = c.read(config['state'])
            ps = state['projects']['example']
            self.assertEqual(len(b.events()), expected)
        self.assertFalse(ps['blocked_event_items'])

    def test_single_fact_over_byte_quota_is_recoverable_after_repair(self):
        b = self.b
        log, config = self.config()
        self.context(config)
        self.cycle(config, 10, deliver=False)
        b.catalog['sessions'][1]['claims'][0]['order'] = 7
        log.write_text(json.dumps(b.fact('large', body='x' * 1048576)) + '\n')
        self.cycle(config, 11, deliver=False)
        self.assertIn(fixture.ITEM, c.read(config['state'])['projects']['example']['blocked_event_items'])
        b.catalog['sessions'][1]['claims'][0]['order'] = 1
        self.cycle(config, 12, deliver=False)
        self.assertFalse(c.read(config['state'])['projects']['example']['blocked_event_items'])
        self.assertEqual(len(b.events()), 1)

    def test_replacement_longer_than_old_cursor_preserves_unrelated_questions(self):
        b = self.b
        log, config = self.blocked_fixture()
        state = c.read(config['state'])
        ps = state['projects']['example']
        ps['pending_event_facts'] = {}
        other = 'codex:99999999-9999-4999-8999-999999999999'
        b.catalog['sessions'].append({'sessionId': other, 'claims': []})
        log.unlink()
        log.write_text(''.join(json.dumps(b.fact('replacement-' + str(i), ref=other, kind='QUESTION')) + '\n' for i in range(200)))
        self.assertGreater(len(log.read_bytes()), ps['cursors'][str(log)])
        c.replay_event_spans(ps, b.sink, lambda f: fixture.ITEM, [])
        self.assertTrue(ps['blocked_event_items'][fixture.ITEM]['source_error'])
        c.save(config['state'], state)
        c.accept_event_loss(config, 'example', fixture.ITEM, 'Accept replaced source')
        b.catalog['sessions'][1]['claims'][0]['order'] = 1
        self.cycle(config, 12, deliver=False)
        ps = c.read(config['state'])['projects']['example']
        self.assertEqual(len(ps['pending']), 200)
        self.assertEqual(ps['accepted_event_losses'][0]['cursor_resets'][str(log)]['to'], 0)

    def test_malformed_interleaved_rows_keep_independent_retries_not_item_block(self):
        b = self.b
        log, config = self.config()
        self.context(config)
        self.cycle(config, 10, deliver=False)
        b.catalog['sessions'][1]['claims'][0]['order'] = 7
        facts = [(json.dumps(b.fact('mixed-' + str(i))) + '\n').encode() for i in range(70)]
        malformed = [b'\n', b'{bad}\n', b'{"body":"\xff"}\n', b'[]\n'] + [
            (json.dumps(row) + '\n').encode() for row in (
                {'event_id': 'bad-ref', 'kind': 'QUESTION', 'ref': []},
                {'event_id': 'bad-kind', 'kind': [], 'ref': fixture.WORKER},
                {'event_id': 'bad-ref-object', 'kind': 'QUESTION', 'ref': {}})]
        log.write_bytes(b''.join(facts[:65] + malformed + facts[65:]))
        self.cycle(config, 11, deliver=False)
        b.catalog['sessions'][1]['claims'][0]['order'] = 1
        for at in range(12, 32):
            self.cycle(config, at, deliver=False)
        ps = c.read(config['state'])['projects']['example']
        self.assertEqual(len(b.events()), 70)
        self.assertNotIn(fixture.ITEM, ps['blocked_event_items'])
        self.assertEqual(len(ps['pending_event_facts']), 7)
        self.assertEqual({r['item_ref'] for r in ps['pending_event_facts'].values()}, {'unresolved'})

    def test_replayed_schedule_observations_use_durable_receipt_retry_path(self):
        import sqlite3
        b = self.b
        log, config = self.config()
        self.context(config)
        self.cycle(config, 10, deliver=False)
        run = b.store.run('events', 'manual', 10)
        b.store.begin_attempt(run, 10)
        b.store.finish_attempt(run, 'delivered', 10, evidence='proof:fake-delivery', destination=fixture.WORKER, group_id=b.group)
        b.catalog['sessions'][1]['claims'][0]['order'] = 7
        log.write_text(''.join(json.dumps(b.fact('receipt-' + str(i), schedule_run_key=run,
                           kind='ERROR' if i == 65 else 'QUESTION')) + '\n' for i in range(70)))
        self.cycle(config, 11, deliver=False)
        b.catalog['sessions'][1]['claims'][0]['order'] = 1
        original, failed, saw_pending = c.ScheduleStore.record_observation, [], False
        def record(store, **receipt):
            if receipt['event_id'] == 'receipt-64' and not failed:
                failed.append(True)
                raise sqlite3.OperationalError('temporary receipt storage outage')
            return original(store, **receipt)
        with patch.object(c.ScheduleStore, 'record_observation', new=record):
            for at in range(12, 24):
                self.cycle(config, at, deliver=False)
                ps = c.read(config['state'])['projects']['example']
                saw_pending |= bool(ps.get('pending_schedule_observations'))
        self.assertTrue(failed)
        self.assertTrue(saw_pending)
        self.assertFalse(ps.get('pending_schedule_observations'))
        self.assertFalse(ps['blocked_event_items'])
        with b.store.transaction() as db:
            observations = db.execute('SELECT event_id,kind FROM observations WHERE run_key=?', (run,)).fetchall()
        self.assertEqual(len(observations), 70)
        self.assertIn(('receipt-65', 'error'), {(r['event_id'], r['kind']) for r in observations})

    def test_replay_verification_reads_only_replayed_chunks_not_large_prefix(self):
        b = self.b
        log, config = self.config()
        prefix = (json.dumps({'kind': 'SELECTED', 'body': 'x' * 1024}) + '\n') * 2048
        log.write_text(prefix)
        self.context(config)
        self.cycle(config, 10, deliver=False)
        b.catalog['sessions'][1]['claims'][0]['order'] = 7
        with log.open('a') as out:
            out.writelines(json.dumps(b.fact('tail-' + str(i))) + '\n' for i in range(70))
        self.cycle(config, 11, deliver=False)
        ps = c.read(config['state'])['projects']['example']
        ps['pending_event_facts'] = {}
        b.catalog['sessions'][1]['claims'][0]['order'] = 1
        with patch.object(c.os, 'pread', wraps=c.os.pread) as reads:
            c.replay_event_spans(ps, b.sink, lambda f: fixture.ITEM, [])
        self.assertTrue(reads.call_args_list)
        self.assertLessEqual(sum(call.args[1] for call in reads.call_args_list), 2 * c.SOURCE_CHUNK)
        self.assertTrue(all(call.args[2] >= len(prefix.encode()) for call in reads.call_args_list))
        self.assertEqual(len(b.events()), 6)

    def test_missing_source_retains_retry_reattributed_into_full_item(self):
        b = self.b
        log, project = b.observation_fixture()
        missing = b.root / 'removed-source.jsonl'
        missing.write_text('')
        project['event_files'].append(str(missing))
        state, errors, accepted = {}, [], []
        def fail(fact):
            if fact.get('item_ref') == 'work:healthy':
                accepted.append(fact['event_id'])
                return True
            raise ValueError('item misconfigured')
        scope = lambda fact: fact.get('item_ref')
        c.observe(project, state, 10, b.catalog, {}, event_sink=fail, event_scope=scope)
        missing.write_text(json.dumps(b.fact('early')) + '\n')
        log.write_text(''.join(json.dumps(b.fact(str(i), item_ref='work:a')) + '\n' for i in range(64)))
        c.observe(project, state, 11, b.catalog, {}, event_sink=fail, event_scope=scope)
        original = next(row for row in state['pending_event_facts'].values() if row['source'] == str(missing))
        missing.unlink()
        with log.open('a') as out:
            out.write(json.dumps(b.fact('healthy', item_ref='work:healthy')) + '\n')
        scope = lambda fact: fact.get('item_ref') or 'work:a'
        c.observe(project, state, 12, b.catalog, {}, event_sink=fail, event_scope=scope, errors=errors)
        c.save(b.root / 'retained.json', state)
        state = c.read(b.root / 'retained.json')
        self.assertIn(original, state['pending_event_facts'].values())
        self.assertEqual(len(state['pending_event_facts']), 65)
        self.assertEqual(accepted, ['healthy'])
        block = state['blocked_event_items']['work:a']
        self.assertIn('early', block['sources'][str(missing)]['recent_ids'])
        self.assertTrue(block['source_error'])
        self.assertIn('retained_retry', str(errors))

    def test_event_fault_does_not_block_same_item_timed_delivery(self):
        import mesh_schedule_dispatch as d
        b = self.b
        _, config = self.blocked_fixture()
        b.catalog['sessions'][1]['claims'][0]['order'] = 1
        b.store.add({'id': 'timed', 'name': 'Timed', 'purpose': 'Read item', 'item_ref': fixture.ITEM,
                     'owner': 'operator', 'trigger': {'kind': 'interval', 'seconds': 60, 'anchor': 0}}, now=1)
        # Also leave a pending event run; exclusion must choose the timed entry.
        b.observe(b.fact('already-recorded'))
        b.reserve(12)
        with patch.object(d, 'native_transport', side_effect=lambda *args, **kwargs: b.transport(*args)):
            report = self.cycle(config, 60)
        self.assertEqual(report['schedules']['delivery']['status'], 'accepted')
        self.assertIn('Entry: Timed', b.calls[0][2])
        self.assertIn(fixture.ITEM, c.read(config['state'])['projects']['example']['blocked_event_items'])
        self.assertEqual(b.store.show('events')['latest_run']['state'], 'pending')

    def test_unreadable_registry_is_a_collect_error_not_loop_failure(self):
        b = self.b
        _, config = self.config()
        with patch.object(c, 'ScheduleStore', side_effect=OSError('registry unreadable')):
            c.collect(config, now=10)
        self.assertEqual(c.read(b.root / 'event-snapshot.json')['error'], 'registry unreadable')
        self.assertEqual(c.read(b.root / 'pr-snapshots.json'), {})
        self.context(config, 11)
        self.cycle(config, 11, deliver=False)

    def test_registry_projection_failure_is_saved_and_collect_returns(self):
        import sqlite3
        b = self.b
        _, config = self.config()
        with patch.object(c.ScheduleStore, 'projection', side_effect=sqlite3.OperationalError('registry cannot be read')):
            c.collect(config, now=10)
        self.assertIn('registry cannot be read', c.read(b.root / 'event-snapshot.json')['error'])
        self.assertEqual(c.read(b.root / 'pr-snapshots.json'), {})

    def test_event_add_without_lead_is_atomic_refusal(self):
        b = self.b
        raw = {'id': 'missing', 'name': 'Missing', 'purpose': 'Read work', 'item_ref': 'work:missing',
               'owner': 'operator', 'trigger': {'kind': 'event', 'source': fixture.SOURCE}}
        for groups in (None, b.groups):
            with self.assertRaisesRegex(ValueError, 'exactly one lead group'):
                b.store.add(raw, now=10, groups=groups)
        self.assertEqual([e['id'] for e in b.store.projection()['entries']], ['events'])

    def test_collect_saves_reduced_context_without_claims_or_payload(self):
        b = self.b
        _, config = self.config()
        b.graph.update(roleClaims=[{'secret': 'never snapshot'}], ignored='untrusted data')
        b.graph['edges'] = [{'type': 'spawned-by', 'from': 'child', 'to': 'parent', 'payload': 'edge-secret', 'title': 'edge-title'}]
        b.graph['nodes'] = [{'id': 'child', 'agent': 'codex', 'runtimeUuid': fixture.WORKER.split(':')[1],
                             'title': 'not needed', 'cloudIdentity': {'provider': 'codex', 'nativeId': 'native', 'payload': 'cloud-secret', 'claims': ['forbidden']}, 'launches': [{'kind': 'spawn', 'caller': fixture.FIRST}]}]
        def command(argv, **kwargs):
            return json.dumps(b.graph if 'show' in argv else {'adapters': [{'scheme': 'work', 'command': ['private']} ]})
        with patch.object(c, 'command', side_effect=command):
            c.collect(config, now=10)
        saved = json.loads((b.root / 'event-snapshot.json').read_text())
        encoded = json.dumps(saved)
        for unwanted in ('roleClaims', 'secret', 'title', 'ignored', 'private', 'edge-secret', 'cloud-secret', 'claims', 'payload'):
            self.assertNotIn(unwanted, encoded)
        self.assertEqual(saved['created_at'], 10)
        self.assertEqual(saved['graph']['links'], b.graph['links'])

    def test_step_reads_only_fenced_catalog_and_saved_context(self):
        b = self.b
        _, config = self.config()
        self.context(config)
        def command(argv, **kwargs):
            self.assertIn('catalog', argv)
            return json.dumps(b.catalog)
        with patch.object(c, 'command', side_effect=command), patch('mesh_schedule_dispatch.read_item', side_effect=lambda mesh, ref, remaining: b.items[ref]):
            report = c.step(config, deliver=False, now=11)
        self.assertEqual(report['events']['snapshot']['age_seconds'], 1)
        self.assertFalse(report['errors'])

    def test_stale_failed_and_missing_context_defer_turns_only(self):
        b = self.b
        for value in (None, {'schema': 'agent-mesh.event-context.v1', 'created_at': 1, 'graph': {}},
                      {'schema': 'agent-mesh.event-context.v1', 'created_at': 199, 'error': 'adapter timeout'},
                      {'schema': 'agent-mesh.event-context.v1', 'created_at': 999, 'graph': {}}):
            with self.subTest(value=value):
                log, config = self.config()
                c.save(b.root / 'controller.json', {'projects': {}, 'version': 1})
                cp = b.root / 'event-snapshot.json'
                if value is not None:
                    c.save(cp, value)
                elif cp.exists():
                    cp.unlink()
                with patch.object(c, 'command', return_value=json.dumps(b.catalog)), patch('mesh_schedule_dispatch.read_item', side_effect=lambda mesh, ref, remaining: b.items[ref]):
                    c.step(config, deliver=False, now=200)
                    log.write_text(json.dumps(b.fact('deferred')) + '\n')
                    report = c.step(config, deliver=False, now=201)
                state = json.loads((b.root / 'controller.json').read_text())['projects']['example']
                self.assertEqual(len(state['pending_event_facts']), 0)
                self.assertEqual(state['cursors'][str(log)], 0)
                self.assertEqual(state.get('pending', {}), {})
                self.assertTrue(any(e['component'] == 'events' for e in report['errors']))

    def test_collect_failure_replaces_old_success_with_visible_failure(self):
        b = self.b
        _, config = self.config()
        self.context(config)
        with patch.object(c, 'command', side_effect=TimeoutError('graph timeout')):
            c.collect(config, now=11)
        value = json.loads((b.root / 'event-snapshot.json').read_text())
        self.assertEqual(value['error'], 'graph timeout')
        self.assertNotIn('graph', value)

    def test_snapshot_cannot_supply_responsible_claims(self):
        b = self.b
        _, config = self.config()
        b.observe()
        b.reserve()
        self.context(config)
        for row in b.catalog['sessions']:
            row['claims'] = []
        with patch.object(c, 'command', return_value=json.dumps(b.catalog)), patch(
                'mesh_schedule_dispatch.read_item', side_effect=lambda mesh, ref, remaining: b.items[ref]), patch(
                'mesh_schedule_dispatch.native_transport', side_effect=AssertionError('unexpected transport')):
            report = c.step(config, now=11)
        self.assertIn('no responsible', report['schedules']['delivery']['reason'])
        self.assertEqual(report['schedules']['delivery']['native_calls'], 0)

    def test_old_and_new_group_events_coalesce_once_after_transfer(self):
        b = self.b
        b.observe()
        new = b.groups.create_group(b.admin, 'New lead')['group_id']
        b.groups.link_ledger(b.admin, new, fixture.ITEM)
        b.groups.transfer_ledger_lead(b.admin, fixture.ITEM, from_group_id=b.group, to_group_id=new)
        b.observe(b.fact('after-transfer'))
        keys = b.reserve(11)
        self.assertEqual(len(keys), 1)
        run = b.store.show('events')['latest_run']
        self.assertEqual(set(run['source_groups']), {b.group, new})
        self.assertEqual(b.store.show('events')['events']['pending'], 0)
        self.assertEqual(b.reserve(12), [])

    def test_transfer_wake_does_not_grant_old_group_access(self):
        from mesh_group_store import GroupActor
        b = self.b
        b.observe()
        new = b.groups.create_group(b.admin, 'New lead')['group_id']
        recipient = 'claude:99999999-9999-4999-8999-999999999999'
        for member in (fixture.SENDER, recipient):
            b.groups.add_member(b.admin, new, member)
        b.groups.link_ledger(b.admin, new, fixture.ITEM)
        b.groups.transfer_ledger_lead(b.admin, fixture.ITEM, from_group_id=b.group, to_group_id=new)
        b.catalog['sessions'][1]['claims'] = []
        b.catalog['sessions'][2]['claims'] = []
        b.catalog['sessions'].append({'sessionId': recipient, 'claims': [{'id': 'new-owner', 'role': 'responsible',
            'itemRef': fixture.ITEM, 'order': 1, 'status': 'active', 'session': recipient}]})
        b.reserve(11)
        self.assertEqual(b.deliver(12)['status'], 'accepted')
        self.assertEqual(b.calls[0][0], recipient)
        with self.assertRaises(ValueError):
            b.groups.events(GroupActor(session_id=recipient), b.group)

    def test_lead_transfer_preserves_old_pending_event_and_source_reference(self):
        b = self.b
        b.observe()
        old_seq = b.events()[0]['seq']
        new = b.groups.create_group(b.admin, 'New lead')['group_id']
        for member in (fixture.SENDER, fixture.FIRST, fixture.SECOND):
            b.groups.add_member(b.admin, new, member)
        b.groups.link_ledger(b.admin, new, fixture.ITEM)
        b.groups.transfer_ledger_lead(b.admin, fixture.ITEM, from_group_id=b.group, to_group_id=new)
        self.assertEqual(len(b.reserve(11)), 1)
        self.assertEqual(b.deliver(12)['status'], 'accepted')
        self.assertIn(b.group, b.calls[0][2])
        run = b.store.show('events')['latest_run']
        self.assertEqual(run['group_id'], new)
        self.assertEqual(b.store.show('events')['events']['cursor'], old_seq)
        self.assertEqual(b.reserve(13), [])

    def test_global_baseline_skips_history_in_previous_lead(self):
        b = self.b
        b.observe()
        new = b.groups.create_group(b.admin, 'Other lead')['group_id']
        b.groups.link_ledger(b.admin, new, fixture.ITEM)
        b.groups.transfer_ledger_lead(b.admin, fixture.ITEM, from_group_id=b.group, to_group_id=new)
        b.store.add({'id': 'late', 'name': 'Late', 'purpose': 'Read work', 'item_ref': fixture.ITEM,
                     'owner': 'operator', 'trigger': {'kind': 'event', 'source': fixture.SOURCE}}, now=11, groups=b.groups)
        b.reserve(12)
        self.assertEqual(b.store.show('late')['run_count'], 0)
        b.observe(b.fact('new-after-entry'))
        b.reserve(13)
        self.assertEqual(b.store.show('late')['run_count'], 1)


if __name__ == '__main__':
    unittest.main()
