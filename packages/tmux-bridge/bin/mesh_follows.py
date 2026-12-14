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


def follower_context(graph, metadata, bridge, *, details=False):
    from mesh_event_dispatch import identities
    catalog = graph_catalog(graph)
    parents = identities(catalog, graph)
    relations = {ref: {p: 'recorded' for p in ps} for ref, ps in parents.items()}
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
            relations.setdefault('codex:' + sid, {})['codex:' + parent] = 'native'
    for child, callers in bridge.items():
        children = resolve(child)
        if len(children) != 1:
            continue
        for caller in ([callers] if isinstance(callers, str) else callers):
            child = next(iter(children))
            parents.setdefault(child, set()).update(resolve(caller))
            relations.setdefault(child, {}).update({p: 'bridge' for p in resolve(caller)})
    return (catalog, parents, relations) if details else (catalog, parents)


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


def working(row, now):
    import math
    growth, stalled = row.get('last_growth_at'), row.get('stalled_seconds', 1800)
    return row.get('active') is True and all(type(v) in (int, float) and math.isfinite(v) for v in (growth, stalled)) and 0 <= now - growth < stalled


def result_policy(event, activity, owners, parents, relations, now, settle, maximum):
    """Return a visible receipt reason and the settling anchor; no state writes."""
    anchor = event.get('observed_at', event['time'])
    ps = set(parents.get(event['source_session'], ()))
    if len(ps) != 1 or not ps.intersection(owners):
        return None, anchor  # Named/uncertain relations never infer automatic collection.
    if child_resumed(event, activity):
        return 'child-resumed', anchor
    if event['time'] <= 0:
        return None, anchor
    parent = next(iter(ps));row = activity.get(parent, {})
    import math
    started, ended = row.get('last_started'), row.get('last_completed')
    if type(started) not in (int, float) or not math.isfinite(started) or not 0 < started <= now:
        return None, anchor
    if started > event['time']:
        return ('responsible-resumed' if event.get('turn_kind') in {'REPLY', 'NOREPLY'} else None), anchor
    if type(ended) in (int, float) and math.isfinite(ended) and event['time'] < ended <= now:
        completed = max(anchor, ended)
        # Only the Codex native adapter has verified in-turn completion delivery.
        if (isinstance(relations.get(event['source_session']), dict) and relations[event['source_session']].get(parent) == 'native'
                and event['source_session'].startswith('codex:') and parent.startswith('codex:')
                and event.get('turn_kind') in {'REPLY', 'NOREPLY'}
                and (now >= completed + settle or now >= anchor + maximum)):
            return 'responsible-turn-completed', completed
        return None, completed
    return None, anchor


def receipt_audit(event, activity, parents, reason):
    """Snapshot a new receipt's delay for the existing cycle report/journal view."""
    if reason != 'responsible-resumed':
        return None
    parent, = parents[event['source_session']]
    return {'event_id': event['event_id'], 'responsible': parent,
            'delay_seconds': activity[parent]['last_started'] - event['time']}


def wake_delay(events, activity, owners, now, settle, *, parents=None, relations=None, maximum=1800):
    if any(working(activity.get(owner, {}), now) for owner in owners):
        return 'responsible turn in progress'
    if events and now >= min(e['event'].get('observed_at', e['event']['time']) for e in events) + maximum:
        return None
    if any(now < result_policy(e['event'], activity, owners, parents or {}, relations or {}, now, settle, maximum)[1] + settle for e in events):
        return 'turn result settling'
    return None
