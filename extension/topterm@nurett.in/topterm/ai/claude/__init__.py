"""Claude Code publishes its active session in a per-process JSON file."""
import json
from pathlib import Path

SESSIONS_DIR = Path.home() / ".claude" / "sessions"
# Session-picking flags, replaced by `--resume <session>` on restore.
SESSION_FLAGS = ("-c", "--continue", "--fork-session")
SESSION_VALUE_FLAGS = ("-r", "--resume", "--session-id")


def session_id(pid: int) -> str | None:
    try:
        return json.loads((SESSIONS_DIR / f"{pid}.json").read_text())["sessionId"]
    except FileNotFoundError:  # Other programs and Claude before its first write.
        return None


def resume_argv(command: list[str], session: str) -> list[str]:
    """The original Claude Code argv with its session-picking flags replaced by `--resume <session>`."""
    argv: list[str] = []
    args = iter(command)
    for arg in args:
        name = arg.split("=", 1)[0]
        if arg in SESSION_FLAGS or (name in SESSION_VALUE_FLAGS and name != arg):
            continue
        if arg in SESSION_VALUE_FLAGS:
            value = next(args, None)
            if value is not None and value.startswith("-"):  # bare --resume: the next token is a flag
                argv.append(value)
            continue
        argv.append(arg)
    return [*argv, "--resume", session]
