"""Identify the active Codex conversation and build its resume command."""
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import UUID

# Ask only the restored Codex client to announce its current thread via OSC 0.
TITLE_CONFIG = 'tui.terminal_title=["thread-id"]'
SHORT_ID = re.compile(r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{5})\.\.\.")


def client_files(pid: int) -> set[Path]:
    """Find the client’s state index even after idle SQLite connections close."""
    files = set()
    home = None
    try:
        for fd in Path(f"/proc/{pid}/fd").iterdir():
            try:
                path = fd.readlink()
            except FileNotFoundError:
                continue
            if not path.is_absolute():
                continue
            if path.match("tmp/arg0-*/codex-arg0*/.lock"):
                home = path.parents[3]
            elif path.match("state_*.sqlite") or path.match("rollout-*.jsonl"):
                files.add(path)
    except (FileNotFoundError, PermissionError):
        pass
    if home is not None and not any(path.suffix == ".sqlite" for path in files):
        files.update(home.glob("state_[0-9]*.sqlite"))
    return files


def index_id(prefix: str, files: set[Path]) -> str | None:
    # Codex 0.179 truncates thread-id to 29 characters plus "...".
    threads = set()
    for path in files:
        if path.suffix != ".sqlite":
            continue
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
                rows = db.execute("SELECT id FROM threads WHERE id GLOB ? LIMIT 2", (prefix + "*",))
                threads.update(row[0] for row in rows)
        except sqlite3.OperationalError:
            # A busy index can be retried at the next tab snapshot.
            return None
    return threads.pop() if len(threads) == 1 else None


def parse_thread_id(value: str | None) -> str | None:
    if value:
        try:
            return str(UUID(value))
        except ValueError:
            pass
    return None


def active_thread_id(args: list[str], files: set[Path], terminal_title: str) -> str | None:
    # /resume may have changed the thread since startup. A partial title
    # must resolve uniquely before we can safely restore that conversation.
    if thread_id := parse_thread_id(terminal_title):
        return thread_id
    rollouts = [path.stem[-36:] for path in files if path.suffix == ".jsonl"]
    match = SHORT_ID.fullmatch(terminal_title)
    if match:
        matching = [thread for thread in rollouts if thread.startswith(match[1])]
        if len(matching) == 1:
            return parse_thread_id(matching[0])
        return parse_thread_id(index_id(match[1], files))
    if len(rollouts) == 1:
        return parse_thread_id(rollouts[0])
    if len(args) >= 2 and args[0] == "resume":
        return parse_thread_id(args[1])
    return None


def snapshot(command: list[str], pid: int | None, terminal_title: str | None) -> list[str] | None:
    if Path(command[0]).name != "codex":
        return None
    args = command[1:]
    if args and args[0] in ("exec", "e", "review", "app-server", "mcp-server", "login", "logout", "fork"):
        return None
    resume = [command[0], "resume"]
    files = client_files(pid) if pid is not None else set()
    current = active_thread_id(args, files, terminal_title or "")
    return [*resume, current] if current else resume


def resume_argv(command: list[str], saved: list[str] | None) -> list[str] | None:
    # Older snapshots only stored the foreground command.
    resume = saved or snapshot(command, None, None)
    if resume is None:
        return None
    return [*resume, "-c", TITLE_CONFIG]
