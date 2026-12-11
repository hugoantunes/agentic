#!/usr/bin/python3
"""Serve the hub's live board and its searchable history on localhost.

The board reads the hub's state.json, events.log and runs/<job>/runs.jsonl, review-watch's
state.json and pid file, and the session transcripts under ~/.claude/projects. It changes none of
them. Its one write is history.db next to hub.py: a SQLite full-text index that a background
thread refreshes every INDEX_SECONDS, so the history outlives the hub's state and can be searched.
DESIGN.md next to this file is the spec.

Usage:
    board.py [--port PORT]
"""

import argparse
import html
import http.server
import importlib.util
import json
import os
import re
import signal
import sqlite3
import textwrap
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Optional


def load_hub():
    """hub.py from this folder: `python3 -I` keeps the script's folder off sys.path, so `import hub` can't find it."""
    spec = importlib.util.spec_from_file_location("hub", Path(__file__).resolve().with_name("hub.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hub = load_hub()

PORT = 8765
REFRESH_SECONDS = 5
INDEX_SECONDS = 10
MESSAGE_CHARS = 400
SUMMARY_CHARS = 300
CARD_EVENTS = 12
DONE_JOBS = 5
TODAY_REVIEWS = 20
SEARCH_ROWS = 2000
SEARCH_GROUPS = 30
GROUP_MATCHES = 3
MATCH_KINDS = {"job": "plan", "run": "result", "event": "event", "session": "session", "review": "review"}
SESSION_BODY_CHARS = 200_000
REVIEW_HEAD_LINES = 40
HISTORY_PATH = hub.HUB_HOME / "history.db"
BOARD_PID = hub.HUB_HOME / "board.pid"
STARTED = time.time()
HUB_CODE = Path(hub.__file__).resolve()
BOARD_CODE = (Path(__file__).resolve(), HUB_CODE)
STOP_SECONDS = 5
REVIEW_WATCH_HOME = Path(os.environ.get("HUB_REVIEW_WATCH_HOME") or Path.home() / ".claude/review-watch")
REVIEW_SESSIONS = hub.CLAUDE_PROJECTS / re.sub(r"[^A-Za-z0-9]", "-", str(Path.home() / "projects"))
REVIEW_COMMAND = "<command-name>/review</command-name>"
COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>")
PR_URL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
EVENT_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) ([!-]) ([^:]+): (.*)$")
FENCE = re.compile(r"^\s*(```|~~~)")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
RULE = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
LIST_ITEM = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")
TABLE_DIVIDER = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
CODE_SPAN = re.compile(r"`([^`]+)`")
CODE_MARK = "\x00"
LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
BOLD = re.compile(r"\*\*(.+?)\*\*")
ITALIC = re.compile(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])")
INDEX_STATUS = {"error": "", "at": 0.0}

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY, source TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL,
    at REAL NOT NULL, title TEXT NOT NULL, summary TEXT NOT NULL, body TEXT NOT NULL, url TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS entries_kind_at ON entries (kind, at);
CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(title, body, content='entries', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS entries_insert AFTER INSERT ON entries BEGIN
    INSERT INTO entries_fts (rowid, title, body) VALUES (new.id, new.title, new.body);
END;
CREATE TRIGGER IF NOT EXISTS entries_delete AFTER DELETE ON entries BEGIN
    INSERT INTO entries_fts (entries_fts, rowid, title, body) VALUES ('delete', old.id, old.title, old.body);
END;
CREATE TRIGGER IF NOT EXISTS entries_update AFTER UPDATE ON entries BEGIN
    INSERT INTO entries_fts (entries_fts, rowid, title, body) VALUES ('delete', old.id, old.title, old.body);
    INSERT INTO entries_fts (rowid, title, body) VALUES (new.id, new.title, new.body);
END;
CREATE TABLE IF NOT EXISTS marks (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def connect() -> sqlite3.Connection:
    connection = sqlite3.connect(HISTORY_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.executescript(SCHEMA)
    return connection


def upsert(connection: sqlite3.Connection, source: str, kind: str, ref: str, at: float, title: str, summary: str, body: str, url: str = "") -> None:
    """Insert or refresh one entry; an unchanged entry is left alone, so the full-text index doesn't churn."""
    connection.execute(
        "INSERT INTO entries (source, kind, ref, at, title, summary, body, url) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (source) DO UPDATE SET kind = excluded.kind, ref = excluded.ref, at = excluded.at, title = excluded.title, "
        "summary = excluded.summary, body = excluded.body, url = excluded.url "
        "WHERE (entries.at, entries.title, entries.summary, entries.body, entries.url) "
        "IS NOT (excluded.at, excluded.title, excluded.summary, excluded.body, excluded.url)",
        (source, kind, ref, at, title, summary, body, url),
    )


def mark(connection: sqlite3.Connection, key: str) -> str:
    row = connection.execute("SELECT value FROM marks WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else ""


def set_mark(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute("INSERT INTO marks (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, value))


def index_jobs(connection: sqlite3.Connection, state: dict) -> None:
    for job in state["jobs"].values():
        url = job["pr"]["url"] if job["pr"] else ""
        body = "\n".join([job["title"], job["branch"], job["repo"], job["state"], url, plan_text(job)])
        upsert(connection, f"job:{job['id']}", "job", job["id"], job["created"], f"{job['id']} {job['title']}", job["state"], body, url)


def spoke_runs() -> list:
    runs = []
    for path in sorted(hub.RUNS_DIR.glob("*/runs.jsonl")):
        runs += [run for run in map(hub.session_output, hub.read_text(str(path)).splitlines()) if run]
    return runs


def index_runs(connection: sqlite3.Connection, runs: list) -> None:
    for run in runs:
        summary = run.get("summary", "")
        title = f"{run['job']} {run['role']}: {run['status']}"
        upsert(connection, f"run:{run['job']}:{run['seq']}", "run", run["job"], run["ended"], title, hub.one_line(summary, SUMMARY_CHARS), summary)


def index_events(connection: sqlite3.Connection) -> None:
    """Index events.log lines written since the last pass; the key holds each line's time, so a new log can't overwrite old entries."""
    if not hub.EVENTS_PATH.exists():
        return
    offset = int(mark(connection, "events.offset") or 0)
    if hub.EVENTS_PATH.stat().st_size < offset:
        offset = 0
    with hub.EVENTS_PATH.open("rb") as events:
        events.seek(offset)
        chunk = events.read()
    complete = chunk[: chunk.rfind(b"\n") + 1]
    position = offset
    for raw in complete.splitlines(keepends=True):
        match = EVENT_LINE.match(raw.decode(errors="replace").rstrip("\n"))
        if match:
            moment, _, subject, text = match.groups()
            at = datetime.strptime(moment, "%Y-%m-%d %H:%M:%S").timestamp()
            upsert(connection, f"event:{moment}:{position}", "event", subject, at, subject, hub.one_line(text, SUMMARY_CHARS), text)
        position += len(raw)
    set_mark(connection, "events.offset", str(offset + len(complete)))


def file_changed(connection: sqlite3.Connection, path: Path) -> bool:
    """Whether the file changed since the last pass, recording its new size and time when it did."""
    stat = path.stat()
    signature = f"{stat.st_mtime_ns}:{stat.st_size}"
    if mark(connection, f"file:{path}") == signature:
        return False
    set_mark(connection, f"file:{path}", signature)
    return True


def read_transcript(path: Path) -> dict:
    """A session's start time, its slash-command arguments and what it said to the reader."""
    started, arguments, texts = 0.0, "", []
    for line in hub.read_text(str(path)).splitlines():
        record = hub.session_output(line)
        if not started and record.get("timestamp"):
            started = hub.iso_epoch(record["timestamp"])
        if not arguments and REVIEW_COMMAND in line:
            found = COMMAND_ARGS.search(line)
            arguments = found.group(1) if found else ""
        text = hub.record_text(record)
        if text:
            texts.append(text)
    return {"started": started or path.stat().st_mtime, "arguments": arguments, "texts": texts}


def session_body(texts: list) -> str:
    return "\n\n".join(texts)[:SESSION_BODY_CHARS]


def index_spoke_sessions(connection: sqlite3.Connection, runs: list, state: dict) -> None:
    sessions = {run["session_id"]: (run["job"], run["role"]) for run in runs}
    sessions |= {job["spoke"]["session_id"]: (job["id"], job["spoke"]["role"]) for job in state["jobs"].values() if job["spoke"]}
    for session_id, (job_id, role) in sessions.items():
        for path in hub.CLAUDE_PROJECTS.glob(f"*/{session_id}.jsonl"):
            if file_changed(connection, path):
                transcript = read_transcript(path)
                summary = hub.one_line(transcript["texts"][-1], SUMMARY_CHARS) if transcript["texts"] else ""
                title = f"{job_id} {role} session"
                upsert(connection, f"session:{session_id}", "session", job_id, transcript["started"], title, summary, session_body(transcript["texts"]))


def is_review_session(path: Path) -> bool:
    with path.open(errors="replace") as transcript:
        for number, line in enumerate(transcript):
            if REVIEW_COMMAND in line:
                return True
            if number >= REVIEW_HEAD_LINES:
                return False
    return False


def index_reviews(connection: sqlite3.Connection) -> None:
    """Index the sessions that ran /review, as review-watch does, from the transcripts of its working folder."""
    if not REVIEW_SESSIONS.is_dir():
        return
    for path in REVIEW_SESSIONS.glob("*.jsonl"):
        if not file_changed(connection, path) or not is_review_session(path):
            continue
        transcript = read_transcript(path)
        found = PR_URL.search(transcript["arguments"])
        url = found.group(0) if found else ""
        ref = f"{found.group(1)}#{found.group(2)}" if found else path.stem
        summary = hub.one_line(transcript["texts"][-1], SUMMARY_CHARS) if transcript["texts"] else ""
        upsert(connection, f"review:{path.stem}", "review", ref, transcript["started"], f"review {ref}", summary, session_body(transcript["texts"]), url)


def index_all(connection: sqlite3.Connection) -> None:
    state, runs = hub.load_state(), spoke_runs()
    with connection:
        index_jobs(connection, state)
        index_runs(connection, runs)
        index_events(connection)
        index_spoke_sessions(connection, runs, state)
        index_reviews(connection)


def keep_indexing() -> None:
    """Refresh the index until the board stops; the last error shows on the board instead of stopping the thread."""
    connection = connect()
    while True:
        try:
            index_all(connection)
            INDEX_STATUS.update(error="", at=time.time())
        except (OSError, sqlite3.Error, KeyError, ValueError) as error:
            INDEX_STATUS["error"] = hub.describe(error)
        time.sleep(INDEX_SECONDS)


def fts_query(text: str) -> str:
    """Each word as a quoted phrase, so `ABC-551` or a URL is searched as typed rather than parsed as query syntax."""
    return " ".join('"' + word.replace('"', '""') + '"' for word in text.split())


def search(connection: sqlite3.Connection, text: str) -> list:
    query = fts_query(text)
    if not query:
        return []
    return connection.execute(
        "SELECT entries.*, snippet(entries_fts, 1, char(2), char(3), '…', 16) AS snip "
        "FROM entries_fts JOIN entries ON entries.id = entries_fts.rowid WHERE entries_fts MATCH ? "
        "ORDER BY entries.at DESC LIMIT ?",
        (query, SEARCH_ROWS),
    ).fetchall()


def reviews_since(connection: sqlite3.Connection, since: float) -> list:
    return connection.execute(
        "SELECT * FROM entries WHERE kind = 'review' AND at >= ? ORDER BY at DESC LIMIT ?", (since, TODAY_REVIEWS)
    ).fetchall()


def job_events(connection: sqlite3.Connection, job_id: str) -> list:
    return connection.execute(
        "SELECT * FROM entries WHERE kind = 'event' AND ref = ? ORDER BY at DESC, id DESC LIMIT ?", (job_id, CARD_EVENTS)
    ).fetchall()


STAGES = (("queued", "Queued"), ("developer", "Develop"), ("documenter", "Document"), ("reviewer", "Review"), ("pr", "PR"), ("ready", "Ready"), ("done", "Done"))
STAGE_OF_STATE = {
    hub.QUEUED: "queued", hub.DEVELOPING: "developer", hub.DOCUMENTING: "documenter", hub.REVIEWING: "reviewer",
    hub.PR_OPEN: "pr", hub.READY: "ready", hub.DONE: "done",
}
ROUND_STEPS = (("developer", "Develop"), ("documenter", "Document"), ("reviewer", "Review"))
ROUND_EVENT = re.compile(r"^PR #\d+: (.*?)(?:; developer round \d+/\d+|, after \d+ developer rounds)")
ICONS = {"done": "✓", "active": "▶", "todo": "", "good": "✓", "warning": "!", "critical": "✕", "idle": "○"}
NEEDS_TITLES = {"warning": "Needs you", "critical": "Blocked", "good": "Ready to merge"}

STYLE = """
:root { color-scheme: light dark; --page: #f9f9f9; --surface: #ffffff; --ink: #191919; --ink-2: #666666;
  --hairline: #e7e7e7; --edge: #c2c2c2; --active: #257de0; --good: #0aac23; --warning: #fbb315;
  --critical: #dc3c3d; --mark: #fff1c2; }
@media (prefers-color-scheme: dark) {
  :root { --page: #0b0b0b; --surface: #191919; --ink: #efefef; --ink-2: #9c9c9c; --hairline: #303030;
    --edge: #474747; --active: #338ced; --mark: #4a3a00; }
}
* { box-sizing: border-box; }
body { background: var(--page); color: var(--ink); margin: 0; font: 14px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width: 1040px; margin: 0 auto; padding: 20px 24px 64px; }
a { color: inherit; }
header { display: flex; flex-wrap: wrap; align-items: center; gap: 12px 20px; margin-bottom: 8px; }
h1 { font-size: 20px; margin: 0; }
.muted { color: var(--ink-2); }
.search { flex: 1; min-width: 240px; display: flex; gap: 8px; }
.search input { flex: 1; font: inherit; padding: 7px 12px; border: 1px solid var(--edge); border-radius: 8px; background: var(--surface); color: var(--ink); }
.chips { display: flex; flex-wrap: wrap; gap: 8px; margin: 8px 0 20px; }
.chip { display: inline-flex; align-items: center; gap: 6px; padding: 3px 12px; border: 1px solid var(--hairline); border-radius: 999px; background: var(--surface); }
.icon { font-weight: 700; display: inline-block; min-width: 1em; text-align: center; }
.good .icon, .done .icon { color: var(--good); }
.active .icon { color: var(--active); }
.warning .icon { color: var(--warning); }
.critical .icon { color: var(--critical); }
.idle .icon { color: var(--ink-2); }
h2 { font-size: 13px; letter-spacing: .04em; text-transform: uppercase; color: var(--ink-2); margin: 28px 0 8px; }
.card { background: var(--surface); border: 1px solid var(--hairline); border-radius: 10px; padding: 16px 18px; margin: 10px 0; }
.card h3 { font-size: 16px; margin: 0; }
.card h3 .id { margin-right: 8px; font-variant-numeric: tabular-nums; }
.meta { margin: 2px 0 0; color: var(--ink-2); }
.stepper { display: flex; list-style: none; margin: 16px 0 12px; padding: 0; }
.step { flex: 1; position: relative; text-align: center; font-size: 12px; color: var(--ink-2); }
.step::before { content: ""; position: absolute; top: 12px; left: -50%; right: 50%; height: 2px; background: var(--hairline); }
.step:first-child::before { display: none; }
.step.done::before, .step.active::before, .step.warning::before, .step.critical::before { background: var(--good); }
.dot { position: relative; z-index: 1; display: inline-flex; align-items: center; justify-content: center; width: 26px; height: 26px;
  border-radius: 50%; border: 2px solid var(--edge); background: var(--surface); font-size: 12px; font-weight: 700; }
.step.done .dot { border-color: var(--good); color: var(--good); }
.step.active .dot { border-color: var(--active); background: var(--active); color: #ffffff; }
.step.warning .dot { border-color: var(--warning); background: var(--warning); color: #0b0b0b; }
.step.critical .dot { border-color: var(--critical); background: var(--critical); color: #ffffff; }
.step .label { display: block; margin-top: 4px; }
.step.done .label { color: var(--ink); }
.step.active .label, .step.warning .label, .step.critical .label { color: var(--ink); font-weight: 600; }
.round { margin: 0 0 12px; padding: 8px 14px; border: 1px dashed var(--edge); border-radius: 8px; font-size: 13px; }
.round p { margin: 0 0 6px; }
.minis { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; color: var(--ink-2); }
.mini { display: inline-flex; align-items: center; gap: 4px; padding: 1px 10px; border: 1px solid var(--hairline); border-radius: 999px; }
.mini.active, .mini.warning, .mini.critical { color: var(--ink); font-weight: 600; border-color: var(--edge); }
.mini.done { color: var(--ink); }
.step .time { display: block; font-size: 11px; font-variant-numeric: tabular-nums; }
.entry { white-space: pre-wrap; overflow-wrap: anywhere; font: inherit; margin: 0; }
.match { text-decoration: none; }
.match:hover { text-decoration: underline; }
.now { margin: 4px 0; }
.waits { margin: 0 0 8px; padding-left: 22px; color: var(--ink-2); }
.quote { margin: 4px 0 8px; padding: 6px 12px; border-left: 3px solid var(--edge); background: var(--page); border-radius: 0 6px 6px 0; }
.needs { border: 2px solid var(--warning); border-radius: 10px; background: var(--surface); padding: 12px 16px; margin: 0 0 10px; }
.needs.critical { border-color: var(--critical); }
.needs.good { border-color: var(--good); }
.needs p { margin: 4px 0; }
code { font: 12px ui-monospace, SFMono-Regular, Menlo, monospace; background: var(--page); border: 1px solid var(--hairline); border-radius: 5px; padding: 1px 6px; }
code.cmd { cursor: pointer; }
code.cmd[data-copied]::after { content: "  copied"; color: var(--good); font-family: system-ui, sans-serif; }
details { margin-top: 8px; }
summary { cursor: pointer; color: var(--ink-2); }
.events { list-style: none; margin: 6px 0 0; padding: 0; font-size: 13px; }
.events li { padding: 2px 0; display: flex; gap: 10px; }
.events time { color: var(--ink-2); font-variant-numeric: tabular-nums; flex: none; }
.row { display: flex; gap: 10px; align-items: baseline; padding: 8px 0; border-top: 1px solid var(--hairline); }
.row:first-child { border-top: none; }
.row time { color: var(--ink-2); font-variant-numeric: tabular-nums; flex: none; min-width: 7em; }
.kind { flex: none; font-size: 11px; text-transform: uppercase; letter-spacing: .04em; color: var(--ink-2); border: 1px solid var(--hairline); border-radius: 4px; padding: 0 6px; }
.group { padding: 12px 0; border-top: 1px solid var(--hairline); }
.group:first-child { border-top: none; }
.group p { margin: 0 0 4px; }
.group .events li { align-items: baseline; }
.panel { background: var(--surface); border: 1px solid var(--hairline); border-radius: 10px; padding: 4px 18px; }
.empty { color: var(--ink-2); padding: 12px 0; }
mark { background: var(--mark); color: inherit; border-radius: 3px; padding: 0 2px; }
.plan { max-width: 860px; }
.plan > :first-child { margin-top: 0; }
.plan h1 { font-size: 20px; margin: 16px 0 8px; }
.plan h2 { font-size: 16px; text-transform: none; letter-spacing: 0; color: var(--ink); margin: 22px 0 6px; }
.plan h3 { font-size: 14px; margin: 16px 0 4px; }
.plan p { margin: 6px 0; }
.plan ul, .plan ol { margin: 4px 0; padding-left: 24px; }
.plan li { margin: 3px 0; }
.plan pre { background: var(--page); border: 1px solid var(--hairline); border-radius: 6px; padding: 8px 12px; overflow-x: auto; }
.plan pre code { border: none; padding: 0; background: none; }
.plan table { border-collapse: collapse; margin: 8px 0; }
.plan th, .plan td { border: 1px solid var(--hairline); padding: 4px 10px; text-align: left; vertical-align: top; }
.plan blockquote { margin: 8px 0; padding-left: 12px; border-left: 3px solid var(--edge); color: var(--ink-2); }
details .plan { margin-top: 8px; padding: 12px 16px; border: 1px solid var(--hairline); border-radius: 8px; }
article.plan { padding: 24px 32px; }
"""

SCRIPT = """
const KEY = "hub-board-open";
const reopen = () => {
  for (const id of JSON.parse(sessionStorage.getItem(KEY) || "[]")) {
    const element = document.getElementById(id);
    if (element) element.open = true;
  }
};
reopen();
document.addEventListener("toggle", () => {
  const open = [...document.querySelectorAll("details[open]")].map((element) => element.id);
  sessionStorage.setItem(KEY, JSON.stringify(open));
}, true);
document.addEventListener("click", (event) => {
  const command = event.target.closest("code.cmd");
  if (command) navigator.clipboard.writeText(command.textContent).then(() => { command.dataset.copied = "1"; });
});
const content = (main) => {
  const copy = main.cloneNode(true);
  copy.querySelector("#updated")?.remove();
  copy.querySelectorAll("[data-copied]").forEach((element) => element.removeAttribute("data-copied"));
  copy.querySelectorAll("details").forEach((element) => element.removeAttribute("open"));
  return copy.innerHTML;
};
async function refresh() {
  if (document.activeElement?.tagName === "INPUT" || !getSelection().isCollapsed) return;
  const stamp = document.getElementById("updated");
  try {
    const response = await fetch(location.href, { cache: "no-store" });
    const next = new DOMParser().parseFromString(await response.text(), "text/html");
    const main = document.querySelector("main");
    const fresh = next.querySelector("main");
    if (content(main) !== content(fresh)) {
      main.innerHTML = fresh.innerHTML;
      reopen();
    } else if (stamp && next.getElementById("updated")) {
      stamp.textContent = next.getElementById("updated").textContent;
    }
    document.title = next.title;
  } catch (error) {
    if (stamp) stamp.textContent = "board unreachable, trying again";
  }
}
if (!new URLSearchParams(location.search).get("q")) setInterval(refresh, REFRESH_MS);
"""


def escape(text) -> str:
    return html.escape(str(text))


def emphasis(text: str) -> str:
    marked = LINK.sub(r'<a href="\2">\1</a>', escape(text))
    return ITALIC.sub(r"<em>\1</em>", BOLD.sub(r"<strong>\1</strong>", marked))


def inline(text: str) -> str:
    """Escaped text with Markdown's code spans, links, bold and italics; a code span's content stays literal, even inside bold."""
    text = text.replace(CODE_MARK, "")
    codes = iter(f"<code>{escape(code)}</code>" for code in CODE_SPAN.findall(text))
    marked = emphasis(CODE_SPAN.sub(CODE_MARK, text))
    return re.sub(CODE_MARK, lambda _: next(codes), marked)


def table_cells(line: str) -> list:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


class Markdown:
    """The Markdown that plans use: headings, paragraphs, nested lists, fenced code, tables, quotes and rules."""

    def __init__(self):
        self.html = []
        self.paragraph = []
        self.lists = []

    def render(self, text: str) -> str:
        lines = text.splitlines()
        index = 0
        while index < len(lines):
            index = self.block(lines, index)
        self.close_paragraph()
        self.close_lists()
        return "".join(self.html)

    def block(self, lines: list, index: int) -> int:
        """Render the block that starts at `index` and return the index of the next one."""
        line = lines[index]
        if FENCE.match(line):
            return self.code(lines, index)
        if line.lstrip().startswith("|") and index + 1 < len(lines) and TABLE_DIVIDER.match(lines[index + 1]):
            return self.table(lines, index)
        self.line(line)
        return index + 1

    def line(self, line: str) -> None:
        heading, item = HEADING.match(line), LIST_ITEM.match(line)
        if not line.strip():
            self.close_paragraph()
        elif heading:
            self.close_all()
            level = len(heading.group(1))
            self.html.append(f"<h{level}>{inline(heading.group(2))}</h{level}>")
        elif RULE.match(line):
            self.close_all()
            self.html.append("<hr>")
        elif item:
            self.list_item(len(item.group(1)), item.group(2), item.group(3))
        elif self.lists and line[0].isspace():
            self.html.append(" " + inline(line.strip()))
        elif line.startswith(">"):
            self.close_all()
            self.html.append(f"<blockquote>{inline(line.lstrip('> '))}</blockquote>")
        else:
            self.close_lists()
            self.paragraph.append(line.strip())

    def list_item(self, indent: int, marker: str, text: str) -> None:
        self.close_paragraph()
        tag = "ul" if marker in "-*+" else "ol"
        self.close_lists(indent)
        if self.lists and self.lists[-1] == (indent, tag):
            self.html.append("</li>")
        else:
            if self.lists and self.lists[-1][0] == indent:
                self.html.append(f"</li></{self.lists.pop()[1]}>")
            number = marker[:-1]
            start = f' start="{number}"' if tag == "ol" and number != "1" else ""
            self.html.append(f"<{tag}{start}>")
            self.lists.append((indent, tag))
        self.html.append(f"<li>{inline(text)}")

    def code(self, lines: list, index: int) -> int:
        """A fenced block; one indented inside a list item stays in that item."""
        if self.lists and lines[index][0].isspace():
            self.close_paragraph()
        else:
            self.close_all()
        fence = FENCE.match(lines[index]).group(1)
        end = index + 1
        while end < len(lines) and not lines[end].strip().startswith(fence):
            end += 1
        self.html.append(f"<pre><code>{escape(textwrap.dedent(chr(10).join(lines[index + 1 : end])))}</code></pre>")
        return end + 1

    def table(self, lines: list, index: int) -> int:
        self.close_all()
        end = index + 2
        while end < len(lines) and lines[end].lstrip().startswith("|"):
            end += 1
        head = "".join(f"<th>{inline(cell)}</th>" for cell in table_cells(lines[index]))
        rows = "".join("<tr>" + "".join(f"<td>{inline(cell)}</td>" for cell in table_cells(line)) + "</tr>" for line in lines[index + 2 : end])
        self.html.append(f"<table><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table>")
        return end

    def close_paragraph(self) -> None:
        if self.paragraph:
            self.html.append(f"<p>{inline(' '.join(self.paragraph))}</p>")
            self.paragraph = []

    def close_lists(self, deeper_than: int = -1) -> None:
        while self.lists and self.lists[-1][0] > deeper_than:
            self.html.append(f"</li></{self.lists.pop()[1]}>")

    def close_all(self) -> None:
        self.close_paragraph()
        self.close_lists()


def markdown_html(text: str) -> str:
    return Markdown().render(text)


def plan_text(job: dict) -> str:
    """The job's plan without the header /handoff wrote; empty when the file is gone."""
    return hub.HEADER.sub("", hub.read_text(job["plan"]), count=1)


def plan_url(job: dict) -> str:
    return "/plan/" + urllib.parse.quote(job["id"], safe="")


def report_path(job: dict) -> Optional[Path]:
    """The job's latest review report, as the hub kept it in the run folder."""
    reports = sorted((hub.RUNS_DIR / job["id"]).glob("*-review.md"))
    return reports[-1] if reports else None


def report_link(job: dict) -> str:
    return f'<a href="/report/{urllib.parse.quote(job["id"], safe="")}" target="_blank">review report</a>'


def ago(epoch: float) -> str:
    seconds = max(0.0, time.time() - epoch)
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    return datetime.fromtimestamp(epoch).strftime("%b %d")


def stamp(epoch: float) -> str:
    moment = datetime.fromtimestamp(epoch)
    return moment.strftime("%H:%M") if moment.date() == datetime.now().date() else moment.strftime("%b %d %H:%M")


def command(text: str) -> str:
    return f'<code class="cmd" title="Click to copy">{escape(text)}</code>'


def chip(kind: str, text: str) -> str:
    return f'<span class="chip {kind}"><span class="icon">{ICONS[kind]}</span>{escape(text)}</span>'


def job_stage(job: dict) -> str:
    return STAGE_OF_STATE[job["waiting"]["from"] if job["state"] == hub.WAITING else job["state"]]


def job_needs(job: dict) -> Optional[tuple]:
    """What the job needs from the user, as (kind, text, command), or None."""
    hold, waiting = job["hold"], job["waiting"]
    if hold and hold["kind"] == "decision":
        questions = " ".join(hub.question_text(number, question) for number, question in enumerate(hold["questions"], 1))
        return "warning", questions, f"decide {job['id']} <answer>"
    if hold:
        return "critical", f"blocked on {hold['on']}: {hold['detail']}", f"go {job['id']}"
    if waiting:
        return "warning", waiting["reason"], f"go {job['id']}"
    if job["state"] == hub.DONE:
        return "good", f"PR #{job['pr']['number']} is ready and approved", f"merge {job['id']}"
    return None


def needs_box(job: dict, needs: tuple) -> str:
    kind, text, typed = needs
    how = "Pick your answer from the menu in the control session, or type" if kind == "warning" and job["hold"] else "Type"
    return (
        f'<div class="needs {kind}"><p><span class="icon">{ICONS[kind]}</span> <strong>{NEEDS_TITLES[kind]}</strong>'
        f' · <a href="#job-{escape(job["id"])}">{escape(job["id"])}</a></p><p>{escape(text)}</p>'
        f'<p class="muted">{how} {command(typed)} in the control session.</p></div>'
    )


def modified(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def changed_since(epoch: float, paths) -> bool:
    return any(modified(path) > epoch for path in paths)


def header_chips(state: dict) -> str:
    running, age = hub.running_pid(hub.PID_PATH, "hub.py"), hub.heartbeat_age()
    if not running:
        chips = [chip("critical", "hub stopped: run /hub in the control session")]
    elif age is not None and age > hub.STALE_SECONDS:
        chips = [chip("warning", f"hub silent for {hub.minutes(age)}")]
    else:
        chips = [chip("good", "hub running")]
    if running and changed_since(modified(hub.PID_PATH), [HUB_CODE]):
        chips.append(chip("warning", "the hub runs an older hub.py: stop it, then run /hub"))
    if changed_since(STARTED, BOARD_CODE):
        chips.append(chip("warning", "the board runs older code: run /hub board"))
    if state["paused"]:
        chips.append(chip("warning", "hub paused: type go to resume"))
    if time.time() < state["limit_until"]:
        chips.append(chip("warning", f"usage limit until {hub.clock(state['limit_until'])}"))
    watching = hub.running_pid(REVIEW_WATCH_HOME / "poll.pid", "poll.py")
    chips.append(chip("good", "review-watch running") if watching else chip("idle", "review-watch not running"))
    if INDEX_STATUS["error"]:
        chips.append(chip("critical", f"history index: {INDEX_STATUS['error']}"))
    return f'<div class="chips">{"".join(chips)}</div>'


def role_seconds(job: dict) -> dict:
    """How long each role has worked on the job: its finished runs in runs.jsonl plus the running spoke."""
    seconds = {}
    runs = hub.read_text(str(hub.RUNS_DIR / job["id"] / "runs.jsonl")).splitlines()
    for run in filter(None, map(hub.session_output, runs)):
        seconds[run["role"]] = seconds.get(run["role"], 0) + run["ended"] - run["started"]
    if job["spoke"]:
        role = job["spoke"]["role"]
        seconds[role] = seconds.get(role, 0) + hub.now() - job["spoke"]["started"]
    return seconds


def job_round(job: dict) -> Optional[tuple]:
    """The round the job is in when it went back to an earlier stage, as (stage it returns to, label), or None.

    A job with a PR that is developing again is still at its PR; one the reviewer sent back is still in review.
    """
    stage = job_stage(job)
    if stage not in dict(ROUND_STEPS):
        return None
    if job["pr"]:
        return "pr", f"PR round {job['rounds']['pr']}/{hub.MAX_ROUNDS}"
    if job["rounds"]["review"] and stage != "reviewer":
        return "reviewer", f"Review round {job['rounds']['review']}/{hub.MAX_ROUNDS}"
    return None


def round_reason(job: dict, anchor: str, events: list) -> str:
    """Why the round started: the PR problem the hub sent to the developer, from the job's events."""
    if anchor == "reviewer":
        return "the reviewer asked for fixes"
    found = (ROUND_EVENT.match(event["summary"]) for event in events)
    return next((match[1] for match in found if match), "feedback on the PR")


def round_track(job: dict, needs: Optional[tuple], events: list) -> str:
    """The steps of the current round, shown under the stage the job returns to."""
    current = job_round(job)
    if not current:
        return ""
    anchor, label = current
    steps = ROUND_STEPS + (("push", "Push"),) if anchor == "pr" else ROUND_STEPS[:2] + (("reviewer", "Review again"),)
    position = [key for key, _ in steps].index(job_stage(job)) if (anchor, job_stage(job)) != ("reviewer", "reviewer") else 0
    if job["next_run"] and job["next_run"]["role"] == hub.PUBLISH:
        position = len(steps) - 1
    parts = []
    for index, (_, name) in enumerate(steps):
        kind = "done" if index < position else "todo" if index > position else (needs[0] if needs and needs[0] != "good" else "active")
        parts.append(f'<span class="mini {kind}"><span class="icon">{ICONS[kind]}</span>{name}</span>')
    reason = escape(round_reason(job, anchor, events))
    return f'<div class="round"><p><strong>{label}</strong> · {reason}</p><div class="minis">{"<span>→</span>".join(parts)}</div></div>'


def stepper(job: dict, needs: Optional[tuple]) -> str:
    current_round = job_round(job)
    current = [key for key, _ in STAGES].index(current_round[0] if current_round else job_stage(job))
    seconds = role_seconds(job)
    steps = []
    for index, (key, label) in enumerate(STAGES):
        if job["state"] == hub.DONE or index < current:
            kind = "done"
        elif index > current:
            kind = "todo"
        elif needs and needs[0] != "good":
            kind = needs[0]
        else:
            kind = "active"
        took = f'<span class="time">{hub.minutes(seconds[key])}</span>' if key in seconds else ""
        steps.append(f'<li class="step {kind}"><span class="dot">{ICONS[kind]}</span><span class="label">{label}</span>{took}</li>')
    return f'<ol class="stepper">{"".join(steps)}</ol>'


def job_meta(job: dict) -> str:
    parts = [escape(job["repo"]), escape(job["branch"]), f'<a href="{plan_url(job)}" target="_blank">plan</a>']
    if report_path(job):
        parts.append(report_link(job))
    if job["pr"]:
        parts.append(f'<a href="{escape(job["pr"]["url"])}">PR #{job["pr"]["number"]}</a>')
    parts.append(f"queued {ago(job['created'])}")
    parts += [f"{name} round {job['rounds'][key]}/{hub.MAX_ROUNDS}" for key, name in (("review", "review"), ("pr", "PR")) if job["rounds"][key]]
    if job["paused"]:
        parts.append(f"paused: {command('go ' + job['id'])} resumes")
    return f'<p class="meta">{" · ".join(parts)}</p>'


def job_activity(job: dict) -> str:
    spoke = job["spoke"]
    if spoke:
        message = hub.latest_progress(spoke["session_id"], MESSAGE_CHARS)
        line = f'<p class="now active"><span class="icon">▶</span> The <strong>{escape(spoke["role"])}</strong> has been working for {hub.minutes(hub.now() - spoke["started"])}</p>'
        return line + (f'<p class="quote">{escape(message)}</p>' if message else "")
    if job["next_run"]:
        return f'<p class="now muted">Next: the {escape(job["next_run"]["role"])}, once the checkout is free.</p>'
    if job["state"] in hub.ON_GITHUB:
        return pr_activity(job)
    return ""


def pr_activity(job: dict) -> str:
    """What the PR waits on, as the hub's last poll of GitHub found it."""
    waits = job["pr"].get("waiting_on") or []
    lead = {
        hub.PR_OPEN: "On GitHub",
        hub.READY: "Ready: green build, no open review-bot thread, branch updated",
        hub.DONE: "Ready and approved",
    }[job["state"]]
    waiting = f'. Waiting on:</p><ul class="waits">{"".join(f"<li>{escape(wait)}</li>" for wait in waits)}</ul>' if waits else ".</p>"
    note = f'<p class="now muted">{escape(job["pr"]["note"])}.</p>' if job["pr"].get("note") else ""
    return f'<p class="now muted">{lead}{waiting}{note}'


def job_history(job: dict, events: list) -> str:
    if not events:
        return ""
    items = "".join(f"<li><time>{stamp(event['at'])}</time><span>{escape(event['summary'])}</span></li>" for event in events)
    return f'<details id="history-{escape(job["id"])}"><summary>History · last {len(events)} events</summary><ol class="events">{items}</ol></details>'


def job_plan(job: dict) -> str:
    text = plan_text(job)
    if not text.strip():
        return ""
    return f'<details id="plan-{escape(job["id"])}"><summary>Plan</summary><div class="plan">{markdown_html(text)}</div></details>'


def job_card(job: dict, events: list) -> str:
    needs = job_needs(job)
    title = f'<h3><span class="id">{escape(job["id"])}</span>{escape(job["title"])}</h3>'
    return (
        f'<section class="card" id="job-{escape(job["id"])}">{title}{job_meta(job)}{stepper(job, needs)}{round_track(job, needs, events)}'
        f"{job_activity(job)}{job_plan(job)}{job_history(job, events)}</section>"
    )


def summary_line(jobs: list) -> str:
    running = sum(1 for job in jobs if job["spoke"])
    waiting = sum(1 for needs in map(job_needs, jobs) if needs and needs[0] != "good")
    on_github = sum(1 for job in jobs if job["state"] in hub.ON_GITHUB)
    return f'<p class="muted">{len(jobs)} open · {running} working · {waiting} need you · {on_github} on GitHub</p>'


def jobs_section(connection: sqlite3.Connection, jobs: list) -> str:
    needs = "".join(needs_box(job, job_needs(job)) for job in jobs if job_needs(job))
    cards = "".join(job_card(job, job_events(connection, job["id"])) for job in jobs)
    empty = '<div class="panel empty">No open jobs. Plan a ticket in a planner session, then run <code>/handoff KEY</code>.</div>'
    return f"{needs}<h2>Jobs</h2>{cards or empty}"


def review_watch_section(connection: sqlite3.Connection) -> str:
    state_path = REVIEW_WATCH_HOME / "state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    running = hub.running_pid(REVIEW_WATCH_HOME / "poll.pid", "poll.py")
    if not running:
        status = chip("idle", "not running: type /review-watch in the control session")
    elif time.time() < state.get("paused_until", 0):
        status = chip("warning", f"paused until {hub.clock(state['paused_until'])}")
    else:
        status = chip("good", "watching for review requests every 10 minutes")
    queue = list(state.get("queue", {}))
    queued = "".join(f'<div class="row"><span class="kind">queued</span><a href="{escape(url)}">{escape(url)}</a></div>' for url in queue)
    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    reviews = "".join(
        f'<div class="row"><time>{stamp(row["at"])}</time><span><a href="{escape(row["url"])}">{escape(row["ref"])}</a>'
        f' <span class="muted">{escape(row["summary"])}</span></span></div>'
        for row in reviews_since(connection, midnight)
    )
    body = queued + reviews or '<div class="empty">No reviews today yet.</div>'
    return f'<h2>Review-watch</h2><div class="chips">{status}</div><div class="panel">{body}</div>'


def merged_section(state: dict) -> str:
    done = sorted((job for job in state["jobs"].values() if job["state"] == hub.MERGED), key=lambda job: job["created"], reverse=True)
    if not done:
        return ""
    rows = "".join(
        f'<div class="row done"><span class="icon">✓</span><span>{escape(job["id"])} · {escape(job["title"])}'
        + f' · <a href="{plan_url(job)}" target="_blank">plan</a>'
        + (f" · {report_link(job)}" if report_path(job) else "")
        + (f' · <a href="{escape(job["pr"]["url"])}">PR #{job["pr"]["number"]}</a>' if job["pr"] else "")
        + "</span></div>"
        for job in done[:DONE_JOBS]
    )
    return f'<h2>Merged or closed</h2><div class="panel">{rows}</div>'


def highlighted(snippet: str) -> str:
    return escape(snippet).replace("\x02", "<mark>").replace("\x03", "</mark>")


def counted(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


def search_groups(connection: sqlite3.Connection, text: str) -> list:
    """The matches grouped by job, or by PR for review-watch's reviews; the group with the latest match comes first."""
    groups = {}
    for row in search(connection, text):
        groups.setdefault((row["kind"] == "review", row["ref"]), []).append(row)
    return list(groups.values())[:SEARCH_GROUPS]


def job_heading(connection: sqlite3.Connection, state: dict, job_id: str) -> str:
    entry = connection.execute("SELECT * FROM entries WHERE kind = 'job' AND ref = ?", (job_id,)).fetchone()
    if not entry:
        return f"<strong>{escape(job_id)}</strong>"
    links = [escape(entry["summary"])]
    if job_id in state["jobs"]:
        job = state["jobs"][job_id]
        if job["state"] != hub.MERGED:
            links.append(f'<a href="/#job-{escape(job_id)}">card</a>')
        links.append(f'<a href="{plan_url(job)}" target="_blank">plan</a>')
        if report_path(job):
            links.append(report_link(job))
    if entry["url"]:
        links.append(f'<a href="{escape(entry["url"])}">PR</a>')
    return f'<strong>{escape(entry["title"])}</strong> <span class="muted">· {" · ".join(links)}</span>'


def group_heading(connection: sqlite3.Connection, state: dict, rows: list) -> str:
    first = rows[0]
    if first["kind"] != "review":
        return job_heading(connection, state, first["ref"])
    name = f'<a href="{escape(first["url"])}">{escape(first["ref"])}</a>' if first["url"] else escape(first["ref"])
    sessions = counted(len({row["source"] for row in rows}), "review session")
    return f'<strong>Review of {name}</strong> <span class="muted">· {sessions}</span>'


def group_html(connection: sqlite3.Connection, state: dict, rows: list) -> str:
    matches = "".join(
        f'<li><time>{stamp(row["at"])}</time><span class="kind">{MATCH_KINDS[row["kind"]]}</span>'
        f'<a class="match" href="/entry/{row["id"]}" title="Open the whole text">{highlighted(row["snip"])}</a></li>'
        for row in rows[:GROUP_MATCHES]
    )
    more = f'<p class="muted">and {len(rows) - GROUP_MATCHES} more matches</p>' if len(rows) > GROUP_MATCHES else ""
    return f'<div class="group"><p>{group_heading(connection, state, rows)}</p><ol class="events">{matches}</ol>{more}</div>'


def results_section(connection: sqlite3.Connection, state: dict, text: str) -> str:
    groups = search_groups(connection, text)
    if not groups:
        return f'<h2>Search</h2><div class="panel empty">Nothing matches “{escape(text)}”. <a href="/">Back to the board</a></div>'
    reviews = sum(1 for rows in groups if rows[0]["kind"] == "review")
    count = f"{counted(len(groups) - reviews, 'job')}, {counted(reviews, 'review')}"
    body = "".join(group_html(connection, state, rows) for rows in groups)
    return f'<h2>Search · {count} match “{escape(text)}” · <a href="/">back to the board</a></h2><div class="panel">{body}</div>'


def document(title: str, body: str, script: str = "") -> str:
    return (
        f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>{escape(title)}</title><style>{STYLE}</style></head>'
        f"<body><main>{body}</main>" + (f"<script>{script}</script>" if script else "") + "</body></html>"
    )


def page(connection: sqlite3.Connection, query: str) -> str:
    """The whole board, or the search results when there is a query. It shows no costs."""
    state = hub.load_state()
    jobs = hub.ordered_jobs(state)
    if query:
        body = results_section(connection, state, query)
    else:
        body = jobs_section(connection, jobs) + review_watch_section(connection) + merged_section(state)
    search_box = (
        f'<form class="search" action="/" method="get"><input type="search" name="q" value="{escape(query)}" '
        'placeholder="Search jobs, events, agent sessions and reviews: ABC-551, a PR URL, a word"></form>'
    )
    header = f'<header><h1>Agent hub</h1>{search_box}<span class="muted" id="updated">updated {datetime.now():%H:%M:%S}</span></header>'
    needing = sum(1 for job in jobs if job_needs(job))
    title = f"({needing}) Agent hub" if needing else "Agent hub"
    return document(title, f"{header}{header_chips(state)}{summary_line(jobs)}{body}", reload_script())


def reload_script() -> str:
    return SCRIPT.replace("REFRESH_MS", str(REFRESH_SECONDS * 1000))


def error_page(error: Exception) -> str:
    """A page for a render that raised; it carries the reload script, so the board comes back by itself."""
    box = (
        f'<div class="needs critical"><p><span class="icon">{ICONS["critical"]}</span> <strong>The board could not render</strong></p>'
        f'<p>{escape(hub.describe(error))}</p><p class="muted">It tries again every {REFRESH_SECONDS} s.</p></div>'
    )
    return document("Agent hub", f"<header><h1>Agent hub</h1></header>{box}", reload_script())


def plan_page(job_id: str) -> Optional[str]:
    """One job's plan on a page of its own; it doesn't reload, so it reads like a document. None for an unknown job."""
    job = hub.load_state()["jobs"].get(job_id)
    if not job:
        return None
    text = plan_text(job)
    plan = markdown_html(text) if text.strip() else f'<p class="muted">The plan file {escape(job["plan"])} is gone.</p>'
    back = f'<p><a href="/">Back to the board</a> · <span class="muted">{escape(job["plan"])}</span></p>'
    return document(f"{job_id} plan", f'{back}<article class="card plan">{plan}</article>')


def report_page(job_id: str) -> Optional[str]:
    """The job's latest review report on a page of its own. None for an unknown job or one with no report."""
    job = hub.load_state()["jobs"].get(job_id)
    path = report_path(job) if job else None
    if not path:
        return None
    back = f'<p><a href="/">Back to the board</a> · <span class="muted">{escape(path)}</span></p>'
    return document(f"{job_id} review report", f'{back}<article class="card plan">{markdown_html(path.read_text(errors="replace"))}</article>')


def entry_page(connection: sqlite3.Connection, entry_id: str) -> Optional[str]:
    """One history entry in full: the text a search match came from. None for an unknown id."""
    row = connection.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone() if entry_id.isdigit() else None
    if not row:
        return None
    github = f' · <a href="{escape(row["url"])}">on GitHub</a>' if row["url"] else ""
    head = (
        f'<p><a href="/">Back to the board</a></p><h1>{escape(row["title"])}</h1>'
        f'<p class="meta">{MATCH_KINDS[row["kind"]]} · {stamp(row["at"])}{github}</p>'
    )
    return document(row["title"], f'{head}<article class="card"><pre class="entry">{escape(row["body"])}</pre></article>')


class BoardHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        status, text = self.respond(urllib.parse.urlsplit(self.path))
        if text is None:
            self.send_error(status)
            return
        body = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @classmethod
    def respond(cls, url: urllib.parse.SplitResult) -> tuple:
        """The status and page for a URL; a render that raises gives the error page, never a dropped connection."""
        try:
            text = cls.render(url)
        except Exception as error:
            return 500, error_page(error)
        return (200, text) if text is not None else (404, None)

    @staticmethod
    def render(url: urllib.parse.SplitResult) -> Optional[str]:
        if url.path.startswith("/plan/"):
            return plan_page(urllib.parse.unquote(url.path.removeprefix("/plan/")))
        if url.path.startswith("/report/"):
            return report_page(urllib.parse.unquote(url.path.removeprefix("/report/")))
        if url.path != "/" and not url.path.startswith("/entry/"):
            return None
        query = urllib.parse.parse_qs(url.query).get("q", [""])[0].strip()
        connection = connect()
        try:
            if url.path == "/":
                return page(connection, query)
            return entry_page(connection, url.path.removeprefix("/entry/"))
        finally:
            connection.close()

    def log_message(self, *args) -> None:
        """Quiet: the page reloads every few seconds, so request lines would flood the output."""


def bind(port: int) -> Optional[http.server.ThreadingHTTPServer]:
    try:
        return http.server.ThreadingHTTPServer(("127.0.0.1", port), BoardHandler)
    except OSError:
        return None


def stop_stale_board() -> bool:
    """Stop the running board when board.py or hub.py changed after it started; True once it is gone."""
    pid = hub.running_pid(BOARD_PID, "board.py")
    if not pid or not changed_since(modified(BOARD_PID), BOARD_CODE):
        return False
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + STOP_SECONDS
    while hub.running_pid(BOARD_PID, "board.py") and time.monotonic() < deadline:
        time.sleep(0.1)
    return not hub.running_pid(BOARD_PID, "board.py")


def serve(port: int) -> None:
    """Serve the board on localhost until killed; a board that already runs there stays, unless its code is older than the files."""
    url = f"http://127.0.0.1:{port}"
    server = bind(port) or (stop_stale_board() and bind(port))
    if not server:
        print(f"board: already running at {url}", flush=True)
        return
    BOARD_PID.write_text(str(os.getpid()))
    connect().close()
    threading.Thread(target=keep_indexing, daemon=True).start()
    print(f"board: {url}", flush=True)
    server.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(prog="board.py", description="The hub's live board and searchable history; DESIGN.md is the spec.")
    parser.add_argument("--port", type=int, default=PORT)
    serve(parser.parse_args().port)


if __name__ == "__main__":
    main()
