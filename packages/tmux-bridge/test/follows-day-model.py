"""Frozen observed inputs, counterfactual registrations. Never sends or infers collection."""
import collections
from mesh_event_dispatch import attribution
from mesh_follows import child_resumed, wake_delay


def replay(data, *, phase=0, grace=3600):
    roots = set(data['parents'])
    parents = {child: set(ps) for child, ps in data['relations'].items()}
    items = {root: 'work:item-' + str(i) for i, root in enumerate(sorted(roots))}
    follows = [{'owner': root, 'target': None, 'children': 1, 'item_ref': items[root], 'started': 0, 'active': True} for root in roots]
    catalog = {'sessions': [{'sessionId': root, 'claims': [{'role': 'responsible', 'status': 'active', 'session': root, 'itemRef': items[root]}]} for root in roots]}
    activity, pending, windows, available = {}, collections.defaultdict(list), collections.defaultdict(list), {}
    timeline = [(e['at'], 'activity', e) for e in data['activity']] + [(f['at'], 'fact', f) for f in data['facts']]
    timeline.sort(key=lambda row: (row[0], row[1]))
    idx, wakes, receipts, outcomes = 0, [], [], {}
    for now in range(phase, int(data['window_seconds']) + 1, 60):
        while idx < len(timeline) and timeline[idx][0] <= now:
            _, kind, row = timeline[idx];idx += 1
            ref = row['session']
            if kind == 'activity':
                state = activity.setdefault(ref, {})
                state['active'] = row['kind'] == 'start'
                if state['active']:
                    state['last_started'] = row['at']
            else:
                item, reason = attribution(ref, catalog, {}, set(items.values()), parents, follows, row['at'])
                if ref in roots and item == items[ref]:
                    receipts.append({**row, 'reason': 'responsible-result'})
                    outcomes[row['event_id']] = 'receipt:responsible-result'
                elif item not in items.values():
                    outcomes[row['event_id']] = reason
                else:
                    owner = next(root for root in roots if items[root] == item)
                    event = {'source_session': ref, 'time': row['at'], 'observed_at': now}
                    pending[owner].append({'event': event, 'fact': row})
                    outcomes[row['event_id']] = 'pending'
        for owner, rows in pending.items():
            kept = []
            for row in rows:
                if child_resumed(row['event'], activity):
                    receipts.append({**row['fact'], 'reason': 'child-resumed'})
                    outcomes[row['fact']['event_id']] = 'receipt:child-resumed'
                else:
                    kept.append(row)
            pending[owner] = kept
            if not kept:
                continue
            delay = wake_delay(kept, activity, [owner], now, 300)
            windows[owner] = [at for at in windows[owner] if at > now - 3600]
            delay = delay or ('open-run' if available.get(owner, 0) > now else 'rate-window' if len(windows[owner]) >= 5 else None)
            if delay:
                for row in kept:
                    outcomes[row['fact']['event_id']] = 'pending:' + delay
                continue
            wakes.append({'at': now, 'owner': owner, 'events': [row['fact']['event_id'] for row in kept]})
            for row in kept:
                outcomes[row['fact']['event_id']] = 'wake:' + owner
            pending[owner] = [];windows[owner].append(now);available[owner] = now + grace
    for fact in data['facts']:
        outcomes.setdefault(fact['event_id'], 'pending:next-poll-after-cutoff')
    cases = {}
    for ref, end in data['cohort'].items():
        matching = [f for f in data['facts'] if f['session'] == ref and f['kind'] != 'QUESTION' and abs(f['at'] - end) < .001]
        cases[ref] = [outcomes[f['event_id']] for f in matching] or ['missing-normalized-end']
    by_id = {fact['event_id']: fact for fact in data['facts']}
    starts = collections.defaultdict(list)
    for row in data['activity']:
        if row['kind'] == 'start':
            starts[row['session']].append(row['at'])
    redundant = sum(any(any(by_id[identity]['at'] < at <= wake['at'] for at in starts[by_id[identity]['session']])
                        for identity in wake['events']) for wake in wakes)
    return {'wakes': wakes, 'receipts': receipts, 'outcomes': outcomes, 'cohort': cases,
            'metrics': {'total_wakes': len(wakes), 'known_useless_resumed_wakes': redundant,
                        'collection_unclassified_wakes': len(wakes),
                        'cohort_notified': sum(any(value.startswith('wake:') for value in values) for values in cases.values()),
                        'cohort_receipts': sum(any(value.startswith('receipt:') for value in values) for values in cases.values()),
                        'cohort_reasons': dict(collections.Counter(values[0].split(':')[0] for values in cases.values()))}}
