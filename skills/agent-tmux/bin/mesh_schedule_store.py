"""Private, durable schedule definitions and occurrence records; never starts a model."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SCHEMA = 'agent-mesh.schedule-registry.v1'
UTC = timezone.utc
ID = re.compile(r'[a-z0-9][a-z0-9_.-]{0,95}')
REF = re.compile(r'[a-z][a-z0-9+.-]{0,63}:[^\s\x00-\x1f]{1,256}')


def default_state_dir():
    return Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local/state')) / 'agent-mesh/schedules'


def finite(value, label, minimum=0):
    if type(value) not in (int, float) or not math.isfinite(value) or value < minimum:
        raise ValueError('invalid ' + label)
    return value


def text(value, label, limit=256):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or any(ord(c) < 32 for c in value):
        raise ValueError('invalid ' + label)
    return value


def local_instant(day, clock, zone):
    """First occurrence in a fold; advance across a gap to its first valid minute."""
    naive = datetime.combine(day, datetime.strptime(clock, '%H:%M').time())
    for _ in range(2881):
        aware = naive.replace(tzinfo=zone, fold=0)
        back = aware.astimezone(UTC).astimezone(zone).replace(tzinfo=None)
        if back == naive:
            return aware.timestamp()
        naive += timedelta(minutes=1)
    raise ValueError('local time cannot be resolved')


def next_local(trigger, after):
    zone = ZoneInfo(trigger['timezone'])
    day = datetime.fromtimestamp(after, zone).date()
    for _ in range(4):
        instant = local_instant(day, trigger['time'], zone)
        if instant > after:
            return instant
        day += timedelta(days=1)
    raise ValueError('next local time cannot be resolved')


def definition(raw, now):
    allowed = {'id', 'name', 'purpose', 'item_ref', 'trigger', 'harness', 'model_hint',
               'enabled', 'paused', 'owner', 'kind', 'reason', 'catchup_window',
               'max_attempts', 'backoff_seconds'}
    if not isinstance(raw, dict) or set(raw) - allowed:
        raise ValueError('unknown schedule field')
    value = dict(raw)
    if not ID.fullmatch(text(value.get('id'), 'id')) or not REF.fullmatch(text(value.get('item_ref'), 'item ref')):
        raise ValueError('invalid schedule identity')
    for field in ('name', 'purpose', 'owner'):
        text(value.get(field), field, 80 if field == 'owner' else 512)
    if ',' in value['owner']:
        raise ValueError('owner must be one accountable actor')
    value.setdefault('kind', 'managed')
    if value['kind'] not in {'managed', 'external'}:
        raise ValueError('invalid schedule kind')
    if value['kind'] == 'external':
        text(value.get('reason'), 'external reason', 512)
    for field in ('enabled', 'paused'):
        value.setdefault(field, field == 'enabled')
        if type(value[field]) is not bool:
            raise ValueError('invalid ' + field)
    if value.get('harness') not in (None, 'claude', 'codex'):
        raise ValueError('invalid harness hint')
    if value.get('model_hint') is not None:
        text(value['model_hint'], 'model hint', 128)
    value.setdefault('catchup_window', 3600)
    value.setdefault('max_attempts', 3)
    value.setdefault('backoff_seconds', 60)
    finite(value['catchup_window'], 'catch-up window')
    finite(value['backoff_seconds'], 'backoff', 1)
    if type(value['max_attempts']) is not int or not 1 <= value['max_attempts'] <= 20:
        raise ValueError('invalid maximum attempts')
    trigger = value.get('trigger')
    if not isinstance(trigger, dict):
        raise ValueError('trigger required')
    kind = trigger.get('kind')
    keys = {'local': {'kind', 'time', 'timezone'}, 'interval': {'kind', 'seconds', 'anchor'},
            'event': {'kind', 'source'}}
    if kind not in keys or set(trigger) != keys[kind]:
        raise ValueError('invalid trigger fields')
    if kind == 'local':
        if not isinstance(trigger['time'], str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', trigger['time']):
            raise ValueError('invalid local time')
        try:
            ZoneInfo(text(trigger['timezone'], 'timezone'))
        except (ZoneInfoNotFoundError, TypeError) as error:
            raise ValueError('invalid IANA timezone') from error
    elif kind == 'interval':
        finite(trigger['seconds'], 'interval', 1)
        finite(trigger['anchor'], 'anchor')
    else:
        text(trigger['source'], 'event source')
    return value


def first_due(value, now):
    trigger = value['trigger']
    if trigger['kind'] == 'local':
        return next_local(trigger, now)
    if trigger['kind'] == 'interval':
        anchor, seconds = trigger['anchor'], trigger['seconds']
        return anchor + max(0, math.floor((now - anchor) / seconds) + 1) * seconds
    return None


class ScheduleStore:
    def __init__(self, state_dir=None):
        self.root = Path(state_dir or default_state_dir()).absolute()
        self.path = self.root / 'schedules.sqlite3'

    @contextmanager
    def transaction(self, write=False):
        if write:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.root.exists() and not self.root.is_symlink():
            yield None
            return
        info = self.root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('schedule state must be private and owned')
        # Directory lock closes the create/open race without closing a second database FD.
        directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            if write:
                try:
                    fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                except FileExistsError:
                    pass
                else:
                    os.close(fd)
            if not self.path.exists() and not self.path.is_symlink():
                yield None
                return
            for suffix in ('', '-journal', '-wal', '-shm'):
                path = Path(str(self.path) + suffix)
                if path.exists() or path.is_symlink():
                    info = path.lstat()
                    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
                        raise ValueError('schedule database must be private and owned')
            db = sqlite3.connect(self.path.as_uri() + ('?mode=rw' if write else '?mode=ro'), uri=True,
                                 isolation_level=None, timeout=5)
        finally:
            os.close(directory)
        try:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version == 0 and write:
                db.execute('CREATE TABLE entries (id TEXT PRIMARY KEY, definition TEXT NOT NULL, retired INTEGER NOT NULL DEFAULT 0)')
                db.execute('CREATE TABLE cursors (entry_id TEXT PRIMARY KEY REFERENCES entries(id), next_run REAL)')
                db.execute('''CREATE TABLE runs (run_key TEXT PRIMARY KEY, entry_id TEXT NOT NULL REFERENCES entries(id),
                            occurrence REAL NOT NULL, created_at REAL NOT NULL, state TEXT NOT NULL, outcome TEXT,
                            attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL, last_attempt REAL,
                            last_delivery REAL, last_verified_success REAL, evidence TEXT)''')
                db.execute('PRAGMA user_version=1')
            elif version != 1:
                raise ValueError('unsupported schedule schema')
            yield db
            db.commit()
        finally:
            db.close()

    def add(self, raw, now=None):
        now = time.time() if now is None else finite(now, 'clock')
        value = definition(raw, now)
        with self.transaction(True) as db:
            db.execute('INSERT INTO entries VALUES (?, ?, 0)', (value['id'], json.dumps(value, sort_keys=True)))
            db.execute('INSERT INTO cursors VALUES (?, ?)', (value['id'], first_due(value, now)))
        return self.show(value['id'])

    @staticmethod
    def _entry(db, identity):
        row = db.execute('SELECT * FROM entries WHERE id=?', (identity,)).fetchone() if db else None
        if row is None:
            raise ValueError('schedule not found')
        return row, json.loads(row['definition'])

    def change(self, identity, action):
        with self.transaction(True) as db:
            row, value = self._entry(db, identity)
            if row['retired']:
                raise ValueError('schedule retired')
            if action == 'remove':
                db.execute('UPDATE entries SET retired=1 WHERE id=?', (identity,))
            elif action in {'pause', 'resume'}:
                value['paused'] = action == 'pause'
                db.execute('UPDATE entries SET definition=? WHERE id=?', (json.dumps(value, sort_keys=True), identity))
            else:
                raise ValueError('invalid schedule action')
        return self.show(identity)

    @staticmethod
    def _create_run(db, value, occurrence, identity, now, missed=False):
        key = hashlib.sha256(json.dumps([value['id'], identity], separators=(',', ':')).encode()).hexdigest()
        db.execute('''INSERT OR IGNORE INTO runs
                    (run_key,entry_id,occurrence,created_at,state,outcome)
                    VALUES (?, ?, ?, ?, ?, ?)''',
                   (key, value['id'], occurrence, now, 'missed' if missed else 'pending',
                    'missed: catch-up window' if missed else 'undeliverable: no responsible'))
        return key

    def run(self, identity, request_id, now=None):
        now = time.time() if now is None else finite(now, 'clock')
        text(request_id, 'request id', 128)
        with self.transaction(True) as db:
            row, value = self._entry(db, identity)
            if row['retired'] or value['paused'] or not value['enabled'] or value['kind'] != 'managed':
                raise ValueError('schedule is not runnable')
            key = self._create_run(db, value, now, ['manual', request_id], now)
        return key

    def scan(self, now=None):
        """Reserve at most one coalesced latest occurrence per entry, without dispatch."""
        now = time.time() if now is None else finite(now, 'clock')
        if not self.path.exists() and not self.path.is_symlink():
            return []
        keys = []
        with self.transaction(True) as db:
            for row in db.execute('SELECT e.*, c.next_run FROM entries e JOIN cursors c ON c.entry_id=e.id').fetchall():
                value = json.loads(row['definition'])
                due = row['next_run']
                if row['retired'] or value['kind'] != 'managed' or value['paused'] or not value['enabled'] or due is None or due > now:
                    continue
                trigger = value['trigger']
                if trigger['kind'] == 'interval':
                    occurrence = due + math.floor((now - due) / trigger['seconds']) * trigger['seconds']
                    following = occurrence + trigger['seconds']
                else:
                    zone = ZoneInfo(trigger['timezone'])
                    day = datetime.fromtimestamp(now, zone).date()
                    occurrence = local_instant(day, trigger['time'], zone)
                    if occurrence > now:
                        occurrence = local_instant(day - timedelta(days=1), trigger['time'], zone)
                    following = next_local(trigger, now)
                keys.append(self._create_run(db, value, occurrence, ['due', occurrence], now,
                                             now - occurrence > value['catchup_window']))
                db.execute('UPDATE cursors SET next_run=? WHERE entry_id=?', (following, row['id']))
        return keys

    def begin_attempt(self, key, now):
        """Future dispatch admission: commit uncertain intent before any external call."""
        finite(now, 'clock')
        with self.transaction(True) as db:
            run = db.execute('SELECT * FROM runs WHERE run_key=?', (key,)).fetchone()
            if run is None:
                raise ValueError('run not found')
            row, value = self._entry(db, run['entry_id'])
            if (row['retired'] or value['paused'] or not value['enabled'] or value['kind'] != 'managed'
                    or run['state'] != 'pending' or run['attempts'] >= value['max_attempts']
                    or run['next_attempt'] is not None and run['next_attempt'] > now):
                return False
            db.execute("UPDATE runs SET state='dispatching', attempts=attempts+1,last_attempt=?,next_attempt=NULL WHERE run_key=?", (now, key))
            return True

    def finish_attempt(self, key, outcome, now, *, proven_pre_enqueue=False, evidence=None):
        finite(now, 'clock')
        if outcome not in {'delivered', 'refused', 'unknown', 'success'}:
            raise ValueError('invalid run outcome')
        with self.transaction(True) as db:
            run = db.execute('SELECT * FROM runs WHERE run_key=?', (key,)).fetchone()
            if run is None:
                raise ValueError('run not found')
            _, value = self._entry(db, run['entry_id'])
            if outcome == 'success':
                text(evidence, 'verified success evidence', 1024)
                if run['state'] != 'delivered':
                    raise ValueError('success requires a delivered run')
                db.execute("UPDATE runs SET state='succeeded',outcome='verified success',last_verified_success=?,evidence=? WHERE run_key=?", (now, evidence, key))
                return
            if run['state'] != 'dispatching':
                raise ValueError('attempt is not dispatching')
            if outcome == 'delivered':
                text(evidence, 'delivery receipt', 1024)
                db.execute("UPDATE runs SET state='delivered',outcome='queued',last_delivery=?,evidence=? WHERE run_key=?", (now, evidence, key))
            elif outcome == 'refused' and proven_pre_enqueue is True:
                exhausted = run['attempts'] >= value['max_attempts']
                retry = None if exhausted else now + value['backoff_seconds'] * 2 ** (run['attempts'] - 1)
                db.execute("UPDATE runs SET state='pending',outcome=?,next_attempt=? WHERE run_key=?", ('retry exhausted' if exhausted else 'refused before enqueue', retry, key))
            else:
                db.execute("UPDATE runs SET state='unknown',outcome='unknown enqueue outcome',next_attempt=NULL WHERE run_key=?", (key,))

    def projection(self):
        with self.transaction() as db:
            result = []
            if db is not None:
                for row in db.execute('SELECT e.*,c.next_run FROM entries e JOIN cursors c ON c.entry_id=e.id ORDER BY e.id'):
                    value = json.loads(row['definition'])
                    runs = [dict(r) for r in db.execute('SELECT * FROM runs WHERE entry_id=? ORDER BY created_at,run_key', (row['id'],))]
                    latest = runs[-1] if runs else {}
                    result.append({**value, 'retired': bool(row['retired']), 'destination': {'lead_group_of': value['item_ref']},
                                   'next_run': None if row['retired'] else row['next_run'],
                                   **{field: max((r[field] for r in runs if r[field] is not None), default=None)
                                      for field in ('last_attempt', 'last_delivery', 'last_verified_success')},
                                   'last_outcome': latest.get('outcome'), 'runs': runs})
            return {'schema': SCHEMA, 'entries': result}

    def show(self, identity):
        for entry in self.projection()['entries']:
            if entry['id'] == identity:
                return entry
        raise ValueError('schedule not found')
