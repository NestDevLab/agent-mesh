#!/usr/bin/env python3
"""Bounded transcript search and paging regression fixtures."""
import importlib.util
import json
import os
import resource
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / 'bin'


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), BIN / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


watch = load('agent-watch')
IDS = [f'{n}{n}{n}{n}{n}{n}{n}{n}-1111-4111-8111-111111111111' for n in range(1, 5)]


def meta(cwd, ts='2026-09-01T10:00:00Z'):
    return {'type': 'session_meta', 'timestamp': ts, 'payload': {'cwd': cwd}}


def context(cwd, ts='2026-09-01T10:00:00Z'):
    return {'type': 'turn_context', 'timestamp': ts, 'payload': {'cwd': cwd}}


def msg(kind, text, ts='2026-09-01T10:00:01Z'):
    return {'type': 'event_msg', 'timestamp': ts, 'payload': {'type': kind, 'message': text}}


def item(role, text, ts='2026-09-01T10:00:01Z'):
    return {'type': 'response_item', 'timestamp': ts,
            'payload': {'type': 'message', 'role': role, 'content': [{'type': 'output_text', 'text': text}]}}


def reference_visible(agent, session_id, transcript):
    """The pre-streaming algorithm, kept as the behavioural oracle."""
    items = []
    for raw_line in transcript.read_text(encoding='utf-8', errors='replace').splitlines():
        try:
            record = json.loads(raw_line)
        except (TypeError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        for event in watch.events_for(agent, record, session_id):
            if event.get('kind') not in {'human_message', 'agent_message'}:
                continue
            public = {'event_id': event['source_event_id'],
                      'role': 'user' if event['kind'] == 'human_message' else 'assistant',
                      'timestamp': event.get('timestamp'), 'text': event.get('body', '')}
            if items and all(items[-1].get(k) == public.get(k) for k in ('role', 'timestamp', 'text')):
                continue
            items.append(public)
    return items


def reference_search(agent, query, cursor, limit, scan_limit):
    needle = query.casefold()
    results = []
    candidates = watch.transcript_candidates(agent)
    position = min(cursor, len(candidates))
    stop = min(position + scan_limit, len(candidates))
    while position < stop and len(results) < limit:
        session_id, transcript = candidates[position]
        position += 1
        facts = watch.transcript_facts(agent, session_id, transcript)
        matches = [e for e in reference_visible(agent, session_id, transcript) if needle in str(e['text']).casefold()][:3]
        if matches:
            results.append({'agent_type': agent, 'session_id': facts['runtime_uuid'], 'cwd': facts['cwd'],
                            'updated_at': watch.datetime.datetime.fromtimestamp(
                                transcript.stat().st_mtime, watch.datetime.timezone.utc
                            ).isoformat().replace('+00:00', 'Z'), 'matches': matches})
    return {'agent_type': agent, 'results': results,
            'next_cursor': position if position < len(candidates) else None}


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'sessions'
        self.root.mkdir()
        env = patch.dict(os.environ, {'CODEX_SESSION_ROOT': str(self.root), 'CLAUDE_SESSION_ROOT': str(self.root)})
        env.start()
        self.addCleanup(env.stop)

    def write(self, index, rows, mtime, raw_tail=b''):
        path = self.root / f'rollout-2026-09-01T10-00-0{index}-{IDS[index]}.jsonl'
        with path.open('wb') as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False).encode('utf-8') + b'\n')
            handle.write(raw_tail)
        os.utime(path, ns=(mtime, mtime))
        return path


class SearchAndPaging(Base):
    def fixture(self):
        self.write(0, [meta('/w/a'), msg('user_message', 'Find the NEEDLE please'),
                       item('assistant', 'needle reply'), msg('agent_message', 'needle reply'),
                       msg('agent_message', 'needle reply'), msg('user_message', 'again needle', '2026-09-01T10:00:02Z'),
                       msg('user_message', 'fourth needle', '2026-09-01T10:00:03Z'),
                       context('/w/a/sub', '2026-09-01T10:00:04Z')], 4_000_000_000)
        self.write(1, [meta('/w/b')] + [msg('user_message', f'filler {n}', f'2026-09-01T10:{n:02d}:00Z') for n in range(40)]
                   + [msg('agent_message', 'late needle at the end', '2026-09-01T11:00:00Z')], 3_000_000_000)
        self.write(2, [meta('/w/c'), msg('user_message', 'nothing to see'),
                       msg('agent_message', 'emoji \U0001F600 inside')], 2_000_000_000)
        self.write(3, [meta('/w/d'), msg('user_message', 'partial needle')], 1_000_000_000,
                   raw_tail=b'{"type": "event_msg", "payload": {"type": "user_message", "message": "needle trunc')

    def test_search_matches_reference_for_every_cursor_and_limit(self):
        self.fixture()
        for query in ('needle', 'NEEDLE', 'absent', 'emoji'):
            for cursor in range(0, 5):
                for limit in (1, 2, 10):
                    with self.subTest(query=query, cursor=cursor, limit=limit):
                        self.assertEqual(watch.search_transcripts('codex', query, cursor, limit, 10),
                                         reference_search('codex', query, cursor, limit, 10))

    def test_cwd_is_last_value_even_after_early_match_cap(self):
        self.fixture()
        first = watch.search_transcripts('codex', 'needle', 0, 1, 10)['results'][0]
        self.assertEqual(len(first['matches']), 3)
        self.assertEqual(first['cwd'], '/w/a/sub')

    def test_pages_match_reference_slices_and_cursors(self):
        self.fixture()
        for index in range(3):
            path, session_id = next(self.root.glob(f'*{IDS[index]}.jsonl')), IDS[index]
            expected = reference_visible('codex', session_id, path)
            for cursor in range(0, len(expected) + 2):
                for limit in (1, 3, 1000):
                    page = watch.transcript_page('codex', session_id, path, cursor, limit)
                    self.assertEqual(page['events'], expected[cursor:cursor + limit])
                    more = cursor + len(page['events']) < len(expected)
                    self.assertEqual(page['next_cursor'], cursor + len(page['events']) if more else None)

    def test_paging_through_cursor_yields_each_event_once(self):
        self.fixture()
        path = next(self.root.glob(f'*{IDS[1]}.jsonl'))
        seen, cursor = [], 0
        while cursor is not None:
            page = watch.transcript_page('codex', IDS[1], path, cursor, 7)
            seen += [event['event_id'] for event in page['events']]
            cursor = page['next_cursor']
        self.assertEqual(seen, [event['event_id'] for event in reference_visible('codex', IDS[1], path)])
        self.assertEqual(len(seen), len(set(seen)))

    def test_unicode_line_separator_no_longer_drops_the_record(self):
        # str.splitlines() also splits on raw U+2028/U+0085 inside JSON strings
        self.write(0, [meta('/w/a'), msg('user_message', 'needle \u2028 split \x85 here')], 4_000_000_000)
        path = next(self.root.glob('*.jsonl'))
        self.assertEqual(reference_visible('codex', IDS[0], path), [])
        self.assertEqual([e['text'] for e in watch.transcript_page('codex', IDS[0], path, 0, 5)['events']],
                         ['needle \u2028 split \x85 here'])

    def test_claude_cwd_and_matches(self):
        rows = [{'type': 'user', 'cwd': '/w/x', 'uuid': 'u1', 'timestamp': '2026-09-01T10:00:00Z',
                 'message': {'role': 'user', 'content': 'claude needle'}},
                {'type': 'assistant', 'cwd': '/w/y', 'uuid': 'u2', 'timestamp': '2026-09-01T10:00:01Z',
                 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'ok'}]}}]
        self.write(0, rows, 4_000_000_000)
        self.assertEqual(watch.search_transcripts('claude', 'needle', 0, 5, 5),
                         reference_search('claude', 'needle', 0, 5, 5))


class Bounds(Base):
    def test_oversized_record_is_skipped_without_losing_neighbours(self):
        huge = msg('user_message', 'needle ' + 'x' * 5_000_000)
        self.write(0, [meta('/w/a'), msg('user_message', 'needle before'), huge,
                       msg('user_message', 'needle after', '2026-09-01T10:00:09Z')], 4_000_000_000)
        with patch.object(watch, 'MAX_RECORD_BYTES', 1_000_000):
            report = watch.search_transcripts('codex', 'needle', 0, 5, 5)
            page = watch.transcript_page('codex', IDS[0], next(self.root.glob('*.jsonl')), 0, 10)
        self.assertEqual([m['text'] for m in report['results'][0]['matches']], ['needle before', 'needle after'])
        self.assertEqual(report['incomplete'], {'skipped_oversized_records': 1})
        self.assertEqual([e['text'] for e in page['events']], ['needle before', 'needle after'])

    def test_oversized_line_never_buffers_whole(self):
        path = self.write(0, [meta('/w/a')], 4_000_000_000,
                          raw_tail=b'{"a": "' + b'y' * 20_000_000 + b'"}\n' + json.dumps(msg('user_message', 'needle')).encode() + b'\n')
        reads = []
        original = watch.Path.open

        def spy(self, *args, **kwargs):
            handle = original(self, *args, **kwargs)
            readline = handle.readline

            class Proxy:
                def __enter__(s):
                    handle.__enter__(); return s

                def __exit__(s, *exc):
                    return handle.__exit__(*exc)

                def readline(s, size=-1):
                    line = readline(size)
                    reads.append(len(line))
                    return line
            return Proxy()
        with patch.object(watch, 'MAX_RECORD_BYTES', 1_000_000), patch.object(watch.Path, 'open', spy):
            report = watch.search_transcripts('codex', 'needle', 0, 5, 5)
        self.assertEqual(len(report['results']), 1)
        self.assertLessEqual(max(reads), 1024 * 1024)
        self.assertTrue(path.exists())

    def test_oversized_record_that_may_move_cwd_fails_closed(self):
        rows = [{'type': 'user', 'cwd': '/w/a', 'uuid': f'u{n}', 'timestamp': f'2026-09-01T10:00:0{n}Z',
                 'message': {'role': 'user', 'content': f'needle {n}'}} for n in range(4)]
        tail = json.dumps({'type': 'user', 'cwd': '/w/other', 'uuid': 'big',
                           'message': {'role': 'user', 'content': 'z' * 3_000_000}}).encode() + b'\n'
        self.write(0, rows, 4_000_000_000, raw_tail=tail)
        with patch.object(watch, 'MAX_RECORD_BYTES', 1_000_000):
            report = watch.search_transcripts('claude', 'needle', 0, 5, 5)
        self.assertEqual(report['results'], [])
        self.assertEqual(report['incomplete'], {'skipped_oversized_records': 1, 'unscoped_sessions': 1})

    def test_cwd_key_split_across_drain_chunks_is_still_seen(self):
        prefix = b'{"type": "turn_context", "payload": {"pad": "' + b'p' * (1024 * 1024 + 1_000_000 - 2 - 52) + b'", "cwd": "/w/z"}}\n'
        self.write(0, [meta('/w/a'), msg('user_message', 'needle')], 4_000_000_000, raw_tail=prefix)
        with patch.object(watch, 'MAX_RECORD_BYTES', 1_000_000):
            report = watch.search_transcripts('codex', 'needle', 0, 5, 5)
        self.assertEqual(report['results'], [])
        self.assertEqual(report['incomplete']['unscoped_sessions'], 1)

    def test_later_known_cwd_clears_an_earlier_unknown_one(self):
        big = json.dumps(context('/w/x') | {'payload': {'cwd': '/w/x', 'pad': 'q' * 2_000_000}}).encode() + b'\n'
        path = self.root / f'rollout-2026-09-01T10-00-00-{IDS[0]}.jsonl'
        path.write_bytes(json.dumps(meta('/w/a')).encode() + b'\n' + big
                         + json.dumps(context('/w/b')).encode() + b'\n'
                         + json.dumps(msg('user_message', 'needle')).encode() + b'\n')
        with patch.object(watch, 'MAX_RECORD_BYTES', 1_000_000):
            report = watch.search_transcripts('codex', 'needle', 0, 5, 5)
        self.assertEqual(report['results'][0]['cwd'], '/w/b')

    def test_deadline_inside_a_later_candidate_rescans_it_next_call(self):
        for index in range(2):
            self.write(index, [meta(f'/w/{index}')] + [msg('user_message', f'x {n}') for n in range(50)]
                       + [msg('user_message', f'needle {index}')], 4_000_000_000 - index)
        clock = iter([0.0] + [0.0] * 60 + [100.0] * 10_000)
        with patch.object(watch.time, 'monotonic', lambda: next(clock)):
            first = watch.search_transcripts('codex', 'needle', 0, 10, 10, deadline_seconds=1)
        self.assertEqual(first['truncated'], 'deadline')
        self.assertEqual(first['next_cursor'], 1)
        self.assertEqual(len(first['results']), 1)
        self.assertNotIn('incomplete', first)
        second = watch.search_transcripts('codex', 'needle', 1, 10, 10)
        self.assertEqual([r['matches'][0]['text'] for r in second['results']], ['needle 1'])

    def test_deadline_inside_the_first_candidate_advances_and_reports_it(self):
        self.write(0, [meta('/w/0')] + [msg('user_message', 'needle')] * 3, 4_000_000_000)
        self.write(1, [meta('/w/1'), msg('user_message', 'needle')], 3_000_000_000)
        with patch.object(watch.time, 'monotonic', side_effect=[0.0, 0.0, 5.0] + [5.0] * 100):
            report = watch.search_transcripts('codex', 'needle', 0, 10, 10, deadline_seconds=1)
        self.assertEqual(report['next_cursor'], 1)
        self.assertEqual(report['incomplete'], {'timed_out_sessions': 1})

    def test_deadline_bounds_an_oversized_drain(self):
        self.write(0, [meta('/w/a')], 4_000_000_000, raw_tail=b'{"a": "' + b'y' * 8_000_000 + b'"}\n')
        ticks = iter(range(1_000_000))
        with patch.object(watch, 'MAX_RECORD_BYTES', 1_000_000), \
                patch.object(watch.time, 'monotonic', lambda: float(next(ticks))):
            report = watch.search_transcripts('codex', 'needle', 0, 5, 5, deadline_seconds=4)
        self.assertEqual(report['incomplete'], {'timed_out_sessions': 1})

    def test_deadline_returns_partial_page_that_resumes_to_the_same_results(self):
        for index in range(4):
            self.write(index, [meta(f'/w/{index}'), msg('user_message', f'needle {index}')], 4_000_000_000 - index)
        full = watch.search_transcripts('codex', 'needle', 0, 10, 10)
        clock = [0.0]
        original = watch.search_transcript

        def slow(*args, **kwargs):
            found = original(*args, **kwargs)
            clock[0] += 10
            return found
        cursor, collected, calls = 0, [], 0
        with patch.object(watch.time, 'monotonic', lambda: clock[0]), patch.object(watch, 'search_transcript', slow):
            while cursor is not None:
                report = watch.search_transcripts('codex', 'needle', cursor, 10, 10, deadline_seconds=5)
                calls += 1
                collected += report['results']
                self.assertNotIn('incomplete', report)
                if report['next_cursor'] is not None:
                    self.assertGreater(report['next_cursor'], cursor)
                    self.assertEqual(report.get('truncated'), 'deadline')
                cursor = report['next_cursor']
        self.assertEqual(calls, 4)
        self.assertEqual(collected, full['results'])

    def test_unmatched_records_are_not_hashed(self):
        self.write(0, [meta('/w/a')] + [{'type': 'response_item', 'payload': {'type': 'reasoning', 'n': n}} for n in range(50)]
                   + [msg('user_message', 'needle')], 4_000_000_000)
        real = watch.hashlib.sha256
        calls = []
        with patch.object(watch.hashlib, 'sha256', side_effect=lambda data: calls.append(1) or real(data)):
            watch.search_transcripts('codex', 'needle', 0, 5, 5)
        self.assertEqual(len(calls), 1)

    def test_memory_error_exits_with_resource_code(self):
        self.write(0, [meta('/w/a'), msg('user_message', 'needle')], 4_000_000_000)
        argv = ['agent-watch.py', '--agent', 'codex', '--search', 'needle', '--format', 'jsonl']
        with patch.object(sys, 'argv', argv), patch.object(watch, 'limit_read_memory', lambda: None), \
                patch.object(watch, 'search_transcripts', side_effect=MemoryError):
            self.assertEqual(watch.main(), watch.EXIT_RESOURCE_LIMIT)

    def test_read_memory_limit_is_applied_in_child(self):
        code = ('import importlib.util,resource;'
                f'spec=importlib.util.spec_from_file_location("w", {str(BIN / "agent-watch.py")!r});'
                'm=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);'
                'm.limit_read_memory();print(resource.getrlimit(resource.RLIMIT_AS)[0]);'
                'print(open("/proc/self/oom_score_adj").read().strip())')
        out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=True,
                             env={**os.environ, 'AGENT_WATCH_READ_MEMORY_BYTES': str(512 * 1024 * 1024)}).stdout.split()
        self.assertEqual(int(out[0]), 512 * 1024 * 1024)
        self.assertEqual(out[1], '1000')


class BridgeTermination(unittest.TestCase):
    """A host timeout signals agent-session.sh; the watcher must not survive it."""

    def run_bridge(self, mode_args):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        bin_dir = Path(temp.name) / 'bin'
        shutil.copytree(BIN, bin_dir, ignore=shutil.ignore_patterns('__pycache__'))
        pid_file = Path(temp.name) / 'watch.pid'
        (bin_dir / 'agent-watch.py').write_text(
            'import os,sys,time\n'
            f'open({str(pid_file)!r},"w").write(str(os.getpid()))\n'
            'time.sleep(60)\n')
        bridge = subprocess.Popen(['bash', str(bin_dir / 'agent-session.sh'), '--agent', 'codex', *mode_args],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  env={**os.environ, 'MESH_TMUX_SOCKET': 'agent-watch-test',
                                       'AGENT_MESH_AGENTS_DIR': str(BIN.parent / 'agents')})
        for _ in range(200):
            if pid_file.exists() and pid_file.read_text():
                break
            time.sleep(0.05)
        watcher = int(pid_file.read_text())
        bridge.send_signal(signal.SIGTERM)
        bridge.wait(timeout=10)
        for _ in range(100):
            try:
                os.kill(watcher, 0)
            except ProcessLookupError:
                return bridge.returncode
            time.sleep(0.05)
        os.kill(watcher, signal.SIGKILL)
        self.fail('watcher outlived the terminated bridge')

    def test_search_watcher_stops_with_bridge(self):
        self.run_bridge(['search', 'needle', '--json'])

    def test_transcript_watcher_stops_with_bridge(self):
        self.assertNotEqual(self.run_bridge(['transcript', IDS[0], '--json']), 3)


if __name__ == '__main__':
    unittest.main()
