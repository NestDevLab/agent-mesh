#!/usr/bin/env python3
"""Decide whether a Codex thread may be resumed in tmux, and verify a tmux release."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")
EXIT_ARCHIVED = 3
EXIT_WRITER = 4
EXIT_DESKTOP = 6
EXIT_UNVERIFIED = 7
SCRIPT_DIR = Path(__file__).resolve().parent


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def proc_root() -> Path:
    return Path(os.environ.get("AGENT_WRITER_PROC_ROOT") or "/proc")


def state_db(home: Path) -> Path | None:
    explicit = os.environ.get("CODEX_STATE_DB")
    if explicit:
        return Path(explicit)
    candidates = sorted(home.glob("state_*.sqlite"), key=lambda p: int(re.sub(r"\D", "", p.stem) or 0))
    return candidates[-1] if candidates else None


def thread_row(home: Path, session: str) -> tuple[dict | None, str | None]:
    """Return (row, problem); a missing or changed schema is a problem, never a verdict."""
    path = state_db(home)
    if path is None or not path.is_file():
        return None, "no Codex state database"
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1) as db:
            db.row_factory = sqlite3.Row
            columns = {row["name"] for row in db.execute("PRAGMA table_info(threads)")}
            needed = {"id", "archived", "source", "is_pinned", "thread_section_id"}
            if not needed <= columns:
                return None, "Codex threads schema has no Desktop visibility columns"
            row = db.execute(
                "SELECT id, archived, source, is_pinned, thread_section_id FROM threads WHERE id = ?",
                (session,),
            ).fetchone()
            return (dict(row) if row else None), None
    except sqlite3.Error as error:
        return None, f"Codex state database unreadable ({type(error).__name__})"


def rollout_files(root: Path, session: str, recursive: bool) -> list[Path]:
    if not root.is_dir():
        return []
    pattern = f"*{session}*.jsonl*"
    found = root.rglob(pattern) if recursive else root.glob(pattern)
    return [p for p in found if p.is_file()]


def writers(session: str) -> list[dict]:
    result = subprocess.run(
        ["node", str(SCRIPT_DIR / "session-writer-status.mjs"), "--agent", "codex", "--session", session, "--json", "--require-complete"],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "writer status failed")
    return json.loads(result.stdout)["writers"]


def desktop_sources() -> set[str]:
    return {s for s in os.environ.get("AGENT_DESKTOP_THREAD_SOURCES", "vscode").split(",") if s}


def resume_check(args: argparse.Namespace) -> int:
    session = args.session
    home = codex_home()
    target = args.target or "<target>"
    row, problem = thread_row(home, session)
    live = [p for p in rollout_files(home / "sessions", session, True) if p.name.endswith(".jsonl")]
    archived = bool(row and row["archived"]) or (
        not live and bool(rollout_files(home / "archived_sessions", session, False)))
    if archived:
        print(f"ERROR: Codex session '{session}' is archived. Restore it with `codex unarchive {session}` "
              "and retry. Codex Desktop may load it right after; if writer-status then shows an app-server "
              f"writer, send work with `codex queue --thread {session} --message <text> --resume` instead.", file=sys.stderr)
        return EXIT_ARCHIVED
    try:
        current = writers(session)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"ERROR: cannot inspect writers for Codex thread '{session}': {error}", file=sys.stderr)
        return EXIT_WRITER
    served = [w for w in current if w.get("role") == "app-server"]
    if served:
        pids = ", ".join(str(w["pid"]) for w in served)
        print(f"ERROR: Codex thread '{session}' is loaded by a Codex app-server (pid {pids}), e.g. Codex Desktop. "
              f"Don't resume it in tmux; send work through the app-server: "
              f"`codex queue --thread {session} --message <text> --resume`.", file=sys.stderr)
        return EXIT_WRITER
    if current:
        pids = ", ".join(str(w["pid"]) for w in current)
        print(f"ERROR: Codex thread '{session}' already has a CLI writer (pid {pids}). Reuse that session, "
              "or release its tmux target with `agent-session.sh --agent codex release <target>`.", file=sys.stderr)
        return EXIT_WRITER
    if problem:
        print(f"WARN: {problem}; cannot tell whether '{session}' is visible in Codex Desktop", file=sys.stderr)
        return 0
    visible = bool(row) and (row["source"] in desktop_sources() or bool(row["is_pinned"])
                             or row["thread_section_id"] is not None)
    if not visible:
        return 0
    release = f"agent-session.sh --agent codex release {target} {session}"
    if not args.allow_desktop_thread:
        print(f"ERROR: Codex thread '{session}' is visible in Codex Desktop and idle. A tmux resume keeps it "
              f"attached to the tmux CLI and Desktop can't drive it until that ends. Prefer "
              f"`codex queue --thread {session} --message <text> --resume`. To resume anyway, pass "
              f"--allow-desktop-thread and release it right after use: `{release}`.", file=sys.stderr)
        return EXIT_DESKTOP
    print(f"WARN: resuming Desktop-visible Codex thread '{session}' in tmux; release it right after use: "
          f"`{release}`", file=sys.stderr)
    return 0


def parent_pid(pid: int) -> int | None:
    try:
        for line in (proc_root() / str(pid) / "status").read_text().splitlines():
            if line.startswith("PPid:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def descendants(roots: set[int]) -> set[int]:
    found = set(roots)
    for entry in proc_root().iterdir():
        if not entry.name.isdigit():
            continue
        pid, chain = int(entry.name), []
        while pid and pid not in found and len(chain) < 64:
            chain.append(pid)
            pid = parent_pid(pid) or 0
        if pid in found:
            found.update(chain)
    return found


def held_threads(pids: set[int], home: Path) -> set[str]:
    locks = os.path.realpath(home / "thread-writer-locks")
    threads = set()
    for pid in pids:
        fd_dir = proc_root() / str(pid) / "fd"
        try:
            entries = list(fd_dir.iterdir())
        except OSError:
            continue
        for fd in entries:
            try:
                target = os.path.realpath(os.readlink(fd))
            except OSError:
                continue
            if os.path.dirname(target) == locks and target.endswith(".lock"):
                threads.add(os.path.basename(target)[:-5])
    return threads


def pane_scan(args: argparse.Namespace) -> int:
    pids = descendants(set(args.pane_pid))
    print(json.dumps({"pids": sorted(pids), "threads": sorted(held_threads(pids, codex_home()))}))
    return 0


def thread_created_ms(thread: str) -> int | None:
    """Creation time embedded in a UUIDv7 thread id."""
    digits = thread.replace("-", "")
    if not re.fullmatch(r"[0-9a-f]{12}7[0-9a-f]{19}", digits):
        return None
    return int(digits[:12], 16)


def thread_origin(home: Path, thread: str) -> tuple[str | None, bool]:
    """(cwd, spawned as a subagent); (None, False) while the thread is not persisted."""
    path = state_db(home)
    if path is None or not path.is_file():
        return None, False
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1) as db:
            row = db.execute("SELECT cwd FROM threads WHERE id = ?", (thread,)).fetchone()
            child = db.execute("SELECT 1 FROM thread_spawn_edges WHERE child_thread_id = ?", (thread,)).fetchone()
            return (row[0] if row else None), bool(child)
    except sqlite3.Error:
        return None, False


def pane_title(args: argparse.Namespace, timeout: float = 10) -> str | None:
    """Read the title and check the pane process in the same tmux snapshot."""
    pane = subprocess.run(["tmux", "-L", args.socket, "display-message", "-p", "-t", args.target,
                           "#{pane_pid} #{pane_title}"], capture_output=True, text=True, timeout=timeout)
    pid, _, title = pane.stdout.strip().partition(" ")
    return title if not pane.returncode and pid == str(args.pane_pid) else None


def title_thread(text: str) -> str | None:
    return importlib.import_module("bridge-launch-record").title_thread(text)


def remote_process(pids: set[int]) -> int | None:
    for pid in sorted(pids):
        try:
            argv = (proc_root() / str(pid) / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
        except FileNotFoundError:
            continue
        if os.path.basename(argv[0]) in (b"node", b"nodejs"):
            argv = argv[1:]
            while argv and argv[0].startswith(b"-") and argv[0] != b"--":
                argv = argv[1:]
        if not argv or not re.fullmatch(rb"codex(?:\.js|-[0-9][\w.-]*)?", os.path.basename(argv[0])):
            continue
        # Ignore prompt text after the option delimiter.
        options = argv[1:argv.index(b"--")] if b"--" in argv else argv[1:]
        remote = any(arg == b"--remote" or arg.startswith(b"--remote=") for arg in options)
        if remote or options[:1] == [b"app-server"]:
            return pid
    return None


def verify_pane_home(pid: int, home: Path) -> None:
    try:
        environ = (proc_root() / str(pid) / "environ").read_bytes().split(b"\0")
    except OSError:
        raise ValueError("cannot read CODEX_HOME from the pane process")
    paths = dict(field.split(b"=", 1) for field in environ if field.startswith((b"CODEX_HOME=", b"HOME=")))
    if not paths.get(b"CODEX_HOME") and not paths.get(b"HOME"):
        raise ValueError("cannot determine the pane's CODEX_HOME")
    pane_home = paths.get(b"CODEX_HOME") or os.path.join(paths[b"HOME"], b".codex")
    if not os.path.isabs(pane_home) or Path(os.fsdecode(pane_home)).resolve() != home.resolve():
        raise ValueError("pane and sender use different CODEX_HOME directories; use the same CODEX_HOME and retry")


def launch_candidate(home: Path, launch: dict, shown: str) -> str:
    db = state_db(home)
    if not db:
        return shown
    try:
        records = importlib.import_module("bridge-launch-record")
        matches = records.codex_candidates(db, launch["cwd"], launch["launchedAtMs"], shown)
    except sqlite3.Error:
        print("WARN: cannot read the Codex thread database; using the launch and pane title", file=sys.stderr)
        return shown
    if len(matches) > 1:
        raise ValueError("title does not identify a unique Codex thread; relaunch by full id")
    if matches and (len(matches[0]) != 36 or title_thread(matches[0]) != matches[0]):
        raise ValueError("invalid database thread id")
    return matches[0] if matches else shown


def displayed_thread(args: argparse.Namespace) -> str:
    deadline = time.monotonic() + 1.5
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("pane has no Codex thread-id title; retry after startup or relaunch with the current bridge")
        title = pane_title(args, timeout=remaining)
        if title is None:
            raise ValueError("pane process changed or title lookup failed")
        shown = title_thread(title)
        if shown:
            return shown
        if args.recheck:
            raise ValueError("pane has no Codex thread-id title; retry after startup or relaunch with the current bridge")
        time.sleep(0.1)


def remote_check(args: argparse.Namespace, home: Path, launch: dict, resolved: dict, lines: list[bytes],
                 shown: str | None = None) -> int:
    records = importlib.import_module("bridge-launch-record")
    shown = shown or displayed_thread(args)
    started = launch.get("launchedAtMs")
    expected = launch.get("threadId")
    prefix = launch.get("verifiedPrefix", "")
    pinned = args.expected_thread or ""
    if expected and not expected.startswith(pinned):
        raise ValueError("launch thread changed during send")
    if not expected and not prefix:
        if not records.in_launch_window(shown, started):
            raise ValueError("created outside the launch window; relaunch")

    # A full id pinned during this send survives a shortened title and DB loss.
    full_pin = pinned if len(pinned) == 36 else None
    thread = expected or full_pin or launch_candidate(home, launch, shown)
    if not (thread.startswith(shown) and thread.startswith(prefix) and thread.startswith(pinned)):
        print("ERROR: pane title names another Codex thread; resume the intended thread", file=sys.stderr)
        return EXIT_WRITER
    if not expected:
        if any(target != args.target and (other.startswith(thread) or thread.startswith(other))
               for other, target in resolved.items()):
            print("ERROR: Codex thread belongs to another target; resume the intended thread", file=sys.stderr)
            return EXIT_WRITER
        if thread != prefix:
            full = len(thread) == 36
            event = records.thread_event(launch, thread if full else None, int(full), "pane_title")
            if not full:
                # A deferred first turn has no row yet. Older readers accept an
                # ambiguous event and never mistake a prefix for a runtime id.
                event["verifiedPrefix"] = thread
            records.append_event(args.launches, event, lines)
    print(thread)
    return 0


def launch_records(args: argparse.Namespace, lines: list[bytes], strict: bool) -> tuple[dict | None, dict]:
    launch, resolved, problem = None, {}, None
    keys = ("event", "tmuxTarget", "agent", "launchId")
    for number, line in enumerate(lines, 1):
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            problem = (number, "corrupt launch record")
            continue
        if not isinstance(event, dict) or not all(isinstance(event.get(k), str) and event[k].strip() for k in keys):
            problem = (number, "incomplete launch record")
            continue
        if event["agent"] != "codex":
            continue
        kind = event["event"]
        thread = event.get("threadId")
        prefix = event.get("verifiedPrefix")
        if kind not in ("launch.started", "launch.thread_resolved", "launch.thread_ambiguous"):
            problem = (number, "unknown launch event")
            continue
        if ((thread is not None and (not isinstance(thread, str) or not thread))
                or (kind == "launch.thread_resolved" and not thread)
                or (prefix is not None and (kind != "launch.thread_ambiguous" or thread is not None
                                            or not isinstance(prefix, str) or title_thread(prefix) != prefix))):
            problem = (number, "incomplete launch record")
            continue
        if event["tmuxTarget"] == args.target:
            if strict and thread and (len(thread) != 36 or title_thread(thread) != thread):
                problem = (number, "invalid launch thread id")
                continue
            if kind == "launch.started":
                if strict and (type(event.get("launchedAtMs")) is not int or event["launchedAtMs"] <= 0):
                    problem = (number, "missing or invalid launch time")
                    continue
                if strict and not thread and not event.get("cwd"):
                    problem = (number, "missing launch directory")
                    continue
                launch, problem = event, None
            elif not launch:
                problem = (number, "launch record has no start event")
        identity = thread or prefix
        if identity:
            resolved[identity] = event["tmuxTarget"]
            if launch and event["launchId"] == launch["launchId"]:
                if (event["tmuxTarget"] != args.target or launch.get("threadId") not in (None, thread)
                        or not identity.startswith(launch.get("verifiedPrefix", ""))):
                    problem = (number, "conflicting launch records")
                    continue
                launch = {**launch, "threadId": thread, "verifiedPrefix": prefix or ""}
    if strict and problem:
        number, reason = problem
        raise ValueError(f"{reason} at {args.launches}:{number}; repair that line or relaunch the target")
    return launch, resolved


def check_launch(args: argparse.Namespace) -> int:
    home = codex_home()
    pids = descendants({args.pane_pid})
    held = set() if args.expected_thread else held_threads(pids, home)
    remote = None if held else remote_process(pids)
    shown = None
    if not held and not remote:
        shown = title_thread(pane_title(args, timeout=1.5) or "")
        if not shown:
            if args.expected_thread:
                raise ValueError("Codex process or thread-id title disappeared during send")
            if not args.recheck:
                print("WARN: pane has no writer lock or recognizable remote process; Codex thread identity was not verified",
                      file=sys.stderr)
            return 0
    records = importlib.import_module("bridge-launch-record")
    try:
        lines = records.read_lines(args.launches)
    except OSError:
        raise ValueError(f"cannot read {args.launches}; check access and retry")
    check_title = bool(remote or shown)
    if check_title and not lines and (args.launches.exists() or args.launches.is_symlink()):
        raise ValueError(f"empty or broken launch record {args.launches}")
    launch, resolved = launch_records(args, lines, check_title)
    if launch is None:
        if args.expected_thread:
            raise ValueError("launch record disappeared during send")
        if check_title and not args.recheck:
            print(f"WARN: no launch record for '{args.target}'; Codex thread identity was not verified",
                  file=sys.stderr)
        return 0
    if remote:
        verify_pane_home(remote, home)
    if check_title:
        return remote_check(args, home, launch, resolved, lines, shown)
    for thread in sorted(held - {launch.get("threadId")}):
        cwd, child = thread_origin(home, thread)
        if child:
            continue
        created = thread_created_ms(thread)
        if created is None or created < launch["launchedAtMs"]:
            reason = "is older than this launch"
        elif resolved.get(thread, args.target) != args.target:
            reason = f"belongs to target '{resolved[thread]}'"
        elif cwd is not None and os.path.realpath(cwd) != os.path.realpath(launch["cwd"]):
            reason = "runs in another directory"
        else:
            continue
        print(f"ERROR: target '{args.target}' is attached to Codex thread '{thread}', which {reason}; resume the intended thread",
              file=sys.stderr)
        return EXIT_WRITER
    return 0


def send_check(args: argparse.Namespace) -> int:
    try:
        return check_launch(args)
    except Exception as error:
        reason = str(error) if type(error) is ValueError else f"guard failed ({type(error).__name__})"
        if "relaunch" not in reason and "retry" not in reason:
            reason += "; retry when ready or relaunch with the thread-id title"
        print(f"ERROR: cannot verify Codex thread for '{args.target}': {reason}", file=sys.stderr)
        return EXIT_UNVERIFIED


def live_rollouts(home: Path, thread: str) -> list[Path]:
    """Rollout files of a thread, oldest first (their names start with the creation time)."""
    return sorted((p for p in rollout_files(home / "sessions", thread, True) if p.name.endswith(".jsonl")),
                  key=lambda p: p.name)


def pane_thread(home: Path, pane_pid: int) -> str | None:
    """The one non-subagent thread whose lock the pane's process holds."""
    roots = [t for t in held_threads(descendants({pane_pid}), home) if not thread_origin(home, t)[1]]
    return roots[0] if len(roots) == 1 else None


def confirmed_thread(home: Path, args: argparse.Namespace, *titles: str) -> str | None:
    """The thread of the one lock the pane holds, unless the pane or a title contradicts it.

    Any program can set a terminal title, so it can only rule a thread out.
    """
    title = pane_title(args)
    if title is None:
        return None
    thread = pane_thread(home, args.pane_pid)
    for shown in filter(None, map(title_thread, (title, *titles))):
        if thread and not thread.startswith(shown):
            return None
    return thread


def reply_cursor(args: argparse.Namespace) -> int:
    """Before a send, print the pane's thread, the end of its rollouts and the time.

    Exit 1 when no single lock proves the thread, as always behind an app-server.
    """
    home = codex_home()
    thread = confirmed_thread(home, args)
    if thread is None:
        return 1
    files = {str(p): p.stat().st_size for p in live_rollouts(home, thread)}
    print(json.dumps({"thread": thread, "files": files, "sinceMs": time.time_ns() // 1_000_000}))
    return 0


def started_since(record: dict, since_ms: int) -> bool:
    """Whether a turn began after the send, by its UUIDv7 id and by the record time.

    Old turns can be written late or replayed into a newer rollout.
    """
    created = thread_created_ms(record["payload"]["turn_id"])
    if created is None:
        raise ValueError("the turn id has no creation time")
    written = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).timestamp() * 1000
    return min(created, written) >= since_ms


def recorded_reply(home: Path, cursor: dict, prompt: str) -> str | None:
    """Final message of the one turn that received the prompt after the cursor.

    Raises ValueError, KeyError or TypeError when the records do not prove it.
    """
    paths, offsets = live_rollouts(home, cursor["thread"]), cursor["files"]
    if set(offsets) - {str(p) for p in paths}:
        raise ValueError("a rollout disappeared")
    wanted, turns, replies = prompt.strip(), [], {}
    for path in paths:
        offset = offsets.get(str(path), 0)
        with path.open("rb") as handle:
            if path.stat().st_size < offset:
                raise ValueError("a rollout was truncated")
            handle.seek(offset)
            for raw in handle:
                if not raw.endswith(b"\n"):
                    raise ValueError("incomplete record")
                record = json.loads(raw)
                if record["type"] != "event_msg":
                    continue
                payload = record["payload"]
                if payload["type"] == "item_completed" and payload["item"]["type"] == "UserMessage":
                    text = "".join(part.get("text", "") for part in payload["item"]["content"])
                    if text.strip() == wanted and started_since(record, cursor["sinceMs"]):
                        turns.append(payload["turn_id"])
                elif payload["type"] == "task_complete":
                    replies[payload["turn_id"]] = payload.get("last_agent_message")
    if len(turns) != 1:
        raise ValueError("the prompt does not identify one turn")
    return replies.get(turns[0])


def reply(args: argparse.Namespace) -> int:
    """Print the recorded reply to the prompt on stdin; exit 1 when it is not proven."""
    prompt, home, cursor = sys.stdin.read(), codex_home(), json.loads(args.cursor)
    for attempt in range(5):
        # The last records may still be on their way to disk.
        if attempt:
            time.sleep(0.3)
        try:
            text = recorded_reply(home, cursor, prompt)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
        if text and text.strip():
            if confirmed_thread(home, args, args.sent_title) != cursor["thread"]:
                return 1
            print(text)
            return 0
    return 1


TURN_END = {"task_complete", "turn_aborted"}


def turn_state(session: str) -> tuple[str, tuple | None]:
    """('idle'|'active'|'unknown', file fingerprint) from a full parse; only a proven idle counts."""
    files = [p for p in rollout_files(codex_home() / "sessions", session, True) if p.name.endswith(".jsonl")]
    if len(files) != 1:
        return "unknown", None
    state = "idle"
    try:
        stat = files[0].stat()
        with files[0].open("rb") as handle:
            for raw in handle:
                if not raw.endswith(b"\n"):
                    return "unknown", None
                if not raw.strip():
                    continue
                try:
                    record = json.loads(raw)
                except ValueError:
                    return "unknown", None
                if not isinstance(record, dict):
                    return "unknown", None
                payload = record.get("payload")
                kind = payload.get("type") if record.get("type") == "event_msg" and isinstance(payload, dict) else None
                if kind == "task_started":
                    state = "active"
                elif kind in TURN_END:
                    state = "idle"
    except OSError:
        return "unknown", None
    return state, (stat.st_size, stat.st_mtime_ns, stat.st_ino)


def in_target(pid: int, roots: set[int]) -> bool | None:
    """Whether pid descends from a target pane, from its live ancestry; None when unprovable."""
    seen = 0
    while pid > 1 and seen < 64:
        if pid in roots:
            return True
        parent = parent_pid(pid)
        if parent is None:
            return None
        pid, seen = parent, seen + 1
    return False if pid == 1 or pid == 0 else None


def outside_writers(session: str, roots: set[int]) -> str | None:
    """Why turns could reach the thread outside the target, or None when only the target writes."""
    try:
        current = writers(session)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        return f"cannot inspect writers ({error})"
    for writer in current:
        if writer.get("role") == "app-server":
            return f"it is served by a Codex app-server (pid {writer['pid']}), which can start turns outside tmux"
        inside = in_target(writer["pid"], roots)
        if inside is None:
            return f"the ancestry of writer pid {writer['pid']} can't be traced"
        if not inside:
            return f"another process (pid {writer['pid']}) writes it"
    return None


def served(args: argparse.Namespace) -> int:
    """Exit 0 only when every current writer is a proven app-server outside the target panes."""
    roots = set(args.pane_pid)
    for session in args.session:
        try:
            current = writers(session)
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
            return 1
        if not current:
            return 1
        for writer in current:
            if writer.get("role") != "app-server" or in_target(writer["pid"], roots) is not False:
                return 1
    return 0


def quiesce(args: argparse.Namespace) -> int:
    owned = set(args.pane_pid)

    def snapshot() -> dict | None:
        result = {}
        for session in args.session:
            state, fingerprint = turn_state(session)
            if state != "idle":
                reason = "has a turn in progress" if state == "active" else "has no complete, readable rollout"
                print(f"ERROR: Codex thread '{session}' {reason}; not released", file=sys.stderr)
                return None
            outside = outside_writers(session, owned)
            if outside:
                print(f"ERROR: Codex thread '{session}' can't be quiesced: {outside}; not released",
                      file=sys.stderr)
                return None
            result[session] = fingerprint
        return result

    before = snapshot()
    if before is None:
        return EXIT_WRITER
    time.sleep(args.settle)
    after = snapshot()
    if after is None:
        return EXIT_WRITER
    if after != before:
        print("ERROR: a rollout changed while target input was blocked; not released", file=sys.stderr)
        return EXIT_WRITER
    return 0


def alive(pid: int) -> bool:
    return (proc_root() / str(pid)).is_dir()


def release_verify(args: argparse.Namespace) -> int:
    deadline = time.monotonic() + args.timeout
    pending = set(args.pid)
    while pending and time.monotonic() < deadline:
        pending = {pid for pid in pending if alive(pid)}
        if pending:
            time.sleep(0.2)
    if pending:
        print(f"ERROR: tmux target processes still running after {args.timeout}s: "
              + ", ".join(map(str, sorted(pending))), file=sys.stderr)
        return EXIT_WRITER
    status = 0
    for session in args.session:
        try:
            current = writers(session)
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
            print(f"ERROR: cannot inspect writers for '{session}': {error}", file=sys.stderr)
            status = EXIT_WRITER
            continue
        cli = [w for w in current if w.get("role") != "app-server"]
        if cli:
            print(f"ERROR: thread {session} still has a CLI writer (pid "
                  + ", ".join(str(w["pid"]) for w in cli) + ")", file=sys.stderr)
            status = EXIT_WRITER
        elif current:
            state, _ = turn_state(session)
            note = "; turn continues in app-server" if state == "active" else ""
            print(f"thread {session}: loaded by the Codex app-server; Desktop can drive it{note}")
        else:
            print(f"thread {session}: no writer")
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("resume-check")
    check.add_argument("--session", required=True)
    check.add_argument("--target")
    check.add_argument("--allow-desktop-thread", action="store_true")
    scan = sub.add_parser("pane-scan")
    scan.add_argument("--pane-pid", type=int, action="append", required=True)
    verify = sub.add_parser("release-verify")
    verify.add_argument("--pid", type=int, action="append", default=[])
    verify.add_argument("--session", action="append", default=[])
    verify.add_argument("--timeout", type=float, default=10)
    hold = sub.add_parser("quiesce")
    hold.add_argument("--session", action="append", required=True)
    hold.add_argument("--pane-pid", type=int, action="append", required=True)
    hold.add_argument("--settle", type=float, default=2)
    serve = sub.add_parser("served")
    serve.add_argument("--session", action="append", required=True)
    serve.add_argument("--pane-pid", type=int, action="append", required=True)
    send = sub.add_parser("send-check")
    send.add_argument("--recheck", action="store_true")
    send.add_argument("--expected-thread")
    send.add_argument("--pane-pid", type=int, required=True)
    send.add_argument("--launches", type=Path, required=True)
    mark = sub.add_parser("reply-cursor")
    mark.add_argument("--pane-pid", type=int, required=True)
    answer = sub.add_parser("reply")
    answer.add_argument("--pane-pid", type=int, required=True)
    answer.add_argument("--cursor", required=True)
    answer.add_argument("--sent-title", default="")
    for command in (send, mark, answer):
        command.add_argument("--socket", required=True)
        command.add_argument("--target", required=True)
    args = parser.parse_args()
    sessions = getattr(args, "session", None) or []
    for value in [sessions] if isinstance(sessions, str) else sessions:
        if not SAFE_ID.fullmatch(value):
            parser.error("--session contains unsafe characters")
    commands = {"resume-check": resume_check, "pane-scan": pane_scan, "release-verify": release_verify,
                "served": served, "send-check": send_check,
                "reply-cursor": reply_cursor, "reply": reply, "quiesce": quiesce}
    return commands[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
