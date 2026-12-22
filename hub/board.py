#!/usr/bin/python3
"""Serve the hub's live board and its searchable history on localhost.

The board reads the hub's state.json, events.log and runs/<job>/runs.jsonl, review-watch's
state.json and pid file, and the session transcripts under ~/.claude/projects. It changes none of
them. Its one write is history.db next to hub.py: a SQLite full-text index that a background
thread refreshes every INDEX_SECONDS, so the history outlives the hub's state and can be searched.
The page is a console: a job list on the left, the selected job on the right. The URL holds what
is selected (`job`, `tab`, `list`, `stage`, `q`, `view`), so every state of the page is a link.
DESIGN.md next to this file is the spec.

Usage:
    board.py [--port PORT]
"""

import argparse
import contextlib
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
from typing import NamedTuple, Optional


def load_hub():
    """hub.py from this folder: `python3 -I` keeps the script's folder off sys.path, so `import hub` can't find it."""
    spec = importlib.util.spec_from_file_location("hub", Path(__file__).resolve().with_name("hub.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hub = load_hub()

PORT = 8765
LOCAL_HOSTS = ("127.0.0.1", "localhost")
REFRESH_SECONDS = 5
NOTIFY_AGAIN_SECONDS = 300
INDEX_SECONDS = 10
INDEX_STALE_SECONDS = 60
MESSAGE_CHARS = 400
SUMMARY_CHARS = 300
CONCLUSION_CHARS = 1000
JOB_EVENTS = 1000
RECENT_EVENTS = 5
ROW_CHARS = 60
NOTICE_CHARS = 200
DONE_JOBS = 30
TODAY_REVIEWS = 20
SEARCH_ROWS = 2000
SEARCH_GROUPS = 30
GROUP_MATCHES = 3
MATCH_KINDS = {"job": "plan", "run": "result", "event": "event", "session": "session", "review": "review"}
SESSION_BODY_CHARS = 200_000
REVIEW_HEAD_LINES = 40
HISTORY_PATH = hub.HUB_HOME / "history.db"
REVIEWS_PATH = hub.HUB_HOME / "reviews.jsonl"
BOARD_PID = hub.HUB_HOME / "board.pid"
STARTED = time.time()
HUB_CODE = Path(hub.__file__).resolve()
BOARD_CODE = (Path(__file__).resolve(), HUB_CODE)
STOP_SECONDS = 5
REVIEW_WATCH_HOME = Path(os.environ.get("HUB_REVIEW_WATCH_HOME") or hub.REVIEW_WATCH_PID.parent)
REVIEW_SESSIONS = hub.CLAUDE_PROJECTS / re.sub(r"[^A-Za-z0-9]", "-", str(Path.home() / "projects"))
REVIEW_COMMAND = re.compile(r"<command-name>/(?:review|(?:[\w-]+:)?pr-review)</command-name>")
COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>")
PR_URL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
EVENT_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) ([!-]) ([^:]+): (.*)$")
EVENT_COST = re.compile(r"(?<= min), (?:\$\d+\.\d\d|cost unknown)|(?<=;) \$\d+\.\d\d in spokes,")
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
INDEX_STATUS = {"error": "", "at": time.monotonic()}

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
    """Index events.log lines written since the last pass, without what the spokes cost: the board shows no costs.

    The key holds each line's time, so a new log can't overwrite old entries.
    """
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
            moment, _, subject, logged = match.groups()
            text = EVENT_COST.sub("", logged)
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
    """A session's start time, its slash-command arguments, what it said to the reader and whether the last of that is an API error."""
    started, arguments, texts, api_error = 0.0, "", [], False
    for line in hub.read_text(str(path)).splitlines():
        record = hub.session_output(line)
        if not started and record.get("timestamp"):
            started = hub.iso_epoch(record["timestamp"])
        if not arguments and REVIEW_COMMAND.search(line):
            found = COMMAND_ARGS.search(line)
            arguments = found.group(1) if found else ""
        text = hub.record_text(record)
        if text:
            texts.append(text)
            api_error = bool(record.get("isApiErrorMessage"))
    return {"started": started or path.stat().st_mtime, "arguments": arguments, "texts": texts, "api_error": api_error}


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
            if REVIEW_COMMAND.search(line):
                return True
            if number >= REVIEW_HEAD_LINES:
                return False
    return False


def kept_reviews() -> dict:
    """Each review's line of reviews.jsonl, by session. A line that is no review record stops the pass, so a rewrite can't drop it."""
    kept = {}
    for number, line in enumerate(hub.read_text(str(REVIEWS_PATH)).splitlines(), 1):
        record = hub.session_output(line)
        if not record.get("session"):
            raise ValueError(f"{REVIEWS_PATH.name} line {number} is not a review record")
        kept[record["session"]] = record
    return kept


def keep_reviews(kept: dict) -> None:
    """Write reviews.jsonl whole, oldest review first, then swap it in, so a stop midway leaves the old file."""
    lines = [json.dumps(record, ensure_ascii=False) for record in sorted(kept.values(), key=lambda record: record["at"])]
    temporary = REVIEWS_PATH.with_suffix(".tmp")
    temporary.write_text("".join(line + "\n" for line in lines))
    temporary.replace(REVIEWS_PATH)


def index_review_transcripts(connection: sqlite3.Connection) -> dict:
    """Index the review sessions whose transcript changed. Returns, by session, the line to keep for each that concluded.

    The conclusion is the session's last message; a session that ends on an API error has none.
    """
    concluded = {}
    for path in REVIEW_SESSIONS.glob("*.jsonl") if REVIEW_SESSIONS.is_dir() else ():
        if not file_changed(connection, path) or not is_review_session(path):
            continue
        transcript = read_transcript(path)
        found = PR_URL.search(transcript["arguments"])
        url = found.group(0) if found else ""
        ref = f"{found.group(1)}#{found.group(2)}" if found else path.stem
        summary = hub.one_line(transcript["texts"][-1], SUMMARY_CHARS) if transcript["texts"] else ""
        upsert(connection, f"review:{path.stem}", "review", ref, transcript["started"], f"review {ref}", summary, session_body(transcript["texts"]), url)
        if transcript["texts"] and not transcript["api_error"]:
            started = datetime.fromtimestamp(transcript["started"]).isoformat(" ", "seconds")
            conclusion = hub.one_line(transcript["texts"][-1], CONCLUSION_CHARS)
            concluded[path.stem] = {"at": started, "pr": ref, "conclusion": conclusion, "url": url, "session": path.stem}
    return concluded


def restore_reviews(connection: sqlite3.Connection, kept: dict) -> None:
    """Index, from its kept line, each review the index lacks: its transcript is gone, so its conclusion is its whole text."""
    indexed = {row["source"] for row in connection.execute("SELECT source FROM entries WHERE kind = 'review'")}
    for session, record in kept.items():
        if f"review:{session}" not in indexed:
            at = datetime.fromisoformat(record["at"]).timestamp()
            summary = hub.one_line(record["conclusion"], SUMMARY_CHARS)
            upsert(connection, f"review:{session}", "review", record["pr"], at, f"review {record['pr']}", summary, record["conclusion"], record["url"])


def index_reviews(connection: sqlite3.Connection) -> None:
    """Index the sessions that ran /review or /pr-review, as review-watch does, from the transcripts of its working folder.

    reviews.jsonl keeps each review's conclusion, because Claude Code deletes the transcript after some weeks.
    """
    kept = kept_reviews()
    concluded = index_review_transcripts(connection)
    if any(kept.get(session) != record for session, record in concluded.items()):
        kept |= concluded
        keep_reviews(kept)
    restore_reviews(connection, kept)


class SourcesFailed(Exception):
    """Some sources of an index pass failed; the others were indexed."""


def index_all(connection: sqlite3.Connection) -> None:
    """Refresh the index from every source, each in a transaction of its own, so one that fails leaves the others indexed.

    The failures are raised together once every source had its turn.
    """
    state, runs = hub.load_state(), spoke_runs()
    sources = (
        ("jobs", lambda: index_jobs(connection, state)),
        ("runs", lambda: index_runs(connection, runs)),
        ("events", lambda: index_events(connection)),
        ("sessions", lambda: index_spoke_sessions(connection, runs, state)),
        ("reviews", lambda: index_reviews(connection)),
    )
    failed = []
    for name, index_source in sources:
        try:
            with connection:
                index_source()
        except Exception as error:
            failed.append(f"{name}: {hub.describe(error)}")
    if failed:
        raise SourcesFailed("; ".join(failed))


def index_pass() -> None:
    """One refresh of the index, on a connection of its own, so a history.db deleted while the board runs is built again.

    Any error shows on the board instead of stopping the thread.
    """
    try:
        with contextlib.closing(connect()) as connection:
            index_all(connection)
        INDEX_STATUS["error"] = ""
    except SourcesFailed as error:
        INDEX_STATUS["error"] = str(error)
    except Exception as error:
        INDEX_STATUS["error"] = hub.describe(error)
    INDEX_STATUS["at"] = time.monotonic()


def keep_indexing() -> None:
    """Refresh the index until the board stops."""
    while True:
        index_pass()
        time.sleep(INDEX_SECONDS)


def reread_events() -> None:
    """Make the next pass index events.log from its start, so a change to how events are indexed reaches older entries."""
    with contextlib.closing(connect()) as connection, connection:
        set_mark(connection, "events.offset", "0")


def index_silence() -> float:
    """Seconds since the last index pass ended, on a clock that stops while the laptop sleeps."""
    return time.monotonic() - INDEX_STATUS["at"]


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


STAGES = (("queued", "Queued"), ("developer", "Develop"), ("reviewer", "Review"), ("documenter", "Document"), ("pr", "PR"), ("ready", "Ready"), ("done", "Done"))
STAGE_OF_STATE = {
    hub.QUEUED: "queued", hub.DEVELOPING: "developer", hub.DOCUMENTING: "documenter", hub.REVIEWING: "reviewer",
    hub.PR_OPEN: "pr", hub.READY: "ready", hub.DONE: "done",
}
ROUND_STEPS = (("developer", "Develop"), ("reviewer", "Review"), ("documenter", "Document"))
PR_ROUND_STEPS = (("developer", "Develop"), ("documenter", "Document"), ("push", "Push"))
REVIEW_ROUND_STEPS = (("developer", "Develop"), ("reviewer", "Review again"))
ROUND_EVENT = re.compile(r"^PR #\d+: (.*?)(?:; developer round \d+(?:/\d+)?|, after \d+ developer rounds)")
FINISHED_EVENT = re.compile(r"^finished: (.*?);")
NEEDS_TITLES = {"attention": "Needs you", "error": "Intervention required", "good": "Ready to merge"}
EVENT_STAGES = (
    (re.compile(r"^(?:the )?developer\b"), "developer"),
    (re.compile(r"^(?:the )?documenter\b"), "documenter"),
    (re.compile(r"^(?:the )?reviewer\b|^review report"), "reviewer"),
    (re.compile(r"^ready to merge|^finished"), "done"),
    (re.compile(r"^ready:"), "ready"),
    (re.compile(r"^(?:opened |rebased |cannot rebase )?PR #|^pushed |^replied to |^\d+ (?:review-bot thread|review comment|drafted PR repl)"), "pr"),
    (re.compile(r"^(?:re)?queued|^created |^developing in "), "queued"),
)
TABS = (("overview", "Overview"), ("plan", "Plan"), ("review", "Review"), ("runs", "Runs"), ("events", "Events"))
LIST_TABS = (("all", "All"), ("active", "Active"), ("open", "Open"), ("history", "History"))
GROUPS = (("needs", "Needs you"), ("running", "Running"), ("github", "WIP"), ("queued", "Queued or waiting"), ("history", "Merged or closed"))
VIEW_PARAMS = (("job", "job"), ("tab", "tab"), ("show", "list"), ("stage", "stage"), ("query", "q"), ("panel", "view"))
REVIEWS_PANEL = "reviews"

STYLE = """
:root { color-scheme: light dark; --top: #191c23; --top-ink: #f3f4f6; --top-muted: #b3bac6; --top-field: #292d37; --top-edge: #414651;
  --canvas: #f7f8fa; --panel: #ffffff; --border: #e1e4e9; --ink: #242833; --muted: #707786; --accent: #4f46e5; --accent-soft: #eef2ff;
  --accent-edge: #a5b4fc; --running: #2563eb; --good: #16a34a; --attention: #b45309; --error: #dc2626; --github: #556070; --idle: #9299a6;
  --track: #dce1e8; --mark: #fff1c2; --mono: ui-monospace, SFMono-Regular, Menlo, monospace; }
@media (prefers-color-scheme: dark) {
  :root { --canvas: #14161b; --panel: #1b1e25; --border: #2d313b; --ink: #e8eaee; --muted: #9aa1ae; --accent: #8b8ff5; --accent-soft: #242745;
    --accent-edge: #4b50a8; --running: #6aa1f5; --good: #4fb86a; --attention: #e0a030; --error: #ef6a66; --github: #a3acba; --idle: #6f7683;
    --track: #343945; --mark: #4a3a00; }
}
* { box-sizing: border-box; }
html, body { height: 100%; }
body { margin: 0; background: var(--panel); color: var(--ink); font: 13.5px/1.5 Inter, Geist, system-ui, -apple-system, "Segoe UI", sans-serif; }
#app { height: 100dvh; display: flex; flex-direction: column; }
a { color: inherit; text-underline-offset: 2px; }
button { font: inherit; color: inherit; background: none; border: none; padding: 0; cursor: pointer; }
a:focus-visible, button:focus-visible, input:focus-visible, summary:focus-visible, code.cmd:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
h1, h2, h3, p { margin: 0; }
.muted, .small { color: var(--muted); }
.small { font-size: 12px; }
.top { flex: none; min-height: 52px; background: var(--top); color: var(--top-ink); display: flex; flex-wrap: wrap; align-items: center; gap: 6px 22px; padding: 8px 24px; }
.wordmark { font-size: 18px; font-weight: 650; letter-spacing: -.5px; text-decoration: none; }
.search { flex: 0 1 540px; min-width: 180px; display: flex; }
.search input { flex: 1; min-width: 0; font: inherit; padding: 6px 12px; border: 1px solid var(--top-edge); border-radius: 6px; background: var(--top-field); color: var(--top-ink); }
.search input::placeholder { color: var(--top-muted); }
.health { margin-left: auto; display: flex; flex-wrap: wrap; align-items: center; gap: 4px 18px; font-size: 12px; color: var(--top-muted); }
.health .good { color: #4ade80; }
.health .attention { color: #fbbf24; }
.health .error { color: #f87171; }
#updated { font-family: var(--mono); }
#notify { border: 1px solid var(--top-edge); border-radius: 6px; padding: 2px 10px; color: var(--top-ink); }
#notify, .notify-on, .notify-denied { display: none; }
body[data-notify="default"] #notify, body[data-notify="granted"] .notify-on, body[data-notify="denied"] .notify-denied { display: inline; }
.chip { display: inline-flex; align-items: center; gap: 7px; }
.dot { width: 8px; height: 8px; border-radius: 50%; background: currentColor; flex: none; }
.good { color: var(--good); }
.running { color: var(--running); }
.attention { color: var(--attention); }
.error { color: var(--error); }
.github { color: var(--github); }
.approval { color: var(--accent); }
.idle { color: var(--idle); }
.alerts:empty { display: none; }
.alerts { flex: none; display: flex; flex-wrap: wrap; gap: 4px 20px; padding: 7px 24px; background: var(--canvas); border-bottom: 1px solid var(--border); font-weight: 600; }
.stats { flex: none; min-height: 60px; display: grid; grid-template-columns: repeat(4, 1fr); align-items: stretch; background: var(--canvas); border-bottom: 1px solid var(--border); }
.stat { display: flex; align-items: center; gap: 12px; padding: 4px 24px; border-right: 1px solid var(--border); color: var(--muted); text-decoration: none; white-space: nowrap; }
.stat:last-child { border-right: none; }
.stat b { font-size: 24px; line-height: 1; font-weight: 650; color: var(--ink); font-variant-numeric: tabular-nums; }
.stat-working b { color: var(--running); }
.stat-needs b { color: var(--attention); }
.stat.current { box-shadow: inset 0 -2px var(--accent); color: var(--ink); }
.stat:hover { background: var(--panel); }
.shell { flex: 1; min-height: 0; display: grid; grid-template-columns: 320px minmax(0, 1fr); }
aside { background: var(--canvas); border-right: 1px solid var(--border); padding: 16px 14px; overflow: auto; }
main { overflow: auto; padding: 24px 32px 56px; min-width: 0; }
.workspace { max-width: 1120px; margin: 0 auto; }
.aside-title { display: flex; align-items: baseline; justify-content: space-between; margin-bottom: 10px; }
.aside-title h2 { font-size: 15px; font-weight: 650; }
.filters { display: flex; gap: 2px; padding: 3px; background: var(--panel); border: 1px solid var(--border); border-radius: 6px; }
.filters a { flex: 1 1 auto; text-align: center; padding: 4px 6px; border-radius: 4px; font-size: 12px; white-space: nowrap; text-decoration: none; color: var(--muted); }
.filters a.current { background: var(--border); color: var(--ink); font-weight: 650; }
.group { margin-top: 20px; }
.group h3, .eyebrow { font-size: 11px; letter-spacing: .07em; text-transform: uppercase; font-weight: 650; color: var(--muted); margin-bottom: 8px; }
.group-needs h3 { color: var(--attention); }
.job { display: block; padding: 10px 12px; margin-bottom: 7px; background: var(--panel); border: 1px solid var(--border); border-radius: 6px; text-decoration: none; }
.job:hover { border-color: var(--accent-edge); }
.job.selected { background: var(--accent-soft); border-color: var(--accent-edge); box-shadow: inset 3px 0 var(--accent); }
.job .ident { display: flex; align-items: center; gap: 7px; font: 12px var(--mono); color: var(--muted); }
.job .name { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; font-weight: 600; margin: 4px 0; overflow-wrap: anywhere; }
.job .line { display: flex; justify-content: space-between; gap: 10px; font-size: 12px; }
.job .line .why { color: var(--muted); text-align: right; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }
.state { font-weight: 600; white-space: nowrap; }
.mini { display: flex; gap: 3px; margin-top: 8px; }
.mini i { height: 3px; flex: 1; border-radius: 2px; background: var(--track); }
.mini i.done { background: var(--good); }
.mini i.current { background: currentColor; }
.aside-foot { margin-top: 24px; border-top: 1px solid var(--border); padding-top: 6px; }
.aside-foot a { display: flex; justify-content: space-between; gap: 10px; padding: 8px 5px; border-radius: 6px; text-decoration: none; }
.aside-foot a.current { background: var(--accent-soft); }
.empty { color: var(--muted); padding: 12px 0; }
.back { display: none; margin-bottom: 14px; }
.note { border: 1px solid var(--border); border-left: 3px solid var(--attention); border-radius: 6px; padding: 8px 14px; margin-bottom: 16px; background: var(--canvas); }
.topline { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; }
.topline h1 { font-size: 23px; line-height: 1.25; letter-spacing: -.4px; margin: 4px 0 6px; overflow-wrap: anywhere; }
.eyebrow { margin-bottom: 0; font-family: var(--mono); letter-spacing: .03em; }
.meta { color: var(--muted); font-size: 12px; overflow-wrap: anywhere; }
.button { flex: none; border: 1px solid var(--border); border-radius: 6px; padding: 6px 12px; background: var(--panel); text-decoration: none; white-space: nowrap; }
.button:hover { background: var(--canvas); }
.status { border: 1px solid var(--border); border-left: 3px solid var(--idle); border-radius: 7px; background: var(--canvas); padding: 12px 16px; margin: 20px 0 22px; color: var(--ink); }
.status.running { border-left-color: var(--running); }
.status.attention { border-left-color: var(--attention); }
.status.error { border-left-color: var(--error); }
.status.github { border-left-color: var(--github); }
.status.approval { border-left-color: var(--accent); }
.status.good { border-left-color: var(--good); }
.status > .lead { display: flex; align-items: center; gap: 8px; font-weight: 650; margin-bottom: 4px; }
.status p { margin: 4px 0; }
.status ul { margin: 4px 0; padding-left: 20px; }
.quote { padding: 6px 12px; border-left: 2px solid var(--border); color: var(--muted); overflow-wrap: anywhere; }
.question { font-weight: 600; margin-top: 10px; }
.option { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; border: 1px solid var(--border); border-radius: 6px; padding: 10px 12px; margin: 8px 0; background: var(--panel); }
.option strong { display: block; }
.tag { font-size: 11px; text-transform: uppercase; letter-spacing: .05em; color: var(--accent); font-weight: 650; }
code { font: 12px var(--mono); background: var(--panel); border: 1px solid var(--border); border-radius: 4px; padding: 1px 6px; overflow-wrap: anywhere; }
code.cmd { cursor: pointer; }
code.cmd[data-copied]::after { content: "  copied"; color: var(--good); font-family: system-ui, sans-serif; }
.pipeline { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); list-style: none; margin: 12px 0 14px; padding: 0; text-align: center; }
.step { position: relative; font-size: 12px; color: var(--muted); }
.step:not(:last-child)::after { content: ""; position: absolute; top: 12px; left: 50%; width: 100%; height: 2px; background: var(--track); }
.step.done:not(:last-child)::after { background: var(--good); opacity: .55; }
.step > * { position: relative; z-index: 1; display: block; text-decoration: none; }
.node { display: grid; place-items: center; width: 25px; height: 25px; margin: 0 auto 6px; border-radius: 50%; background: var(--canvas); border: 1px solid var(--track); font-size: 12px; }
.step.done { color: var(--ink); }
.step.done .node { color: var(--good); border-color: var(--good); }
.step.current { font-weight: 700; }
.step.current .node { background: currentColor; border-color: currentColor; }
.step.current .node span { color: var(--panel); }
.step.running { color: var(--running); }
.step.attention { color: var(--attention); }
.step.error { color: var(--error); }
.step.github { color: var(--github); }
.step.approval { color: var(--accent); }
.step.good { color: var(--good); }
.step.idle { color: var(--idle); }
.step .label, .step .time { display: block; }
.step a:hover .label { text-decoration: underline; }
.step .time { font: 11px var(--mono); font-weight: 400; color: var(--muted); min-height: 17px; }
.round { border: 1px solid var(--border); border-radius: 6px; background: var(--canvas); padding: 10px 12px; margin-bottom: 14px; }
.roundsteps { display: flex; gap: 8px; margin-top: 8px; }
.roundsteps span { flex: 1; text-align: center; font-size: 12px; padding: 6px; border: 1px solid var(--border); border-radius: 4px; background: var(--panel); color: var(--muted); }
.roundsteps .done { color: var(--ink); border-color: var(--good); }
.roundsteps .current { color: var(--ink); font-weight: 650; border-color: var(--running); }
.outcome { margin: 0 0 14px; }
.tabs { display: flex; gap: 22px; margin: 16px 0 20px; border-top: 1px solid var(--border); border-bottom: 1px solid var(--border); overflow-x: auto; }
.tabs a { padding: 11px 4px 9px; color: var(--muted); border-bottom: 2px solid transparent; text-decoration: none; white-space: nowrap; }
.tabs a.current { color: var(--accent); border-bottom-color: var(--accent); font-weight: 650; }
.pane h2 { font-size: 15px; font-weight: 650; margin: 0 0 10px; }
.pane h2:not(:first-child) { margin-top: 24px; }
.summary { display: grid; grid-template-columns: 48px 1fr; gap: 8px 12px; max-width: 860px; }
.summary b { font-weight: 650; }
details { border: 1px solid var(--border); background: var(--canvas); border-radius: 6px; padding: 10px 14px; margin: 14px 0; }
summary { cursor: pointer; color: var(--muted); }
.diagram { margin: 12px 0 2px; overflow-x: auto; white-space: pre-wrap; font: 12px var(--mono); color: var(--muted); }
.diagram svg { max-width: 100%; height: auto; }
.pane-head { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; }
.events { list-style: none; margin: 0; padding: 0; }
.events li { display: grid; grid-template-columns: 8px 8.5em 1fr; gap: 12px; align-items: baseline; padding: 5px 0; border-top: 1px solid var(--border); }
.events li:first-child { border-top: none; }
.events time { font: 12px var(--mono); color: var(--muted); }
.events .text { overflow-wrap: anywhere; }
.events .notice .text { font-weight: 600; }
.events .dot { width: 7px; height: 7px; color: var(--track); }
.events .notice .dot { color: var(--accent); }
.kind { font-size: 11px; text-transform: uppercase; letter-spacing: .03em; color: var(--muted); }
.stagefilter { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; }
.stagefilter a { border: 1px solid var(--border); border-radius: 999px; padding: 2px 10px; font-size: 12px; text-decoration: none; color: var(--muted); }
.stagefilter a.current { border-color: var(--accent); color: var(--accent); font-weight: 650; }
.scroll { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; }
th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }
th { color: var(--muted); font-weight: 500; white-space: nowrap; }
td.mono { font: 12px var(--mono); white-space: nowrap; }
.row { display: flex; gap: 12px; align-items: baseline; padding: 7px 0; border-top: 1px solid var(--border); }
.row:first-child { border-top: none; }
.row time { color: var(--muted); font: 12px var(--mono); flex: none; min-width: 7em; }
.group-match { padding: 12px 0; border-top: 1px solid var(--border); }
.group-match:first-child { border-top: none; }
.group-match p { margin: 0 0 4px; }
.matches { list-style: none; margin: 0; padding: 0; }
.matches li { display: flex; gap: 12px; align-items: baseline; padding: 2px 0; }
.matches time { color: var(--muted); font: 12px var(--mono); flex: none; min-width: 8.5em; }
.matches .kind { flex: none; min-width: 4.5em; }
.match { text-decoration: none; }
.match:hover { text-decoration: underline; }
.entry { white-space: pre-wrap; overflow-wrap: anywhere; font: inherit; margin: 0; }
.panel { background: var(--panel); border: 1px solid var(--border); border-radius: 6px; padding: 4px 18px; }
mark { background: var(--mark); color: inherit; border-radius: 2px; padding: 0 2px; }
.plan { max-width: 860px; font-size: 14px; }
.plan > :first-child { margin-top: 0; }
.plan h1 { font-size: 20px; margin: 16px 0 8px; }
.plan h2 { font-size: 16px; margin: 22px 0 6px; }
.plan h3 { font-size: 14px; margin: 16px 0 4px; }
.plan p { margin: 6px 0; }
.plan ul, .plan ol { margin: 4px 0; padding-left: 24px; }
.plan li { margin: 3px 0; }
.plan pre { background: var(--canvas); border: 1px solid var(--border); border-radius: 4px; padding: 8px 12px; overflow-x: auto; }
.plan pre code { border: none; padding: 0; background: none; }
.plan table { width: auto; margin: 8px 0; }
.plan th, .plan td { border: 1px solid var(--border); padding: 4px 10px; }
.plan blockquote { margin: 8px 0; padding-left: 12px; border-left: 2px solid var(--border); color: var(--muted); }
.page { max-width: 960px; margin: 0 auto; padding: 24px 32px 64px; }
.page h1 { font-size: 20px; margin: 12px 0 6px; }
.card { background: var(--panel); border: 1px solid var(--border); border-radius: 6px; padding: 24px 32px; margin: 12px 0; }
.box { border: 1px solid var(--border); border-left: 3px solid var(--error); border-radius: 6px; padding: 12px 16px; margin: 24px; }
.box p { margin: 3px 0; }
@media (max-width: 1000px) {
  .shell { grid-template-columns: 270px minmax(0, 1fr); }
  main { padding: 20px 20px 48px; }
  .stat { padding: 4px 14px; }
}
@media (max-width: 760px) {
  .top { padding: 8px 12px; gap: 6px 10px; }
  .health .extra { display: none; }
  .alerts { padding: 7px 12px; }
  .stats { min-height: 52px; }
  .stat { flex-direction: column; align-items: flex-start; gap: 0; padding: 4px 10px; font-size: 11px; }
  .stat b { font-size: 18px; }
  .shell { display: block; overflow: auto; }
  aside, main { overflow: visible; border-right: none; }
  .shell[data-pane="list"] main, .shell[data-pane="detail"] aside { display: none; }
  .back { display: inline-block; }
  .topline { flex-direction: column; gap: 6px; }
  .topline h1 { font-size: 20px; }
  .pipeline { overflow-x: auto; grid-template-columns: repeat(7, minmax(64px, 1fr)); }
  .tabs { gap: 14px; }
  .events li { grid-template-columns: 8px 6.5em 1fr; }
  .page { padding: 16px 14px 48px; }
  .card { padding: 16px; }
}
"""

SCRIPT = """
const NOTIFIED = "hub-board-notified";
const stored = (store, key, fallback) => JSON.parse(store.getItem(key) || fallback);
const permission = () => ("Notification" in window ? Notification.permission : "unsupported");
const announce = () => {
  document.body.dataset.notify = permission();
  const needs = [...document.querySelectorAll("[data-need]")];
  const told = stored(localStorage, NOTIFIED, "{}");
  const due = Date.now() - NOTIFY_AGAIN_MS;
  const open = {};
  for (const need of needs) {
    const key = need.dataset.need;
    if (permission() === "granted" && (told[key] || 0) <= due) {
      const note = new Notification(need.dataset.title, { body: need.dataset.body, tag: key, renotify: true });
      note.onclick = () => { window.focus(); go(need.dataset.href); };
      told[key] = Date.now();
    }
    if (told[key]) open[key] = told[key];
  }
  localStorage.setItem(NOTIFIED, JSON.stringify(open));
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
const regions = (root) => new Map([...root.querySelectorAll("[data-region]")].map((region) => [region.dataset.region, region]));
const content = (region) => {
  const copy = region.cloneNode(true);
  copy.querySelector("#updated")?.remove();
  copy.querySelectorAll("[data-copied]").forEach((element) => element.removeAttribute("data-copied"));
  copy.querySelectorAll("details[open]").forEach((element) => element.removeAttribute("open"));
  copy.querySelectorAll(".diagram").forEach((element) => element.replaceChildren());
  return copy.innerHTML;
};
const swap = (region, fresh) => {
  const open = [...region.querySelectorAll("details[open][id]")].map((element) => element.id);
  const focused = region.contains(document.activeElement) ? document.activeElement.id : "";
  region.innerHTML = fresh.innerHTML;
  for (const id of open) {
    const element = document.getElementById(id);
    if (element) element.open = true;
  }
  if (focused) document.getElementById(focused)?.focus();
};
const show = (next, pane = "") => {
  const shown = regions(document);
  const fresh = regions(next);
  const sameShape = shown.size === fresh.size && [...shown.keys()].every((name) => fresh.has(name));
  if (!sameShape) {
    document.getElementById("app").innerHTML = next.getElementById("app").innerHTML;
  } else {
    const scrolled = [...document.querySelectorAll("aside, main")].map((pane) => [pane, pane.scrollTop]);
    for (const [name, region] of shown) {
      if (content(region) !== content(fresh.get(name))) swap(region, fresh.get(name));
    }
    for (const [pane, top] of scrolled) pane.scrollTop = top;
    const stamp = document.getElementById("updated");
    if (stamp && next.getElementById("updated")) stamp.textContent = next.getElementById("updated").textContent;
  }
  const shell = document.querySelector(".shell");
  if (shell && pane) shell.dataset.pane = pane === "asked" ? next.querySelector(".shell")?.dataset.pane || "list" : pane;
  document.title = next.title;
  announce();
  draw();
};
const load = async (url) => {
  const response = await fetch(url, { cache: "no-store" });
  return new DOMParser().parseFromString(await response.text(), "text/html");
};
const selected = (url) => new URL(url, location.href).searchParams.get("job");
const busy = () => document.activeElement?.tagName === "INPUT" || !getSelection().isCollapsed;
async function refresh() {
  const url = location.href;
  if (busy() || new URLSearchParams(location.search).get("q")) return;
  try {
    const next = await load(url);
    if (location.href === url && !busy()) show(next);
  } catch (error) {
    const stamp = document.getElementById("updated");
    if (stamp) stamp.textContent = "board unreachable, trying again";
  }
}
async function go(url, push = true, pane = "asked") {
  try {
    const next = await load(url);
    const moved = selected(url) !== selected(location.href);
    if (push) history.pushState(null, "", url);
    show(next, pane);
    if (moved) document.querySelector("main")?.scrollTo(0, 0);
  } catch (error) {
    location.href = url;
  }
}
announce();
draw();
document.addEventListener("click", (event) => {
  const command = event.target.closest("code.cmd");
  if (command) navigator.clipboard.writeText(command.textContent).then(() => { command.dataset.copied = "1"; });
  if (event.target.closest("#notify")) Notification.requestPermission().then(announce);
  const link = event.target.closest("a[data-nav]");
  if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  go(link.href, true, link.closest(".stats, .filters") ? "list" : "asked");
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && event.target.matches?.("code.cmd")) event.target.click();
  if ((event.metaKey || event.ctrlKey) && event.key === "k") {
    event.preventDefault();
    document.querySelector(".search input")?.focus();
  }
});
window.addEventListener("popstate", () => go(location.href, false));
setInterval(refresh, REFRESH_MS);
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


class View(NamedTuple):
    """What the URL selects: the job and its tab, the list filter, the Events tab's stage, a search, or the reviews panel."""

    job: str = ""
    tab: str = "overview"
    show: str = "all"
    stage: str = ""
    query: str = ""
    panel: str = ""


def view_of(query_string: str) -> View:
    """The view a URL's query asks for; a value the board doesn't know falls back to the default."""
    asked = {name: values[0].strip() for name, values in urllib.parse.parse_qs(query_string).items()}
    view = View(**{field: asked.get(param, "") for field, param in VIEW_PARAMS})
    return view._replace(
        tab=view.tab if view.tab in dict(TABS) else View().tab,
        show=view.show if view.show in LIST_FILTERS else View().show,
        stage=view.stage if view.stage in dict(STAGES) else "",
        panel=view.panel if view.panel == REVIEWS_PANEL else "",
    )


def href(view: View, **changes) -> str:
    """The escaped URL of the view with these changes; a default value stays out of it."""
    target, default = view._replace(**changes), View()
    pairs = [(param, getattr(target, field)) for field, param in VIEW_PARAMS if getattr(target, field) != getattr(default, field)]
    return escape("/?" + urllib.parse.urlencode(pairs)) if pairs else "/"


def job_href(view: View, job_id: str, tab: str = "overview", stage: str = "") -> str:
    return href(view, job=job_id, tab=tab, stage=stage, query="", panel="")


def nav(url: str, body: str, classes: str = "", current: bool = False, element_id: str = "") -> str:
    """A link inside the board: the page script follows it without a reload, and it still works as a plain link."""
    names = " ".join(filter(None, (classes, "current" if current else "")))
    attributes = (f' id="{escape(element_id)}"' if element_id else "") + (f' class="{names}"' if names else "") + (' aria-current="true"' if current else "")
    return f'<a data-nav href="{url}"{attributes}>{body}</a>'


def markdown_html(text: str) -> str:
    return Markdown().render(text)


def plan_text(job: dict) -> str:
    """The job's plan without the header /handoff wrote; empty when the file is gone."""
    return hub.HEADER.sub("", hub.read_text(job["plan"]), count=1)


def plan_url(job: dict) -> str:
    return "/plan/" + urllib.parse.quote(job["id"], safe="")


def kept_files(job: dict, suffix: str) -> list:
    """The files the hub kept in the job's run folder with this suffix, oldest first."""
    return sorted((hub.RUNS_DIR / job["id"]).glob(f"*-{suffix}.md"))


def report_path(job: dict) -> Optional[Path]:
    """The job's latest review report, as the hub kept it in the run folder."""
    reports = kept_files(job, "review")
    return reports[-1] if reports else None


def report_link(job: dict) -> str:
    return f'<a href="/report/{urllib.parse.quote(job["id"], safe="")}" target="_blank">review report</a>'


def stamp(epoch: float) -> str:
    moment = datetime.fromtimestamp(epoch)
    return moment.strftime("%H:%M") if moment.date() == datetime.now().date() else moment.strftime("%b %d %H:%M")


def command(text: str) -> str:
    return f'<code class="cmd" tabindex="0" title="Click to copy">{escape(text)}</code>'


def chip(kind: str, text: str, classes: str = "") -> str:
    return f'<span class="chip {kind}{" " + classes if classes else ""}"><span class="dot"></span>{escape(text)}</span>'


def counted(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


def modified(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def changed_since(epoch: float, paths) -> bool:
    return any(modified(path) > epoch for path in paths)


def is_finished(job: dict) -> bool:
    return job["state"] == hub.MERGED


def job_stage(job: dict) -> str:
    """The stage the job stands on; a finished job stands on its last one."""
    if is_finished(job):
        return STAGES[-1][0]
    return STAGE_OF_STATE[job["waiting"]["from"] if job["state"] == hub.WAITING else job["state"]]


def clears_itself(job: dict) -> bool:
    """True for a block the hub lifts without the user: a usage limit, the first Docker block, or the first network failure."""
    hold = job["hold"]
    if not hold or hold["kind"] != "blocked":
        return False
    if hold["on"] == "docker":
        return not hub.docker_retried(job)
    return hold["on"] == "usage_limit" or (hold["on"] == "network" and not job["network_retried"])


def job_needs(job: dict) -> Optional[tuple]:
    """What the job needs from the user, as (kind, text, command), or None. A block that clears itself needs nothing."""
    hold, waiting = job["hold"], job["waiting"]
    if hold and hold["kind"] == "decision":
        questions = " ".join(hub.question_text(number, question) for number, question in enumerate(hold["questions"], 1))
        return "attention", questions, f"decide {job['id']} <answer>"
    if hold and not clears_itself(job):
        return "attention", f"blocked on {hold['on']}: {hold['detail']}", f"go {job['id']}"
    if waiting:
        return "error", waiting["reason"], f"go {job['id']}"
    if job["state"] == hub.DONE:
        return "good", f"PR #{job['pr']['number']} is ready and approved", f"merge {job['id']}"
    return None


def job_status(job: dict) -> tuple:
    """The job's state as (kind, label): the kind picks the colour, the label says it in words."""
    hold = job["hold"]
    if is_finished(job):
        return "idle", "Merged or closed"
    if job["spoke"]:
        return "running", f"Running: {job['spoke']['role']}"
    if hold and hold["kind"] == "decision":
        return "attention", "Decision required"
    if hold:
        return "attention", f"Blocked: {hold['on'].replace('_', ' ')}"
    if job["waiting"]:
        return "error", "Intervention required"
    if job["paused"]:
        return "idle", "Paused"
    if job["state"] == hub.PR_OPEN:
        return "github", "Open"
    if job["state"] == hub.READY:
        return "approval", "Awaiting approval" if hub.lacks_approval(job) else "Merge blocked by GitHub"
    if job["state"] == hub.DONE:
        return "good", "Ready to merge"
    if job["next_run"]:
        return "idle", f"Next: {job['next_run']['role']}"
    return "idle", "Queued"


def job_wait(job: dict) -> str:
    """One short line on what the job does or waits for, for its row in the list."""
    hold, waiting, spoke = job["hold"], job["waiting"], job["spoke"]
    if is_finished(job):
        return f"started {stamp(job['created'])}"
    if spoke:
        return hub.minutes(hub.now() - spoke["started"])
    if hold and hold["kind"] == "decision":
        return counted(len(hold["questions"]), "question")
    if hold:
        return hub.one_line(hold["detail"], ROW_CHARS)
    if waiting:
        return hub.one_line(waiting["reason"], ROW_CHARS)
    if job["state"] in hub.ON_GITHUB:
        return first_wait(job["pr"].get("waiting_on") or [])
    return "waits for the checkout" if job["next_run"] else ""


def first_wait(waits: list) -> str:
    if not waits:
        return ""
    return hub.one_line(waits[0], ROW_CHARS) + (f" +{len(waits) - 1}" if len(waits) > 1 else "")


def job_group(job: dict) -> str:
    """The one group the job is listed under: what needs the user comes before what runs, then GitHub, then the rest."""
    if is_finished(job):
        return "history"
    if job_needs(job):
        return "needs"
    if job["spoke"]:
        return "running"
    return "github" if job["state"] in hub.ON_GITHUB else "queued"


def needs_user(job: dict) -> bool:
    needs = job_needs(job)
    return bool(needs) and needs[0] != "good"


LIST_FILTERS = {
    "all": lambda job: True,
    "active": lambda job: job_group(job) in ("needs", "running", "queued"),
    "working": lambda job: bool(job["spoke"]),
    "needs": needs_user,
    "open": lambda job: job_group(job) == "github",
    "history": is_finished,
}


def listed_jobs(state: dict, show: str) -> list:
    """The jobs the list shows, in the order it shows them: by group, then the hub's order; finished jobs newest first."""
    finished = sorted(filter(is_finished, state["jobs"].values()), key=lambda job: job["created"], reverse=True)[:DONE_JOBS]
    order = [key for key, _ in GROUPS]
    jobs = sorted(hub.ordered_jobs(state), key=lambda job: order.index(job_group(job))) + finished
    return [job for job in jobs if LIST_FILTERS[show](job)]


def selected_job(state: dict, view: View, listed: list) -> tuple:
    """The job the detail pane shows and a note when it is not the one the URL names: (job or None, note)."""
    if view.job in state["jobs"]:
        return state["jobs"][view.job], ""
    fallback = (listed or listed_jobs(state, "all") or listed_jobs(state, "history") or [None])[0]
    if not view.job:
        return fallback, ""
    return fallback, f"{view.job} is not on the board" + (f": showing {fallback['id']} instead." if fallback else ".")


def job_runs(job: dict) -> list:
    """The job's finished spoke runs, oldest first, as the hub recorded them in runs.jsonl."""
    lines = hub.read_text(str(hub.RUNS_DIR / job["id"] / "runs.jsonl")).splitlines()
    return [run for run in map(hub.session_output, lines) if run]


def role_seconds(job: dict) -> dict:
    """How long each role has worked on the job: its finished runs plus the running spoke."""
    seconds = {}
    for run in job_runs(job):
        seconds[run["role"]] = seconds.get(run["role"], 0) + run["ended"] - run["started"]
    if job["spoke"]:
        role = job["spoke"]["role"]
        seconds[role] = seconds.get(role, 0) + hub.now() - job["spoke"]["started"]
    return seconds


def job_round(job: dict) -> Optional[tuple]:
    """The round the job is in when it went back to an earlier stage, as (stage it returns to, label), or None.

    A job with a PR that is developing again is still at its PR; one the reviewer sent back to the developer is still in review.
    """
    stage = job_stage(job)
    if is_finished(job) or stage not in dict(ROUND_STEPS):
        return None
    if job["pr"]:
        return "pr", f"Fixing PR feedback, round {job['rounds']['pr']}"
    if job["rounds"]["review"] and stage == "developer":
        return "reviewer", f"Fixing review findings, round {job['rounds']['review']}"
    return None


def round_reason(job: dict, anchor: str, events: list) -> str:
    """Why the round started: the PR problem the hub sent to the developer, from the job's events."""
    if anchor == "reviewer":
        return "the reviewer asked for fixes"
    found = (ROUND_EVENT.match(event["summary"]) for event in reversed(events))
    return next((match[1] for match in found if match), "feedback on the PR")


def round_track(job: dict, events: list) -> str:
    """The steps of the current round, shown under the stage the job returns to.

    A PR round has no review step: a job an older hub left on the review stage with a PR is at its push.
    """
    current = job_round(job)
    if not current:
        return ""
    anchor, label = current
    steps = PR_ROUND_STEPS if anchor == "pr" else REVIEW_ROUND_STEPS
    keys = [key for key, _ in steps]
    position = keys.index(job_stage(job)) if job_stage(job) in keys else len(steps) - 1
    if job["next_run"] and job["next_run"]["role"] == hub.PUBLISH:
        position = len(steps) - 1
    kinds = ("done" if index < position else "todo" if index > position else "current" for index in range(len(steps)))
    path = "".join(f'<span class="{kind}">{name}</span>' for kind, (_, name) in zip(kinds, steps))
    reason = escape(round_reason(job, anchor, events))
    return f'<div class="round"><p><strong>{label}</strong> · {reason}</p><div class="roundsteps">{path}</div></div>'


def job_outcome(events: list) -> str:
    """How a finished job ended, as the hub's last `finished` event says it; empty when the event is gone."""
    found = (FINISHED_EVENT.match(event["summary"]) for event in reversed(events))
    return next((match[1] for match in found if match), "")


def stage_kinds(job: dict, outcome: str = "") -> list:
    """Each stage as done, current or todo. A job in a fix round stands on the stage it returns to; a closed PR never reached Ready."""
    keys = [key for key, _ in STAGES]
    if is_finished(job):
        reached = keys.index("ready") if "closed" in outcome else len(keys)
        return ["done" if index < reached else "todo" for index in range(len(keys))]
    current_round = job_round(job)
    current = keys.index(current_round[0] if current_round else job_stage(job))
    if job["state"] == hub.DONE:
        return ["done"] * len(keys)
    return ["done" if index < current else "todo" if index > current else "current" for index in range(len(keys))]


def pipeline(job: dict, view: View, events: list) -> str:
    """The seven stages with the minutes each role worked; a stage with events links to them in the Events tab."""
    kind, _ = job_status(job)
    seconds = role_seconds(job)
    with_events = {stage for stage, _ in staged_events(events)}
    marks = {"done": "✓", "current": "●", "todo": "·"}
    steps = []
    for (key, label), reached in zip(STAGES, stage_kinds(job, job_outcome(events))):
        took = hub.minutes(seconds[key]) if key in seconds else ""
        inner = f'<span class="node"><span>{marks[reached]}</span></span><span class="label">{label}</span><span class="time">{took}</span>'
        body = nav(job_href(view, job["id"], "events", key), inner) if key in with_events else f"<span>{inner}</span>"
        colour = f" {kind}" if reached == "current" else ""
        steps.append(f'<li class="step {reached}{colour}" data-stage="{key}">{body}</li>')
    return f'<p class="eyebrow">Lifecycle</p><ol class="pipeline">{"".join(steps)}</ol>'


def mini_lifecycle(job: dict) -> str:
    if is_finished(job):
        return ""
    kind, _ = job_status(job)
    segments = "".join(f'<i class="{reached}"></i>' for reached in stage_kinds(job))
    return f'<span class="mini {kind}">{segments}</span>'


def job_row(job: dict, view: View, selected: Optional[dict]) -> str:
    kind, label = job_status(job)
    chosen = bool(selected) and selected["id"] == job["id"] and not view.query and not view.panel
    wait = job_wait(job)
    body = (
        f'<span class="ident"><span class="dot {kind}"></span>{escape(job["id"])} · {escape(job["repo"])}</span>'
        f'<span class="name">{escape(job["title"])}</span>'
        f'<span class="line"><span class="state {kind}">{escape(label)}</span><span class="why" title="{escape(wait)}">{escape(wait)}</span></span>'
        f"{mini_lifecycle(job)}"
    )
    return nav(job_href(view, job["id"]), body, "job selected" if chosen else "job", chosen, f"row-{job['id']}")


def review_watch_status() -> tuple:
    """Review-watch's state as (kind, short label, sentence); it is a separate tool, so the board only reads its files."""
    state_path = REVIEW_WATCH_HOME / "state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    if not hub.running_pid(REVIEW_WATCH_HOME / "poll.pid", "poll.py"):
        return "idle", "off", "not running: type /review-watch in the control session"
    if time.time() < state.get("paused_until", 0):
        return "attention", "paused", f"paused until {hub.clock(state['paused_until'])}"
    return "good", "running", "watching for review requests every 10 minutes"


def list_region(state: dict, view: View, listed: list, selected: Optional[dict]) -> str:
    open_jobs = hub.ordered_jobs(state)
    tabs = "".join(nav(href(view, show=key), name, current=view.show == key) for key, name in LIST_TABS)
    groups = []
    for key, name in GROUPS:
        rows = [job_row(job, view, selected) for job in listed if job_group(job) == key]
        if rows:
            groups.append(f'<section class="group group-{key}"><h3>{name} · {len(rows)}</h3>{"".join(rows)}</section>')
    if view.show == "history":
        empty = '<p class="empty">No merged or closed jobs yet.</p>'
    elif not open_jobs:
        empty = '<p class="empty">No open jobs. Plan a ticket in a planner session, then run <code>/handoff KEY</code>.</p>'
    else:
        empty = '<p class="empty">No job matches this filter.</p>'
    kind, short, _ = review_watch_status()
    watch = nav(href(View(show=view.show), panel=REVIEWS_PANEL), f'<span>Review-watch</span><span class="{kind}">{short}</span>', current=bool(view.panel))
    return (
        f'<div class="aside-title"><h2>Jobs</h2><span class="small">{len(open_jobs)} open</span></div>'
        f'<div class="filters">{tabs}</div>{"".join(groups) or empty}<div class="aside-foot">{watch}</div>'
    )


def stats_region(state: dict, view: View) -> str:
    """The strip: each count is the number of rows its filter lists."""
    counts = (("all", "All"), ("working", "Working"), ("needs", "Needs you"), ("open", "Open"))
    return "".join(
        nav(href(view, show=key), f"<b>{len(listed_jobs(state, key))}</b>{name}", f"stat stat-{key}", view.show == key)
        for key, name in counts
    )


def hub_health() -> tuple:
    running, age = hub.running_pid(hub.PID_PATH, "hub.py"), hub.heartbeat_age()
    if not running:
        return "error", "Hub stopped: run /hub in the control session"
    if age is not None and age > hub.STALE_SECONDS:
        return "attention", f"Hub silent for {hub.minutes(age)}"
    return "good", "Hub running"


def health_region() -> str:
    """The header's right side: the hub, review-watch, the browser-notification switch and the time of this render."""
    watch_kind, watch_short, _ = review_watch_status()
    notify = (
        '<button type="button" id="notify">Notify me in the browser</button><span class="notify-on extra">notifications on</span>'
        '<span class="notify-denied extra">notifications blocked in the browser settings</span>'
    )
    updated = f'<span class="extra" id="updated">updated {datetime.now():%H:%M:%S}</span>'
    return chip(*hub_health()) + chip(watch_kind, f"Review-watch {watch_short}", "extra") + notify + updated


def alerts_region(state: dict) -> str:
    """Warnings that hold for the whole board: stale code, a paused hub, a usage limit, a history index that failed or went silent."""
    alerts = []
    if hub.running_pid(hub.PID_PATH, "hub.py") and changed_since(modified(hub.PID_PATH), [HUB_CODE]):
        alerts.append(chip("attention", "the hub runs an older hub.py: stop it, then run /hub"))
    if changed_since(STARTED, BOARD_CODE):
        alerts.append(chip("attention", "the board runs older code: run /hub board"))
    if state["paused"]:
        alerts.append(chip("attention", "hub paused: type go to resume"))
    if time.time() < state["limit_until"]:
        alerts.append(chip("attention", f"usage limit until {hub.clock(state['limit_until'])}"))
    if INDEX_STATUS["error"]:
        alerts.append(chip("error", f"history index: {INDEX_STATUS['error']}"))
    elif index_silence() > INDEX_STALE_SECONDS:
        alerts.append(chip("error", f"history index: no pass for {hub.minutes(index_silence())}: run /hub board"))
    return "".join(alerts)


def needs_region(state: dict) -> str:
    """One hidden element per job that needs the user; the page script sends a browser notification for each new one, and again every NOTIFY_AGAIN_SECONDS while it stays."""
    marks = []
    for job in hub.ordered_jobs(state):
        needs = job_needs(job)
        if needs:
            kind, text, _ = needs
            marks.append(
                f'<span data-need="{escape(job["id"])}:{kind}:{zlib.crc32(text.encode())}" data-href="{job_href(View(), job["id"])}" '
                f'data-title="{escape(NEEDS_TITLES[kind])}: {escape(job["id"])}" data-body="{escape(hub.one_line(text, NOTICE_CHARS))}"></span>'
            )
    return "".join(marks)


def ask_html(job: dict, number: int, ask: dict, alone: bool) -> str:
    """One structured question: its evidence and its options, the recommended one first; a lone question's options copy a whole command."""
    options = sorted(ask.get("options") or [], key=lambda option: option.get("label") != ask.get("recommended"))
    rows = []
    for option in options:
        label = hub.one_line(option.get("label", ""))
        tag = '<span class="tag">Recommended</span>' if label and option.get("label") == ask.get("recommended") else ""
        copy = command(f"decide {job['id']} {label}") if alone and label else ""
        rows.append(f'<div class="option"><div>{tag}<strong>{escape(label)}</strong><span class="small">{escape(option.get("effect", ""))}</span></div>{copy}</div>')
    evidence = f'<p class="small">Evidence: {escape(ask["evidence"])}</p>' if ask.get("evidence") else ""
    return f'<p class="question">{number}. {escape(ask.get("question", ""))}</p>{evidence}{"".join(rows)}'


def decision_body(job: dict) -> str:
    """The questions a spoke asks. The browser sends nothing: each command is copied and typed in the control session."""
    hold = job["hold"]
    asks = hub.structured_asks(hold)
    alone = len(hold["questions"]) == 1
    if asks:
        questions = "".join(ask_html(job, number, ask, alone) for number, ask in enumerate(asks, 1))
    else:
        questions = "".join(f'<p class="question">{escape(question)}</p>' for question in hold["questions"])
    answer = "<answer>" if alone else "; ".join(f"{number}: <answer>" for number in range(1, len(hold["questions"]) + 1))
    typed = command(f"decide {job['id']} {answer}")
    return f'{questions}<p class="muted">Pick your answer from the menu in the control session, or type {typed} there.</p>'


def pr_body(job: dict) -> str:
    """What the PR waits on, as the hub's last poll of GitHub found it; nothing listed means nothing known, not all green."""
    waits = job["pr"].get("waiting_on") or []
    ready_wait = "It waits for an approval; it cannot merge before that." if hub.lacks_approval(job) else "It is approved, but GitHub does not allow the merge yet."
    lead = {
        hub.PR_OPEN: "The PR is open on GitHub.",
        hub.READY: f"Green build, no open review thread, no conflict, no base migration missing. {ready_wait}",
        hub.DONE: f"Ready and approved. Type {command('merge ' + job['id'])} in the control session.",
    }[job["state"]]
    waiting = f'<p>Waiting on:</p><ul class="waits">{"".join(f"<li>{escape(wait)}</li>" for wait in waits)}</ul>' if waits else ""
    note = f'<p class="muted">{escape(job["pr"]["note"])}.</p>' if job["pr"].get("note") else ""
    return f"<p>{lead}</p>{waiting}{note}"


def status_body(job: dict, events: list) -> str:
    hold, waiting, spoke = job["hold"], job["waiting"], job["spoke"]
    if is_finished(job):
        return f"<p>{escape(job_outcome(events) or 'Its PR was merged or closed.')}</p>"
    if spoke:
        message = hub.latest_progress(spoke["session_id"], MESSAGE_CHARS)
        line = f'<p>The <strong>{escape(spoke["role"])}</strong> has been working for {hub.minutes(hub.now() - spoke["started"])}.</p>'
        return line + (f'<p class="quote">{escape(message)}</p>' if message else "")
    if hold and hold["kind"] == "decision":
        return decision_body(job)
    if hold:
        plan = "" if clears_itself(job) else f'<p class="muted">Fix it, then type {command("go " + job["id"])} in the control session.</p>'
        waits = f"<p>{escape(hub.block_plan(job, hold))}</p>" if clears_itself(job) else ""
        return f"<p>{escape(hold['detail'])}</p>{waits}{plan}"
    if waiting:
        effect = escape(hub.go_effect(waiting["next_run"]))
        commands = f'{command("go " + job["id"])} {effect}; {command("requeue " + job["id"])} starts over'
        return f'<p>{escape(waiting["reason"])}</p><p class="muted">In the control session: {commands}.</p>'
    if job["state"] in hub.ON_GITHUB:
        return pr_body(job)
    if job["next_run"]:
        return f'<p class="muted">Next: the {escape(job["next_run"]["role"])}, once the checkout is free.</p>'
    return '<p class="muted">It starts when the hub has a free checkout for its repo.</p>'


def status_panel(job: dict, events: list) -> str:
    kind, label = job_status(job)
    paused = f'<p class="muted">Paused: {command("go " + job["id"])} resumes it.</p>' if job["paused"] else ""
    return f'<div class="status {kind}"><p class="lead {kind}"><span class="dot"></span><span>{escape(label)}</span></p>{status_body(job, events)}{paused}</div>'


def job_head(job: dict) -> str:
    parts = [f"started {stamp(job['created'])}"]
    parts += [counted(job["rounds"][key], f"{name} fix round") for key, name in (("review", "review"), ("pr", "PR")) if job["rounds"][key]]
    parts.append(f"branch <code>{escape(job['branch'])}</code>")
    parts.append(f'<a href="{plan_url(job)}" target="_blank">plan</a>')
    if report_path(job):
        parts.append(report_link(job))
    pr = f'<a class="button" href="{escape(job["pr"]["url"])}">PR #{job["pr"]["number"]} ↗</a>' if job["pr"] else ""
    return (
        f'<div class="topline"><div><p class="eyebrow">{escape(job["id"])} / {escape(job["repo"])}</p>'
        f'<h1>{escape(job["title"])}</h1><p class="meta">{" · ".join(parts)}</p></div>{pr}</div>'
    )


def event_rows(events: list, notices: set) -> str:
    rows = []
    for stage, event in events:
        noticed = event["source"] in notices
        kind = "notice" if noticed else "event"
        rows.append(
            f'<li class="{kind}" data-stage="{stage}"><span class="dot" title="{kind}"></span>'
            f'<time>{stamp(event["at"])}</time><span class="text">{escape(event["summary"])}</span></li>'
        )
    return f'<ol class="events">{"".join(rows)}</ol>'


def notice_sources() -> set:
    """The history keys of the events.log lines that are notices; a line the log no longer holds counts as an ordinary event."""
    if not hub.EVENTS_PATH.exists():
        return set()
    sources, position = set(), 0
    for raw in hub.EVENTS_PATH.read_bytes().splitlines(keepends=True):
        match = EVENT_LINE.match(raw.decode(errors="replace").rstrip("\n"))
        if match and match[2] == hub.NOTICE:
            sources.add(f"event:{match[1]}:{position}")
        position += len(raw)
    return sources


def overview_pane(job: dict, view: View, events: list) -> str:
    """Why the change exists and what it does, as the documenter wrote it, then the latest events."""
    tldr = job.get("tldr")
    if tldr:
        summary = f'<div class="summary"><b>Why</b><span>{escape(tldr["motivation"])}</span><b>Fix</b><span>{escape(tldr["fix"])}</span></div>'
        diagram = (
            f'<details id="diagram-{escape(job["id"])}"><summary>Implementation diagram</summary>'
            f'<div class="diagram" data-source="{escape(tldr["diagram"])}"></div></details>'
            if tldr["diagram"]
            else ""
        )
    else:
        summary, diagram = '<p class="empty">No summary yet: the documenter writes it when it finishes.</p>', ""
    latest = list(reversed(staged_events(events)))[:RECENT_EVENTS]
    all_events = nav(job_href(view, job["id"], "events"), f"All {counted(len(events), 'event')}")
    activity = event_rows(latest, notice_sources()) if latest else '<p class="empty">No events yet.</p>'
    return f'<h2>Change summary</h2>{summary}{diagram}<div class="pane-head"><h2>Recent activity</h2>{all_events}</div>{activity}'


def plan_pane(job: dict) -> str:
    text = plan_text(job)
    link = f'<a href="{plan_url(job)}" target="_blank">open on its own page</a>'
    if not text.strip():
        return f'<h2>Plan</h2><p class="empty">The plan file {escape(job["plan"])} is gone.</p>'
    return f'<div class="pane-head"><h2>Approved plan</h2>{link}</div><article class="plan">{markdown_html(text)}</article>'


def kept_article(path: Path) -> str:
    return f'<article class="plan">{markdown_html(path.read_text(errors="replace"))}</article>'


def review_pane(job: dict) -> str:
    """The review reports and the drafted PR replies the hub kept in the run folder: the latest open, the earlier ones folded."""
    reports, replies = kept_files(job, "review"), kept_files(job, "replies")
    if not reports and not replies:
        return '<h2>Review</h2><p class="empty">No review report yet: the reviewer writes one when it finishes.</p>'
    parts = []
    if reports:
        parts.append(f'<div class="pane-head"><h2>Latest review report</h2>{report_link(job)}</div><p class="small">{escape(reports[-1])}</p>{kept_article(reports[-1])}')
    for path in reversed(reports[:-1]):
        parts.append(f'<details id="kept-{escape(job["id"])}-{escape(path.stem)}"><summary>Earlier report {escape(path.name)}</summary>{kept_article(path)}</details>')
    if replies:
        parts.append("<h2>Drafted PR replies</h2>")
    for path in reversed(replies):
        parts.append(f'<details id="kept-{escape(job["id"])}-{escape(path.stem)}"><summary>{escape(path)}</summary>{kept_article(path)}</details>')
    return "".join(parts)


def entry_link(connection: sqlite3.Connection, source: str, text: str) -> str:
    row = connection.execute("SELECT id FROM entries WHERE source = ?", (source,)).fetchone()
    return f'<a href="/entry/{row["id"]}" target="_blank">{escape(text)}</a>' if row else ""


def run_row(connection: sqlite3.Connection, run: dict) -> str:
    models = ", ".join(sorted(run.get("model_usage") or {})) or "—"
    outcome = escape(run["status"]) + (" · resumed session" if run.get("resumed") else "")
    links = filter(None, (entry_link(connection, f"run:{run['job']}:{run['seq']}", "result"), entry_link(connection, f"session:{run['session_id']}", "session")))
    summary = f'<span class="small">{escape(hub.one_line(run.get("summary", ""), SUMMARY_CHARS))}</span>'
    return (
        f'<tr><td class="mono">{run["seq"]}</td><td>{escape(run["role"])}</td><td>{escape(models)}</td><td class="mono">{stamp(run["started"])}</td>'
        f'<td class="mono">{hub.minutes(run["ended"] - run["started"])}</td><td>{outcome}<br>{summary}</td><td>{" · ".join(links)}</td></tr>'
    )


def runs_pane(connection: sqlite3.Connection, job: dict) -> str:
    """Every spoke run of the job, oldest first, and the time each role worked. It shows no costs."""
    rows = [run_row(connection, run) for run in job_runs(job)]
    spoke = job["spoke"]
    if spoke:
        rows.append(
            f'<tr><td class="mono">{spoke["seq"]}</td><td>{escape(spoke["role"])}</td><td>—</td><td class="mono">{stamp(spoke["started"])}</td>'
            f'<td class="mono">{hub.minutes(hub.now() - spoke["started"])}</td><td class="running">running</td><td></td></tr>'
        )
    if not rows:
        return '<h2>Runs</h2><p class="empty">No spoke has run yet.</p>'
    seconds = role_seconds(job)
    totals = " · ".join(f"{label} {hub.minutes(seconds[key])}" for key, label in ROUND_STEPS if key in seconds)
    head = "<tr><th>#</th><th>Role</th><th>Model</th><th>Started</th><th>Duration</th><th>Outcome</th><th>History</th></tr>"
    return f'<h2>Runs</h2><p class="muted">Time worked: {totals}</p><div class="scroll"><table><thead>{head}</thead><tbody>{"".join(rows)}</tbody></table></div>'


def events_pane(job: dict, view: View, events: list) -> str:
    """The job's whole history, oldest first, as the log has it but without costs; a notice is one the control session showed."""
    staged = staged_events(events)
    if not staged:
        return '<h2>Events</h2><p class="empty">No events yet.</p>'
    present = {stage for stage, _ in staged}
    filters = nav(job_href(view, job["id"], "events"), "All", current=not view.stage) + "".join(
        nav(job_href(view, job["id"], "events", key), label, current=view.stage == key) for key, label in STAGES if key in present
    )
    shown = [(stage, event) for stage, event in staged if not view.stage or stage == view.stage]
    count = f'<span class="small">{counted(len(shown), "event")} · bold with a filled dot is a notice</span>'
    body = event_rows(shown, notice_sources()) if shown else '<p class="empty">No events in this stage.</p>'
    return f'<div class="pane-head"><h2>Events</h2>{count}</div><div class="stagefilter">{filters}</div>{body}'


def tab_pane(connection: sqlite3.Connection, job: dict, view: View, events: list) -> str:
    if view.tab == "plan":
        return plan_pane(job)
    if view.tab == "review":
        return review_pane(job)
    if view.tab == "runs":
        return runs_pane(connection, job)
    if view.tab == "events":
        return events_pane(job, view, events)
    return overview_pane(job, view, events)


def job_detail(connection: sqlite3.Connection, job: dict, view: View) -> str:
    events = job_events(connection, job["id"])
    tabs = "".join(nav(job_href(view, job["id"], key), name, current=view.tab == key, element_id=f"tab-{key}") for key, name in TABS)
    return (
        f"{job_head(job)}{status_panel(job, events)}{pipeline(job, view, events)}{round_track(job, events)}"
        f'<nav class="tabs" aria-label="Job details">{tabs}</nav><section class="pane">{tab_pane(connection, job, view, events)}</section>'
    )


def reviews_detail(connection: sqlite3.Connection) -> str:
    """Review-watch's queue and today's reviews. Review-watch is a separate tool: the board reads its files and changes nothing."""
    state_path = REVIEW_WATCH_HOME / "state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    kind, _, sentence = review_watch_status()
    queue = list(state.get("queue", {}))
    queued = "".join(f'<div class="row"><span class="kind">queued</span><a href="{escape(url)}">{escape(url)}</a></div>' for url in queue)
    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    reviews = "".join(
        f'<div class="row"><time>{stamp(row["at"])}</time><span><a href="{escape(row["url"])}">{escape(row["ref"])}</a>'
        f' <span class="muted">{escape(row["summary"])}</span></span></div>'
        for row in reviews_since(connection, midnight)
    )
    body = queued + reviews or '<div class="empty">No reviews today yet.</div>'
    return (
        f'<p class="eyebrow">Review-watch</p><div class="topline"><h1>Reviews of other people\'s PRs</h1></div>'
        f'<div class="status {kind}"><p class="lead {kind}"><span class="dot"></span><span>Review-watch {escape(sentence)}</span></p>'
        f'<p class="muted">Earlier reviews are in the search.</p></div><div class="panel">{body}</div>'
    )


def highlighted(snippet: str) -> str:
    return escape(snippet).replace("\x02", "<mark>").replace("\x03", "</mark>")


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
        links.append(nav(job_href(View(), job_id), "open"))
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
    return f'<div class="group-match"><p>{group_heading(connection, state, rows)}</p><ol class="matches">{matches}</ol>{more}</div>'


def results_detail(connection: sqlite3.Connection, state: dict, text: str) -> str:
    groups = search_groups(connection, text)
    back = nav("/", "back to the board")
    if not groups:
        return f'<p class="eyebrow">Search</p><div class="panel empty">Nothing matches “{escape(text)}”. {back}</div>'
    reviews = sum(1 for rows in groups if rows[0]["kind"] == "review")
    count = f"{counted(len(groups) - reviews, 'job')}, {counted(reviews, 'review')}"
    body = "".join(group_html(connection, state, rows) for rows in groups)
    return f'<p class="eyebrow">Search · {count} match “{escape(text)}” · {back}</p><div class="panel">{body}</div>'


def detail_region(connection: sqlite3.Connection, state: dict, view: View, job: Optional[dict], note: str) -> str:
    back = nav(href(View(show=view.show)), "← Jobs", "back button")
    if view.query:
        return back + results_detail(connection, state, view.query)
    if view.panel:
        return back + reviews_detail(connection)
    said = f'<p class="note">{escape(note)}</p>' if note else ""
    if not job:
        return f'{back}{said}<p class="empty">No job to show. Plan a ticket in a planner session, then run <code>/handoff KEY</code>.</p>'
    return back + said + job_detail(connection, job, view)


def document(title: str, body: str, script: str = "") -> str:
    return (
        f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{escape(title)}</title><style>{STYLE}</style></head>"
        f"<body>{body}" + (f"<script>{script}</script>" if script else "") + "</body></html>"
    )


def top_bar(query: str, health: str) -> str:
    search_box = (
        f'<form class="search" action="/" method="get"><input type="search" name="q" value="{escape(query)}" aria-label="Search the history" '
        'placeholder="Search jobs, events, sessions and reviews: ABC-551, a PR URL, a word"></form>'
    )
    return f'<header class="top"><a class="wordmark" href="/">agentic</a>{search_box}<div class="health" data-region="health">{health}</div></header>'


def page(connection: sqlite3.Connection, view: View = View()) -> str:
    """The console: header, counts, the job list and the selected job, a search result or review-watch. It shows no costs."""
    state = hub.load_state()
    listed = listed_jobs(state, view.show)
    job, note = selected_job(state, view, listed)
    pane = "detail" if view.job or view.query or view.panel else "list"
    body = (
        f'{top_bar(view.query, health_region())}<div class="alerts" data-region="alerts">{alerts_region(state)}</div>'
        f'<nav class="stats" data-region="stats" aria-label="Job counts">{stats_region(state, view)}</nav>'
        f'<div class="shell" data-pane="{pane}"><aside><div data-region="list">{list_region(state, view, listed, job)}</div></aside>'
        f'<main><div class="workspace" data-region="detail">{detail_region(connection, state, view, job, note)}</div></main></div>'
        f'<div hidden data-region="needs">{needs_region(state)}</div>'
    )
    needing = sum(1 for open_job in hub.ordered_jobs(state) if job_needs(open_job))
    title = f"({needing}) Agent hub" if needing else "Agent hub"
    return document(title, f'<div id="app">{body}</div>', reload_script())


def reload_script() -> str:
    return SCRIPT.replace("REFRESH_MS", str(REFRESH_SECONDS * 1000)).replace("NOTIFY_AGAIN_MS", str(NOTIFY_AGAIN_SECONDS * 1000))


def error_page(error: Exception) -> str:
    """A page for a render that raised; it carries the reload script, so the board comes back by itself."""
    box = (
        '<div class="box"><p><strong>The board could not render</strong></p>'
        f'<p>{escape(hub.describe(error))}</p><p class="muted">It tries again every {REFRESH_SECONDS} s.</p></div>'
    )
    return document("Agent hub", f'<div id="app">{top_bar("", "")}{box}</div>', reload_script())


def standalone(title: str, body: str) -> str:
    """A page that doesn't reload, so it reads like a document."""
    return document(title, f'<div class="page">{body}</div>')


def plan_page(job_id: str) -> Optional[str]:
    """One job's plan on a page of its own. None for an unknown job."""
    job = hub.load_state()["jobs"].get(job_id)
    if not job:
        return None
    text = plan_text(job)
    plan = markdown_html(text) if text.strip() else f'<p class="muted">The plan file {escape(job["plan"])} is gone.</p>'
    back = f'<p><a href="{job_href(View(), job_id)}">Back to the board</a> · <span class="muted">{escape(job["plan"])}</span></p>'
    return standalone(f"{job_id} plan", f'{back}<article class="card plan">{plan}</article>')


def report_page(job_id: str) -> Optional[str]:
    """The job's latest review report on a page of its own. None for an unknown job or one with no report."""
    job = hub.load_state()["jobs"].get(job_id)
    path = report_path(job) if job else None
    if not path:
        return None
    back = f'<p><a href="{job_href(View(), job_id)}">Back to the board</a> · <span class="muted">{escape(path)}</span></p>'
    return standalone(f"{job_id} review report", f'{back}<article class="card plan">{markdown_html(path.read_text(errors="replace"))}</article>')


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
    return standalone(row["title"], f'{head}<article class="card"><pre class="entry">{escape(row["body"])}</pre></article>')


class BoardHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if urllib.parse.urlsplit("//" + self.headers.get("Host", "")).hostname not in LOCAL_HOSTS:
            self.send_error(403, "The board answers only to its localhost address")
            return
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
        connection = connect()
        try:
            if url.path == "/":
                return page(connection, view_of(url.query))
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
    reread_events()
    threading.Thread(target=keep_indexing, daemon=True).start()
    print(f"board: {url}", flush=True)
    server.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(prog="board.py", description="The hub's live board and searchable history; DESIGN.md is the spec.")
    parser.add_argument("--port", type=int, default=PORT)
    serve(parser.parse_args().port)


if __name__ == "__main__":
    main()
