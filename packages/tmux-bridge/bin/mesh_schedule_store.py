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
OBSERVATION_LIMIT = 50
OBSERVATION_SUMMARY_LIMIT = 512
LOSSES = ('unknown', 'exhausted', 'missed', 'gate_refused', 'gate_expired')
LOSS_PARAMS = ','.join('?' for _ in LOSSES)
DISPATCH_GUARD = 30
DISPATCH_REVIEW_SECONDS = 10 * 60
LATE_WINDOW = 24 * 3600
DEADLINE_SQL = """CASE WHEN json_valid(e.definition) THEN
    r.occurrence + coalesce(json_extract(e.definition,'$.grace_seconds'),3600) END"""
LATE_END_SQL = f"max(coalesce(r.last_delivery,r.occurrence), {DEADLINE_SQL}) + {LATE_WINDOW}"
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
               'max_attempts', 'backoff_seconds', 'grace_seconds', 'event_wake_limit', 'event_window_seconds'}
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
    value.setdefault('grace_seconds', 3600)
    finite(value['grace_seconds'], 'confirmation grace')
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
        for field, default, low, high in [('event_wake_limit', 5, 1, 100), ('event_window_seconds', 3600, 60, 86400)]:
            if type(value.get(field, default)) is not int or not low <= value.get(field, default) <= high:
                raise ValueError('invalid ' + field)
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
                            last_delivery REAL, last_verified_success REAL, evidence TEXT, origin TEXT NOT NULL)''')
                version = 2
                db.execute('PRAGMA user_version=2')
            elif version == 1 and write:
                db.execute("ALTER TABLE runs ADD COLUMN origin TEXT NOT NULL DEFAULT 'manual'")
                for run in db.execute('SELECT run_key,entry_id,occurrence FROM runs').fetchall():
                    if run['run_key'] == self._run_key(run['entry_id'], ['due', run['occurrence']]):
                        db.execute("UPDATE runs SET origin='timed' WHERE run_key=?", (run['run_key'],))
                version = 2
                db.execute('PRAGMA user_version=2')
            elif version not in (1, 2, 3):
                raise ValueError('unsupported schedule schema')
            if write and version == 2:
                for column in ('destination', 'group_id', 'routing'):
                    db.execute('ALTER TABLE runs ADD COLUMN ' + column + ' TEXT')
                db.execute('PRAGMA user_version=3')
            if write:
                db.execute('CREATE TABLE IF NOT EXISTS confirmations (run_key TEXT PRIMARY KEY REFERENCES runs(run_key), session TEXT NOT NULL, evidence TEXT NOT NULL, verified_at REAL NOT NULL)')
                db.execute('CREATE TABLE IF NOT EXISTS dispatch_cursor (id INTEGER PRIMARY KEY CHECK(id=1), last_entry TEXT NOT NULL)')
                db.execute("""CREATE TABLE IF NOT EXISTS observations (
                    run_key TEXT NOT NULL REFERENCES runs(run_key), event_id TEXT NOT NULL,
                    source TEXT NOT NULL, ref TEXT NOT NULL, kind TEXT NOT NULL,
                    observed_at REAL NOT NULL, received_at REAL NOT NULL, summary TEXT NOT NULL,
                    PRIMARY KEY(run_key,event_id))""")
                db.execute('CREATE INDEX IF NOT EXISTS observations_recent ON observations(run_key,observed_at DESC,received_at DESC,event_id DESC)')
                db.execute('CREATE INDEX IF NOT EXISTS runs_recent ON runs(entry_id,created_at DESC,run_key DESC)')
                db.execute('CREATE INDEX IF NOT EXISTS runs_occurrence ON runs(entry_id,origin,occurrence)')
                # The first writer snapshots completed history before admitting new work.
                # Keep v3 and all delivery tables readable by older controllers.
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='schedule_reviews'").fetchone():
                    db.execute("""CREATE TABLE schedule_reviews (
                        run_key TEXT PRIMARY KEY REFERENCES runs(run_key), state TEXT NOT NULL,
                        at REAL NOT NULL, actor TEXT, reason TEXT)""")
                    db.execute(f"""INSERT INTO schedule_reviews(run_key,state,at)
                        SELECT run_key,state,? FROM runs WHERE state IN ({LOSS_PARAMS},'delivered')""",
                               (time.time(), *LOSSES))
            yield db
            db.commit()
        finally:
            db.close()

    def add(self, raw, now=None, *, groups=None):
        now = time.time() if now is None else finite(now, 'clock')
        value = definition(raw, now)
        baseline = None
        if value['trigger']['kind'] == 'event' and value['kind'] == 'managed':
            if groups is None:
                raise ValueError('event entry requires exactly one lead group')
            from mesh_group_store import GroupActor
            leads = [group for group in groups.list_groups(GroupActor(manage=True), ledger_ref=value['item_ref'])
                     if any(link['ref'] == value['item_ref'] and link['lead'] for link in group['ledger_links'])]
            if len(leads) != 1:
                raise ValueError('event entry requires exactly one lead group')
            baseline = (leads[0]['group_id'], groups.event_tail(GroupActor(manage=True)))
        if value['trigger']['kind'] == 'event' and value['kind'] == 'managed' and baseline is None:
            raise ValueError('event entry requires exactly one lead group')
        with self.transaction(True) as db:
            db.execute('INSERT INTO entries VALUES (?, ?, 0)', (value['id'], json.dumps(value, sort_keys=True)))
            db.execute('INSERT INTO cursors VALUES (?, ?)', (value['id'], first_due(value, now)))
            if baseline:
                self._event_tables(db)
                db.execute('INSERT INTO event_batches VALUES (?,?,?,0,0,NULL,NULL)', (value['id'], *baseline))
        return self.show(value['id'])

    @staticmethod
    def _entry(db, identity):
        row = db.execute('SELECT * FROM entries WHERE id=?', (identity,)).fetchone() if db else None
        if row is None:
            raise ValueError('schedule not found')
        return row, json.loads(row['definition'])

    @staticmethod
    def _close_waiting(db, identity):
        db.execute("""UPDATE runs SET state='suppressed',outcome='suppressed: removed',next_attempt=NULL
                      WHERE entry_id=? AND state='pending'""", (identity,))

    def change(self, identity, action, now=None):
        now = time.time() if now is None else finite(now, 'clock')
        with self.transaction(True) as db:
            row, value = self._entry(db, identity)
            if row['retired']:
                raise ValueError('schedule retired')
            if action == 'remove':
                db.execute('UPDATE entries SET retired=1 WHERE id=?', (identity,))
                self._close_waiting(db, identity)
                if value['trigger']['kind'] == 'event':
                    self._event_tables(db)
                    db.execute("UPDATE event_batches SET pending=0,reason='removed' WHERE entry_id=?", (identity,))
            elif action in {'pause', 'resume'}:
                if action == 'resume' and value['paused']:
                    due = db.execute('SELECT next_run FROM cursors WHERE entry_id=?', (identity,)).fetchone()[0]
                    self._scan_entry(db, row, value, due, now)
                if action == 'pause':
                    db.execute("UPDATE runs SET state='suppressed',outcome='suppressed: paused',next_attempt=NULL WHERE entry_id=? AND state='pending' AND origin!='event'", (identity,))
                value['paused'] = action == 'pause'
                db.execute('UPDATE entries SET definition=? WHERE id=?', (json.dumps(value, sort_keys=True), identity))
            else:
                raise ValueError('invalid schedule action')
        return self.show(identity)

    @staticmethod
    def _run_key(identity, occurrence):
        return hashlib.sha256(json.dumps([identity, occurrence], separators=(',', ':')).encode()).hexdigest()

    @classmethod
    def _create_run(cls, db, value, occurrence, identity, now, missed=False, suppressed=False):
        key = cls._run_key(value['id'], identity)
        origin = 'timed' if identity[0] == 'due' else 'manual'
        if origin == 'timed':
            db.execute("""UPDATE runs SET state='superseded',outcome='superseded: newer trigger',next_attempt=NULL
                          WHERE entry_id=? AND origin='timed' AND state='pending' AND attempts=0 AND occurrence<?""",
                       (value['id'], occurrence))
        state = 'suppressed' if suppressed else 'missed' if missed else 'pending'
        outcome = ('suppressed: paused' if suppressed else 'missed: catch-up window' if missed
                   else 'undeliverable: no responsible')
        db.execute("""INSERT OR IGNORE INTO runs
                    (run_key,entry_id,occurrence,created_at,state,outcome,origin)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                   (key, value['id'], occurrence, now, state, outcome, origin))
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

    def _scan_entry(self, db, row, value, due, now, *, item_state=None):
        if row['retired'] or value['kind'] != 'managed' or not value['enabled'] or due is None or due > now:
            return None
        trigger = value['trigger']
        if trigger['kind'] == 'interval':
            occurrence = due + math.floor((now - due) / trigger['seconds']) * trigger['seconds']
            following = occurrence + trigger['seconds']
        elif trigger['kind'] == 'local':
            zone = ZoneInfo(trigger['timezone'])
            day = datetime.fromtimestamp(now, zone).date()
            occurrence = local_instant(day, trigger['time'], zone)
            if occurrence > now:
                occurrence = local_instant(day - timedelta(days=1), trigger['time'], zone)
            following = next_local(trigger, now)
        else:
            raise ValueError('event source cannot have a timed cursor')
        key = self._create_run(db, value, occurrence, ['due', occurrence], now,
                               missed=now - occurrence > value['catchup_window'] and not isinstance(item_state, str),
                               suppressed=value['paused'] or item_state is True)
        db.execute('UPDATE cursors SET next_run=? WHERE entry_id=?', (following, row['id']))
        return key

    def scan(self, now=None, *, errors=None, item_states=None):
        """Reserve one coalesced latest trigger per entry; isolate malformed entries."""
        now = time.time() if now is None else finite(now, 'clock')
        if not self.path.exists() and not self.path.is_symlink():
            return []
        own_errors = errors is None
        errors = [] if errors is None else errors
        keys = []
        with self.transaction(True) as db:
            # Preserve the pause verdict on existing pending runs before coalescing.
            self._apply_item_states(db, item_states or {})
            rows = db.execute('SELECT e.*, c.next_run FROM entries e JOIN cursors c ON c.entry_id=e.id').fetchall()
            for row in rows:
                if row['retired']:
                    # Older writers retired entries without closing their pending runs.
                    self._close_waiting(db, row['id'])
                    continue
                db.execute('SAVEPOINT schedule_entry')
                try:
                    value = definition(json.loads(row['definition']), now)
                    if value['id'] != row['id']:
                        raise ValueError('schedule identity mismatch')
                    item_state = (item_states or {}).get(value['item_ref'])
                    key = self._scan_entry(db, row, value, row['next_run'], now, item_state=item_state)
                    self._expire_pending(db, value, now, unreadable=isinstance(item_state, str))
                    if key is not None:
                        keys.append(key)
                except (ValueError, KeyError, TypeError, OverflowError, sqlite3.Error) as error:
                    db.execute('ROLLBACK TO schedule_entry')
                    errors.append({'schedule': row['id'], 'error': str(error)})
                finally:
                    db.execute('RELEASE schedule_entry')
            # Reservation, timed cursors and observed pause effects commit together.
            self._apply_item_states(db, item_states or {})
        if own_errors and errors:
            raise ValueError('schedule scan errors: ' + json.dumps(errors))
        return keys

    @staticmethod
    def _expire_pending(db, value, now, *, unreadable=False):
        # A newer timed occurrence fences retries even inside the catch-up window.
        # Preserve pause precedence while ancestry is unreadable for a first wake.
        db.execute("""UPDATE runs SET state='missed',outcome='missed: delivery window closed',next_attempt=NULL
                      WHERE entry_id=? AND state='pending' AND (attempts>0 OR (origin='timed' AND NOT ?)) AND
                      (occurrence<? OR (origin='timed' AND occurrence<(
                       SELECT max(occurrence) FROM runs WHERE entry_id=? AND origin='timed')))""",
                   (value['id'], unreadable, now - value.get('catchup_window', 3600), value['id']))

    def begin_attempt(self, key, now, *, routing=None):
        """Future dispatch admission: commit uncertain intent before any external call."""
        finite(now, 'clock')
        with self.transaction(True) as db:
            run = db.execute('SELECT * FROM runs WHERE run_key=?', (key,)).fetchone()
            if run is None:
                raise ValueError('run not found')
            row, value = self._entry(db, run['entry_id'])
            if (run['state'] == 'pending' and (run['origin'] == 'timed' or run['attempts'])
                    and now - run['occurrence'] > value.get('catchup_window', 3600)):
                self._expire_pending(db, value, now)
                return False
            continuation = json.loads(run['routing'] or '{}').get('deferred') is True
            if (row['retired'] or value['paused'] or not value['enabled'] or value['kind'] != 'managed'
                    or run['state'] != 'pending' or run['attempts'] >= value['max_attempts'] and not continuation
                    or run['next_attempt'] is not None and run['next_attempt'] > now):
                return False
            if run['origin'] == 'timed' and db.execute(
                    "SELECT 1 FROM runs WHERE entry_id=? AND origin='timed' AND occurrence>? LIMIT 1",
                    (run['entry_id'], run['occurrence'])).fetchone():
                self._expire_pending(db, value, now)
                return False
            db.execute("UPDATE runs SET state='dispatching', outcome='dispatching: enqueue outcome unknown until receipt', attempts=attempts+?,last_attempt=?,next_attempt=NULL,routing=? WHERE run_key=?", (0 if continuation else 1, now, json.dumps(routing) if routing is not None else None, key))
            return True

    def finish_attempt(self, key, outcome, now, *, proven_pre_enqueue=False, evidence=None, destination=None, group_id=None, reason=None):
        finite(now, 'clock')
        if outcome not in {'delivered', 'refused', 'unknown', 'success', 'gate_refused', 'gate_expired', 'deferred'}:
            raise ValueError('invalid run outcome')
        with self.transaction(True) as db:
            run = db.execute('SELECT * FROM runs WHERE run_key=?', (key,)).fetchone()
            if run is None:
                raise ValueError('run not found')
            row, value = self._entry(db, run['entry_id'])
            if outcome == 'success':
                raise ValueError('verified success requires recipient confirmation')
            if run['state'] != 'dispatching':
                raise ValueError('attempt is not dispatching')
            if db.execute('SELECT 1 FROM schedule_reviews WHERE run_key=? AND actor IS NOT NULL', (key,)).fetchone():
                raise ValueError('operator already closed this dispatch')
            if outcome == 'delivered':
                text(evidence, 'delivery receipt', 1024)
                text(destination, 'delivery recipient')
                text(group_id, 'delivery group')
                db.execute("UPDATE runs SET state='delivered',outcome='queued',last_delivery=?,evidence=?,destination=?,group_id=? WHERE run_key=?", (now, evidence, destination, group_id, key))
            elif outcome == 'deferred' and proven_pre_enqueue is True:
                route = json.loads(run['routing'] or '{}')
                route['deferred'] = True
                db.execute("UPDATE runs SET state='pending',outcome='deferred: cycle_native_budget',next_attempt=?,routing=? WHERE run_key=?",
                           (now + value['backoff_seconds'], json.dumps(route), key))
            elif outcome == 'refused' and proven_pre_enqueue is True:
                exhausted = run['attempts'] >= value['max_attempts']
                retry = None if exhausted else now + value['backoff_seconds'] * 2 ** (run['attempts'] - 1)
                db.execute("UPDATE runs SET state=?,outcome=?,next_attempt=? WHERE run_key=?", ('exhausted' if exhausted else 'pending', ('retry exhausted' if exhausted else 'refused before enqueue') + (': ' + reason if reason else ''), retry, key))
            elif outcome in {'gate_refused', 'gate_expired'}:
                db.execute("UPDATE runs SET state=?,outcome=?,next_attempt=NULL WHERE run_key=?",
                           (outcome, reason or outcome, key))
            else:
                db.execute("UPDATE runs SET state='unknown',outcome='unknown enqueue outcome',next_attempt=NULL WHERE run_key=?", (key,))
            if outcome in ('refused', 'deferred') and proven_pre_enqueue is True:
                if row['retired']:
                    self._close_waiting(db, run['entry_id'])
                else:
                    self._expire_pending(db, value, now)

    def work_items(self, now):
        """All due/pending item refs, in the same fair rotation as delivery."""
        with self.transaction() as db:
            if db is None:
                return []
            rows = db.execute("""SELECT e.id,e.definition FROM entries e JOIN cursors c ON c.entry_id=e.id
                WHERE e.retired=0 AND (c.next_run<=? OR EXISTS
                (SELECT 1 FROM runs r WHERE r.entry_id=e.id AND r.state='pending')) ORDER BY e.id""", (now,)).fetchall()
            has_cursor = db.execute("SELECT 1 FROM sqlite_master WHERE name='dispatch_cursor'").fetchone()
            cursor = db.execute('SELECT last_entry FROM dispatch_cursor WHERE id=1').fetchone() if has_cursor else None
            if cursor:
                rows.sort(key=lambda row: (row['id'] <= cursor[0], row['id']))
            refs = []
            for row in rows:
                try:
                    value = definition(json.loads(row['definition']), now)
                    if value['kind'] == 'managed' and value['enabled']:
                        refs.append(value['item_ref'])
                except (ValueError, KeyError, TypeError):
                    pass  # scan reports the malformed entry with its identity
            return list(dict.fromkeys(refs))

    @staticmethod
    def _apply_item_states(db, states):
        for row in db.execute('SELECT id,definition FROM entries WHERE retired=0').fetchall():
            try:
                state = states.get(json.loads(row['definition'])['item_ref'])
            except (ValueError, KeyError, TypeError):
                continue
            if state is True:
                db.execute("UPDATE runs SET state='suppressed',outcome='suppressed: paused',next_attempt=NULL WHERE entry_id=? AND state='pending' AND origin!='event'", (row['id'],))
            elif isinstance(state, str):
                db.execute("UPDATE runs SET outcome=? WHERE entry_id=? AND state='pending'", (state, row['id']))

    def apply_item_states(self, states):
        if not states or not self.path.exists():
            return
        with self.transaction(True) as db:
            self._apply_item_states(db, states)

    def pending_cycle(self, now, *, excluded_entries=()):
        """One entry per step, round-robin by ID; never a priority decision."""
        if not self.path.exists():
            return None
        with self.transaction(True) as db:
            entries = db.execute("""SELECT DISTINCT e.id FROM entries e JOIN runs r ON r.entry_id=e.id
                WHERE e.retired=0 AND r.state='pending' AND (r.next_attempt IS NULL OR r.next_attempt<=?)
                AND (r.origin!='timed' OR NOT EXISTS (SELECT 1 FROM runs newer
                     WHERE newer.entry_id=r.entry_id AND newer.origin='timed' AND newer.occurrence>r.occurrence))
                ORDER BY e.id""", (now,)).fetchall()
            if not entries:
                return None
            cursor = db.execute('SELECT last_entry FROM dispatch_cursor WHERE id=1').fetchone()
            names = [entry['id'] for entry in entries if entry['id'] not in excluded_entries]
            if not names:
                return None
            identity = next((name for name in names if cursor and name > cursor[0]), names[0])
            db.execute('INSERT INTO dispatch_cursor VALUES (1,?) ON CONFLICT(id) DO UPDATE SET last_entry=excluded.last_entry', (identity,))
            raw = db.execute('SELECT definition FROM entries WHERE id=?', (identity,)).fetchone()[0]
            row = db.execute("""SELECT * FROM runs r WHERE entry_id=? AND state='pending'
                AND (next_attempt IS NULL OR next_attempt<=?) AND (origin!='timed' OR NOT EXISTS
                (SELECT 1 FROM runs n WHERE n.entry_id=r.entry_id AND n.origin='timed' AND n.occurrence>r.occurrence))
                ORDER BY created_at,run_key LIMIT 1""", (identity, now)).fetchone()
            run = dict(row)
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='event_run_sources'").fetchone():
                sources = db.execute('SELECT groups_json FROM event_run_sources WHERE run_key=?', (run['run_key'],)).fetchone()
                run['source_groups'] = json.loads(sources[0]) if sources else []
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='event_run_facts'").fetchone():
                facts = db.execute('SELECT ids_json FROM event_run_facts WHERE run_key=?', (run['run_key'],)).fetchone()
                run['event_ids'] = json.loads(facts[0]) if facts else []
        return definition(json.loads(raw), now), run

    def pending_reason(self, key, reason, *, suppressed=False):
        text(reason, 'pending reason', 1024)
        with self.transaction(True) as db:
            db.execute("UPDATE runs SET outcome=?,state=?,next_attempt=CASE WHEN ? THEN NULL ELSE next_attempt END WHERE run_key=? AND state='pending'",
                       (reason, 'suppressed' if suppressed else 'pending', suppressed, key))

    @staticmethod
    def _blocked_events(db):
        # A first-write baseline has no actor. It cannot release an uncertain batch.
        has_batches = db.execute("SELECT 1 FROM sqlite_master WHERE name='event_batches'").fetchone()
        waiting = 'SELECT entry_id FROM event_batches WHERE pending>0' if has_batches else 'SELECT NULL WHERE 0'
        return f"""SELECT r.run_key,r.entry_id,coalesce(r.last_attempt,r.created_at) AS attempted
                  FROM runs r JOIN entries e ON e.id=r.entry_id
                  LEFT JOIN schedule_reviews v ON v.run_key=r.run_key
                  WHERE e.retired=0 AND r.entry_id IN ({waiting}) AND r.origin='event' AND v.actor IS NULL
                    AND (r.state='unknown' OR (r.state='dispatching' AND coalesce(r.last_attempt,r.created_at)<?))"""

    def losses(self, now=None):
        """Find actionable keys even when they have fallen outside recent history."""
        now = time.time() if now is None else finite(now, 'clock')
        with self.transaction() as db:
            if not db or not db.execute("SELECT 1 FROM sqlite_master WHERE name='schedule_reviews'").fetchone():
                raise ValueError('schedule health unavailable')
            rows = db.execute(f"""WITH blocked AS ({self._blocked_events(db)})
                SELECT r.entry_id,r.run_key,CASE WHEN r.state='delivered' THEN 'unconfirmed' ELSE r.state END AS state,
                       r.occurrence,r.outcome,r.last_delivery
                FROM runs r JOIN entries e ON e.id=r.entry_id
                LEFT JOIN schedule_reviews v ON v.run_key=r.run_key AND v.state=r.state
                WHERE (v.run_key IS NULL AND (r.state IN ({LOSS_PARAMS})
                    OR (r.state='dispatching' AND coalesce(r.last_attempt,r.created_at)<=?)
                    OR (r.state='delivered' AND {LATE_END_SQL}<=?)))
                    OR r.run_key IN (SELECT run_key FROM blocked)
                ORDER BY r.state='delivered',r.occurrence,r.run_key LIMIT 50""",
                (now - DISPATCH_GUARD, *LOSSES, now - DISPATCH_REVIEW_SECONDS, now))
            return [dict(row) for row in rows]

    def acknowledge(self, key, actor, reason, now=None):
        """Record operator review without retrying or confirming a wake."""
        now = time.time() if now is None else finite(now, 'clock')
        text(actor, 'operator')
        text(reason, 'acknowledgement reason', 512)
        if not self.path.exists():
            raise ValueError('schedule registry unavailable')
        with self.transaction(True) as db:
            run = db.execute('SELECT state,coalesce(last_attempt,created_at) AS attempted FROM runs WHERE run_key=?',
                             (key,)).fetchone()
            if not run or run['state'] not in (*LOSSES, 'dispatching'):
                raise ValueError('only a terminal loss or interrupted dispatch can be acknowledged')
            previous = db.execute('SELECT actor,reason,at FROM schedule_reviews WHERE run_key=?', (key,)).fetchone()
            if previous and previous['actor'] is not None:
                if previous['actor'] != actor or previous['reason'] != reason:
                    raise ValueError('conflicting acknowledgement')
                return {'by': actor, 'reason': reason, 'at': previous['at']}
            if run['state'] == 'dispatching' and now - run['attempted'] < DISPATCH_REVIEW_SECONDS:
                raise ValueError('dispatch must be at least 10 minutes old')
            db.execute("""INSERT INTO schedule_reviews(run_key,state,at,actor,reason) VALUES (?,?,?,?,?)
                          ON CONFLICT(run_key) DO UPDATE SET at=excluded.at,actor=excluded.actor,reason=excluded.reason""",
                       (key, run['state'], now, actor, reason))
            return {'by': actor, 'reason': reason, 'at': now}

    def confirm(self, key, session, evidence, now=None):
        """Trusted local actor binding, matching the existing group CLI boundary."""
        now = time.time() if now is None else finite(now, 'clock')
        text(session, 'confirming session')
        text(evidence, 'verification evidence', 1024)
        if not REF.fullmatch(evidence):
            raise ValueError('verification evidence must be a reference')
        with self.transaction(True) as db:
            run = db.execute('SELECT * FROM runs WHERE run_key=?', (key,)).fetchone()
            if run is None or run['state'] not in ('delivered', 'succeeded') or run['destination'] != session:
                raise ValueError('only the delivered recipient may confirm')
            previous = db.execute('SELECT * FROM confirmations WHERE run_key=?', (key,)).fetchone()
            if previous:
                if previous['session'] != session or previous['evidence'] != evidence:
                    raise ValueError('confirmation conflicts with existing evidence')
                return {**dict(previous), 'duplicate': True}
            db.execute('INSERT INTO confirmations VALUES (?,?,?,?)', (key, session, evidence, now))
            db.execute("UPDATE runs SET state='succeeded',outcome='verified success',last_verified_success=? WHERE run_key=?", (now, key))
            return {'run_key': key, 'session': session, 'evidence': evidence, 'verified_at': now, 'duplicate': False}

    @staticmethod
    def prepare_observation(key, event_id, session, kind, observed_at, summary, *, now=None):
        """Validate and bound the data before storage or durable retry staging."""
        now = time.time() if now is None else finite(now, 'receipt clock')
        text(key, 'run key', 64)
        if not re.fullmatch('[a-f0-9]{64}', key):
            raise ValueError('invalid observation run key')
        text(event_id, 'source event id', 256)
        text(session, 'source session', 256)
        if not REF.fullmatch(session):
            raise ValueError('invalid observation source ref')
        if kind not in ('question', 'error'):
            raise ValueError('invalid observation kind')
        if observed_at is not None:
            finite(observed_at, 'observation time')
        if not isinstance(summary, str):
            raise ValueError('invalid observation summary')
        return {'key': key, 'event_id': event_id, 'session': session, 'kind': kind,
                'observed_at': observed_at, 'summary': ' '.join(summary.split())[:OBSERVATION_SUMMARY_LIMIT], 'now': now}

    def record_observation(self, key, event_id, session, kind, observed_at, summary, *, now=None):
        """Append follower data only to a delivered or uncertain bound run.

        This receipt never changes a run, confirmation, cursor or retry state.
        The trusted local follower adapter supplies the exact source identity.
        """
        receipt = self.prepare_observation(key, event_id, session, kind, observed_at, summary, now=now)
        summary, now = receipt['summary'], receipt['now']
        if not self.path.exists():
            raise ValueError('observation run not found')
        with self.transaction(True) as db:
            run = db.execute('SELECT * FROM runs WHERE run_key=?', (key,)).fetchone()
            if run is None:
                raise ValueError('observation run not found')
            if run['state'] in ('delivered', 'succeeded'):
                bound = run['destination'] == session
            elif run['state'] in ('unknown', 'dispatching'):
                route = json.loads(run['routing'] or '{}')
                destinations = route.get('destinations', []) if isinstance(route, dict) else []
                bound = isinstance(destinations, list) and session in destinations
            else:
                bound = False
            if not bound:
                raise ValueError('observation source is not bound to this run')
            value = {'run_key': key, 'event_id': event_id, 'source': 'follower', 'ref': session,
                     'kind': kind, 'observed_at': now if observed_at is None else observed_at, 'received_at': now, 'summary': summary}
            previous = db.execute('SELECT * FROM observations WHERE run_key=? AND event_id=?', (key, event_id)).fetchone()
            if previous:
                if any(previous[field] != value[field] for field in value
                       if field != 'received_at' and not (field == 'observed_at' and observed_at is None)):
                    raise ValueError('observation conflicts with existing receipt')
                return {**dict(previous), 'duplicate': True}
            db.execute('INSERT INTO observations VALUES (:run_key,:event_id,:source,:ref,:kind,:observed_at,:received_at,:summary)', value)
            return {**value, 'duplicate': False}

    @staticmethod
    def _project_entry(db, row, limit=None, now=None):
        now = time.time() if now is None else now
        value = json.loads(row['definition'])
        latest_row = db.execute('SELECT * FROM runs WHERE entry_id=? ORDER BY created_at DESC,run_key DESC LIMIT 1', (row['id'],)).fetchone()
        has_confirmations = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='confirmations'").fetchone() is not None
        has_observations = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='observations'").fetchone() is not None
        has_reviews = db.execute("SELECT 1 FROM sqlite_master WHERE name='schedule_reviews'").fetchone()
        def present(run):
            value = dict(run)
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='event_run_sources'").fetchone():
                sources = db.execute('SELECT groups_json FROM event_run_sources WHERE run_key=?', (value['run_key'],)).fetchone()
                value['source_groups'] = json.loads(sources[0]) if sources else []
            row = db.execute('SELECT * FROM confirmations WHERE run_key=?', (value['run_key'],)).fetchone() if has_confirmations else None
            value['confirmation'] = dict(row) if row else None
            review = db.execute('SELECT actor AS "by",reason,at FROM schedule_reviews WHERE run_key=? AND state=?',
                                (run['run_key'], run['state'])).fetchone() if has_reviews else None
            value['acknowledgement'] = dict(review) if review and review['by'] is not None else None
            value['historical'] = bool(review and review['by'] is None)
            observation = db.execute('SELECT * FROM observations WHERE run_key=? ORDER BY observed_at DESC,received_at DESC,event_id DESC LIMIT 1',
                                     (value['run_key'],)).fetchone() if has_observations else None
            value['attention'] = observation['kind'] if observation else None
            value['last_observation'] = dict(observation) if observation else None
            if limit is not None:
                observations = db.execute('SELECT * FROM observations WHERE run_key=? ORDER BY observed_at DESC,received_at DESC,event_id DESC LIMIT ?',
                                          (value['run_key'], OBSERVATION_LIMIT)).fetchall() if has_observations else []
                value['observations'] = [dict(item) for item in reversed(observations)]
                value['observation_count'] = db.execute('SELECT count(*) FROM observations WHERE run_key=?', (value['run_key'],)).fetchone()[0] if has_observations else 0
                value['observations_truncated'] = value['observation_count'] > OBSERVATION_LIMIT
            return value
        latest = present(latest_row) if latest_row else None
        aggregate = dict(db.execute("""SELECT count(*) AS run_count, max(last_attempt) AS last_attempt,
                         max(last_delivery) AS last_delivery, max(last_verified_success) AS last_verified_success
                         FROM runs WHERE entry_id=?""", (row['id'],)).fetchone())
        result = {**value, 'retired': bool(row['retired']), 'destination': {'lead_group_of': value['item_ref']},
                  'next_run': None if row['retired'] else row['next_run'], **aggregate,
                  'last_outcome': latest['outcome'] if latest else None, 'latest_run': latest,
                  'attention': latest['attention'] if latest else None}
        due = db.execute("SELECT * FROM runs WHERE entry_id=? AND origin='timed' AND state NOT IN ('suppressed','superseded') ORDER BY occurrence DESC LIMIT 1", (row['id'],)).fetchone()
        result['late'] = bool(due and due['last_verified_success'] is None and now > due['occurrence'] + value.get('grace_seconds', 3600))
        if value['trigger']['kind'] == 'event':
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='event_batches'").fetchone()
            event = db.execute('SELECT * FROM event_batches WHERE entry_id=?', (row['id'],)).fetchone() if exists else None
            result['events'] = dict(event) if event else {'pending': 0, 'last_event': None, 'reason': None}
        if limit is not None:
            recent = db.execute('SELECT * FROM runs WHERE entry_id=? ORDER BY created_at DESC,run_key DESC LIMIT ?',
                                (row['id'], limit)).fetchall()
            result['runs'] = [present(run) for run in reversed(recent)]
        return result

    def health(self, now, *, dispatch_seconds=DISPATCH_GUARD):
        """Bounded watcher output across all runs, including interrupted older sends."""
        result = {name: {'count': 0, 'oldest_age_seconds': None}
                  for name in (*LOSSES, 'dispatching', 'pending', 'late', 'blocked_events', 'historical', 'acknowledged')}
        with self.transaction() as db:
            if db is None:
                return None
            rows = db.execute(f"""
                WITH candidates AS (
                    SELECT r.state, r.run_key, occurrence, e.retired, coalesce(last_attempt,created_at) AS attempted,
                        {DEADLINE_SQL} AS deadline, {LATE_END_SQL} AS late_end
                    FROM runs r JOIN entries e ON e.id=r.entry_id
                    WHERE r.state IN ({LOSS_PARAMS},'dispatching','pending','delivered')
                )
                SELECT CASE WHEN v.actor IS NOT NULL THEN 'acknowledged'
                            WHEN v.run_key IS NOT NULL THEN 'historical'
                            WHEN r.state='delivered' THEN 'late' ELSE r.state END AS bucket,
                    count(*), min(CASE WHEN r.state IN ('dispatching','unknown') THEN attempted ELSE occurrence END)
                FROM candidates r LEFT JOIN schedule_reviews v ON v.run_key=r.run_key AND v.state=r.state
                WHERE v.run_key IS NOT NULL OR r.state IN ({LOSS_PARAMS})
                    OR (r.state='dispatching' AND attempted<?)
                    OR (r.state='pending' AND r.retired=0 AND deadline<?)
                    OR (r.state='delivered' AND deadline<? AND late_end>?)
                GROUP BY bucket
            """, (*LOSSES, *LOSSES, now - dispatch_seconds, now, now, now))
            for name, count, oldest in rows:
                if count:
                    result[name] = {'count': count, 'oldest_age_seconds': max(0, int(now - oldest))}
            count, oldest = db.execute(f"""WITH blocked AS ({self._blocked_events(db)})
                SELECT count(DISTINCT entry_id),min(attempted) FROM blocked""", (now - dispatch_seconds,)).fetchone()
            if count:
                result['blocked_events'] = {'count': count, 'oldest_age_seconds': max(0, int(now - oldest))}
        return result

    def projection(self):
        with self.transaction() as db:
            result = []
            if db is not None:
                rows = db.execute('SELECT e.*,c.next_run FROM entries e JOIN cursors c ON c.entry_id=e.id ORDER BY e.id')
                for row in rows:
                    result.append(self._project_entry(db, row))
            return {'schema': SCHEMA, 'entries': result}

    def show(self, identity, limit=50):
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('history limit must be between 1 and 1000')
        with self.transaction() as db:
            row = db.execute('SELECT e.*,c.next_run FROM entries e JOIN cursors c ON c.entry_id=e.id WHERE e.id=?', (identity,)).fetchone() if db else None
            if row is None:
                raise ValueError('schedule not found')
            return self._project_entry(db, row, limit)

    @staticmethod
    def _event_tables(db):
        db.execute("""CREATE TABLE IF NOT EXISTS event_batches (
            entry_id TEXT PRIMARY KEY REFERENCES entries(id), group_id TEXT NOT NULL,
            cursor INTEGER NOT NULL, wakes INTEGER NOT NULL, pending INTEGER NOT NULL,
            last_event TEXT, reason TEXT)""")
        db.execute("CREATE TABLE IF NOT EXISTS event_run_sources (run_key TEXT PRIMARY KEY REFERENCES runs(run_key), groups_json TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS event_run_facts (run_key TEXT PRIMARY KEY REFERENCES runs(run_key), ids_json TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS event_turn_ends (run_key TEXT PRIMARY KEY REFERENCES runs(run_key), event_id TEXT NOT NULL, observed_at REAL NOT NULL)")

    def baseline_events(self, identity, group_id, tail):
        with self.transaction(True) as db:
            self._event_tables(db)
            db.execute('INSERT INTO event_batches VALUES (?,?,?,0,0,NULL,NULL) ON CONFLICT(entry_id) DO UPDATE SET group_id=excluded.group_id WHERE event_batches.group_id!=excluded.group_id', (identity, group_id, tail))

    def record_event_end(self, key, session, event_id, now):
        with self.transaction(True) as db:
            self._event_tables(db)
            run = db.execute("SELECT * FROM runs WHERE run_key=? AND origin='event'", (key,)).fetchone()
            if run and run['state'] == 'delivered' and run['destination'] == session:
                db.execute('INSERT OR IGNORE INTO event_turn_ends VALUES (?,?,?)', (key, event_id, now))

    def reserve_events(self, identity, group_id, events, now, reason=None, *, pending_count=None, last_event=None):
        """Only bookmarks live here; typed payload history belongs to the group."""
        with self.transaction(True) as db:
            self._event_tables(db)
            row, value = self._entry(db, identity)
            old = db.execute('SELECT * FROM event_batches WHERE entry_id=?', (identity,)).fetchone()
            cursor = old['cursor'] if old else 0
            window = value.get('event_window_seconds', 3600)
            wakes, first = db.execute("SELECT count(*),min(created_at) FROM runs WHERE entry_id=? AND origin='event' AND created_at>?", (identity, now - window)).fetchone()
            events = [event for event in events if event['event']['item_ref'] == value['item_ref']]
            pending = [event for event in events if event['seq'] > cursor and not event['event']['receipt']
                       and event['event']['item_ref'] == value['item_ref']]
            opened = db.execute("""SELECT 1 FROM runs r WHERE entry_id=? AND origin='event' AND
                (state='pending' OR (state IN ('dispatching','unknown') AND NOT EXISTS
                (SELECT 1 FROM schedule_reviews v WHERE v.run_key=r.run_key AND v.actor IS NOT NULL))
                OR (state='delivered' AND last_delivery+?>?
                AND NOT EXISTS (SELECT 1 FROM event_turn_ends t WHERE t.run_key=r.run_key)))""",
                (identity, value.get('grace_seconds', 3600), now)).fetchone()
            if row['retired'] or not value['enabled'] or value['kind'] != 'managed':
                reason = 'inactive entry'
                if row['retired']:
                    pending_count = 0
            elif value['paused']:
                reason = 'paused'
            elif opened and not reason:
                reason = 'waiting for open run confirmation or reconciliation'
            elif wakes >= value.get('event_wake_limit', 5) and not reason:
                reason = 'event wake window: retry at ' + str(first + window)
            key = None
            remaining = len(pending) if pending_count is None else pending_count
            if pending and not reason:
                end = pending[-1]['seq']
                key = self._create_run(db, value, now, ['event', group_id, cursor, end], now)
                db.execute("UPDATE runs SET origin='event' WHERE run_key=?", (key,))
                db.execute('INSERT OR IGNORE INTO event_run_sources VALUES (?,?)', (key, json.dumps(sorted({e['group_id'] for e in pending}))))
                db.execute('INSERT OR IGNORE INTO event_run_facts VALUES (?,?)', (key, json.dumps([e['event']['event_id'] for e in pending])))
                cursor, wakes, remaining = end, wakes + 1, remaining - len(pending)
            last = last_event or (json.dumps(events[-1]['event'], sort_keys=True) if events else (old['last_event'] if old else None))
            db.execute('INSERT INTO event_batches VALUES (?,?,?,?,?,?,?) ON CONFLICT(entry_id) DO UPDATE SET group_id=excluded.group_id,cursor=excluded.cursor,wakes=excluded.wakes,pending=excluded.pending,last_event=excluded.last_event,reason=excluded.reason',
                       (identity, group_id, cursor, wakes, remaining, last, reason))
            return key
