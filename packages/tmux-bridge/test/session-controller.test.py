import copy
import contextlib
import datetime as dt
import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('controller', Path(__file__).resolve().parents[1] / 'bin/session-controller.py')
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)


class ControllerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        lock_root = patch.object(c, 'instance_lock_root', return_value=self.root / 'locks', create=True)
        lock_root.start()
        self.addCleanup(lock_root.stop)
        self.ledger = self.root / 'item.md'
        self.ledger.write_text('old')
        self.events = self.root / 'events.jsonl'
        self.events.write_text('{"id":"historical"}\n')
        self.director = self.root / 'director.json'
        self.director.write_text('{}')
        self.project = {'id': 'example', 'ledger': [str(self.ledger)],
                        'event_files': [str(self.events)], 'director_state': str(self.director)}
        self.now = dt.datetime(2026, 11, 3, 11, tzinfo=dt.timezone.utc).timestamp()

    def test_new_event_file_after_baseline_keeps_first_complete_rows(self):
        late = self.root / 'late.jsonl'
        self.project['event_files'].append(str(late))
        state = {}
        c.observe(self.project, state, self.now)
        self.assertEqual(state.get('pending', {}), {})
        late.write_text('{"kind":"CHANGED","value":1}\n{"kind":"CHANGED","value":2}\n{"kind":')
        c.observe(self.project, state, self.now + 1)
        self.assertEqual([item['value']['value'] for item in state['pending'].values()], [1, 2])
        c.observe(self.project, state, self.now + 2)
        self.assertEqual(len(state['pending']), 2)

    def test_legacy_baseline_keeps_first_rows_of_new_event_file(self):
        late = self.root / 'late.jsonl'
        self.project['event_files'] = [str(self.root / '*.jsonl')]
        state = {}
        c.observe(self.project, state, self.now)
        state.pop('event_patterns')
        state.pop('baseline_complete')  # state written by the previous controller
        c.observe(self.project, state, self.now + 0.5)  # migrate pattern identities first
        late.write_text('{"kind":"CHANGED","value":1}\n')
        c.observe(self.project, state, self.now + 1)
        self.assertEqual(len(state['pending']), 1)
        self.assertEqual(next(iter(state['pending'].values()))['value']['value'], 1)

    def test_new_pattern_baselines_old_rows_then_new_file_starts_at_zero(self):
        state = {}
        c.observe(self.project, state, self.now)
        folder = self.root / 'incoming'
        folder.mkdir()
        (folder / 'old.jsonl').write_text('{"kind":"CHANGED","value":1}\n')
        self.project['event_files'].append(str(folder / '*.jsonl'))
        c.observe(self.project, state, self.now + 1)
        self.assertFalse(state.get('pending'))
        (folder / 'new.jsonl').write_text('{"kind":"CHANGED","value":2}\n')
        c.observe(self.project, state, self.now + 2)
        self.assertEqual(len(state['pending']), 1)
        self.assertEqual(next(iter(state['pending'].values()))['value']['value'], 2)

    def test_legacy_new_wildcard_does_not_replay_historical_sibling(self):
        state = {}
        c.observe(self.project, state, self.now)
        state.pop('event_patterns')
        state.pop('baseline_complete')
        (self.root / 'historical.jsonl').write_text('{"kind":"CHANGED","value":1}\n')
        self.project['event_files'].append(str(self.root / '*.jsonl'))
        c.observe(self.project, state, self.now + 1)
        self.assertFalse(state.get('pending'))
        (self.root / 'new.jsonl').write_text('{"kind":"CHANGED","value":2}\n')
        c.observe(self.project, state, self.now + 2)
        self.assertEqual(len(state['pending']), 1)
        self.assertEqual(next(iter(state['pending'].values()))['value']['value'], 2)

    def test_cycle_sync_after_handover_outside_plexus_and_observe_only_has_no_sync(self):
        config = {'schedule_state': str(self.root / 'schedules'), 'state': str(self.root / 'controller.json'), 'mesh_bin': str(self.root / 'installed-bin'),
                  'session': 'codex:controller', 'claim_id': 'claim-test', 'owner_project': 'global',
                  'projects': [self.project]}
        config_path = self.root / 'config.json'
        c.save(config_path, config)
        for observe_only, sync_failure in [(False, False), (True, False), (False, True)]:
            with self.subTest(observe_only=observe_only, sync_failure=sync_failure):
                events = []
                active_guard = False

                @contextlib.contextmanager
                def guard(_config):
                    nonlocal active_guard
                    events.append('handover-completed')
                    active_guard = True
                    try:
                        yield
                    finally:
                        active_guard = False

                def invoke(argv, **_kwargs):
                    if argv[-1] == 'sync':
                        self.assertTrue(active_guard)
                        self.assertEqual(argv, [c.sys.executable, str(self.root / 'installed-bin/mesh-comms.py'), 'sync'])
                        events.append('sync')
                        if sync_failure:
                            raise c.CommandError(78, 'sync refused')
                    elif 'run' in argv:
                        self.assertTrue(active_guard)
                        events.append('role-run')
                        payload = json.loads(argv[-1])
                        self.assertNotIn('mesh-comms.py', ' '.join(payload['argv']))
                    return '{}'

                args = ['controller', '--config', str(config_path), '--once']
                if observe_only:
                    args += ['--observe-only']
                with patch.object(c.sys, 'argv', args), patch.object(c, 'mode_guard', guard), \
                        patch.object(c, 'command', side_effect=invoke), patch.object(c, 'collect'), \
                        patch.object(c, 'triage_pending') as triage, contextlib.redirect_stdout(c.sys.stderr):
                    if sync_failure:
                        with self.assertRaises(c.CommandError):
                            c.main()
                        triage.assert_not_called()
                        self.assertNotIn('role-run', events)
                    else:
                        c.main()
                        if observe_only:
                            self.assertNotIn('sync', events)
                            triage.assert_not_called()
                        else:
                            self.assertEqual(events.count('sync'), 1)
                            self.assertLess(events.index('handover-completed'), events.index('sync'))
                            self.assertLess(events.index('sync'), events.index('role-run'))

    def test_baseline_partial_rows_and_replay(self):
        state = {}
        c.observe(self.project, state, self.now)
        self.assertFalse(state.get('pending'))
        self.ledger.write_text('new')
        with self.events.open('a') as out:
            out.write('{"id":"fresh"}\n{"id":')
        c.observe(self.project, state, self.now + 1)
        self.assertEqual(len(state['pending']), 2)
        before = copy.deepcopy(state['pending'])
        c.observe(self.project, state, self.now + 2)
        self.assertEqual(state['pending'], before)
        with self.events.open('a') as out:
            out.write('"completed"}\n')
        c.observe(self.project, state, self.now + 3)
        self.assertEqual(len(state['pending']), 3)

    def test_real_deadline_closed_exclusion_without_inactivity_wake(self):
        self.director.write_text(json.dumps({'threads': {
            'live': {'last_activity_at': self.now - 21601, 'wait': {'until': self.now - 1}}, 'closed': {'wait': {'until': self.now - 1}, 'resolved': True},
            'future': {'wait': {'until': self.now + 60}}}}))
        state = {}
        c.observe(self.project, state, self.now)
        self.assertEqual([x['kind'] for x in state['pending'].values()], ['deadline'])
        self.assertTrue(c.judgment(state['pending'].values()))

    def test_repeated_content_is_a_new_transition_and_directors_are_excluded(self):
        state = {}
        c.observe(self.project, state, self.now)
        for offset, text in enumerate(['new', 'old', 'new']):
            self.ledger.write_text(text)
            c.observe(self.project, state, self.now + offset)
            for identity in state['pending']:
                state.setdefault('seen', {})[identity] = self.now
            self.assertEqual(len(state['pending']), 1)
            state['pending'] = {}
        with self.events.open('a') as out:
            out.write('{"ref":"claude:director","kind":"REPLY"}\n')
        c.observe(self.project, state, self.now + 4, {'sessions': [{'sessionId': 'claude:director', 'role': 'director'}]})
        self.assertFalse(state['pending'])

    def test_shared_log_and_triage_cache_are_project_and_payload_bound(self):
        alpha = dict(self.project, id='alpha', event_files=[], shared_event_files=[str(self.events)])
        beta = dict(self.project, id='beta', event_files=[], shared_event_files=[str(self.events)])
        states = [{}, {}]
        for project, state in zip([alpha, beta], states):
            c.observe(project, state, self.now)
        with self.events.open('a') as out:
            out.write('{"project":"alpha","kind":"REPLY","body":"quiet"}\n')
            out.write('{"project":"beta","kind":"QUESTION","body":"needs action"}\n')
        for project, state in zip([alpha, beta], states):
            c.observe(project, state, self.now + 1)
        self.assertNotEqual(set(states[0]['pending']), set(states[1]['pending']))
        keys = [c.batch_key(p, s['pending']) for p,s in zip([alpha,beta],states)]
        self.assertNotEqual(*keys)
        mode = self.root / 'mode'
        mode.write_text('claude')
        config = {'schedule_state': str(self.root / 'schedules'), 'state': str(self.root / 'controller.json'), 'mode_file': str(mode),
                  'mesh_bin': str(self.root), 'session': 'codex:self', 'projects': [alpha,beta]}
        c.save(config['state'], {'projects': {'alpha': states[0], 'beta': states[1]}})
        for project, identity, wake in zip([alpha,beta],keys,[False,True]):
            c.save(self.root / ('triage-' + identity + '.json'), {'project':project['id'],
                   'batch':identity,'result': {'wake_director':wake,'digest':project['id']}})
        catalog = {'sessions': [{'runtime':'claude','sessionId':'claude:beta','claims':[{
            'role':'director','project':'beta','status':'active','expiresAt':self.now+100}]}]}
        def invoke(argv, **kwargs):
            if 'catalog' in argv:
                return json.dumps(catalog)
            self.assertIn('beta', argv[argv.index('--message')+1])
            return '{"status":"queued"}'
        with patch.object(c,'command',side_effect=invoke):
            report = c.step(config,now=self.now+2)
        self.assertEqual(report['projects'],{'alpha':'triaged-quiet','beta':'queued'})
        self.assertFalse(report['errors'])

    def test_schedule_native_call_reserves_project_budget_even_after_error(self):
        mode = self.root / 'mode'
        mode.write_text('codex')
        config = {'schedule_state': str(self.root / 'schedules'), 'state': str(self.root / 'controller.json'),
                  'mode_file': str(mode), 'mesh_bin': str(self.root), 'session': 'codex:self',
                  'projects': [self.project]}
        self.director.write_text(json.dumps({'threads': {'due': {'wait': {'until': self.now}}}}))
        def schedule(*args, cycle_budget, **kwargs):
            self.assertEqual(cycle_budget['remaining'], 22)
            cycle_budget['native_calls'] += 1
            raise RuntimeError('interrupted after schedule transport')
        with patch.object(c, 'command', return_value='{"sessions":[]}') as command, \
                patch.object(c, 'deliver_one', side_effect=schedule):
            result = c.step(config, now=self.now)
        self.assertEqual(command.call_count, 1)  # catalog only, no project enqueue
        self.assertEqual(command.call_args.kwargs['timeout'], 2)
        self.assertEqual(result['projects']['example'], 'pending-next-cycle')
        self.assertTrue(result['errors'])

    def test_refusal_and_explicit_unknown_receipt_reconciliation(self):
        mode = self.root / 'mode'
        mode.write_text('codex')
        config = {'schedule_state': str(self.root / 'schedules'), 'state': str(self.root / 'controller.json'), 'mode_file': str(mode),
                  'mesh_bin': str(self.root), 'session':'codex:self','projects':[self.project]}
        self.director.write_text(json.dumps({'threads': {'due': {'wait':{'until':self.now}}}}))
        catalog = {'sessions':[{'runtime':'codex','sessionId':'codex:target','claims':[{
            'role':'director','project':'example','status':'active','expiresAt':self.now+100}]}]}
        with patch.object(c,'command',side_effect=[json.dumps(catalog),c.CommandError(78,'refused before enqueue')]):
            self.assertTrue(c.step(config,now=self.now)['errors'])
        ps = c.read(config['state'])['projects']['example']
        self.assertNotIn('dispatching',ps)
        with patch.object(c,'command',side_effect=[json.dumps(catalog),TimeoutError('unknown')]):
            c.step(config,now=self.now+1)
        ps = c.read(config['state'])['projects']['example']
        correlation='controller-'+ps['dispatching']['id']
        with self.assertRaises(ValueError):
            c.reconcile(config,'example','wrong','queued')
        c.reconcile(config,'example',correlation,'queued')
        ps = c.read(config['state'])['projects']['example']
        self.assertFalse(ps['pending'])
        self.assertNotIn('dispatching',ps)

    def test_recap_slots_do_not_wake_directors(self):
        for month, hour in [(1, 7), (7, 6)]:
            now = dt.datetime(2026, month, 2, hour, 30, 15, tzinfo=dt.timezone.utc).timestamp()
            state = {'observed_at': now - 60}
            c.observe(self.project, state, now)
            self.assertFalse(state.get('pending'))

    def test_quiet_projects_never_create_inactivity_wakes_or_activity_state(self):
        for activity in (None, self.now - 21601, self.now + 999999, 'not-a-timestamp'):
            with self.subTest(activity=activity):
                self.director.write_text(json.dumps({'recap': {'marked_at': self.now},
                    'threads': {'quiet': {'last_activity_at': activity}}}))
                catalog = {'sessions': [{'project': 'example', 'role': 'director',
                    'last_activity_at': activity, 'last_seen_at': self.now}]}
                state = {}
                c.observe(self.project, state, self.now, catalog)
                for offset in (21600, 86400, 604800):
                    c.observe(self.project, state, self.now + offset, catalog)
                    self.assertFalse(state.get('pending'))
                for field in ('activity_at', 'started_at', 'last_input_at', 'safety_requested_at'):
                    self.assertNotIn(field, state)

    def test_quiet_cycles_beyond_six_hours_never_call_a_model_or_transport(self):
        mode = self.root / 'mode'
        mode.write_text('codex')
        config = {'schedule_state': str(self.root / 'schedules'), 'state': str(self.root / 'controller.json'),
                  'mode_file': str(mode), 'mesh_bin': str(self.root), 'session': 'codex:self',
                  'projects': [self.project]}
        catalog = {'sessions': [{'project': 'example', 'role': 'director',
                                'last_activity_at': self.now - 21601}]}
        for offset in (0, 21601, 604800):
            with patch.object(c, 'command', return_value=json.dumps(catalog)) as call:
                report = c.step(config, now=self.now + offset)
            self.assertEqual(call.call_count, 1)
            self.assertIn('catalog', call.call_args.args[0])
            self.assertEqual(report['projects']['example'], 'quiet')
            self.assertFalse(report['errors'])
            with patch.object(c, 'command') as triage:
                c.triage_pending(config)
            triage.assert_not_called()

    def test_pending_safety_retires_even_when_an_observation_adapter_fails(self):
        mode = self.root / 'mode'
        mode.write_text('codex')
        config = {'schedule_state': str(self.root / 'schedules'), 'state': str(self.root / 'controller.json'),
                  'mode_file': str(mode), 'mesh_bin': str(self.root), 'session': 'codex:self',
                  'projects': [self.project]}
        item = {'kind': 'safety', 'value': {'no_activity_since': self.now - 30000}}
        c.save(config['state'], {'projects': {'example': {'pending': {'old': item}}}})
        self.director.write_text('invalid-json')
        with patch.object(c, 'command', return_value=json.dumps({'sessions': []})) as call:
            report = c.step(config, now=self.now)
        self.assertTrue(report['errors'])
        self.assertEqual(call.call_count, 1)
        ps = c.read(config['state'])['projects']['example']
        self.assertFalse(ps['pending'])
        self.assertEqual(ps['retired_pending']['old']['item'], item)
        with patch.object(c, 'command') as triage:
            c.triage_pending(config)
        triage.assert_not_called()

    def test_external_input_remains_observable_without_activity_bookkeeping(self):
        state = {}
        c.observe(self.project, state, self.now)
        c.observe(self.project, state, self.now + 21600)
        self.assertFalse(state.get('pending'))
        self.ledger.write_text('actual work')
        c.observe(self.project, state, self.now + 21601)
        self.assertEqual([x['kind'] for x in state['pending'].values()], ['ledger'])
        self.assertNotIn('last_input_at', state)
        self.assertFalse(c.judgment([{'kind': 'safety', 'value': {}}]))
        self.assertTrue(c.judgment([{'kind': 'event', 'value': {'needs_principal': True}}]))

    def test_all_pending_safety_payloads_retire_and_migration_is_idempotent(self):
        pending = {'old-recap': {'kind': 'recap', 'value': 'old-slot'},
                   'old-safety': {'kind': 'safety', 'value': {'no_recap_since': self.now - 30000}},
                   'current-safety': {'kind': 'safety', 'value': {'no_activity_since': self.now - 30000}},
                   'custom-safety': {'kind': 'safety', 'value': {'extra': ['preserved', {'version': 1}]}}}
        state = {'pending': copy.deepcopy(pending), 'activity_at': self.now - 30000,
                 'started_at': self.now - 30000, 'last_input_at': self.now - 30000,
                 'safety_requested_at': self.now - 30000, 'seen': {'prior': self.now - 1}}
        c.observe(self.project, state, self.now)
        self.assertFalse(state['pending'])
        retired = copy.deepcopy(state['retired_pending'])
        self.assertEqual({k: v['item'] for k, v in retired.items()}, pending)
        self.assertEqual(retired['old-recap']['reason'], 'superseded-by-activity-policy')
        self.assertTrue(all(v['reason'] == 'inactivity-wake-removed' for k, v in retired.items() if k != 'old-recap'))
        self.assertEqual(state['seen'], {'prior': self.now - 1})
        for field in ('activity_at', 'started_at', 'last_input_at', 'safety_requested_at'):
            self.assertNotIn(field, state)
        c.observe(self.project, state, self.now + 86400)
        self.assertEqual(state['retired_pending'], retired)
        self.assertFalse(state['pending'])

    def test_unknown_mixed_batch_stays_intact_until_explicit_reconciliation(self):
        mode = self.root / 'mode'
        mode.write_text('codex')
        config = {'schedule_state': str(self.root / 'schedules'), 'state': str(self.root / 'controller.json'),
                  'mode_file': str(mode), 'mesh_bin': str(self.root), 'session': 'codex:self',
                  'projects': [self.project]}
        pending = {'safety': {'kind': 'safety', 'value': {'no_activity_since': self.now - 30000}},
                   'recap': {'kind': 'recap', 'value': 'old-slot'},
                   'deadline': {'kind': 'deadline', 'value': {'id': 'due', 'until': self.now - 1}}}
        dispatch = {'id': 'unknown-batch', 'session': 'codex:target', 'keys': list(pending), 'at': self.now - 5}
        for outcome in ('queued', 'refused'):
            with self.subTest(outcome=outcome):
                ps = {'pending': copy.deepcopy(pending), 'dispatching': copy.deepcopy(dispatch)}
                c.save(config['state'], {'projects': {'example': ps}})
                for offset in (0, 21601):
                    with patch.object(c, 'command', return_value=json.dumps({'sessions': []})) as call:
                        report = c.step(config, now=self.now + offset)
                    self.assertEqual(call.call_count, 1, 'unknown batch must not enqueue or retry')
                    self.assertTrue(report['errors'])
                    ps = c.read(config['state'])['projects']['example']
                    self.assertEqual(ps['pending'], pending)
                    self.assertEqual(ps['dispatching'], dispatch)
                    self.assertFalse(ps.get('retired_pending'))
                with contextlib.redirect_stdout(c.sys.stderr):
                    c.reconcile(config, 'example', 'controller-unknown-batch', outcome)
                ps = c.read(config['state'])['projects']['example']
                self.assertNotIn('dispatching', ps)
                self.assertNotIn('safety_requested_at', ps)
                c.observe(self.project, ps, self.now + 21602)
                if outcome == 'queued':
                    self.assertFalse(ps['pending'])
                    self.assertEqual(set(ps['seen']), set(pending))
                else:
                    self.assertEqual(ps['pending'], {'deadline': pending['deadline']})
                    self.assertEqual({k: v['item'] for k, v in ps['retired_pending'].items()},
                                     {k: v for k, v in pending.items() if k != 'deadline'})

    def test_non_inflight_obsolete_items_retire_without_changing_unknown_batch(self):
        pending = {'sent': {'kind': 'safety', 'value': {'no_activity_since': self.now - 30000}},
                   'not-sent': {'kind': 'safety', 'value': {'no_recap_since': self.now - 30000}}}
        dispatch = {'id': 'unknown', 'keys': ['sent']}
        state = {'pending': copy.deepcopy(pending), 'dispatching': copy.deepcopy(dispatch)}
        c.observe(self.project, state, self.now)
        self.assertEqual(state['dispatching'], dispatch)
        self.assertEqual(state['pending'], {'sent': pending['sent']})
        self.assertEqual(state['retired_pending']['not-sent']['item'], pending['not-sent'])

    def test_routing_requires_exact_live_director_claim_and_mode(self):
        def row(runtime):
            return {'runtime': runtime, 'sessionId': runtime + ':test', 'claims': [{
                'role': 'director', 'project': 'example', 'status': 'active', 'expiresAt': self.now + 50}]}
        catalog = {'sessions': [row('codex'), row('claude')]}
        self.assertEqual(c.target(self.project, 'codex', [{'kind': 'recap'}], catalog, self.now), 'codex:test')
        self.assertEqual(c.target(self.project, 'claude', [{'kind': 'recap'}], catalog, self.now), 'claude:test')
        self.assertEqual(c.target(self.project, 'claude', [{'kind': 'ledger', 'value': {}}], catalog, self.now), 'claude:test')
        catalog['sessions'][0]['claims'][0]['project'] = 'other'
        with self.assertRaises(RuntimeError):
            c.target(self.project, 'codex', [], catalog, self.now)

    def test_durable_pending_and_no_blind_retry_after_unknown_enqueue(self):
        mode = self.root / 'mode'
        mode.write_text('codex')
        config = {'schedule_state': str(self.root / 'schedules'), 'state': str(self.root / 'controller.json'), 'mode_file': str(mode), 'mesh_bin': str(self.root),
                  'session': 'codex:self', 'projects': [self.project]}
        catalog = {'sessions': [{'runtime': 'codex', 'sessionId': 'codex:target', 'claims': [{
            'role': 'director', 'project': 'example', 'status': 'active', 'expiresAt': self.now + 100}]}]}
        with patch.object(c, 'command', return_value=json.dumps(catalog)):
            c.step(config, now=self.now)
        self.director.write_text(json.dumps({'threads': {'due': {'wait': {'until': self.now}}}}))
        with patch.object(c, 'command', side_effect=[json.dumps(catalog), TimeoutError('unknown')]) as call:
            result = c.step(config, now=self.now + 1)
            self.assertEqual(call.call_count, 2)
            self.assertTrue(result['errors'])
        state = c.read(config['state'])
        self.assertTrue(state['projects']['example']['pending'])
        self.assertTrue(state['projects']['example']['dispatching'])
        with patch.object(c, 'command', return_value=json.dumps(catalog)) as call:
            c.step(config, now=self.now + 2)
            self.assertEqual(call.call_count, 1)


class ControllerInstanceTest(unittest.TestCase):
    # Real main and real OS locks; all graph/provider calls are fixture effects.
    WORKER = r"""
import contextlib, importlib.util, json, os, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location('controller', sys.argv[1])
c = importlib.util.module_from_spec(spec); spec.loader.exec_module(c)
root, config_path = Path(sys.argv[2]), sys.argv[3]
c.instance_lock_root = lambda: root / 'locks'
config = c.read(config_path)
log = Path(config['fixture_log'])
def record(value):
    with log.open('a') as out: out.write(value + '\n')
native_command = c.command
def command(argv, **kwargs):
    record('command:' + ('heartbeat' if 'heartbeat' in argv else 'maintain' if 'maintain' in argv else 'step'))
    result = native_command(argv, **kwargs) if config.get('fixture_native') else '{}'
    if 'run' in argv: record('step-done')
    return result
c.command = command
c.collect = lambda config: record('collect')
@contextlib.contextmanager
def guard(config): yield
c.mode_guard = guard
sys.argv = ['controller', '--config', config_path, '--observe-only'] + (['--once'] if config.get('fixture_once') else [])
c.main()
"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.children = []
        self.addCleanup(self.stop_children)

    def stop_children(self):
        for process in self.children:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
            process.communicate(timeout=5)

    def launch(self, name, claim='claim-example', once=False, native=False, session='codex:example'):
        directory = self.root / name
        directory.mkdir()
        config = {'state': str(directory / 'state.json'), 'mesh_bin': str(self.root / 'bin'),
                  'session': session, 'owner_project': 'global', 'claim_id': claim,
                  'projects': [], 'fixture_log': str(directory / 'effects'), 'fixture_once': once}
        if native:
            config.update(fixture_native=True, mesh_bin=str(Path(c.__file__).parent),
                          schedule_state=str(self.root / 'schedules'), groups_state=str(self.root / 'groups'),
                          mode_file=str(self.root / 'mode'))
            (self.root / 'mode').write_text('codex')
        path = directory / 'config.json'; path.write_text(json.dumps(config))
        process = subprocess.Popen([sys.executable, '-B', '-c', self.WORKER,
            str(Path(c.__file__)), str(self.root), str(path)], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, start_new_session=True, env=self.environment())
        self.children.append(process)
        return process, directory

    def ready(self, process, directory):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            log = directory / 'effects'
            if log.exists() and 'step-done' in log.read_text():
                self.assertIsNone(process.poll())
                return
            if process.poll() is not None:
                self.fail(process.communicate()[1])
            time.sleep(0.01)
        self.fail('incumbent did not complete its fixture cycle')

    def test_same_identity_and_claim_other_state_refused_before_any_effect(self):
        incumbent, first = self.launch('first')
        self.ready(incumbent, first)
        duplicate, other = self.launch('other-state', once=True)
        _, error = duplicate.communicate(timeout=5)
        self.assertNotEqual(duplicate.returncode, 0)
        self.assertIn('controller instance already running', error)
        self.assertFalse((other / 'effects').exists())
        self.assertFalse((other / 'state.json').exists())
        self.assertIsNone(incumbent.poll())

    def test_sigkill_group_gone_restarts_immediately_without_expiry_or_lock_deletion(self):
        incumbent, first = self.launch('before-crash')
        self.ready(incumbent, first)
        os.killpg(incumbent.pid, signal.SIGKILL)
        incumbent.communicate(timeout=5)
        with self.assertRaises(ProcessLookupError):
            os.killpg(incumbent.pid, 0)
        files = list((self.root / 'locks').iterdir())
        self.assertEqual(len(files), 1)
        inode = files[0].stat().st_ino
        restart, after = self.launch('after-crash-other-state', once=True)
        _, error = restart.communicate(timeout=5)
        self.assertEqual(restart.returncode, 0, error)
        self.assertIn('command:step', (after / 'effects').read_text())
        self.assertEqual(files[0].stat().st_ino, inode)

    def environment(self):
        return {**os.environ, 'HOME': str(self.root), 'XDG_STATE_HOME': str(self.root / 'xdg-state'),
                'XDG_CONFIG_HOME': str(self.root / 'xdg-config'), 'NODE_OPTIONS': '',
                'PYTHONDONTWRITEBYTECODE': '1'}

    def graph(self, *args, success=True):
        result = subprocess.run(['node', str(Path(c.__file__).parent / 'mesh-graph.mjs'),
            '--json', *args], env=self.environment(), capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return json.loads(result.stdout) if success else result

    def test_valid_native_claim_duplicate_other_state_and_crash_restart(self):
        session = 'codex:11111111-1111-4111-8111-111111111111'
        self.graph('add', '--agent', 'codex', '--runtime-uuid', session.split(':')[1],
                   '--tmux-target', 'fixture-controller', '--cwd', '/workspace/example')
        self.graph('migrate', '--apply')
        claim = self.graph('role', 'claim', '--session', session, '--role', 'global-controller',
                           '--project', 'global', '--ttl', '86400')['claim']
        self.assertEqual(claim['ttl'], 86400)
        incumbent, first = self.launch('native-first', claim['id'], native=True, session=session)
        self.ready(incumbent, first)
        duplicate, other = self.launch('native-other-state', claim['id'], once=True, native=True, session=session)
        _, error = duplicate.communicate(timeout=5)
        self.assertNotEqual(duplicate.returncode, 0)
        self.assertIn('controller instance already running', error)
        self.assertFalse((other / 'effects').exists())
        self.assertFalse((other / 'state.json').exists())
        self.assertIsNone(incumbent.poll())
        os.killpg(incumbent.pid, signal.SIGKILL)
        incumbent.communicate(timeout=5)
        with self.assertRaises(ProcessLookupError):
            os.killpg(incumbent.pid, 0)
        restart, after = self.launch('native-restart', claim['id'], once=True, native=True, session=session)
        _, error = restart.communicate(timeout=10)
        self.assertEqual(restart.returncode, 0, error)
        self.assertTrue((after / 'state.json').exists())
        checked = self.graph('role', 'check', '--session', session, '--role', 'global-controller',
                             '--project', 'global', '--claim-id', claim['id'])
        self.assertEqual(checked['claim']['id'], claim['id'])
        self.assertEqual(checked['claim']['ttl'], 86400)

    def test_lock_namespace_ignores_home_tmp_and_config_paths(self):
        expected = c.instance_lock_root()
        with patch.dict(os.environ, {'HOME': str(self.root / 'other-home'),
                                    'TMPDIR': str(self.root / 'other-tmp'),
                                    'XDG_STATE_HOME': str(self.root / 'other-state')}):
            self.assertEqual(c.instance_lock_root(), expected)
        self.assertIn(str(os.getuid()), expected.name)

    def test_symlink_or_shared_lock_directory_fails_closed(self):
        target = self.root / 'target'; target.mkdir()
        link = self.root / 'link'; link.symlink_to(target, target_is_directory=True)
        for root in (link, target):
            if root == target:
                root.chmod(0o777)
            with self.subTest(root=root), patch.object(c, 'instance_lock_root', return_value=root):
                with self.assertRaises((OSError, RuntimeError)):
                    with c.controller_instance({'claim_id': 'claim-example'}):
                        self.fail('unsafe directory admitted')

    def test_different_claim_keeps_native_admission_path(self):
        incumbent, first = self.launch('first')
        self.ready(incumbent, first)
        other, directory = self.launch('new-claim', claim='claim-successor', once=True)
        _, error = other.communicate(timeout=5)
        self.assertEqual(other.returncode, 0, error)
        self.assertIn('command:heartbeat', (directory / 'effects').read_text())
        self.assertIsNone(incumbent.poll())


if __name__ == '__main__':
    unittest.main()
