#!/usr/bin/env python3
"""Read local native session metadata. Never writes or contacts a provider."""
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

def collect(sessions):
    home = Path.home()
    root = Path(os.environ.get('CLAUDE_SESSION_ROOT', home / '.claude/projects'))
    pidroot = Path(os.environ.get('CLAUDE_SESSION_METADATA_ROOT', home / '.claude/sessions'))
    desktop = Path(os.environ.get('CLAUDE_DESKTOP_SESSION_ROOT', home / '.config/Claude/claude-code-sessions'))
    db = Path(os.environ.get('CODEX_STATE_DB', home / '.codex/state_5.sqlite'))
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
    connection = sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True) if db.exists() else None
    try:
        for session in sessions:
            agent, uuid = session.split(':', 1)
            if agent == 'codex':
                if connection is None:
                    result[session] = dict(status='missing', reason='native-store-unavailable')
                    continue
                row = connection.execute('SELECT archived FROM threads WHERE id = ?', (uuid,)).fetchone()
                result[session] = dict(status='dead', reason='thread-not-found') if row is None else dict(status='archived' if row[0] else 'ok', link=session, source='codex-threads')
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
    finally:
        if connection:
            connection.close()
    return result

UUID = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$', re.I)


def resolve_selector(agent, selector):
    from urllib.parse import urlsplit
    if selector.startswith('https://'):
        url = urlsplit(selector)
        if url.netloc != 'claude.ai' or url.query or url.fragment or not url.path.startswith('/code/'):
            return dict(error_code='session_selector_unsupported')
        selector = url.path[6:]
    local = selector[6:] if selector.startswith('local_') else None
    native = selector if UUID.fullmatch(selector) else local if local and UUID.fullmatch(local) else None
    remote = bridge(selector)
    if not native and not remote:
        return dict(error_code='session_selector_unsupported')
    if UUID.fullmatch(selector):
        return dict(candidates=[selector.lower()])
    home = Path.home()
    root = Path(os.environ.get('CLAUDE_SESSION_ROOT', home / '.claude/projects'))
    pidroot = Path(os.environ.get('CLAUDE_SESSION_METADATA_ROOT', home / '.claude/sessions'))
    desktop = Path(os.environ.get('CLAUDE_DESKTOP_SESSION_ROOT', home / '.config/Claude/claude-code-sessions'))
    graphroot = Path(os.environ.get('MESH_GRAPH_STATE', os.environ.get('AGENT_MESH_GRAPH_DIR', Path(os.environ.get('XDG_STATE_HOME', home / '.local/state')) / 'agent-mesh/graph')))
    candidates = set()
    successors = {}
    def add(value):
        if isinstance(value, str) and UUID.fullmatch(value):
            candidates.add(value.lower())
    if native:
        add(native)
    if agent != 'claude':
        return dict(candidates=sorted(candidates))
    for path in files(pidroot, '*.json'):
        try:
            value = read_json(path)
            if remote and bridge(value.get('bridgeSessionId')) == remote:
                add(value.get('sessionId'))
        except (OSError, ValueError):
            continue
    for path in files(desktop, '*/*/local_*.json'):
        try:
            value = read_json(path)
            aliases = value.get('bridgeSessionIds', []) + [value.get('remoteControlSpawn', {}).get('ccrSessionId')]
            if path.stem == selector or remote and remote in [bridge(v) for v in aliases]:
                add(value.get('cliSessionId'))
        except (OSError, ValueError, TypeError):
            continue
    if (graphroot / 'graph.json').exists():
        graph = read_json(graphroot / 'graph.json')
        for node in graph.get('nodes', []):
            successor = node.get('supersededBy', '')
            if node.get('agent') == agent and isinstance(successor, str) and successor.startswith(agent + ':') and UUID.fullmatch(successor.split(':', 1)[1]):
                successors.setdefault(node.get('runtimeUuid'), set()).add(successor.split(':', 1)[1])
        for node in graph.get('nodes', []):
            if node.get('agent') != agent:
                continue
            link = node.get('sessionLink') or {}
            if remote and link.get('link') == 'https://claude.ai/code/' + remote:
                add(node.get('runtimeUuid'))
    # Metadata/catalogue hits need no transcript I/O. Fallback reads at most
    # 32 KiB at each end of a file and 1 MiB across all files per lookup.
    if remote and not candidates:
        remaining = 1024 * 1024
        window = 32 * 1024
        exhausted = False
        def modified(path):
            try:
                return (path.stat().st_mtime_ns, str(path))
            except OSError:
                return (-1, str(path))
        for path in sorted(files(root, '*/*.jsonl'), key=modified, reverse=True):
            if not UUID.fullmatch(path.stem):
                continue
            if remaining == 0:
                exhausted = True
                break
            try:
                with path.open('rb') as stream:
                    size = path.stat().st_size
                    head = stream.read(min(window, remaining))
                    remaining -= len(head)
                    offset = max(len(head), size - window)
                    stream.seek(offset)
                    tail = stream.read(min(window, remaining))
                    remaining -= len(tail)
                # Ignore truncated JSON records at either window boundary.
                if len(head) < size and not head.endswith(b'\n'):
                    head = head.rsplit(b'\n', 1)[0] if b'\n' in head else b''
                if offset > len(head):
                    tail = tail.split(b'\n', 1)[1] if b'\n' in tail else b''
                for line in (head + b'\n' + tail).splitlines():
                    if b'bridgeSessionId' not in line:
                        continue
                    try:
                        value = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if value.get('type') == 'bridge-session' and bridge(value.get('bridgeSessionId')) == remote:
                        if value.get('sessionId') == path.stem:
                            add(path.stem)
            except OSError:
                continue
        if exhausted and not candidates:
            return dict(candidates=[], incomplete=True)
    if remote:
        resolved = set()
        for candidate in candidates:
            seen = set()
            while candidate in successors:
                if candidate in seen or len(successors[candidate]) != 1:
                    return dict(error_code='session_selector_unknown')
                seen.add(candidate)
                candidate = next(iter(successors[candidate]))
            resolved.add(candidate)
        candidates = resolved
    return dict(candidates=sorted(candidates))


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == '--resolve':
        print(json.dumps(resolve_selector(sys.argv[2], sys.argv[3])))
    else:
        print(json.dumps(collect(json.load(sys.stdin))))
