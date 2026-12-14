"""Turn events inside the existing controller. No observer, transport or history store."""
import hashlib
import json
import time
from datetime import datetime

from mesh_group_store import GroupActor
from mesh_schedule_dispatch import active_responsibles, ancestry

SOURCE = 'session.turn-ended'
KINDS = {'REPLY', 'NOREPLY', 'QUESTION', 'ERROR'}


def event_entries(registry):
    return [entry for entry in registry.projection()['entries'] if not entry['retired']
            and entry['enabled'] and entry['kind'] == 'managed' and entry['trigger']['kind'] == 'event'
            and entry['trigger']['source'] == SOURCE]


def reduced_graph(graph, schemes):
    edges = [{k: e[k] for k in ('type', 'from', 'to')} for e in graph.get('edges', [])
             if e.get('type') == 'spawned-by' and not e.get('until') and not e.get('endedAt')]
    needed = {e[k] for e in edges for k in ('from', 'to')}
    nodes = []
    for node in graph.get('nodes', []):
        launches = [{'kind': 'spawn', 'caller': launch['caller']} for launch in node.get('launches', [])
                    if launch.get('kind') == 'spawn' and launch.get('caller')]
        if node['id'] in needed or launches:
            reduced = {k: node[k] for k in ('id', 'agent', 'runtimeUuid') if k in node}
            if isinstance(node.get('cloudIdentity'), dict):
                reduced['cloudIdentity'] = {k: node['cloudIdentity'][k] for k in ('provider', 'accountScope', 'nativeId') if k in node['cloudIdentity']}
            nodes.append({**reduced, 'launches': launches})
    links = [{'session': link['session'], 'ref': link['ref'], 'until': None} for link in graph.get('links', [])
             if link.get('until') is None and link.get('ref', '').split(':', 1)[0] in schemes]
    return {'nodes': nodes, 'edges': edges, 'links': links}


def identities(catalog, graph):
    """Use recorded native launch/edge ancestry only, one level at resolution."""
    nodes, parents = {}, {}
    sessions = {row['sessionId'] for row in catalog['sessions']}
    aliases = {}
    for sid in sessions:
        aliases.setdefault(sid.split(':', 1)[1], set()).add(sid)
    for node in graph.get('nodes', []):
        cloud = node.get('cloudIdentity')
        ref = ':'.join(str(cloud[k]) for k in ('provider', 'accountScope', 'nativeId')) if cloud else (
            str(node.get('agent')) + ':' + str(node.get('runtimeUuid', '')).lower())
        if ref not in sessions:
            continue
        nodes[node['id']] = ref
        for launch in node.get('launches', []):
            if launch.get('kind') == 'spawn' and launch.get('caller'):
                matches = {launch['caller']} if launch['caller'] in sessions else aliases.get(launch['caller'], set())
                parents.setdefault(ref, set()).update(matches)
    for edge in graph.get('edges', []):
        if edge.get('type') == 'spawned-by' and not edge.get('until') and not edge.get('endedAt'):
            child, parent = nodes.get(edge['to']), nodes.get(edge['from'])
            if child and parent:
                parents.setdefault(child, set()).add(parent)
    return parents


def attribution(ref, catalog, graph, active_items, parents=None, follows=(), at=0):
    rows = {row['sessionId']: row for row in catalog['sessions']}
    recorded = (identities(catalog, graph) if parents is None else parents).get(ref, set())
    if ref not in rows and not any(r['active'] and at >= r['started'] and
            (r['target'] == ref or r['target'] in recorded or r['children'] and r['owner'] in recorded)
            for r in follows):
        return None, 'unattributed'
    def direct(session):
        claims = {c['itemRef'] for c in rows.get(session, {}).get('claims', [])
                  if c.get('itemRef') and c.get('status') == 'active' and c.get('session') == session}
        if claims:
            return claims, 'claim'
        return {link['ref'] for link in graph.get('links', []) if link.get('session') == session
                and link.get('until') is None and link.get('ref', '').split(':', 1)[0] in catalog.get('item_schemes', [])}, 'link'
    candidates, evidence = direct(ref)
    if not candidates:
        from mesh_follows import follow_candidates
        for inherited in (False, True):
            if inherited and len(recorded) > 1:
                return None, 'ambiguous'
            selected = follow_candidates(ref, follows, {ref: recorded}, at, inherited=inherited)
            if selected:
                return (next(iter(selected)), 'follow') if len(selected) == 1 else (None, 'ambiguous')
        if len(recorded) == 1:
            candidates, _ = direct(next(iter(recorded)))
            evidence = 'parent'
        elif len(recorded) > 1:
            return None, 'ambiguous'
    if len(candidates) > 1:
        selected = candidates & active_items
        return (next(iter(selected)), evidence) if len(selected) == 1 else (None, 'ambiguous')
    return (next(iter(candidates)), evidence) if candidates else (None, 'unattributed')


def observe_turn(fact, catalog, graph, entries, groups, state, now, parents=None, registry=None, follows=()):
    """Return true for facts consumed by item events, before role-wide exclusions."""
    if fact.get('kind') not in KINDS:
        return False
    event_id = fact.get('event_id')
    if not isinstance(event_id, str) or not event_id:
        raise ValueError('turn fact requires stable event id')
    revision = hashlib.sha256(json.dumps(fact, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    recorded = groups.find_event(GroupActor(manage=True), event_id)
    if recorded is not None:
        if recorded['source_session'] != fact.get('ref') or recorded['source_revision'] != revision:
            raise ValueError('typed event source identity conflict')
    if registry is not None and fact.get('schedule_run_key') and fact['kind'] in {'REPLY', 'NOREPLY', 'ERROR'}:
        timestamp = fact.get('timestamp')
        if timestamp:
            datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
        registry.record_event_end(fact['schedule_run_key'], fact.get('ref'), event_id, now)
    if recorded is not None:
        return True  # Preserve original attribution/classification across catalog changes.
    items = {entry['item_ref'] for entry in entries}
    from mesh_follows import fact_time
    ref, evidence = attribution(fact.get('ref'), catalog, graph, items, parents, follows, fact_time(fact))
    if ref and ref not in items:
        if evidence == 'follow':
            raise ValueError('registered follow item has no active turn-event entry')
        return False
    diagnostics = state.setdefault('event_diagnostics', {})
    if not ref:
        if set(diagnostics) - {'ambiguous', 'unattributed'}:
            diagnostics = state['event_diagnostics'] = {reason: {'count': sum(r.get('reason') == reason for r in diagnostics.values()), 'recent': []}
                for reason in ('ambiguous', 'unattributed')}
        row = diagnostics.setdefault(evidence, {'count': 0, 'recent': []})
        row['count'] += 1
        row['recent'] = (row['recent'] + [event_id[:256]])[-16:]
        return False
    actor = GroupActor(manage=True)
    leads = [g for g in groups.list_groups(actor, ledger_ref=ref)
             if any(link['ref'] == ref and link['lead'] for link in g['ledger_links'])]
    if len(leads) != 1:
        raise ValueError('turn event has no unique lead group')
    responsible = {claim['session'] for claim in active_responsibles(catalog, ref, now)}
    if registry is not None:
        for entry in entries:
            if entry['item_ref'] == ref:
                registry.baseline_events(entry['id'], leads[0]['group_id'], groups.event_tail(actor))
    timestamp = fact.get('timestamp')
    at = datetime.fromisoformat(timestamp.replace('Z', '+00:00')).timestamp() if timestamp else 0
    groups.append_event(actor, leads[0]['group_id'], {
        'event_id': event_id, 'type': SOURCE, 'source_session': fact.get('ref'), 'item_ref': ref,
        'source_revision': revision, 'cause_run_key': fact.get('schedule_run_key'), 'time': at,
        'payload': str(fact.get('body', ''))[:512], 'untrusted': True, 'observed_at': now, 'turn_kind': fact['kind'],
        'receipt': bool(fact.get('schedule_run_key') or fact.get('ref') in responsible)})
    return True


def scan_events(config, registry, entries, groups, now, errors, reader, *, deadline=None, blocked_items=None, catalog=None, activity=None, parents=None, relations=None, receipt_audits=None):
    reserved, cache, deadline = [], {}, min(time.monotonic() + 4, deadline if deadline is not None else float('inf'))
    def bounded_reader(ref):
        if ref not in cache:
            if time.monotonic() >= deadline:
                raise ValueError('event ancestry deadline exceeded')
            cache[ref] = reader(ref)
        return cache[ref]
    for entry in entries:
        try:
            matches = [g for g in groups.list_groups(GroupActor(manage=True), ledger_ref=entry['item_ref'])
                       if any(link['ref'] == entry['item_ref'] and link['lead'] for link in g['ledger_links'])]
            if len(matches) != 1:
                raise ValueError('no unique lead group')
            group = matches[0]['group_id']
            bookmark = registry.show(entry['id']).get('events', {})
            if 'cursor' not in bookmark:
                registry.baseline_events(entry['id'], group, groups.event_tail(GroupActor(manage=True)))
                continue
            cursor = bookmark['cursor']
            events = groups.item_events(GroupActor(manage=True), entry['item_ref'], after=cursor)
            pending_count, last_event = groups.event_summary(GroupActor(manage=True), None, entry['item_ref'], cursor)
            from mesh_follows import wake_delay, result_policy, receipt_audit
            settle = config.get('event_settle_seconds', 300)
            if type(settle) is not int or not 0 <= settle <= 3600:
                raise ValueError('invalid event_settle_seconds')
            maximum = config.get('event_max_wait_seconds', 1800)
            if type(maximum) is not int or not 1 <= maximum <= 86400:
                raise ValueError('invalid event_max_wait_seconds')
            owners = [c['session'] for c in active_responsibles(catalog or {'sessions': []}, entry['item_ref'], now)]
            changed = False
            for row in events:
                event = row['event']
                receipt, _ = result_policy(event, activity or {}, owners, parents or {}, relations or {}, now, settle, maximum)
                if receipt:
                    audit = receipt_audit(event, activity or {}, parents or {}, receipt)
                    groups.event_receipt(GroupActor(manage=True), event['event_id'], receipt)
                    if audit is not None and receipt_audits is not None:
                        receipt_audits.append(audit)
                    event['receipt'] = True
                    changed = True
            if changed:
                pending_count, last_event = groups.event_summary(GroupActor(manage=True), None, entry['item_ref'], cursor)
            events = [row for row in events if not row['event']['receipt']]
            reason = None
            try:
                if ancestry(entry['item_ref'], bounded_reader):
                    reason = 'paused'
            except (ValueError, KeyError, TypeError) as error:
                reason = 'undeliverable: ' + str(error)
            reason = (blocked_items or {}).get(entry['item_ref'], reason) or wake_delay(events, activity or {}, owners, now, settle, parents=parents, relations=relations, maximum=maximum)
            key = registry.reserve_events(entry['id'], group, events, now, reason, pending_count=pending_count, last_event=last_event)
            if key:
                reserved.append(key)
        except Exception as error:
            errors.append({'component': 'events', 'entry': entry['id'], 'error': str(error)})
    return reserved
