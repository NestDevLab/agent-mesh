#!/usr/bin/env python3
"""Trusted local follow administration; --session is a caller identity, not authentication."""
import argparse
import json
from pathlib import Path
import subprocess
import sqlite3
import sys
from mesh_follows import change_follow, registrations
from mesh_schedule_store import ScheduleStore


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('action', choices=['add', 'list', 'remove'])
    cli.add_argument('--session', required=True)
    cli.add_argument('--item')
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument('--target')
    mode.add_argument('--children', action='store_true')
    cli.add_argument('--id')
    cli.add_argument('--state')
    cli.add_argument('--json', action='store_true')
    args = cli.parse_args()
    catalog = json.loads(subprocess.check_output(['node', str(Path(__file__).with_name('mesh-graph.mjs')), 'catalog', 'list'], timeout=2))
    store = ScheduleStore(args.state)
    if args.action == 'list':
        import time
        result = [r for r in registrations(store, catalog, time.time()) if r['owner'] == args.session and (not args.item or r['item_ref'] == args.item)]
    else:
        if args.action == 'remove' and not args.id:
            raise ValueError('remove requires --id')
        result = change_follow(store, catalog, args.session, args.item, target=args.target, children=args.children,
                               remove=args.id if args.action == 'remove' else None)
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        print('agent-mesh follow: ' + str(error), file=sys.stderr)
        sys.exit(2)
