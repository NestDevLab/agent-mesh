"""Exercise the same capture and verify commands as the bridge suite."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CHECK = Path(__file__).resolve().parents[1] / 'scripts/check-graph-events.py'


def event(target):
    return json.dumps({'node': {'tmuxTarget': target}}, ensure_ascii=False).encode() + b'\n'


class GraphEventsIsolation(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.log = Path(root.name) / 'events.jsonl'
        self.checkpoint = Path(root.name) / 'before.json'

    def check(self, mode, error=None):
        result = subprocess.run([sys.executable, CHECK, mode, self.log, self.checkpoint],
                                capture_output=True, text=True)
        if error is None:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)

    def append(self, data):
        with self.log.open('ab') as stream:
            stream.write(data)

    def test_only_new_events_are_checked(self):
        self.append(event('iso-live-old') * 6000)
        self.check('capture')
        self.assertLess(self.checkpoint.stat().st_size, 512)
        self.append(event('live-session') + event('mesh-codex-main-extra'))
        self.check('verify')
        self.append(event('mesh-smoke-new') + event('live-session'))
        self.check('verify', 'suite fixture reached default graph: mesh-smoke-new')

    def test_truncation_and_removal(self):
        self.append(event('live'))
        self.check('capture')
        self.log.write_bytes(b'')
        self.check('verify', 'truncated')
        self.log.unlink()
        self.check('verify', 'disappeared')

    def test_identical_replacement(self):
        self.append(event('live'))
        self.check('capture')
        other = self.log.with_suffix('.new')
        other.write_bytes(self.log.read_bytes())
        other.replace(self.log)
        self.check('verify', 'replaced')

    def test_tail_rewrite_followed_by_growth(self):
        self.append(event('live') * 6000)
        self.check('capture')
        with self.log.open('r+b') as stream:
            stream.seek(-len(event('live')), 2)
            stream.write(event('edit') + event('live'))
        self.check('verify', 'rewritten')

    def test_absent_then_created(self):
        self.check('capture')
        self.check('verify')
        self.append(event('live'))
        self.check('verify')
        self.append(event('mesh-codex-main').rstrip())
        self.check('verify', 'suite fixture')

    def test_split_record_and_unfinished_final_record(self):
        data = event('iso-transient-🍎')
        split = data.index('🍎'.encode()) + 1
        self.append(event('live') + data[:split])
        self.check('capture')
        self.append(data[split:-4])
        self.check('verify')
        self.append(data[-4:])
        self.check('verify', 'suite fixture')

    def test_multibyte_character_across_buffer_boundary(self):
        self.log.touch()
        self.check('capture')
        self.append(b' ' * 8182 + '{"text":"🍎"}\n'.encode() + event('live'))
        self.check('verify')
        self.append(b'broken\n')
        self.check('verify', 'FAIL:')

    def test_existing_record_only_gains_newline(self):
        self.append(event('launch-options-old').rstrip())
        self.check('capture')
        self.append(b'\n' + event('live'))
        self.check('verify')

    def test_oversized_append_fails_closed(self):
        self.check('capture')
        self.append(b' ' * (8 * 1024 * 1024 + 1))
        self.check('verify', 'exceeds size limit')


if __name__ == '__main__':
    unittest.main()
