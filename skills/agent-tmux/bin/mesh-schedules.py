#!/usr/bin/env python3
"""Trusted local schedule administration. Run reserves work; it never sends."""
import argparse
import json
import sqlite3
import sys

sys.dont_write_bytecode = True
from mesh_schedule_store import ScheduleStore


def main():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--state', help='Private Mesh schedule state directory')
    common.add_argument('--json', action='store_true')
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest='command', required=True)
    commands.add_parser('list', parents=[common])
    commands.add_parser('losses', parents=[common], help='List losses, interrupted sends and unconfirmed deliveries')
    for name in ('show', 'pause', 'resume', 'remove', 'run'):
        sub = commands.add_parser(name, parents=[common])
        sub.add_argument('id')
        if name == 'show':
            sub.add_argument('--limit', type=int, default=50, help='Recent run history, 1..1000 (default 50)')
        if name == 'run':
            sub.add_argument('--request-id', required=True, help='Stable idempotency key for this manual request')
    ack = commands.add_parser('ack', parents=[common], help='Operator review of a loss or a dispatch interrupted for at least 10 minutes')
    ack.add_argument('run_key')
    ack.add_argument('--by', required=True)
    ack.add_argument('--reason', required=True)
    confirm = commands.add_parser('confirm', parents=[common])
    confirm.add_argument('run_key')
    confirm.add_argument('--session', required=True)
    confirm.add_argument('--evidence', required=True)
    add = commands.add_parser('add', parents=[common])
    add.add_argument('--file', required=True, help='JSON definition file, or - for stdin')
    args = cli.parse_args()
    store = ScheduleStore(args.state)
    if args.command == 'list':
        result = store.projection()
    elif args.command == 'losses':
        result = store.losses()
    elif args.command == 'show':
        result = store.show(args.id, args.limit)
    elif args.command == 'add':
        if args.file == '-':
            raw = sys.stdin.read(65537)
        else:
            with open(args.file) as stream:
                raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError('definition too large')
        from mesh_group_store import GroupStore
        from pathlib import Path
        import os
        groups = GroupStore(os.environ.get('MESH_GROUPS_STATE') or Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local/state')) / 'agent-mesh/groups')
        result = store.add(json.loads(raw), groups=groups)
    elif args.command == 'ack':
        result = store.acknowledge(args.run_key, args.by, args.reason)
    elif args.command == 'confirm':
        result = store.confirm(args.run_key, args.session, args.evidence)
    elif args.command == 'run':
        result = {'run_key': store.run(args.id, args.request_id)}
    else:
        result = store.change(args.id, args.command)
    # Stable machine-readable projection is also suitable for local Plexus readers.
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, sqlite3.Error) as error:
        print('agent-mesh schedule: ' + str(error), file=sys.stderr)
        sys.exit(2)
