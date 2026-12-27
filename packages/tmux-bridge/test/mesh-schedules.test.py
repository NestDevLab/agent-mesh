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
        self.store.change('example', 'pause', now=61)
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
        self.store.change('example', 'pause', now=60)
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
        self.store.change('example', 'remove', now=13)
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
        self.assertIsNone(report['schedule_health'])
        self.assertIsNone(controller.read(self.root / 'controller-alarm-state.json')['schedule_health'])
        self.assertFalse(self.store.root.exists())

    def test_resume_without_scans_consumes_paused_triggers(self):
        self.store.add(entry(), 1)
        self.store.change('example', 'pause', now=10)
        self.store.change('example', 'resume', now=130)
        self.assertEqual(self.runs()[-1]['state'], 'suppressed')
        self.assertEqual(self.runs()[-1]['occurrence'], 120)
        self.assertEqual(self.store.scan(131), [])
        self.assertEqual(self.store.show('example')['next_run'], 180)

    def test_resume_coalesces_pause_boundaries_without_late_admission(self):
        for name, pause_at, resume_at, suppressed_at, next_due in [
            ('boundary inside pause', 119, 120.1, 120, 180),
            ('unscanned due before pause', 120.1, 120.5, 120, 180),
            ('resume exactly due', 119, 120, 120, 180),
            ('long pause', 119, 400, 360, 420),
        ]:
            with self.subTest(case=name):
                store = ScheduleStore(self.root / name)
                store.add(entry(catchup_window=30), now=118)
                manual = store.run('example', 'manual-before-pause', now=118.5)
                store.change('example', 'pause', now=pause_at)
                store.change('example', 'resume', now=resume_at)
                value = store.show('example')
                timed = [run for run in value['runs'] if run['origin'] == 'timed']
                self.assertEqual(len(timed), 1)
                old = timed[0]
                self.assertEqual(old['occurrence'], suppressed_at)
                self.assertEqual(old['state'], 'suppressed')
                self.assertEqual(old['outcome'], 'suppressed: paused')
                self.assertEqual(old['attempts'], 0)
                self.assertEqual(value['next_run'], next_due)
                self.assertIsNone(value['last_delivery'])
                self.assertEqual(store.scan(resume_at), [])
                self.assertIsNone(store.pending_cycle(resume_at))
                self.assertFalse(store.begin_attempt(old['run_key'], resume_at))
                self.assertFalse(store.begin_attempt(manual, resume_at))
                fresh = store.scan(next_due)
                self.assertEqual(len(fresh), 1)
                runs = {run['run_key']: run for run in store.show('example')['runs']}
                self.assertEqual(len([run for run in runs.values() if run['origin'] == 'timed']), 2)
                self.assertEqual(runs[fresh[0]]['occurrence'], next_due)
                self.assertEqual(runs[fresh[0]]['state'], 'pending')
                self.assertEqual(runs[old['run_key']]['state'], 'suppressed')
                self.assertEqual(store.show('example')['next_run'], next_due + 60)
                self.assertEqual(store.pending_cycle(next_due)[1]['run_key'], fresh[0])
                self.assertFalse(store.begin_attempt(old['run_key'], next_due))
                self.assertFalse(store.begin_attempt(manual, next_due))
                self.assertTrue(store.begin_attempt(fresh[0], next_due))

    def test_new_trigger_does_not_retry_an_older_refusal(self):
        self.store.add(entry(), 1)
        old = self.store.scan(60)[0]
        self.store.begin_attempt(old, 60)
        self.store.finish_attempt(old, 'refused', 61, proven_pre_enqueue=True)
        newer = self.store.scan(120)[0]
        self.assertEqual(self.runs()[0]['state'], 'missed')
        self.assertEqual(self.store.health(121)['missed'], {'count': 1, 'oldest_age_seconds': 61})
        self.assertFalse(self.store.begin_attempt(old, 121))
        self.assertTrue(self.store.begin_attempt(newer, 121))

    def test_first_wake_waiting_for_a_responsible_also_expires(self):
        self.store.add(entry(catchup_window=5), 1)
        key = self.store.scan(60)[0]
        self.store.scan(66)
        self.assertFalse(self.store.begin_attempt(key, 66))
        self.assertEqual(self.runs()[0]['state'], 'missed')
        self.assertEqual(self.runs()[0]['attempts'], 0)
        self.assertEqual(self.store.health(66)['missed'], {'count': 1, 'oldest_age_seconds': 6})

    def test_retry_window_includes_boundary_and_expires_pending_backoff(self):
        self.store.add(entry(catchup_window=5, backoff_seconds=5), 1)
        key = self.store.scan(60)[0]
        self.store.begin_attempt(key, 60)
        self.store.finish_attempt(key, 'refused', 60, proven_pre_enqueue=True)
        self.assertTrue(self.store.begin_attempt(key, 65))
        self.store.finish_attempt(key, 'refused', 65, proven_pre_enqueue=True)
        self.store.scan(66)
        self.assertEqual(self.runs()[0]['state'], 'missed')
        self.assertIsNone(self.runs()[0]['next_attempt'])
        self.assertIsNone(self.store.pending_cycle(75))
        self.assertFalse(self.store.begin_attempt(key, 75))

    def test_manual_retry_rechecks_window_at_admission(self):
        self.store.add(entry(catchup_window=3, backoff_seconds=1), 1)
        key = self.store.run('example', 'manual', 5)
        self.store.begin_attempt(key, 5)
        self.store.finish_attempt(key, 'refused', 6, proven_pre_enqueue=True)
        self.assertFalse(self.store.begin_attempt(key, 9))
        self.assertEqual(self.runs()[0]['state'], 'missed')

    def test_alarm_counts_old_losses_even_after_success_without_private_data(self):
        config = self.config(1)
        self.store.add(entry(max_attempts=1, grace_seconds=10, purpose='hidden details'), 1)
        for at, result in [(1, 'unknown'), (2, 'unknown'), (3, 'refused'), (4, None), (90, None)]:
            key = self.store.run('example', 'request-' + str(at), at)
            self.store.begin_attempt(key, at)
            if result:
                self.store.finish_attempt(key, result, at, proven_pre_enqueue=True, reason='private reason')
        key = self.store.scan(60)[0]
        self.store.begin_attempt(key, 60)
        self.store.finish_attempt(key, 'delivered', 61, destination='session', group_id='group', evidence='private receipt')
        with patch.object(controller, 'command', return_value='{"sessions":[]}'):
            report = controller.step(config, now=100)
        alarm = controller.read(self.root / 'controller-alarm-state.json')
        health = alarm['schedule_health']
        self.assertEqual(report['schedule_health'], health)
        self.assertEqual(health['unknown'], {'count': 2, 'oldest_age_seconds': 99})
        self.assertEqual(health['dispatching'], {'count': 1, 'oldest_age_seconds': 96})
        self.assertEqual(health['exhausted'], {'count': 1, 'oldest_age_seconds': 97})
        self.assertEqual(health['missed'], {'count': 0, 'oldest_age_seconds': None})
        self.assertEqual(health['late'], {'count': 1, 'oldest_age_seconds': 40})
        self.assertNotIn('private', json.dumps(alarm))
        self.assertNotIn('hidden', json.dumps(alarm))
        self.assertNotIn(key, json.dumps(alarm))
        self.store.confirm(key, 'session', 'proof:done', now=101)
        self.assertEqual(self.store.health(101)['late']['count'], 0)
        self.assertEqual(self.store.health(101)['unknown']['count'], 2)

    def test_remove_suppresses_waiting_runs_and_cancels_backoff(self):
        self.store.add(entry(grace_seconds=1), 1)
        retry = self.store.run('example', 'retry', 10)
        self.store.begin_attempt(retry, 11)
        self.store.finish_attempt(retry, 'refused', 12, proven_pre_enqueue=True)
        self.store.scan(60)
        self.assertEqual(self.store.health(62)['pending']['count'], 2)
        removed = self.store.change('example', 'remove', 63)
        self.assertEqual(removed['run_count'], 2)
        for run in removed['runs']:
            self.assertEqual(run['state'], 'suppressed')
            self.assertEqual(run['outcome'], 'suppressed: removed')
            self.assertIsNone(run['next_attempt'])
        self.assertEqual(self.store.health(100000)['pending']['count'], 0)
        self.assertIsNone(self.store.pending_cycle(100000))

    def test_old_remove_and_late_refusal_cannot_strand_a_retry(self):
        self.store.add(entry(grace_seconds=1), 1)
        key = self.store.run('example', 'sending', 10)
        self.store.begin_attempt(key, 11)
        self.store.change('example', 'remove', 12)
        self.store.finish_attempt(key, 'refused', 13, proven_pre_enqueue=True)
        self.assertEqual(self.runs()[0]['state'], 'suppressed')
        with self.store.transaction(True) as db:
            db.execute("UPDATE runs SET state='pending',next_attempt=15 WHERE run_key=?", (key,))
        self.store.scan(16)
        self.assertEqual(self.runs()[0]['outcome'], 'suppressed: removed')
        self.assertEqual(self.store.health(17)['pending']['count'], 0)

    def test_pending_all_origins_and_bounded_confirmation_grace(self):
        value = entry(grace_seconds=10)
        self.store.add(value, 1)
        manual = self.store.run('example', 'manual', 10)
        event = self.store.reserve_events('example', 'group', [
            {'seq': 1, 'group_id': 'group', 'event': {
                'item_ref': value['item_ref'], 'event_id': 'update', 'receipt': False}}], 20)
        self.store.scan(60)
        self.assertEqual(self.store.health(70)['pending']['count'], 2)
        self.assertEqual(self.store.health(71)['pending'], {'count': 3, 'oldest_age_seconds': 61})
        with self.assertRaises(ValueError):
            self.store.acknowledge(manual, 'operator', 'still pending')
        for key in (manual, event):
            self.store.begin_attempt(key, 71)
            self.store.finish_attempt(key, 'delivered', 72, destination='session', group_id='group', evidence='receipt')
        self.assertEqual(self.store.health(73)['late'], {'count': 2, 'oldest_age_seconds': 63})
        with self.assertRaises(ValueError):
            self.store.acknowledge(event, 'operator', 'delivered')
        self.assertEqual(self.store.health(72 + 86400 - 1)['late']['count'], 2)
        self.assertEqual(self.store.health(72 + 86400)['late']['count'], 0)
        self.assertEqual(self.store.health(90000)['pending']['count'], 1)

    def test_delayed_delivery_leaves_alarm_but_stays_discoverable_and_confirmable(self):
        self.store.add(entry(grace_seconds=10), 1)
        key = self.store.scan(60)[0]
        self.store.begin_attempt(key, 500)
        self.store.finish_attempt(key, 'delivered', 501, destination='session', group_id='group', evidence='receipt')
        end = 501 + 86400
        self.assertEqual(self.store.health(end - 1)['late']['count'], 1)
        self.assertEqual(self.store.losses(end - 1), [])
        self.assertEqual(self.store.health(end)['late']['count'], 0)
        loss, = self.store.losses(end)
        self.assertEqual((loss['state'], loss['run_key'], loss['last_delivery']), ('unconfirmed', key, 501))
        self.assertEqual(self.runs()[0]['state'], 'delivered')
        self.store.confirm(key, 'session', 'proof:done', now=end + 1)
        self.assertEqual(self.store.losses(end + 1), [])

    def test_on_time_delivery_gets_a_full_day_of_alarm_after_grace(self):
        for grace in (3600, 86399, 86400, 172800):
            with self.subTest(grace=grace):
                store = ScheduleStore(self.root / str(grace))
                store.add(entry(grace_seconds=grace), 1)
                key = store.scan(60)[0]
                store.begin_attempt(key, 60)
                store.finish_attempt(key, 'delivered', 60, destination='session', group_id='group', evidence='receipt')
                deadline = 60 + grace
                end = deadline + 86400
                self.assertEqual(store.health(deadline)['late']['count'], 0)
                self.assertEqual(store.losses(deadline), [])
                self.assertEqual(store.health(deadline + 1)['late']['count'], 1)
                self.assertEqual(store.health(end - 1)['late']['count'], 1)
                self.assertEqual(store.losses(end - 1), [])
                self.assertEqual(store.health(end)['late']['count'], 0)
                loss, = store.losses(end)
                self.assertEqual((loss['state'], loss['run_key']), ('unconfirmed', key))

    def test_missing_delivery_time_uses_grace_deadline_for_the_alarm_cutoff(self):
        self.store.add(entry(grace_seconds=10), 1)
        key = self.store.scan(60)[0]
        self.store.begin_attempt(key, 70)
        self.store.finish_attempt(key, 'delivered', 80, destination='session', group_id='group', evidence='receipt')
        with self.store.transaction(True) as db:
            db.execute('UPDATE runs SET last_delivery=NULL WHERE run_key=?', (key,))
        end = 60 + 10 + 86400
        self.assertEqual(self.store.health(end - 1)['late']['count'], 1)
        self.assertEqual(self.store.losses(end - 1), [])
        self.assertEqual(self.store.health(end)['late']['count'], 0)
        self.assertEqual(self.store.losses(end)[0]['state'], 'unconfirmed')

    def test_list_and_show_keep_latest_unverified_timed_run_late_after_review(self):
        self.store.add(entry(grace_seconds=10), 1)
        key = self.store.scan(60)[0]
        self.store.begin_attempt(key, 60)
        self.store.finish_attempt(key, 'unknown', 61)
        self.store.acknowledge(key, 'operator', 'checked', now=62)
        for at, late in [(70, False), (71, True), (90000, True)]:
            with patch('mesh_schedule_store.time.time', return_value=at):
                self.assertEqual(self.store.projection()['entries'][0]['late'], late)
                self.assertEqual(self.store.show('example')['late'], late)
        self.store.scan(120)
        with patch('mesh_schedule_store.time.time', return_value=130):
            self.assertFalse(self.store.show('example')['late'])

    def test_upgrade_partitions_history_once_and_keeps_version_three(self):
        self.store.add(entry(grace_seconds=1), 1)
        old = self.store.run('example', 'old', 2)
        self.store.begin_attempt(old, 2)
        self.store.finish_attempt(old, 'unknown', 3)
        delivered = self.store.run('example', 'queued', 3)
        self.store.begin_attempt(delivered, 3)
        self.store.finish_attempt(delivered, 'delivered', 3, destination='session', group_id='group', evidence='receipt')
        pending = self.store.run('example', 'waiting', 3)
        with self.store.transaction(True) as db:
            db.execute('DROP TABLE schedule_reviews')
        self.assertEqual(self.store.show('example')['run_count'], 3)
        self.store.scan(4)
        self.store.begin_attempt(pending, 4)
        self.store.finish_attempt(pending, 'unknown', 5)
        restarted = ScheduleStore(self.store.root)
        restarted.scan(6)
        health = restarted.health(7)
        self.assertEqual(health['historical'], {'count': 2, 'oldest_age_seconds': 5})
        self.assertEqual(health['late']['count'], 0)
        self.assertEqual(health['unknown'], {'count': 1, 'oldest_age_seconds': 3})
        with restarted.transaction() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 3)
        self.assertEqual({run['run_key'] for run in self.runs() if run['historical']}, {old, delivered})

    def test_acknowledgement_is_audited_and_never_reopens_a_loss(self):
        self.store.add(entry(max_attempts=1, catchup_window=1), 1)
        keys = self.store.scan(63)
        for at, result in enumerate(('unknown', 'refused', 'gate_refused', 'gate_expired'), 64):
            key = self.store.run('example', result, at)
            self.store.begin_attempt(key, at)
            self.store.finish_attempt(key, result, at, proven_pre_enqueue=True)
            keys.append(key)
        before = self.runs()
        for key in keys:
            review = self.store.acknowledge(key, 'operator', 'investigated', now=70)
            self.assertEqual(review, self.store.acknowledge(key, 'operator', 'investigated', now=71))
            self.assertFalse(self.store.begin_attempt(key, 72))
        with self.assertRaises(ValueError):
            self.store.acknowledge(keys[0], 'another', 'conflict')
        health = self.store.health(75)
        self.assertEqual(health['acknowledged'], {'count': 5, 'oldest_age_seconds': 15})
        self.assertFalse(any(bucket['count'] for name, bucket in health.items() if name != 'acknowledged'))
        for previous, current in zip(before, self.runs(), strict=True):
            audit = current.pop('acknowledgement')
            self.assertEqual(audit, {'by': 'operator', 'reason': 'investigated', 'at': 70})
            self.assertIsNone(previous.pop('acknowledgement'))
            self.assertEqual(previous, current)

    def test_unreadable_database_cannot_report_healthy_counts(self):
        config = self.config(1)
        self.store.root.mkdir(mode=0o700)
        self.store.path.write_bytes(b'broken registry')
        self.store.path.chmod(0o600)
        with patch.object(controller, 'command', return_value='{"sessions":[]}'):
            report = controller.step(config, now=60)
        self.assertIsNone(report['schedule_health'])
        self.assertIsNone(controller.read(self.root / 'controller-alarm-state.json')['schedule_health'])

    def test_alarm_exposes_unavailable_registry_without_error_text(self):
        config = self.config(1)
        with patch.object(controller, 'command', return_value='{"sessions":[]}'), \
                patch.object(controller.ScheduleStore, 'health', side_effect=ValueError('private failure')):
            report = controller.step(config, now=60)
        alarm = controller.read(self.root / 'controller-alarm-state.json')
        self.assertIsNone(alarm['schedule_health'])
        self.assertNotIn('private failure', json.dumps(alarm))
        self.assertIn('private failure', str(report['errors']))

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
        # This CLI exercise uses real time; no timed occurrence may become due.
        anchor = instant('9999-01-01T00:00:00Z')
        cli('add', '--file', '-', value=entry(trigger={'kind': 'interval', 'seconds': 60, 'anchor': anchor}))
        shown = cli('show', 'example', '--limit', '3')
        self.assertEqual(shown['runs'], [])
        self.assertEqual(shown['next_run'], anchor)
        cli('show', 'example', '--limit', '1001', okay=False)
        one = cli('run', 'example', '--request-id', 'request-1')
        self.assertEqual(cli('run', 'example', '--request-id', 'request-1'), one)
        key = one['run_key']
        ack = ('ack', key, '--by', 'operator', '--reason', 'reviewed')
        cli(*ack, okay=False)
        created = cli('show', 'example')['latest_run']['created_at']
        self.store.begin_attempt(key, created)
        self.store.finish_attempt(key, 'unknown', created)
        self.assertEqual(cli('losses')[0]['run_key'], key)
        receipt = cli(*ack)
        self.assertEqual(cli('losses'), [])
        self.assertEqual(receipt['by'], 'operator')
        self.assertEqual(cli('show', 'example')['runs'][0]['acknowledgement']['at'], receipt['at'])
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
