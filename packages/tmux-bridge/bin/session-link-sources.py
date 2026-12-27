#!/usr/bin/env python3
"""Read local native session metadata. Never writes or contacts a provider."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

BRIDGE = re.compile(r'^(?:cse|session)_[A-Za-z0-9]{1,128}$')

def bridge(value):
    return 'session_' + value.split('_', 1)[1] if isinstance(value, str) and BRIDGE.fullmatch(value) else None

def files(root, pattern):
    return sorted(root.glob(pattern)) if root.exists() else []

def read_json(path):
    return json.loads(path.read_text())

def codex_stores(home):
    if 'CODEX_STATE_DB' in os.environ:
        return [Path(os.environ['CODEX_STATE_DB'])]
    if 'CODEX_STATE_DBS' in os.environ:
        paths = [path for path in os.environ['CODEX_STATE_DBS'].split(os.pathsep) if path]
    else:
        config = home / '.config/agent-mesh/links.json'
        settings = read_json(config) if config.exists() else {}
        if not isinstance(settings, dict):
            raise ValueError(f'{config} must contain a JSON object')
        paths = settings.get('codex_state_dbs', [])
    stores = [home / '.codex/state_5.sqlite']
    if not isinstance(paths, list):
        raise ValueError('codex_state_dbs must be a list of absolute paths')
    for path in paths:
        if not isinstance(path, str) or not path.startswith(('/', '~/')) or '\x00' in path:
            raise ValueError('codex_state_dbs requires absolute paths or ~/ paths')
        stores.append(Path(path).expanduser())
    return list(dict.fromkeys(stores))

def codex_thread(stores, session, uuid):
    unavailable = archived = False
    for index, connection in enumerate(stores):
        if connection is None:
            unavailable = True
            continue
        try:
            row = connection.execute('SELECT archived FROM threads WHERE id = ?', (uuid,)).fetchone()
        except sqlite3.Error:
            stores[index] = None
            unavailable = True
            continue
        if row is not None:
            if not row[0]:
                return dict(status='ok', link=session, source='codex-threads')
            archived = True
    if archived:
        return dict(status='archived', link=session, source='codex-threads')
    if unavailable:
        return dict(status='missing', reason='native-store-unavailable')
    return dict(status='dead', reason='thread-not-found')

def collect(sessions):
    home = Path.home()
    root = Path(os.environ.get('CLAUDE_SESSION_ROOT', home / '.claude/projects'))
    pidroot = Path(os.environ.get('CLAUDE_SESSION_METADATA_ROOT', home / '.claude/sessions'))
    desktop = Path(os.environ.get('CLAUDE_DESKTOP_SESSION_ROOT', home / '.config/Claude/claude-code-sessions'))
    desktop_rows = []
    for path in files(desktop, '*/*/local_*.json'):
        value = read_json(path)
        desktop_rows.append((path.stat().st_mtime_ns, str(path), value))
    desktop_rows.sort(reverse=True, key=lambda row: (row[0], row[1]))
    pidrows = []
    for path in files(pidroot, '*.json'):
        value = read_json(path)
        try:
            os.kill(int(value.get('pid', path.stem)), 0)
        except (ValueError, ProcessLookupError):
            continue
        pidrows.append((path.stat().st_mtime_ns, str(path), value))
    pidrows.sort(reverse=True, key=lambda row: (row[0], row[1]))
    result = {}
    with ExitStack() as stack:
        stores = []
        if any(session.startswith('codex:') for session in sessions):
            for db in codex_stores(home):
                try:
                    connection = sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)
                except (OSError, RuntimeError, sqlite3.Error):
                    stores.append(None)
                else:
                    stack.callback(connection.close)
                    stores.append(connection)
        for session in sessions:
            agent, uuid = session.split(':', 1)
            if agent == 'codex':
                result[session] = codex_thread(stores, session, uuid)
                continue
            is_cloud = agent == 'claude-cloud'
            cloud_id = bridge(uuid.split(':', 1)[1]) if is_cloud else None
            matching = [row for _, _, row in desktop_rows if (row.get('cliSessionId') == uuid if not is_cloud else cloud_id in [bridge(v) for v in row.get('bridgeSessionIds', [])] or cloud_id == bridge(row.get('remoteControlSpawn', {}).get('ccrSessionId')))]
            if is_cloud and not matching:
                result[session] = dict(status='ok', link='https://claude.ai/code/' + cloud_id,
                                       source='cloud-identity', reason='remote-reachability-unverified')
                continue
            chosen = None
            found_transcript = False
            if not is_cloud:
                candidates = sorted(files(root, f'*/{uuid}.jsonl'), key=lambda p: (p.stat().st_mtime_ns, str(p)))
                hits = []
                for path in candidates:
                    found_transcript = True
                    for index, line in enumerate(path.read_text().splitlines()):
                        try:
                            record = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        value = bridge(record.get('bridgeSessionId'))
                        if value:
                            hits.append((str(record.get('timestamp') or ''), path.stat().st_mtime_ns, str(path), index, value))
                if hits:
                    chosen = (max(hits)[-1], 'claude-transcript')
                if chosen is None:
                    chosen = next(((bridge(v.get('bridgeSessionId')), 'claude-pidfile') for _, _, v in pidrows if v.get('sessionId') == uuid and bridge(v.get('bridgeSessionId'))), None)
            if chosen is None and matching:
                row = matching[0]
                ids = row.get('bridgeSessionIds', [])
                value = next((bridge(v) for v in reversed(ids) if bridge(v)), None) or bridge(row.get('remoteControlSpawn', {}).get('ccrSessionId'))
                if value:
                    chosen = (value, 'claude-desktop')
            if matching and matching[0].get('isArchived') is True:
                result[session] = dict(status='archived', link='https://claude.ai/code/' + chosen[0] if chosen else None, source='claude-desktop', reason='native-archived')
            elif chosen:
                result[session] = dict(status='ok', link='https://claude.ai/code/' + chosen[0], source=chosen[1], reason='local-link-evidence; remote-reachability-unverified')
            else:
                result[session] = dict(status='missing', reason='bridge-identity-unavailable' if found_transcript or matching else 'native-evidence-unavailable')
    return result

if __name__ == '__main__':
    print(json.dumps(collect(json.load(sys.stdin))))
