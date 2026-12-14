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


def resolve_selector(agent, selector, complete=False):
    import time
    from urllib.parse import urlsplit
    previous = json.load(sys.stdin) if complete and os.environ.get('MESH_SESSION_CHECKPOINT') == '1' else {}
    if not isinstance(previous, dict):
        previous = {}
    checkpoint = {}
    deadline = time.monotonic() + (60 if complete else 4)
    def changed(path):
        info = path.stat()
        signature = [str(value) for value in (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)]
        checkpoint[str(path)] = signature
        return previous.get(str(path)) != signature
    metadata_left = 8 * 1024 * 1024
    class Limit(Exception):
        pass
    def check():
        if time.monotonic() >= deadline:
            raise Limit()
    def paths(root, pattern):
        count = 0
        for path in root.glob(pattern):
            check()
            count += 1
            if count > 20000:
                raise Limit()
            yield path
    def document(path, cap, metadata=False):
        nonlocal metadata_left
        check()
        if not path.exists():
            return {}
        size = path.stat().st_size
        if complete and not changed(path):
            return {}
        if metadata:
            metadata_left -= size
            if metadata_left < 0:
                raise Limit()
        if size > cap:
            raise Limit()
        with path.open('rb') as stream:
            data = stream.read(cap + 1)
        if len(data) > cap:
            raise Limit()
        try:
            value = json.loads(data)
            return value if isinstance(value, dict) else {}
        except (ValueError, UnicodeError):
            return {}
    def lookup():
        nonlocal selector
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
        candidates, successors = set(), {}
        def add(value):
            if isinstance(value, str) and UUID.fullmatch(value):
                candidates.add(value.lower())
                if len(candidates) > 32:
                    raise Limit()
        if native:
            add(native)
        if agent != 'claude':
            return dict(candidates=sorted(candidates))
        for path in paths(pidroot, '*.json'):
            value = document(path, 256 * 1024, True)
            if remote and bridge(value.get('bridgeSessionId')) == remote:
                add(value.get('sessionId'))
        for path in paths(desktop, '*/*/local_*.json'):
            value = document(path, 256 * 1024, True)
            aliases = value.get('bridgeSessionIds', [])
            aliases = aliases if isinstance(aliases, list) else []
            spawn = value.get('remoteControlSpawn')
            spawn = spawn if isinstance(spawn, dict) else {}
            if path.stem == selector or remote and remote in [bridge(v) for v in aliases + [spawn.get('ccrSessionId')]]:
                add(value.get('cliSessionId'))
        graph_path = graphroot / 'graph.json'
        graph = document(graph_path, 32 * 1024 * 1024)
        cached = previous.get('_successors', {})
        if complete and str(graph_path) in checkpoint and checkpoint[str(graph_path)] == previous.get(str(graph_path)) and isinstance(cached, dict):
            successors = {key: set(targets) for key, targets in cached.items() if UUID.fullmatch(key) and isinstance(targets, list) and all(isinstance(value, str) and UUID.fullmatch(value) for value in targets)}
        nodes = graph.get('nodes', [])
        nodes = nodes if isinstance(nodes, list) else []
        for node in nodes:
            check()
            if not isinstance(node, dict) or node.get('agent') != agent:
                continue
            runtime = node.get('runtimeUuid')
            successor = node.get('supersededBy')
            if isinstance(runtime, str) and isinstance(successor, str) and successor.startswith(agent + ':') and UUID.fullmatch(successor.split(':', 1)[1]):
                successors.setdefault(runtime, set()).add(successor.split(':', 1)[1])
            link = node.get('sessionLink')
            if remote and isinstance(link, dict) and link.get('link') == 'https://claude.ai/code/' + remote:
                add(runtime)
        if complete:
            checkpoint['_successors'] = {key: sorted(targets) for key, targets in successors.items() if UUID.fullmatch(key)}
        incomplete = False
        if remote and not candidates:
            remaining = 1024 * 1024
            transcripts = []
            for path in paths(root, '*/*.jsonl'):
                if UUID.fullmatch(path.stem) and (not complete or changed(path)):
                    transcripts.append((path.stat().st_mtime_ns, str(path), path))
            for _, _, path in sorted(transcripts, reverse=True):
                check()
                if not complete and remaining == 0:
                    incomplete = True
                    break
                with path.open('rb') as stream:
                    if complete:
                        def lines():
                            while True:
                                check()
                                line = stream.readline(1024 * 1024 + 1)
                                if not line:
                                    break
                                if len(line) > 1024 * 1024:
                                    # Scan oversized non-bridge records without retaining them.
                                    while True:
                                        check()
                                        if b'bridgeSessionId' in line:
                                            raise Limit()
                                        if line.endswith(b'\n'):
                                            break
                                        overlap = line[-32:]
                                        chunk = stream.readline(1024 * 1024)
                                        if not chunk:
                                            break
                                        line = overlap + chunk
                                    continue
                                yield line
                        records = lines()
                    else:
                        size = path.stat().st_size
                        head = stream.read(min(32 * 1024, remaining))
                        remaining -= len(head)
                        offset = max(len(head), size - 32 * 1024)
                        stream.seek(offset)
                        tail = stream.read(min(32 * 1024, remaining))
                        remaining -= len(tail)
                        if len(head) < size and not head.endswith(b'\n'):
                            head = head.rsplit(b'\n', 1)[0] if b'\n' in head else b''
                        if offset > len(head):
                            tail = tail.split(b'\n', 1)[1] if b'\n' in tail else b''
                        records = (head + b'\n' + tail).splitlines()
                    for line in records:
                        check()
                        if b'bridgeSessionId' not in line:
                            continue
                        try:
                            value = json.loads(line)
                        except (ValueError, UnicodeError):
                            continue
                        if isinstance(value, dict) and value.get('type') == 'bridge-session' and bridge(value.get('bridgeSessionId')) == remote and value.get('sessionId') == path.stem:
                            add(path.stem)
        if remote:
            resolved = set()
            for candidate in candidates:
                seen = set()
                while candidate in successors:
                    check()
                    if candidate in seen or len(successors[candidate]) != 1:
                        raise Limit()
                    seen.add(candidate)
                    candidate = next(iter(successors[candidate]))
                resolved.add(candidate)
            candidates = resolved
        return dict(candidates=sorted(candidates), **({"incomplete": True} if incomplete else {}))
    try:
        result = lookup()
        if complete and 'error_code' not in result:
            result['checkpoint'] = checkpoint
        return result
    except (Limit, OSError, ValueError, TypeError):
        return dict(error_code='session_selector_unknown', retryable=True)


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] in ('--resolve', '--resolve-complete'):
        print(json.dumps(resolve_selector(sys.argv[2], sys.argv[3], sys.argv[1] == '--resolve-complete')))
    else:
        print(json.dumps(collect(json.load(sys.stdin))))
