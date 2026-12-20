"""Resolve filenames rendered by the Codex TUI without OSC 8 targets."""
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote, urlsplit

from topterm.ai.codex import active_thread_id, client_files

MARKDOWN_LINK = re.compile(r"\[([^\]\n]*)\]\(([^\n]+?\.csv)\)", re.IGNORECASE)


def csv_links(pid: int, title: str, name: str) -> set[Path]:
    try:
        command = (Path(f"/proc/{pid}") / "cmdline").read_bytes().decode().split("\0")
    except FileNotFoundError:
        return set()
    if Path(command[0]).name != "codex":
        return set()
    files = client_files(pid)
    thread = active_thread_id(command[1:], files, title)
    if not thread:
        return set()

    paths = set()
    for message in assistant_messages(files, thread, name):
        for label, target in MARKDOWN_LINK.findall(message):
            url = urlsplit(target)
            if url.scheme not in ("", "file") or url.netloc not in ("", "localhost"):
                continue
            path = Path(unquote(url.path))
            if path.is_absolute() and (path.name == name or label == name):
                paths.add(path)
    return paths


def assistant_messages(files: set[Path], thread: str, name: str):
    # Standalone clients can have just a rollout. Shared clients use the thread index.
    for path in files:
        if path.name.endswith(f"-{thread}.jsonl"):
            with path.open() as stream:
                for line in stream:
                    if name not in line or not line.endswith("\n"):
                        continue
                    payload = json.loads(line)["payload"]
                    if payload.get("role") == "assistant":
                        for part in payload["content"]:
                            if part["type"] == "output_text":
                                yield part["text"]
            return

    homes = {path.parent for path in files if path.suffix == ".sqlite"}
    for home in homes:
        for history in home.glob("thread_history_[0-9]*.sqlite"):
            try:
                with closing(sqlite3.connect(history.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                    rows = db.execute(
                        "SELECT item_json FROM thread_items WHERE thread_id=? "
                        "AND item_type='agentMessage' AND instr(item_json, ?) > 0",
                        (thread, name),
                    )
                    for (item,) in rows:
                        yield json.loads(item)["text"]
            except sqlite3.OperationalError:
                continue
