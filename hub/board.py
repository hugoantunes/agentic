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
import zlib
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
JOB_EVENTS = 1000
HISTORY_HEAD = 3
HISTORY_TAIL = 10
NOTICE_CHARS = 200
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
        "SELECT * FROM entries WHERE kind = 'event' AND ref = ? ORDER BY at, id LIMIT ?", (job_id, JOB_EVENTS)
    ).fetchall()


def staged_events(events: list) -> list:
    """Each event, oldest first, with the stage it belongs to; an event that names no stage stays in the one before it."""
    stage, staged = "queued", []
    for event in events:
        stage = next((name for pattern, name in EVENT_STAGES if pattern.search(event["summary"])), stage)
        staged.append((stage, event))
    return staged


STAGES = (("queued", "Queued"), ("developer", "Develop"), ("documenter", "Document"), ("reviewer", "Review"), ("pr", "PR"), ("ready", "Ready"), ("done", "Done"))
STAGE_OF_STATE = {
    hub.QUEUED: "queued", hub.DEVELOPING: "developer", hub.DOCUMENTING: "documenter", hub.REVIEWING: "reviewer",
    hub.PR_OPEN: "pr", hub.READY: "ready", hub.DONE: "done",
}
ROUND_STEPS = (("developer", "Develop"), ("documenter", "Document"), ("reviewer", "Review"))
ROUND_EVENT = re.compile(r"^PR #\d+: (.*?)(?:; developer round \d+(?:/\d+)?|, after \d+ developer rounds)")
NEEDS_TITLES = {"warning": "Needs you", "critical": "Blocked", "good": "Ready to merge"}
EVENT_STAGES = (
    (re.compile(r"^(?:the )?developer\b"), "developer"),
    (re.compile(r"^(?:the )?documenter\b"), "documenter"),
    (re.compile(r"^(?:the )?reviewer\b|^review report"), "reviewer"),
    (re.compile(r"^ready to merge|^finished"), "done"),
    (re.compile(r"^ready:"), "ready"),
    (re.compile(r"^(?:opened |rebased |cannot rebase )?PR #|^pushed |^replied to |^\d+ (?:review-bot thread|drafted PR repl)"), "pr"),
    (re.compile(r"^(?:re)?queued|^created |^developing in "), "queued"),
)
STAGE_RULE = (
    '.card[data-filter="{stage}"] .event:not([data-stage="{stage}"]) {{ display: none; }}\n'
    '.card[data-filter="{stage}"] .step[data-stage="{stage}"] {{ background: var(--page); }}'
)

STYLE = """
:root { color-scheme: light dark; --page: #f6f6f5; --surface: #ffffff; --ink: #1b1b1a; --ink-2: #6b6b68;
  --hairline: #e4e4e1; --edge: #c9c9c5; --active: #2563c9; --good: #1f8a3b; --warning: #b77400;
  --critical: #c8322f; --mark: #fff1c2; --mono: ui-monospace, SFMono-Regular, Menlo, monospace; }
@media (prefers-color-scheme: dark) {
  :root { --page: #111110; --surface: #1a1a19; --ink: #ececea; --ink-2: #9a9a96; --hairline: #2c2c2a;
    --edge: #454542; --active: #6aa1f5; --good: #4fb86a; --warning: #e0a030; --critical: #ef6a66; --mark: #4a3a00; }
}
* { box-sizing: border-box; }
body { background: var(--page); color: var(--ink); margin: 0; font: 13px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width: 1000px; margin: 0 auto; padding: 16px 24px 64px; }
a { color: inherit; text-underline-offset: 2px; }
button { font: inherit; color: inherit; background: none; border: none; padding: 0; cursor: pointer; }
header { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 16px; padding-bottom: 12px; border-bottom: 1px solid var(--hairline); }
h1 { font-size: 15px; font-weight: 600; margin: 0; }
.muted { color: var(--ink-2); }
.search { flex: 1; min-width: 240px; display: flex; }
.search input { flex: 1; font: inherit; padding: 5px 10px; border: 1px solid var(--edge); border-radius: 4px; background: var(--surface); color: var(--ink); }
#updated { font-family: var(--mono); font-size: 12px; }
#notify { border: 1px solid var(--edge); border-radius: 4px; padding: 3px 10px; background: var(--surface); }
#notify, .notify-on, .notify-denied { display: none; }
body[data-notify="default"] #notify, body[data-notify="granted"] .notify-on, body[data-notify="denied"] .notify-denied { display: inline; }
.chips { display: flex; flex-wrap: wrap; gap: 4px 20px; margin: 10px 0 2px; }
.status { display: inline-flex; align-items: center; gap: 6px; }
.dot { width: 7px; height: 7px; border-radius: 50%; background: var(--edge); flex: none; }
.good > .dot { background: var(--good); }
.active > .dot { background: var(--active); }
.warning > .dot { background: var(--warning); }
.critical > .dot { background: var(--critical); }
.warning.status, .critical.status { font-weight: 600; }
.summary { margin: 0 0 16px; }
h2 { font-size: 12px; font-weight: 600; letter-spacing: .03em; text-transform: uppercase; color: var(--ink-2); margin: 28px 0 8px; }
.card { background: var(--surface); border: 1px solid var(--hairline); border-radius: 6px; padding: 16px 18px; margin: 8px 0; }
.card h3 { font-size: 15px; font-weight: 600; margin: 0; }
.card h3 .id { font-family: var(--mono); font-size: 13px; margin-right: 10px; color: var(--ink-2); }
.meta { margin: 2px 0 0; color: var(--ink-2); }
.stepper { display: grid; grid-template-columns: repeat(7, 1fr); gap: 4px; list-style: none; margin: 14px 0 10px; padding: 0; }
.step { border-top: 3px solid var(--hairline); color: var(--ink-2); font-size: 12px; }
.step > * { display: block; width: 100%; text-align: left; padding: 5px 2px 4px; }
.step button:hover .label { text-decoration: underline; }
.step.done { border-color: var(--good); color: var(--ink); }
.step.active { border-color: var(--active); color: var(--ink); font-weight: 600; }
.step.warning { border-color: var(--warning); color: var(--ink); font-weight: 600; }
.step.critical { border-color: var(--critical); color: var(--ink); font-weight: 600; }
.step .label, .step .time { display: block; }
.step .time { font: 11px var(--mono); font-weight: 400; color: var(--ink-2); }
.tldr { margin: 10px 0 0; padding-left: 12px; border-left: 2px solid var(--edge); max-width: 820px; }
.tldr p { margin: 2px 0; }
.tldr strong { display: inline-block; min-width: 2.6em; font-weight: 600; }
.diagram { margin: 8px 0 2px; overflow-x: auto; white-space: pre-wrap; font: 12px var(--mono); color: var(--ink-2); }
.diagram svg { max-width: 100%; height: auto; }
.round { margin: 0 0 10px; }
.round .path { color: var(--ink-2); }
.round .path .done { color: var(--ink); }
.round .path .current { color: var(--ink); font-weight: 600; }
.now { margin: 4px 0; }
.waits { margin: 0 0 8px; padding-left: 20px; color: var(--ink-2); }
.quote { margin: 4px 0 8px; padding: 6px 12px; border-left: 2px solid var(--edge); color: var(--ink-2); }
.needs { border: 1px solid var(--hairline); border-left: 3px solid var(--warning); border-radius: 6px; background: var(--surface); padding: 10px 16px; margin: 0 0 8px; }
.needs.critical { border-left-color: var(--critical); }
.needs.good { border-left-color: var(--good); }
.needs p { margin: 3px 0; }
code { font: 12px var(--mono); background: var(--page); border: 1px solid var(--hairline); border-radius: 4px; padding: 1px 6px; }
code.cmd { cursor: pointer; }
code.cmd[data-copied]::after { content: "  copied"; color: var(--good); font-family: system-ui, sans-serif; }
.history { margin-top: 12px; padding-top: 10px; border-top: 1px solid var(--hairline); }
.history-title { margin: 0 0 4px; font-size: 12px; text-transform: uppercase; letter-spacing: .03em; color: var(--ink-2); font-weight: 600; }
.history-title button { text-transform: none; letter-spacing: 0; font-weight: 400; text-decoration: underline; margin-left: 8px; }
.events { list-style: none; margin: 0; padding: 0; font-size: 12.5px; }
.events li { padding: 2px 0; display: flex; gap: 12px; align-items: baseline; }
.events time { color: var(--ink-2); font: 12px var(--mono); flex: none; min-width: 8.5em; }
.events .gap button { color: var(--ink-2); text-decoration: underline; }
.card:not([data-filter]) .event.middle, .card:not([data-filter]) .reset, .card[data-filter] .gap { display: none; }
STAGE_RULES
.row { display: flex; gap: 12px; align-items: baseline; padding: 7px 0; border-top: 1px solid var(--hairline); }
.row:first-child { border-top: none; }
.row time { color: var(--ink-2); font: 12px var(--mono); flex: none; min-width: 7em; }
.kind { flex: none; font-size: 11px; text-transform: uppercase; letter-spacing: .03em; color: var(--ink-2); min-width: 4.5em; }
.group { padding: 12px 0; border-top: 1px solid var(--hairline); }
.group:first-child { border-top: none; }
.group p { margin: 0 0 4px; }
.match { text-decoration: none; }
.match:hover { text-decoration: underline; }
.entry { white-space: pre-wrap; overflow-wrap: anywhere; font: inherit; margin: 0; }
.panel { background: var(--surface); border: 1px solid var(--hairline); border-radius: 6px; padding: 4px 18px; }
.empty { color: var(--ink-2); padding: 12px 0; }
mark { background: var(--mark); color: inherit; border-radius: 2px; padding: 0 2px; }
.plan { max-width: 860px; font-size: 14px; }
.plan > :first-child { margin-top: 0; }
.plan h1 { font-size: 20px; margin: 16px 0 8px; }
.plan h2 { font-size: 16px; text-transform: none; letter-spacing: 0; color: var(--ink); margin: 22px 0 6px; }
.plan h3 { font-size: 14px; margin: 16px 0 4px; }
.plan p { margin: 6px 0; }
.plan ul, .plan ol { margin: 4px 0; padding-left: 24px; }
.plan li { margin: 3px 0; }
.plan pre { background: var(--page); border: 1px solid var(--hairline); border-radius: 4px; padding: 8px 12px; overflow-x: auto; }
.plan pre code { border: none; padding: 0; background: none; }
.plan table { border-collapse: collapse; margin: 8px 0; }
.plan th, .plan td { border: 1px solid var(--hairline); padding: 4px 10px; text-align: left; vertical-align: top; }
.plan blockquote { margin: 8px 0; padding-left: 12px; border-left: 2px solid var(--edge); color: var(--ink-2); }
article.plan { padding: 24px 32px; }
"""

SCRIPT = """
const FILTERS = "hub-board-filters";
const NOTIFIED = "hub-board-notified";
const stored = (store, key, fallback) => JSON.parse(store.getItem(key) || fallback);
const restore = () => {
  for (const [id, stage] of Object.entries(stored(sessionStorage, FILTERS, "{}"))) {
    const card = document.getElementById(id);
    if (card) card.dataset.filter = stage;
  }
};
const permission = () => ("Notification" in window ? Notification.permission : "unsupported");
const announce = () => {
  document.body.dataset.notify = permission();
  const boxes = [...document.querySelectorAll(".needs[data-need]")];
  const told = new Set(stored(localStorage, NOTIFIED, "[]"));
  for (const box of boxes) {
    if (told.has(box.dataset.need) || permission() !== "granted") continue;
    const note = new Notification(box.dataset.title, { body: box.dataset.body, tag: box.dataset.need });
    note.onclick = () => { window.focus(); location.hash = box.dataset.job; };
    told.add(box.dataset.need);
  }
  const open = new Set(boxes.map((box) => box.dataset.need));
  localStorage.setItem(NOTIFIED, JSON.stringify([...told].filter((need) => open.has(need))));
};
let mermaid = null;
const draw = async () => {
  const boxes = [...document.querySelectorAll(".diagram[data-source]")].filter((box) => !box.firstChild);
  if (!boxes.length) return;
  try {
    if (!mermaid) {
      mermaid = (await import("https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs")).default;
      const theme = matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "neutral";
      mermaid.initialize({ startOnLoad: false, securityLevel: "strict", theme });
    }
  } catch (error) {
    boxes.forEach((box) => { box.textContent = box.dataset.source; });
    return;
  }
  for (const [index, box] of boxes.entries()) {
    try {
      box.innerHTML = (await mermaid.render(`diagram-${Date.now()}-${index}`, box.dataset.source)).svg;
    } catch (error) {
      box.textContent = box.dataset.source;
    }
  }
};
restore();
announce();
draw();
document.addEventListener("click", (event) => {
  const command = event.target.closest("code.cmd");
  if (command) navigator.clipboard.writeText(command.textContent).then(() => { command.dataset.copied = "1"; });
  if (event.target.closest("#notify")) Notification.requestPermission().then(announce);
  const show = event.target.closest("button[data-show]");
  if (!show) return;
  const card = show.closest(".card");
  const filters = stored(sessionStorage, FILTERS, "{}");
  if (!show.dataset.show || card.dataset.filter === show.dataset.show) {
    delete card.dataset.filter;
    delete filters[card.id];
  } else {
    card.dataset.filter = show.dataset.show;
    filters[card.id] = show.dataset.show;
  }
  sessionStorage.setItem(FILTERS, JSON.stringify(filters));
});
const content = (main) => {
  const copy = main.cloneNode(true);
  copy.querySelector("#updated")?.remove();
  copy.querySelectorAll("[data-copied]").forEach((element) => element.removeAttribute("data-copied"));
  copy.querySelectorAll("[data-filter]").forEach((element) => element.removeAttribute("data-filter"));
  copy.querySelectorAll(".diagram").forEach((element) => element.replaceChildren());  return copy.innerHTML;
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
      restore();
      draw();
    } else if (stamp && next.getElementById("updated")) {
      stamp.textContent = next.getElementById("updated").textContent;
    }
    document.title = next.title;
    announce();
  } catch (error) {
    if (stamp) stamp.textContent = "board unreachable, trying again";
  }
}
if (!new URLSearchParams(location.search).get("q")) setInterval(refresh, REFRESH_MS);
"""
STYLE = STYLE.replace("STAGE_RULES", "\n".join(STAGE_RULE.format(stage=key) for key, _ in STAGES))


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


def stamp(epoch: float) -> str:
    moment = datetime.fromtimestamp(epoch)
    return moment.strftime("%H:%M") if moment.date() == datetime.now().date() else moment.strftime("%b %d %H:%M")


def command(text: str) -> str:
    return f'<code class="cmd" title="Click to copy">{escape(text)}</code>'


def chip(kind: str, text: str) -> str:
    return f'<span class="status {kind}"><span class="dot"></span>{escape(text)}</span>'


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
    anchor = f"job-{job['id']}"
    notice = (
        f'data-need="{escape(job["id"])}:{kind}:{zlib.crc32(text.encode())}" data-job="{escape(anchor)}" '
        f'data-title="{escape(NEEDS_TITLES[kind])}: {escape(job["id"])}" data-body="{escape(hub.one_line(text, NOTICE_CHARS))}"'
    )
    return (
        f'<div class="needs {kind}" {notice}><p><strong>{NEEDS_TITLES[kind]}</strong>'
        f' · <a href="#{escape(anchor)}">{escape(job["id"])}</a></p><p>{escape(text)}</p>'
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
        return "pr", f"Fixing PR feedback, round {job['rounds']['pr']}"
    if job["rounds"]["review"] and stage != "reviewer":
        return "reviewer", f"Fixing review findings, round {job['rounds']['review']}"
    return None


def round_reason(job: dict, anchor: str, events: list) -> str:
    """Why the round started: the PR problem the hub sent to the developer, from the job's events."""
    if anchor == "reviewer":
        return "the reviewer asked for fixes"
    found = (ROUND_EVENT.match(event["summary"]) for event in reversed(events))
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
    kinds = ("done" if index < position else "todo" if index > position else "current" for index in range(len(steps)))
    path = " › ".join(f'<span class="{kind}">{name}</span>' for kind, (_, name) in zip(kinds, steps))
    reason = escape(round_reason(job, anchor, events))
    return f'<p class="round"><strong>{label}</strong> · {reason} · <span class="path">{path}</span></p>'


def stepper(job: dict, needs: Optional[tuple], events: list) -> str:
    """The job's stages as a row; a stage with events is a button that filters the history to that stage."""
    current_round = job_round(job)
    current = [key for key, _ in STAGES].index(current_round[0] if current_round else job_stage(job))
    seconds = role_seconds(job)
    with_events = {stage for stage, _ in staged_events(events)}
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
        inner = f'<span class="label">{label}</span>{took}'
        body = f'<button type="button" data-show="{key}" title="Show the events of this step">{inner}</button>' if key in with_events else f"<span>{inner}</span>"
        steps.append(f'<li class="step {kind}" data-stage="{key}">{body}</li>')
    return f'<ol class="stepper">{"".join(steps)}</ol>'


def job_meta(job: dict) -> str:
    parts = [escape(job["repo"]), escape(job["branch"]), f'<a href="{plan_url(job)}" target="_blank">plan</a>']
    if report_path(job):
        parts.append(report_link(job))
    if job["pr"]:
        parts.append(f'<a href="{escape(job["pr"]["url"])}">PR #{job["pr"]["number"]}</a>')
    parts.append(f"started {stamp(job['created'])}")
    parts += [counted(job["rounds"][key], f"{name} fix round") for key, name in (("review", "review"), ("pr", "PR")) if job["rounds"][key]]
    if job["paused"]:
        parts.append(f"paused: {command('go ' + job['id'])} resumes")
    return f'<p class="meta">{" · ".join(parts)}</p>'


def job_activity(job: dict) -> str:
    spoke = job["spoke"]
    if spoke:
        message = hub.latest_progress(spoke["session_id"], MESSAGE_CHARS)
        line = f'<p class="now">The <strong>{escape(spoke["role"])}</strong> has been working for {hub.minutes(hub.now() - spoke["started"])}</p>'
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


def job_history(events: list) -> str:
    """The job's events, oldest first: the first HISTORY_HEAD and the last HISTORY_TAIL show, the rest on request.

    Each event carries its stage, so the page can show one step's events when that step is clicked.
    """
    if not events:
        return ""
    hidden = range(HISTORY_HEAD, len(events) - HISTORY_TAIL)
    items = []
    for index, (stage, event) in enumerate(staged_events(events)):
        if hidden and index == hidden.start:
            items.append(f'<li class="gap"><button type="button" data-show="all">… {counted(len(hidden), "more event")}: show all</button></li>')
        fold = " middle" if index in hidden else ""
        items.append(f'<li class="event{fold}" data-stage="{stage}"><time>{stamp(event["at"])}</time><span>{escape(event["summary"])}</span></li>')
    reset = '<button type="button" class="reset" data-show="">back to the first and last events</button>'
    return f'<div class="history"><p class="history-title">History{reset}</p><ol class="events">{"".join(items)}</ol></div>'


def job_tldr(job: dict) -> str:
    """Why the change exists and what it does, as the documenter wrote it; the page script draws the diagram."""
    tldr = job.get("tldr")
    if not tldr:
        return ""
    diagram = f'<div class="diagram" data-source="{escape(tldr["diagram"])}"></div>' if tldr["diagram"] else ""
    return f'<div class="tldr"><p><strong>Why</strong> {escape(tldr["motivation"])}</p><p><strong>Fix</strong> {escape(tldr["fix"])}</p>{diagram}</div>'


def job_card(job: dict, events: list) -> str:
    needs = job_needs(job)
    title = f'<h3><span class="id">{escape(job["id"])}</span>{escape(job["title"])}</h3>'
    return (
        f'<section class="card" id="job-{escape(job["id"])}">{title}{job_meta(job)}{job_tldr(job)}{stepper(job, needs, events)}'
        f"{round_track(job, needs, events)}{job_activity(job)}{job_history(events)}</section>"
    )


def summary_line(jobs: list) -> str:
    running = sum(1 for job in jobs if job["spoke"])
    waiting = sum(1 for needs in map(job_needs, jobs) if needs and needs[0] != "good")
    on_github = sum(1 for job in jobs if job["state"] in hub.ON_GITHUB)
    return f'<p class="muted summary">{len(jobs)} open · {running} working · {waiting} need you · {on_github} on GitHub</p>'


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
        f'<div class="row"><div>{escape(job["id"])} · {escape(job["title"])}'
        + f' · <a href="{plan_url(job)}" target="_blank">plan</a>'
        + (f" · {report_link(job)}" if report_path(job) else "")
        + (f' · <a href="{escape(job["pr"]["url"])}">PR #{job["pr"]["number"]}</a>' if job["pr"] else "")
        + f"{job_tldr(job)}</div></div>"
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
    notify = (
        '<button type="button" id="notify">Notify me in the browser</button><span class="muted notify-on">notifications on</span>'
        '<span class="muted notify-denied">notifications blocked in the browser settings</span>'
    )
    header = f'<header><h1>Agent hub</h1>{search_box}{notify}<span class="muted" id="updated">updated {datetime.now():%H:%M:%S}</span></header>'
    needing = sum(1 for job in jobs if job_needs(job))
    title = f"({needing}) Agent hub" if needing else "Agent hub"
    return document(title, f"{header}{header_chips(state)}{summary_line(jobs)}{body}", reload_script())


def reload_script() -> str:
    return SCRIPT.replace("REFRESH_MS", str(REFRESH_SECONDS * 1000))


def error_page(error: Exception) -> str:
    """A page for a render that raised; it carries the reload script, so the board comes back by itself."""
    box = (
        '<div class="needs critical"><p><strong>The board could not render</strong></p>'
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
