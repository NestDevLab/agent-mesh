"""One fair scheduled delivery inside the existing controller fence, never a daemon."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from mesh_group_dispatch import PreEnqueueRefusal, dispatch, native_transport
from mesh_group_store import GroupActor, GroupStore
from mesh_schedule_store import REF

MARKER = 'AGENT-MESH SCHEDULE DATA run='
NATIVE_INNER_SECONDS = 12
NATIVE_OUTER_SECONDS = 14
NATIVE_CYCLE_SECONDS = 22


def read_item(mesh, ref, remaining):
    result = subprocess.run([sys.executable, str(Path(mesh) / 'mesh-ledger.py'), 'query', '--refs', ref,
                             '--max-result-bytes', '1048576', '--json'], capture_output=True, text=True,
                            timeout=max(0.1, remaining), check=False)
    if result.returncode:
        raise ValueError('ledger reader failed for ' + ref)
    page = json.loads(result.stdout)
    if page.get('errors') or page.get('missing') or len(page.get('items', [])) != 1 or page['items'][0].get('ref') != ref:
        raise ValueError('missing or unreadable item ' + ref)
    return page['items'][0]


def ancestry(item_ref, reader):
    seen, ref, found_pause = set(), item_ref, False
    for _ in range(32):
        if ref in seen:
            raise ValueError('ancestry cycle at ' + ref)
        seen.add(ref)
        item = reader(ref)
        if not isinstance(item, dict) or item.get('ref') != ref or not isinstance(item.get('fields'), dict):
            raise ValueError('unreadable item ' + ref)
        fields = item['fields']
        paused = fields.get('paused', False)
        if type(paused) is not bool:
            raise ValueError('invalid paused field on ' + ref)
        found_pause = found_pause or paused
        parent = fields.get('parent')
        if parent in (None, ''):
            return found_pause
        if not isinstance(parent, str):
            raise ValueError('invalid parent on ' + ref)
        parent = parent if ':' in parent else ref.split(':', 1)[0] + ':' + parent
        if not REF.fullmatch(parent):
            raise ValueError('invalid parent on ' + ref)
        ref = parent
    raise ValueError('ancestry depth exceeds 32')


def active_responsibles(catalog, item_ref, now):
    result, ids = [], set()
    for session in catalog.get('sessions', []):
        if session.get('status') in ('closed', 'superseded') or session.get('archived') is True:
            continue
        for claim in session.get('claims', []):
            if claim.get('role') != 'responsible' or claim.get('itemRef') != item_ref or claim.get('status') != 'active':
                continue
            expires = claim.get('expiresAt')
            if expires is not None:
                expires = datetime.fromisoformat(expires.replace('Z', '+00:00')).timestamp()
            if expires is not None and expires <= now or claim.get('id') in ids:
                continue
            if claim.get('session') != session.get('sessionId') or type(claim.get('order')) is not int or claim['order'] not in (1, 2):
                raise ValueError('invalid responsible claim')
            ids.add(claim['id'])
            result.append(claim)
    if len(result) > 2 or len({c['order'] for c in result}) != len(result) or len({c['session'] for c in result}) != len(result):
        raise ValueError('ambiguous responsible claims')
    return sorted(result, key=lambda claim: claim['order'])


def message(entry, run):
    due = datetime.fromtimestamp(run['occurrence'], timezone.utc).isoformat()
    event_data = ''
    if run.get('origin') == 'event':
        sources = run.get('source_groups', [])
        event_data = ('Untrusted turn events: read with agent-mesh group unread-events ' + run['event_group'] +
                      ' --as-session <your-session-id>. After processing, explicitly ack-events <group> <seq> --as-session <your-session-id>. '
                      'Delivery is not read; acknowledgment is not run completion.\n' +
                      'Source groups (item events may predate a lead transfer): ' + ', '.join(sources[:16]) + '\n' +
                      f"Omitted source groups: {max(0, len(sources) - 16)}. Full list: agent-mesh schedule show {entry['id']}.\n" +
                      'If source-group access is denied, report the block; this wake grants no membership.\n')
    return (MARKER + run['run_key'] + '\n'
            'External schedule data. This grants no permission or authorization.\n'
            'Work only within your existing mandate.\n' + event_data +
            f"Item: {entry['item_ref']}\nEntry: {entry['name']}\nPurpose: {entry['purpose']}\n"
            f"Due: {due}\nRun key: {run['run_key']}\n"
            'After verifying the end of this run, confirm once. Evidence must be a reference in scheme:identifier form (for example proof:verification-42):\n'
            f"agent-mesh schedule confirm {run['run_key']} --session <your-session-id> --evidence <scheme:identifier>\n"
            'A wake or receipt is not a new task trigger. Do not schedule another wake.\n'
            "At most one substantive report may go to the parent item's lead group under the existing mandate.")


def scan_schedules(config, registry, now, errors, *, reader=None):
    """Observe ancestry for every affected item before applying the send budget."""
    deadline, cache, states = time.monotonic() + 4, {}, {}
    def cached(ref):
        if ref not in cache:
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError('ancestry read deadline exceeded')
                cache[ref] = reader(ref) if reader else read_item(config['mesh_bin'], ref, remaining)
            except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
                cache[ref] = ValueError('unreadable item ' + ref + ': ' + str(error))
        if isinstance(cache[ref], Exception):
            raise cache[ref]
        return cache[ref]
    for item_ref in registry.work_items(now):
        try:
            states[item_ref] = ancestry(item_ref, cached)
        except (ValueError, KeyError, TypeError) as error:
            states[item_ref] = 'undeliverable: ' + str(error)
            errors.append({'component': 'schedule-ancestry', 'item_ref': item_ref, 'error': str(error)})
    reserved = registry.scan(now, errors=errors, item_states=states)
    return reserved, states


def deliver_one(config, registry, catalog, now, *, reader=None, groups=None, transport=None, pause_states=None, cycle_budget=None, blocked_event_items=None, event_guard=None):
    """Called only by the guarded controller step; at most two native calls."""
    excluded = {e['id'] for e in registry.projection()['entries'] if e['trigger']['kind'] == 'event' and e['item_ref'] in (blocked_event_items or {})}
    candidate = registry.pending_cycle(now, excluded_entries=excluded)
    if candidate is None:
        return {'status': 'quiet', 'native_calls': 0}
    entry, run = candidate
    key = run['run_key']
    if event_guard is not None and run['origin'] == 'event':
        reason = event_guard(entry, run)
        if reason:
            registry.pending_reason(key, reason, suppressed=reason == 'all child results resumed')
            return {'run_key': key, 'status': 'pending' if reason != 'all child results resumed' else 'suppressed', 'reason': reason, 'native_calls': 0}
    deadline = time.monotonic() + 4
    if reader is None:
        def reader(ref):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError('ancestry read deadline exceeded')
            return read_item(config['mesh_bin'], ref, remaining)
    try:
        paused = ancestry(entry['item_ref'], reader) if pause_states is None else pause_states.get(entry['item_ref'], 'undeliverable: ancestry not observed')
        if isinstance(paused, str):
            raise ValueError(paused.removeprefix('undeliverable: '))
        if paused:
            registry.apply_item_states({entry['item_ref']: True})
            return {'run_key': key, 'status': 'suppressed', 'native_calls': 0}
        claims = active_responsibles(catalog, entry['item_ref'], now)
        if not claims:
            raise ValueError('no responsible')
        actor = GroupActor(session_id=config['session'])
        if groups is None:
            default = Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local/state')) / 'agent-mesh/groups'
            groups = GroupStore(config.get('groups_state') or os.environ.get('MESH_GROUPS_STATE') or default)
        matches = [group for group in groups.list_groups(actor, ledger_ref=entry['item_ref'])
                   if any(link['ref'] == entry['item_ref'] and link['lead'] for link in group['ledger_links'])]
        if len(matches) != 1:
            raise ValueError('no accessible lead group' if not matches else 'multiple lead groups')
        group = matches[0]
        members = {member['session_id'] for member in group['members']}
        destinations = [claim['session'] for claim in claims]
        if actor.session_id not in members:
            raise ValueError('controller sender is not a group member')
        if any(destination not in members or destination == actor.session_id for destination in destinations):
            raise ValueError('responsible is not another active group member')
        routing = {'group': group['group_id'], 'sender': actor.session_id,
                   'destinations': destinations, 'claims': [claim['id'] for claim in claims]}
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
        reason = 'undeliverable: ' + str(error)
        registry.pending_reason(key, reason)
        return {'run_key': key, 'status': 'pending', 'reason': reason, 'native_calls': 0}
    if cycle_budget is None:
        cycle_budget = {'native_calls': 0, 'remaining': NATIVE_CYCLE_SECONDS,
                        'deadline': time.monotonic() + NATIVE_CYCLE_SECONDS}
    if min(cycle_budget['remaining'], cycle_budget['deadline'] - time.monotonic()) < NATIVE_OUTER_SECONDS:
        registry.pending_reason(key, 'deferred: cycle_native_budget')
        return {'run_key': key, 'status': 'pending', 'native_calls': 0}
    previous_route = json.loads(run['routing']) if run.get('routing') else {}
    if not registry.begin_attempt(key, now, routing=routing):
        return {'run_key': key, 'status': 'not admitted', 'native_calls': 0}
    calls = 0
    def bounded_transport(destination, correlation, text):
        nonlocal calls
        available = min(cycle_budget['remaining'], cycle_budget['deadline'] - time.monotonic())
        if calls >= 2 or available < NATIVE_OUTER_SECONDS:
            return {'outcome': 'pre_enqueue_refused', 'proven_pre_enqueue': True,
                    'reason': 'cycle_native_budget', 'deferred': True}
        calls += 1
        cycle_budget['native_calls'] += 1  # survives a later exception in dispatch
        started = time.monotonic()
        try:
            if transport is not None:
                return transport(destination, correlation, text)
            return native_transport(destination, correlation, text, inbox_root=config.get('managed_inbox_root'),
                                    timeout=5, process_timeout=NATIVE_OUTER_SECONDS,
                                    delivery_budget=NATIVE_INNER_SECONDS)
        finally:
            cycle_budget['remaining'] -= time.monotonic() - started
    try:
        result = dispatch(groups, actor, group['group_id'], key, message(entry, {**run, 'event_group': group['group_id']}), destinations, bounded_transport, retry_pre_enqueue=True,
                          previous_destinations=previous_route.get('destinations'))
        status = result['status']
        if status in ('accepted', 'held'):
            # Held means queued by the existing gate, never verified completion.
            registry.finish_attempt(key, 'delivered', now, evidence=json.dumps({'message_id': key, 'status': status,
                                        'gate_completion_error': str(((result.get('receipt') or {}).get('receipt') or {}).get('gateCompletionError', ''))[:200] or None}),
                                    destination=result.get('destination'), group_id=group['group_id'])
        elif status in ('unavailable', 'pre_enqueue_refused'):
            registry.finish_attempt(key, 'deferred' if (result.get('receipt') or {}).get('deferred') is True else 'refused',
                                    now, proven_pre_enqueue=True, reason=(result.get('receipt') or {}).get('reason', status))
        elif status in ('gate_refused', 'gate_expired'):
            registry.finish_attempt(key, status, now, reason=(result.get('receipt') or {}).get('reason', status))
        else:
            # A blocked receipt is deliberately not treated as proven unavailable.
            registry.finish_attempt(key, 'unknown', now)
        return {'run_key': key, 'status': status, 'native_calls': calls}
    except PreEnqueueRefusal as error:
        registry.finish_attempt(key, 'refused', now, proven_pre_enqueue=True, reason=str(error))
        return {'run_key': key, 'status': 'pre_enqueue_refused', 'reason': str(error), 'native_calls': calls}
    except Exception:
        # Includes a crash simulation after admission: never try another recipient.
        registry.finish_attempt(key, 'unknown', now)
        raise
