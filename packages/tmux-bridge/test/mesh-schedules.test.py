"""Deterministic schedules: isolated state, fake clock, no live transports."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / 'bin'
sys.path.insert(0, str(BIN))
from mesh_schedule_store import ScheduleStore, local_instant, next_local
import mesh_schedule_dispatch as sd

spec = importlib.util.spec_from_file_location('schedule_controller', BIN / 'session-controller.py')
controller = importlib.util.module_from_spec(spec)
spec.loader.exec_module(controller)


def instant(iso):
    return datetime.fromisoformat(iso.replace('Z', '+00:00')).timestamp()


def entry(**changes):
    return dict({'id': 'example', 'name': 'Example check', 'purpose': 'Observe item progress',
                 'item_ref': 'tracker:ITEM-42', 'owner': 'operator',
                 'trigger': {'kind': 'interval', 'seconds': 60, 'anchor': 0}}, **changes)


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = ScheduleStore(self.root / 'schedules')
        mock_reader = patch.object(sd, 'read_item', side_effect=lambda mesh, ref, remaining: {'ref': ref, 'fields': {}})
        mock_reader.start()
        self.addCleanup(mock_reader.stop)

    def runs(self):
        return self.store.show('example')['runs']

    def test_new_timed_occurrence_supersedes_only_unattempted_timed_pending(self):
        self.store.add(entry(), 1)
        manual = self.store.run('example', 'manual', 10)
        first = self.store.scan(60)[0]
        second = self.store.scan(120)[0]
        records = {r['run_key']: r for r in self.runs()}
        self.assertEqual(records[first]['state'], 'superseded')
        self.assertEqual(records[manual]['state'], 'pending')
        self.assertEqual(records[second]['state'], 'pending')
        self.assertFalse(self.store.begin_attempt(first, 121))
        self.store.begin_attempt(second, 121)
        self.store.scan(180)
        self.assertEqual({r['run_key']: r for r in self.runs()}[second]['state'], 'dispatching')

    def test_exhausted_retry_is_terminal(self):
        self.store.add(entry(max_attempts=1), 1)
        key = self.store.scan(60)[0]
        self.store.begin_attempt(key, 60)
        self.store.finish_attempt(key, 'refused', 61, proven_pre_enqueue=True)
        self.assertEqual(self.runs()[0]['state'], 'exhausted')

    def test_paused_trigger_is_recorded_and_pending_never_revives(self):
        self.store.add(entry(), 1)
        old = self.store.scan(60)[0]
        self.store.change('example', 'pause')
        self.store.scan(120)
        self.assertEqual(self.runs()[-1]['state'], 'suppressed')
        self.assertEqual(self.runs()[-1]['outcome'], 'suppressed: paused')
        self.assertEqual(self.store.show('example')['next_run'], 180)
        self.store.change('example', 'resume', now=121)
        self.assertFalse(self.store.begin_attempt(old, 121))
        self.assertEqual(self.store.scan(121), [])

    def test_registry_failure_does_not_stop_project_observations(self):
        config = self.config(1)
        director = self.root / 'director.json'
        director.write_text('{}')
        config['projects'] = [{'id': 'example', 'director_state': str(director)}]
        with patch.object(controller, 'command', return_value='{"sessions":[]}'), \
                patch.object(controller.ScheduleStore, 'scan', side_effect=ValueError('broken registry')):
            report = controller.step(config, now=60)
        self.assertEqual(report['projects']['example'], 'quiet')
        self.assertIn('broken registry', str(report['errors']))

    def test_invalid_entry_does_not_stop_other_entries(self):
        self.store.add(entry(id='broken'), 1)
        self.store.add(entry(), 1)
        with self.store.transaction(True) as db:
            db.execute("UPDATE entries SET definition='{}' WHERE id='broken'")
        errors = []
        self.assertEqual(len(self.store.scan(60, errors=errors)), 1)
        self.assertEqual(errors[0]['schedule'], 'broken')
        self.assertEqual(len(self.runs()), 1)

    def test_list_is_summary_show_is_bounded_and_disk_history_preserved(self):
        self.store.add(entry(), 1)
        for number in range(60):
            self.store.run('example', 'request-' + str(number), 10 + number)
        summary = self.store.projection()['entries'][0]
        self.assertNotIn('runs', summary)
        self.assertEqual(summary['run_count'], 60)
        self.assertEqual(summary['latest_run']['occurrence'], 69)
        self.assertEqual(len(self.store.show('example')['runs']), 50)
        self.assertEqual(len(self.store.show('example', limit=3)['runs']), 3)
        with self.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM runs').fetchone()[0], 60)

    def test_amsterdam_spring_gap_first_valid_and_autumn_fold_once(self):
        trigger = {'kind': 'local', 'time': '02:30', 'timezone': 'Europe/Amsterdam'}
        for before, due, following in [
            ('2026-03-28T23:00:00Z', '2026-03-29T01:00:00Z', '2026-03-30T00:30:00Z'),
            ('2026-10-24T23:00:00Z', '2026-10-25T00:30:00Z', '2026-10-26T01:30:00Z'),
        ]:
            with self.subTest(due=due):
                store = ScheduleStore(self.root / due[:10])
                value = store.add(entry(trigger=trigger), instant(before))
                self.assertEqual(value['next_run'], instant(due))
                self.assertEqual(len(store.scan(instant(due))), 1)
                self.assertEqual(store.scan(instant(due) + 3600), [])
                self.assertEqual(store.show('example')['next_run'], instant(following))
                self.assertEqual(next_local(trigger, instant(due)), instant(following))

    def test_interval_anchor_survives_poll_drift_and_coalesces_downtime(self):
        self.store.add(entry(), 1)
        self.store.scan(65)
        self.assertEqual(self.runs()[0]['occurrence'], 60)
        self.assertEqual(self.store.show('example')['next_run'], 120)
        restarted = ScheduleStore(self.store.root)
        restarted.scan(187)
        self.assertEqual([r['occurrence'] for r in self.runs()], [60, 180])
        self.assertEqual(self.store.show('example')['next_run'], 240)
        self.assertEqual(restarted.scan(187), [])

    def test_catchup_inside_window_and_missed_outside_window(self):
        self.store.add(entry(catchup_window=5), 1)
        self.store.scan(63)
        self.store.scan(130)
        self.assertEqual([r['state'] for r in self.runs()], ['superseded', 'missed'])
        self.assertEqual(self.runs()[0]['outcome'], 'superseded: newer trigger')
        self.assertEqual(self.runs()[1]['occurrence'], 120)
        self.assertFalse(self.store.begin_attempt(self.runs()[1]['run_key'], 130))
        self.assertEqual(self.store.scan(130), [])

    def test_pause_between_due_reservation_and_admission(self):
        self.store.add(entry(), 1)
        key = self.store.scan(60)[0]
        self.store.change('example', 'pause')
        self.assertFalse(self.store.begin_attempt(key, 60))
        self.assertEqual(len(self.store.scan(120)), 1)
        with self.assertRaises(ValueError):
            self.store.run('example', 'paused', 120)
        self.store.change('example', 'resume', now=121)
        self.assertFalse(self.store.begin_attempt(key, 121))

    def test_manual_idempotency_same_admission_path_and_retirement_keeps_history(self):
        self.store.add(entry(), 1)
        key = self.store.run('example', 'request-1', 10)
        self.assertEqual(self.store.run('example', 'request-1', 11), key)
        self.assertEqual(len(self.runs()), 1)
        self.assertEqual(self.runs()[0]['occurrence'], 10)
        self.assertTrue(self.store.begin_attempt(key, 12))
        self.assertFalse(self.store.begin_attempt(key, 12))
        self.store.change('example', 'remove')
        value = self.store.show('example')
        self.assertTrue(value['retired'])
        self.assertIsNone(value['next_run'])
        self.assertEqual(len(value['runs']), 1)
        self.assertEqual(self.store.scan(1000), [])
        with self.assertRaises(ValueError):
            self.store.run('example', 'after-retirement', 1000)

    def test_restart_before_enqueue_unknown_and_after_enqueue_never_retry(self):
        self.store.add(entry(), 1)
        key = self.store.scan(60)[0]
        restarted = ScheduleStore(self.store.root)
        self.assertEqual(restarted.scan(60), [])
        self.assertTrue(restarted.begin_attempt(key, 60))
        # Crash after durable intent, before an acknowledgement: never blindly retry.
        restarted = ScheduleStore(self.store.root)
        self.assertFalse(restarted.begin_attempt(key, 61))
        self.assertEqual(self.runs()[0]['state'], 'dispatching')
        restarted.finish_attempt(key, 'unknown', 61)
        self.assertFalse(restarted.begin_attempt(key, 1000))
        other = self.store.run('example', 'queued-request', 62)
        self.assertTrue(self.store.begin_attempt(other, 62))
        self.store.finish_attempt(other, 'delivered', 63, evidence='transport:receipt-1', destination='codex:example', group_id='group-example')
        self.assertFalse(ScheduleStore(self.store.root).begin_attempt(other, 1000))
        value = self.store.show('example')
        self.assertEqual(value['last_delivery'], 63)
        self.assertIsNone(value['last_verified_success'])
        self.store.confirm(other, 'codex:example', 'verification:result-1', now=64)
        self.assertEqual(self.store.show('example')['last_verified_success'], 64)

    def test_only_proven_refusal_retries_with_bounded_backoff(self):
        self.store.add(entry(max_attempts=2, backoff_seconds=10), 1)
        key = self.store.scan(60)[0]
        self.assertTrue(self.store.begin_attempt(key, 60))
        self.store.finish_attempt(key, 'refused', 61, proven_pre_enqueue=True)
        self.assertFalse(self.store.begin_attempt(key, 70))
        self.assertTrue(self.store.begin_attempt(key, 71))
        self.store.finish_attempt(key, 'refused', 72, proven_pre_enqueue=True)
        self.assertFalse(self.store.begin_attempt(key, 10000))
        self.assertEqual(self.runs()[0]['attempts'], 2)
        self.assertEqual(self.runs()[0]['outcome'], 'retry exhausted')
        unknown = self.store.run('example', 'unproven', 73)
        self.store.begin_attempt(unknown, 73)
        self.store.finish_attempt(unknown, 'refused', 74)
        self.assertFalse(self.store.begin_attempt(unknown, 10000))
        self.assertEqual(self.runs()[-1]['state'], 'unknown')

    def config(self, number):
        mode = self.root / 'mode'
        mode.write_text('codex')
        return {'state': str(self.root / ('controller-' + str(number) + '.json')),
                'mode_file': str(mode), 'mesh_bin': str(BIN), 'projects': [],
                'schedule_state': str(self.store.root)}

    def test_two_controller_steps_concurrently_reserve_once_no_send_or_model(self):
        self.store.add(entry(), 1)
        configs = [self.config(1), self.config(2)]
        def catalog_only(argv, **kwargs):
            self.assertEqual(argv[-2:], ['catalog', 'list'])
            return '{"sessions":[]}'
        with patch.object(controller, 'command', side_effect=catalog_only) as command:
            with ThreadPoolExecutor(max_workers=2) as pool:
                reports = list(pool.map(lambda config: controller.step(config, now=60), configs))
            self.assertEqual(command.call_count, 2)
        self.assertEqual(sum(len(r['schedules']['reserved']) for r in reports), 1)
        self.assertEqual(len(self.runs()), 1)
        self.assertEqual(self.runs()[0]['attempts'], 0)
        self.assertEqual(self.runs()[0]['outcome'], 'undeliverable: no responsible')

    def test_quiet_controller_has_no_model_or_send_and_no_database_creation(self):
        config = self.config(1)
        with patch.object(controller, 'command', return_value='{"sessions":[]}') as command:
            report = controller.step(config, now=60)
            controller.triage_pending(config)
        self.assertEqual(command.call_count, 1)
        self.assertEqual(command.call_args.args[0][-2:], ['catalog', 'list'])
        self.assertEqual(report['schedules']['reserved'], [])
        self.assertFalse(self.store.root.exists())

    def test_resume_without_scans_consumes_paused_triggers(self):
        self.store.add(entry(), 1)
        self.store.change('example', 'pause', now=10)
        self.store.change('example', 'resume', now=130)
        self.assertEqual(self.runs()[-1]['state'], 'suppressed')
        self.assertEqual(self.runs()[-1]['occurrence'], 120)
        self.assertEqual(self.store.scan(131), [])
        self.assertEqual(self.store.show('example')['next_run'], 180)

    def test_new_trigger_does_not_retry_an_older_refusal(self):
        self.store.add(entry(), 1)
        old = self.store.scan(60)[0]
        self.store.begin_attempt(old, 60)
        self.store.finish_attempt(old, 'refused', 61, proven_pre_enqueue=True)
        newer = self.store.scan(120)[0]
        self.assertFalse(self.store.begin_attempt(old, 121))
        self.assertTrue(self.store.begin_attempt(newer, 121))

    def test_external_and_event_definitions_visible_without_timed_dispatch(self):
        self.store.add(entry(kind='external', reason='Owned by a separate watchdog'), 1)
        with self.assertRaisesRegex(ValueError, 'lead group'):
            self.store.add(entry(id='event-input', trigger={'kind': 'event', 'source': 'adapter:changes'}), 1)
        self.assertEqual(len(self.store.projection()['entries']), 1)
        self.assertEqual(self.store.show('example')['next_run'], 60)
        self.assertEqual(self.store.scan(120), [])
        with self.assertRaises(ValueError):
            self.store.run('example', 'external', 120)
        self.assertEqual(self.store.show('example')['destination'], {'lead_group_of': 'tracker:ITEM-42'})

    def test_bad_definitions_and_private_state(self):
        for changes in [dict(owner=['one', 'two']), dict(owner='one,two'), dict(kind='external'),
                        dict(session='codex:example'), dict(trigger={'kind': 'local', 'time': '02:30', 'timezone': 'Invalid/Zone'}),
                        dict(trigger={'kind': 'interval', 'seconds': 0, 'anchor': 0})]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.store.add(entry(**changes), 1)
        self.store.root.mkdir(mode=0o755)
        with self.assertRaises(ValueError):
            self.store.add(entry(), 1)

    def test_cli_and_readonly_plexus_projection(self):
        env = dict(os.environ, XDG_STATE_HOME=str(self.root / 'xdg'), PYTHONDONTWRITEBYTECODE='1')
        def cli(*args, value=None, okay=True):
            completed = subprocess.run([sys.executable, str(BIN / 'agent-mesh'), 'schedule', *args,
                                        '--state', str(self.store.root), '--json'],
                                       input=json.dumps(value) if value else None,
                                       capture_output=True, text=True, env=env)
            self.assertEqual(completed.returncode, 0 if okay else 2, completed.stderr)
            return json.loads(completed.stdout) if okay else None
        self.assertEqual(cli('list')['entries'], [])
        self.assertFalse(self.store.root.exists())
        cli('add', '--file', '-', value=entry())
        self.assertEqual(cli('show', 'example', '--limit', '3')['runs'], [])
        cli('show', 'example', '--limit', '1001', okay=False)
        one = cli('run', 'example', '--request-id', 'request-1')
        self.assertEqual(cli('run', 'example', '--request-id', 'request-1'), one)
        cli('pause', 'example')
        cli('run', 'example', '--request-id', 'request-2', okay=False)
        cli('resume', 'example')
        before = self.store.path.read_bytes()
        graph = subprocess.run(['node', str(BIN / 'mesh-graph.mjs'), 'query', 'schedules',
                                '--schedule-state', str(self.store.root)], capture_output=True, text=True, env=env)
        self.assertEqual(graph.returncode, 0, graph.stderr)
        self.assertEqual(json.loads(graph.stdout)['entries'][0]['id'], 'example')
        self.assertEqual(before, self.store.path.read_bytes())
        cli('remove', 'example')
        self.assertEqual(len(cli('show', 'example')['runs']), 1)


if __name__ == '__main__':
    unittest.main()
