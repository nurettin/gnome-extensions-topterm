"""Remember each tab's label, directory and foreground command across restarts."""
import json
import os
import shlex
from dataclasses import asdict, dataclass
from pathlib import Path

from topterm.ai import claude, codex


@dataclass
class TabState:
    title: str
    cwd: str
    command: list[str] | None  # argv of the foreground job; None at an idle prompt
    claude_session: str | None  # set when the foreground job is Claude Code
    codex_resume: list[str] | None = None

    def typed(self) -> str | None:
        """Only session resume commands get a newline at the first prompt."""
        if not self.command:
            return None
        if self.claude_session is not None:
            resume = claude.resume_argv(self.command, self.claude_session)
        else:
            resume = codex.resume_argv(self.command, self.codex_resume)
        if resume is not None:
            return shlex.join(resume) + "\n"
        return shlex.join(self.command)


def default_path() -> Path:
    return Path.home() / ".local" / "state" / "topterm" / "tabs.json"


def load(path: Path) -> list[TabState]:
    if not path.exists():
        return []
    return [TabState(**tab) for tab in json.loads(path.read_text())]


def save(path: Path, tabs: list[TabState]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps([asdict(tab) for tab in tabs], indent=2))
    tmp.replace(path)  # atomic, so a reboot mid-write never leaves half a file


def snapshot(title: str, shell_pid: int, terminal_title: str | None) -> TabState | None:
    """The tab's state, or None when its shell has already exited and the tab is closing."""
    try:
        cwd = os.readlink(f"/proc/{shell_pid}/cwd")
        stat = Path(f"/proc/{shell_pid}/stat").read_text()
    except FileNotFoundError:
        return None
    # Fields after the parenthesised comm: state ppid pgrp session tty_nr tpgid ...
    job = int(stat.rsplit(")", 1)[1].split()[5])
    try:
        command = [arg.decode() for arg in Path(f"/proc/{job}/cmdline").read_bytes().split(b"\0")[:-1]]
    except FileNotFoundError:  # the job exited since tpgid was read
        command = []
    if job == shell_pid or not command:
        return TabState(title=title, cwd=cwd, command=None, claude_session=None)
    resume = codex.snapshot(command, job, terminal_title)
    claude_session = claude.session_id(job) if resume is None else None
    return TabState(title, cwd, command, claude_session, resume)
