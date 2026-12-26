"""Check suite isolation while live sessions append to the default graph."""
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import sys

WINDOW = 64 * 1024
MAX_RECORD = 8 * 1024 * 1024
FIXTURE = re.compile(
    r'^(?:iso-(?:live|transient)-|mesh-(?:smoke|bash-smoke|idle-expiry-test)-|'
    r'launch-options-|mesh-codex-main$)'
)


def fingerprint(stream, size):
    # Sample the original head and tail at fixed byte offsets. In-place edits
    # in an unsampled middle or a truncate-and-restore can escape detection.
    digest = hashlib.sha256()
    for offset in sorted({0, max(0, size - WINDOW)}):
        length = min(size - offset, WINDOW)
        stream.seek(offset)
        sample = stream.read(length)
        if len(sample) != length:
            raise ValueError('default graph event stream truncated while sampling')
        digest.update(sample)
    return digest.hexdigest()


def capture(stream):
    stat = os.fstat(stream.fileno())
    return dict(device=stat.st_dev, inode=stat.st_ino, size=stat.st_size,
                digest=fingerprint(stream, stat.st_size))


def record_start(stream, offset):
    # Reassemble a record split at capture, even inside a UTF-8 character.
    stream.seek(offset - 1)
    if b'\n' in stream.read(2):  # Already aligned, or just adding a terminator.
        return offset
    start = max(0, offset - MAX_RECORD)
    stream.seek(start)
    tail = stream.read(offset - start)
    boundary = tail.rfind(b'\n') + 1
    if not boundary and start:
        raise ValueError('default graph record exceeds size limit')
    return start + boundary


def verify(stream, before):
    stat = os.fstat(stream.fileno())
    start = 0
    if before is not None:
        start = before['size']
        if (stat.st_dev, stat.st_ino) != (before['device'], before['inode']):
            raise ValueError('default graph event stream was replaced')
        if stat.st_size < start or fingerprint(stream, start) != before['digest']:
            raise ValueError('default graph event stream was truncated or rewritten')

    # Freeze EOF so a busy writer cannot keep the check running indefinitely.
    end = stat.st_size
    if start == end:
        return
    if start:
        start = record_start(stream, start)
    stream.seek(start)
    while stream.tell() < end:
        line = stream.readline(min(MAX_RECORD + 1, end - stream.tell()))
        if not line:
            raise ValueError('default graph event stream truncated while reading')
        if len(line) > MAX_RECORD:
            raise ValueError('default graph record exceeds size limit')
        if not line.strip():
            continue
        try:
            event = json.loads(line.decode('utf-8'))
        except ValueError:
            if not line.endswith(b'\n') and stream.tell() == end:
                return  # A live writer may still be finishing the last record.
            raise
        node = event.get('node')
        target = node.get('tmuxTarget') if isinstance(node, dict) else None
        if isinstance(target, str) and FIXTURE.match(target):
            raise ValueError(f'suite fixture reached default graph: {target}')


def main(mode, path, checkpoint):
    try:
        source = path.open('rb')
    except FileNotFoundError:
        source = nullcontext(None)
    with source as stream:
        if mode == 'capture':
            checkpoint.write_text(json.dumps(capture(stream) if stream else None))
        elif mode == 'verify':
            before = json.loads(checkpoint.read_text())
            if stream:
                verify(stream, before)
            elif before is not None:
                raise ValueError('default graph event stream disappeared')
        else:
            raise ValueError('expected capture or verify')


if __name__ == '__main__':
    try:
        main(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]))
    except (OSError, ValueError) as error:
        sys.exit(f'FAIL: {error}')
