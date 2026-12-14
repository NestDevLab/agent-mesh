"""Owner-bound follow evidence in the existing schedule store; no routing authority."""
import hashlib
import json
import re
import time
from mesh_schedule_dispatch import active_responsibles

SESSION = re.compile(r'[a-z][a-z0-9_-]*:[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,254}')


def graph_catalog(graph):
    rows = {}
    for node in graph.get('nodes', []):
        cloud = node.get('cloudIdentity')
        if cloud and any(key not in cloud for key in ('provider', 'accountScope', 'nativeId')):
            continue
        ref = ':'.join(str(cloud[k]) for k in ('provider', 'accountScope', 'nativeId')) if cloud else str(node.get('agent')) + ':' + str(node.get('runtimeUuid', '')).lower()
        old = rows.get(ref, {})
        closed = old.get('status') in ('closed', 'superseded') or node.get('catalogStatus') in ('closed', 'superseded') or node.get('status') == 'closed'
        rows[ref] = {'sessionId': ref, 'status': 'closed' if closed else node.get('catalogStatus') or node.get('status'),
                     'archived': old.get('archived') is True or (node.get('surface') or {}).get('archived') is True, 'claims': []}
    for claim in graph.get('roleClaims', []):
        if claim.get('session') in rows:
            rows[claim['session']]['claims'].append(claim)
    return {'sessions': list(rows.values())}


def registrations(store, catalog, now):
    if not store.path.exists():
        return []
    with store.transaction() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='follow_registrations'").fetchone():
            return []
        rows = [dict(r) for r in db.execute('SELECT * FROM follow_registrations ORDER BY started,id')]
    for row in rows:
        try:
            row['active'] = any(c['id'] == row['claim_id'] and c['session'] == row['owner']
                                for c in active_responsibles(catalog, row['item_ref'], now))
        except (ValueError, TypeError, KeyError):
            row['active'] = False
    return rows


def change_follow(store, catalog, owner, item, *, target=None, children=False, remove=None, now=None):
    now = time.time() if now is None else now
    if not isinstance(owner, str) or not SESSION.fullmatch(owner):
        raise ValueError('invalid owner session')
    if remove:
        with store.transaction(True) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='follow_registrations'").fetchone():
                raise ValueError('follow not found')
            if db.execute('DELETE FROM follow_registrations WHERE id=? AND owner=?', (remove, owner)).rowcount != 1:
                raise ValueError('follow not owned by this session')
        return {'removed': remove}
    claims = [c for c in active_responsibles(catalog, item, now) if c['session'] == owner]
    if len(claims) != 1:
        raise ValueError('follow requires this session to be an active item responsible')
    if bool(target) == bool(children) or target and (not isinstance(target, str) or not SESSION.fullmatch(target)):
        raise ValueError('choose one target session or own children')
    identity = hashlib.sha256(json.dumps([owner, item, target, bool(children), claims[0]['id']]).encode()).hexdigest()
    with store.transaction(True) as db:
        db.execute('CREATE TABLE IF NOT EXISTS follow_registrations (id TEXT PRIMARY KEY,owner TEXT NOT NULL,item_ref TEXT NOT NULL,target TEXT,children INTEGER NOT NULL,claim_id TEXT NOT NULL,started REAL NOT NULL)')
        db.execute('INSERT OR IGNORE INTO follow_registrations VALUES (?,?,?,?,?,?,?)', (identity, owner, item, target, int(children), claims[0]['id'], now))
        return dict(db.execute('SELECT * FROM follow_registrations WHERE id=?', (identity,)).fetchone())


def follow_candidates(ref, rows, parents, at, *, inherited=False):
    candidates = set()
    if not isinstance(ref, str):
        return candidates
    roots = parents.get(ref, set()) if inherited else {ref}
    for row in rows:
        if not row['active'] or at < row['started']:
            continue
        if row['target'] is not None and row['target'] in roots or inherited and row['children'] and len(parents.get(ref, set())) == 1 and row['owner'] in parents.get(ref, set()):
            candidates.add(row['item_ref'])
    return candidates


def follower_context(graph, metadata, bridge):
    from mesh_event_dispatch import identities
    catalog = graph_catalog(graph)
    parents = identities(catalog, graph)
    refs = {r['sessionId'] for r in catalog['sessions']} | {'codex:' + sid for sid in metadata}
    aliases = {}
    for ref in refs:
        aliases.setdefault(ref.partition(':')[2], set()).add(ref)
    def resolve(value):
        if isinstance(value, str) and value.partition(':')[0] in {'codex', 'claude'} and SESSION.fullmatch(value):
            return {value}
        return aliases.get(value, set())
    for sid, row in metadata.items():
        for parent in row.get('native_parents', []):
            parents.setdefault('codex:' + sid, set()).add('codex:' + parent)
    for child, callers in bridge.items():
        children = resolve(child)
        if len(children) != 1:
            continue
        for caller in ([callers] if isinstance(callers, str) else callers):
            parents.setdefault(next(iter(children)), set()).update(resolve(caller))
    return catalog, parents


def fact_time(fact):
    from datetime import datetime
    try:
        return datetime.fromisoformat(fact.get('timestamp', '').replace('Z', '+00:00')).timestamp()
    except (ValueError, TypeError, AttributeError):
        return 0


def child_resumed(event, activity):
    import math
    at = activity.get(event['source_session'], {}).get('last_started')
    ended = event.get('time')
    return type(ended) in (int, float) and math.isfinite(ended) and ended > 0 and type(at) in (int, float) and math.isfinite(at) and at > ended


def wake_delay(events, activity, owners, now, settle):
    if any(activity.get(owner, {}).get('active') is True for owner in owners):
        return 'responsible turn in progress'
    if any(now < e['event'].get('observed_at', e['event']['time']) + settle for e in events):
        return 'turn result settling'
    return None
