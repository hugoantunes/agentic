"""Summarize two complete local weeks of hub deliveries without copying private text."""

import argparse
import json
import math
import os
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import mean, median

WEEK = timedelta(days=7)
EVENT = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) [!-] ([\w-]+): (.*)$")
ACTIONS = ("decided:", "go:", "requeued:")
PR_ROUND = re.compile(r"PR #\d+: .*; developer round \d+(/\d+)?$")
EVENT_COST = re.compile(r"; \$(\d+(?:\.\d+)?) in spokes, [\d.]+ h since queued$")


def monday(week, today):
    current = today - timedelta(days=today.weekday())
    if not week:
        return current - WEEK
    if not re.fullmatch(r"\d{4}-W\d{2}", week):
        raise ValueError("use an ISO week such as 2026-W51")
    start = date.fromisocalendar(int(week[:4]), int(week[-2:]), 1)
    if start >= current:
        raise ValueError("choose a completed week")
    return start


def read_events(path):
    """Keep line numbers for evidence. The hub records wall time without a UTC offset."""
    events = defaultdict(list)
    with path.open(encoding="utf-8") as lines:
        for number, line in enumerate(lines, 1):
            match = EVENT.match(line)
            if not match:
                raise ValueError(f"unrecognized event at {path.name} line {number}")
            stamp, key, message = match.groups()
            events[key].append((datetime.fromisoformat(stamp), number, message))
    return events


def outcome(message):
    if message.startswith(("finished: merged PR #", "finished: PR merged on GitHub")):
        return "merged"
    if message.startswith("finished: PR closed without a merge"):
        return "closed"
    return "unknown"


def run_metrics(home, key, count):
    """Read per-run deltas, including resumed sessions. Missing costs stay unknown."""
    path = home / "runs" / key / "runs.jsonl"
    if not path.is_file():
        return {"run_history": "missing"}
    try:
        runs = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        if not runs or len(runs) != count:
            return {"run_history": "incomplete"}
        for index, run in enumerate(runs, 1):
            if run["job"] != key or run["seq"] != index:
                return {"run_history": "incomplete"}
        costs = [r.get("cost_usd") for r in runs]
        known = all(type(c) in (float, int) and math.isfinite(c) and c >= 0 for c in costs)
        return {
            "run_history": "complete",
            "usd": round(sum(costs), 6) if known else None,
            "review_questions": sum(r["role"] == "reviewer" and r["status"] == "needs_decision" for r in runs),
            "blocked_runs": sum(r["status"] == "blocked" for r in runs),
            "failed_runs": sum(r["status"] in ("failed", "interrupted") for r in runs),
        }
    except (ValueError, KeyError, TypeError, OSError):
        return {"run_history": "unreadable"}


def event_cost(message):
    """The hub's own total from the finished event, for a job whose run records are incomplete."""
    match = EVENT_COST.search(message)
    return {"usd": float(match[1]), "usd_source": "finished event"} if match else {}


def merge_ready(history):
    """The last merge-ready notice of the final attempt, or None when a requeue came after every notice."""
    ready = None
    for stamp, text in history:
        if text.startswith("requeued:"):
            ready = None
        elif text.startswith("ready to merge:"):
            ready = stamp
    return ready


def delivery(home, key, job, events, finish):
    """Count the whole job even when the work started in a previous week."""
    end, line, message = finish
    row = {"id": key, "outcome": outcome(message), "finish_line": line, "date": str(end.date())}
    row.update(run_metrics(home, key, job.get("seq")))
    if row["run_history"] != "complete":
        row.update(event_cost(message))
    queue = next((stamp for stamp, _, text in events if text.startswith("queued:")), None)
    if queue is None:
        return row
    history = [(stamp, text) for stamp, n, text in events if n <= line]
    ready = merge_ready(history)
    if ready and queue <= ready <= end:
        row["hours_to_merge_ready"] = round((ready.timestamp() - queue.timestamp()) / 3600, 3)
    row["actions"] = sum(text.startswith(ACTIONS) for _, text in history)
    row["pr_rounds"] = sum(bool(PR_ROUND.match(text)) for _, text in history)
    return row


def summarize(rows):
    merged = [r for r in rows if r["outcome"] == "merged"]
    result = {status: sum(r["outcome"] == status for r in rows) for status in ("merged", "closed", "unknown")}
    for metric in ("usd", "actions", "hours_to_merge_ready", "review_questions", "pr_rounds"):
        values = [r[metric] for r in merged if r.get(metric) is not None]
        stat = median if metric == "hours_to_merge_ready" else mean
        result[metric] = {"n": len(values), stat.__name__: round(stat(values), 2) if values else None}
    return result


def completion(jobs, finishes, start):
    """Give every job seven calendar days of follow-up, including Friday starts."""
    queued, merged, unknown = 0, 0, 0
    for key, job in jobs.items():
        created = datetime.fromtimestamp(int(job["created"]))
        if not start <= created.date() < start + WEEK:
            continue
        queued += 1
        terminal = finishes.get(key, [])
        if len(terminal) > 1 or (not terminal and job["state"] == "merged"):
            unknown += 1
        elif terminal and terminal[0][0] <= created + WEEK:
            status = outcome(terminal[0][2])
            unknown += status == "unknown"
            merged += status == "merged"
    return {"queued_week": start.strftime("%G-W%V"), "queued": queued, "merged_in_7d": merged, "unknown": unknown}


def report(home, start):
    jobs = json.loads((home / "state.json").read_text(encoding="utf-8"))["jobs"]
    events = read_events(home / "events.log")
    end = start + WEEK
    terminals = {key: [e for e in history if e[2].startswith("finished:")] for key, history in events.items()}
    rows, previous, undated, open_jobs = [], [], [], []
    previous_open = 0
    for key, job in sorted(jobs.items()):
        queued = datetime.fromtimestamp(job["created"]).date()
        if queued >= end:
            continue
        history = events.get(key, [])
        finishes = terminals.get(key, [])
        if len(finishes) > 1 or (not finishes and job["state"] == "merged"):
            undated.append(key)
            continue
        if queued < start and (not finishes or finishes[0][0].date() >= start):
            previous_open += 1
        if not finishes or finishes[0][0].date() >= end:
            open_jobs.append(key)
            continue
        day = finishes[0][0].date()
        if start - WEEK <= day:
            target = rows if day >= start else previous
            target.append(delivery(home, key, job, history, finishes[0]))
    return {
        "week": start.strftime("%G-W%V"),
        "from": str(start),
        "through": str(end - timedelta(days=1)),
        "summary": summarize(rows),
        "completion": completion(jobs, terminals, start - WEEK),
        "previous_week": (start - WEEK).strftime("%G-W%V"),
        "previous_summary": summarize(previous),
        "previous_completion": completion(jobs, terminals, start - 2 * WEEK),
        "deliveries": rows,
        "open_at_week_end": open_jobs,
        "previous_open_count": previous_open,
        "undated_or_ambiguous": undated,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("week", nargs="?", help="YYYY-Www, default last completed week")
    args = parser.parse_args()
    home = Path(os.environ.get("HUB_HOME") or "~/.claude/hub").expanduser()
    try:
        start = monday(args.week, date.today())
        data = report(home, start)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(f"cannot evaluate hub history — {error}")
    print(json.dumps(data, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
