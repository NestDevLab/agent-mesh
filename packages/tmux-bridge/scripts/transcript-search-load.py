#!/usr/bin/env python3
"""Load check for agent-watch transcript search on a synthetic, oversized Codex transcript.

Builds one large transcript (4-byte UTF-8 text, one record above the per-record cap, and the
only match in its last record), runs concurrent searches, and checks each reader's peak RSS
and exit status. Exit 0 means every acceptance check passed.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

SESSION = "01a00000-0000-7000-8000-000000000001"
SMALL = "01a00000-0000-7000-8000-000000000002"
NEEDLE = "late-needle-7f3a"


def record(kind: str, text: str, ts: str) -> bytes:
    payload = {"type": kind, "message": text}
    return json.dumps({"type": "event_msg", "timestamp": ts, "payload": payload}, ensure_ascii=False).encode() + b"\n"


def tool_output(size: int, ts: str) -> bytes:
    body = ("tool output \U0001F600 " * (size // 20 + 1))[:size]
    payload = {"type": "function_call_output", "call_id": "c", "output": body}
    return json.dumps({"type": "response_item", "timestamp": ts, "payload": payload}, ensure_ascii=False).encode() + b"\n"


def build(root: Path, size_mb: int, huge_mb: int) -> Path:
    day = root / "2026" / "01" / "01"
    day.mkdir(parents=True, exist_ok=True)
    path = day / f"rollout-2026-01-01T00-00-00-{SESSION}.jsonl"
    target = size_mb * 1024 * 1024
    meta = {"type": "session_meta", "timestamp": "2026-01-01T00:00:00Z", "payload": {"cwd": "/workspace/load"}}
    with path.open("wb") as handle:
        handle.write(json.dumps(meta).encode() + b"\n")
        turn = 0
        while handle.tell() < target:
            ts = f"2026-01-01T00:{turn // 60 % 60:02d}:{turn % 60:02d}Z"
            handle.write(record("user_message", f"question {turn} \U0001F600", ts))
            handle.write(tool_output(1024 * 1024 if turn % 7 else 8 * 1024 * 1024, ts))
            handle.write(record("agent_message", f"answer {turn} \U0001F600", ts))
            if turn == 20 and huge_mb:
                handle.write(record("user_message", "x" * (huge_mb * 1024 * 1024), ts))
            turn += 1
        handle.write(record("agent_message", f"final {NEEDLE} \U0001F600", "2026-01-01T23:59:59Z"))
    small = day / f"rollout-2026-01-01T00-00-01-{SMALL}.jsonl"
    small.write_bytes(json.dumps(meta).encode() + b"\n" + record("user_message", "unrelated", "2026-01-01T00:00:01Z"))
    os.utime(small, (time.time() - 3600, time.time() - 3600))
    return path


def run(args: argparse.Namespace, root: Path) -> list[dict]:
    env = {**os.environ, "CODEX_SESSION_ROOT": str(root)}
    started = time.monotonic()
    children = {}
    for index in range(args.concurrency):
        proc = subprocess.Popen(
            [sys.executable, args.watch, "--agent", "codex", "--search", NEEDLE, "--format", "jsonl", "--scan-limit", "1000"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        children[proc.pid] = (index, proc)
    reports = []
    while children:
        pid, status, usage = os.wait4(-1, 0)
        if pid not in children:
            continue
        index, proc = children.pop(pid)
        stdout, stderr = proc.stdout.read(), proc.stderr.read()
        code = os.waitstatus_to_exitcode(status)
        try:
            parsed = json.loads(stdout) if code == 0 else {}
        except ValueError:
            parsed = {}
        reports.append({
            "reader": index, "exit": code, "seconds": round(time.monotonic() - started, 2),
            "peak_rss_mib": round(usage.ru_maxrss / 1024, 1),
            "results": len(parsed.get("results", [])),
            "late_match": any(NEEDLE in m["text"] for r in parsed.get("results", []) for m in r["matches"]),
            "skipped_oversized_records": parsed.get("incomplete", {}).get("skipped_oversized_records", 0),
            "stderr": stderr.decode(errors="replace").strip()[-200:],
        })
    return sorted(reports, key=lambda item: item["reader"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", type=Path, required=True, help="scratch directory for the synthetic transcript")
    parser.add_argument("--size-mb", type=int, default=1200)
    parser.add_argument("--huge-line-mb", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--max-rss-mib", type=float, default=512)
    parser.add_argument("--max-seconds", type=float, default=120)
    parser.add_argument("--expect-oversized", type=int, default=1)
    parser.add_argument("--build-only", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--watch", default=str(Path(__file__).resolve().parents[1] / "bin" / "agent-watch.py"))
    args = parser.parse_args()
    root = args.dir / "sessions"
    transcript = root / "2026" / "01" / "01" / f"rollout-2026-01-01T00-00-00-{SESSION}.jsonl"
    if args.build_only:
        build(root, args.size_mb, args.huge_line_mb)
        return 0
    if not transcript.exists():
        # build in a child, forked readers would count the builder's heap in ru_maxrss
        subprocess.run([sys.executable, __file__, "--build-only", "--dir", str(args.dir),
                        "--size-mb", str(args.size_mb), "--huge-line-mb", str(args.huge_line_mb)], check=True)
    reports = run(args, root)
    checks = {
        "all_exit_zero": all(r["exit"] == 0 for r in reports),
        "late_match_found": all(r["late_match"] for r in reports),
        "oversized_reported": all(r["skipped_oversized_records"] == args.expect_oversized for r in reports),
        "peak_rss_within_budget": all(r["peak_rss_mib"] <= args.max_rss_mib for r in reports),
        "wall_time_within_budget": all(r["seconds"] <= args.max_seconds for r in reports),
    }
    print(json.dumps({"transcript_bytes": transcript.stat().st_size, "readers": reports, "checks": checks}, indent=2))
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
