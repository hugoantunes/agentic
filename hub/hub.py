#!/usr/bin/python3
"""Run planned jobs through developer, reviewer and documenter spokes, then take each PR to a typed merge.

DESIGN.md next to this script is the spec. The hub has no model. Each step of a job is a spoke: one
headless `claude -p` run that returns JSON matching its role's schema in schemas/. The hub reads the
result and picks the next step; spokes never talk to each other.

`run` loops in the background of the control session. Every TICK_SECONDS it writes the heartbeat,
settles finished spokes, resumes spokes whose block cleared, polls open PRs (every
GITHUB_POLL_SECONDS) and starts the next step of each job whose repo checkout is free. The other
subcommands are the control commands: they change state.json under the same lock, and the loop acts
on the change at its next tick. `merge` alone acts at once, because only the user's typed command
may merge.

Files under $HUB_HOME (default: this script's folder):
    state.json            jobs, checkout claims, the pause and usage-limit marks, the plan check stamps
    repos.json            optional; per GitHub slug, the repo's migrations path: {"acme/widgets": {"migrations": "db/versions"}}
    events.log            one line per event; `!` marks the ones for the user, which `watch` prints
    heartbeat             epoch of the last tick
    hub.pid               the running loop
    runs/<job>/           per spoke run its prompt, JSON envelope and stderr; trigger files; drafted
                          PR replies; the PR body; runs.jsonl with cost and modelUsage per run;
                          plan.md, the plan body the job last started from
    schemas/<role>.json   the --json-schema of each role
    prompts/documenter.md the documenter's prompt; until it and its schema exist, documenting is skipped

Usage:
    hub.py run
    hub.py stamp --plan FILE
    hub.py enqueue --plan FILE --repo DIR --title TITLE [--base BRANCH] [--unchecked]
    hub.py status
    hub.py decide ID ANSWER...
    hub.py go [ID]
    hub.py pause [ID]
    hub.py requeue ID [REASON...]
    hub.py plan-diff ID
    hub.py merge ID
    hub.py watch
    hub.py statusline

board.py next to this script serves the live board and the searchable history.
"""

import argparse
import contextlib
import difflib
import fcntl
import functools
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
import uuid
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import NamedTuple, Optional
from zoneinfo import ZoneInfo

HUB_HOME = Path(os.environ.get("HUB_HOME") or Path(__file__).resolve().parent)
STATE_PATH = HUB_HOME / "state.json"
REPOS_PATH = HUB_HOME / "repos.json"
LOCK_PATH = HUB_HOME / "state.lock"
EVENTS_PATH = HUB_HOME / "events.log"
HEARTBEAT_PATH = HUB_HOME / "heartbeat"
PID_PATH = HUB_HOME / "hub.pid"
WATCH_OFFSET_PATH = HUB_HOME / "watch.offset"
RUNS_DIR = HUB_HOME / "runs"
SCHEMAS_DIR = HUB_HOME / "schemas"
TLDR_PARTS = ("motivation", "fix", "diagram")
MERMAID_FENCE = re.compile(r"^\s*```(?:mermaid)?[ \t]*\n?|\n?```\s*$")
DOCUMENTER_PROMPT = HUB_HOME / "prompts" / "documenter.md"
REVIEW_WATCH_PID = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "review-watch/poll.pid"
CLAUDE = os.environ.get("HUB_CLAUDE") or str(Path.home() / ".local" / "bin" / "claude")
CLAUDE_PROJECTS = Path(os.environ.get("HUB_CLAUDE_PROJECTS") or Path.home() / ".claude/projects")
GH = os.environ.get("HUB_GH") or "gh"


class Role(NamedTuple):
    """How one kind of spoke runs: a profile, kept in ROLES. Each role has the one under its own name; the developer has PR_ROUND too."""

    model: str
    effort: str
    budget_usd: str
    timeout_minutes: int
    advisor: bool


PR_ROUND = "developer_pr"
ROLES = {
    "developer": Role("opus", "xhigh", "30", 120, advisor=False),
    PR_ROUND: Role("sonnet", "xhigh", "20", 120, advisor=False),
    "documenter": Role("sonnet", "high", "5", 30, advisor=True),
    "reviewer": Role("opus", "xhigh", "15", 90, advisor=False),
}
ADVISOR_SETTINGS = json.dumps({"advisorModel": "opus"})
PLAN_CHECK_WAYS_OUT = "`/handoff` runs the plan check, and `--unchecked` skips it"
PUBLISH = "publish"

QUEUED, DEVELOPING, DOCUMENTING, REVIEWING = "queued", "developing", "documenting", "reviewing"
PR_OPEN, READY, DONE, MERGED, WAITING = "pr_open", "ready", "done", "merged", "waiting_on_you"
ACTIVE = (DEVELOPING, DOCUMENTING, REVIEWING)
ON_GITHUB = (PR_OPEN, READY, DONE)
STATUSES = ("done", "needs_fix", "needs_decision", "blocked", "failed")
USAGE_COUNTERS = (
    "inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens",
    "cacheCreationEphemeral5mInputTokens", "cacheCreationEphemeral1hInputTokens", "thinkingTokens", "webSearchRequests", "costUSD",
)
NO_TOTALS = {"cost_usd": 0, "model_usage": {}, "advisor_calls": 0}
NO_USAGE = {"cost_usd": None, "model_usage": {}, "advisor_calls": 0}

MAX_ERRORS = 3
TICK_SECONDS = 30
GITHUB_POLL_SECONDS = 90
STALE_SECONDS = 600
WATCH_SECONDS = 15
COMMENT_QUIET_SECONDS = 300
ACTIONS_APP = "github-actions"
ANNOTATION_LEVELS = frozenset({"warning", "failure"})
NETWORK_RETRY_SECONDS = 120
KILL_GRACE_SECONDS = 10
EXIT_GRACE_SECONDS = 120
COMMAND_TIMEOUT_SECONDS = 600
LOG_TAIL_CHARS = 60_000
PLAIN_QUESTION_CHARS = 4_000
TRANSCRIPT_CHUNK_BYTES = 65_536
PROGRESS_CHARS = 70
BUDGET_EXHAUSTED = "error_max_budget_usd"
LIMIT_FALLBACK_SECONDS = 3600
MIN_PAUSE_SECONDS = 600
NOTICE, INFO = "!", "-"

PR_FIELDS = "state,headRefOid,mergeStateStatus,reviewDecision,statusCheckRollup"
REBASE_STATES = frozenset({"BEHIND", "DIRTY"})
MERGE_STATE_UNKNOWN = "UNKNOWN"
MERGEABLE_STATES = frozenset({"CLEAN", "HAS_HOOKS", "UNSTABLE"})
MERGE_STATE_WAIT = "GitHub has not computed the merge state yet"
NO_APPROVAL, CHANGES_REQUESTED = "no approval yet", "a reviewer requested changes"
FAILED_CONCLUSIONS = frozenset({"FAILURE", "TIMED_OUT", "CANCELLED", "STARTUP_FAILURE", "ACTION_REQUIRED", "ERROR"})
PASSED_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
STOPWORDS = frozenset("a an and at by for from in is it of on or the to when with".split())

TITLE = re.compile(
    r"^(?P<type>fix|feat|chore|refactor|docs|test|perf|build|ci|style|revert)"
    r"(?:/(?P<ticket>[A-Z][A-Z0-9]*-\d+))?: (?P<subject>\S.*)$"
)
HEADER = re.compile(r"\A---\n.*?\n---\n+", re.S)
GITHUB_REMOTE = re.compile(r"github\.com[:/](?P<slug>[\w.-]+/[\w.-]+?)(?:\.git)?/?$")
ACTIONS_RUN = re.compile(r"/actions/runs/(\d+)")
COMMENT_ID = re.compile(r"(\d+)\D*$")
PR_EXTRAS = {
    "waiting_on": list, "pending_replies": dict, "retried": dict, "rebase_rounds": list, "repos_note": str,
    "allowed": dict, "annotations_note": str,
}
LINK = re.compile(r"https?://[^\s)>\]]+")
ROUND_NOUNS = (("annotation:", "new check annotation"), ("check:", "failed check"))
RERUN_BUSY = "already running"
COMMIT_END = "\x1e"
THREADS_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) { repository(owner: $owner, name: $name) { "
    "pullRequest(number: $number) { reviewThreads(first: 100) { nodes { id isResolved "
    "comments(first: 50) { nodes { url author { __typename login } } } } } } } }"
)
RESOLVE_MUTATION = (
    "mutation($thread: ID!, $body: String!) { "
    "addPullRequestReviewThreadReply(input: {pullRequestReviewThreadId: $thread, body: $body}) { comment { id } } "
    "resolveReviewThread(input: {threadId: $thread}) { thread { id } } }"
)
BOT_NOISE = (
    re.compile(r"<!--.*?-->", re.S),
    re.compile(r"<details>\s*<summary>Prompt for AI agents.*?</details>", re.S),
    re.compile(r"<a\b[^>]*>\s*<picture>.*?</picture>\s*</a>", re.S),
    re.compile(r"<sub>.*?</sub>", re.S),
    re.compile(r"!\[[^\]]*\]\([^)]*\)[ \t]*"),
)
ANSWER_PART = re.compile(r"(\d+)\s*:\s*(.*?)\s*(?=;\s*\d+\s*:|$)", re.S)
NETWORK_WORDS = re.compile(r"network|connection|dns|resolve|unreachable|timed? ?out|\b50[234]\b", re.I)
LIMIT_HIT = re.compile(r"hit your [\w -]*limit|limit reached", re.I)
RESETS_AT = re.compile(r"\bresetsAt\W{1,4}(\d{10})\b")
RESETS_CLOCK = re.compile(
    r"resets (?:at )?(?:(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}),? (?:at )?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<meridiem>[ap]m)\s*\((?P<zone>[^)]+)\)",
    re.I,
)

STOP = {"signal": ""}
PROCESSES = {}


class HubError(Exception):
    """A command the current state does not allow; its text is the whole message for the user."""


class Feedback(NamedTuple):
    """One PR problem for the developer: its label, the tdd-ticket trigger, and the PR marks to record once acted on."""

    label: str
    args: tuple
    marks: tuple


def now() -> float:
    return time.time()


def clock(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).strftime("%a %H:%M")


def minutes(seconds: float) -> str:
    return f"{max(0, int(seconds // 60))} min"


def one_line(text, limit: int = 500) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def last_line(text: str) -> str:
    lines = (text or "").strip().splitlines()
    return lines[-1][:300] if lines else ""


def iso_epoch(text: Optional[str]) -> float:
    if not text:
        return 0.0
    with contextlib.suppress(TypeError, ValueError):
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    return 0.0


def read_text(path: str) -> str:
    file = Path(path)
    return file.read_text(errors="replace") if file.exists() else ""


def log(text: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}", flush=True)


def event(subject: str, text: str, notice: bool = False) -> None:
    """Append one line to events.log and print it; a notice (`!`) is one the control session shows the user."""
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {NOTICE if notice else INFO} {subject}: {one_line(text, 800)}"
    HUB_HOME.mkdir(parents=True, exist_ok=True)
    with EVENTS_PATH.open("a") as events:
        events.write(line + "\n")
    print(line, flush=True)


def describe(error: BaseException) -> str:
    if isinstance(error, subprocess.CalledProcessError):
        command = " ".join(map(str, error.cmd))[:200]
        return f"{command} failed: {last_line(error.stderr or error.stdout or '')}"
    return f"{type(error).__name__}: {error}"


def run_command(args: list, cwd: Optional[str] = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        args, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=check, timeout=COMMAND_TIMEOUT_SECONDS
    )


def git(repo: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return run_command(["git", *args], cwd=repo, check=check)


def git_out(repo: str, *args: str) -> str:
    return git(repo, *args).stdout.strip()


def dirty(repo: str) -> bool:
    return bool(git_out(repo, "status", "--porcelain"))


def gh(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return run_command([GH, *args], check=check)


def gh_json(*args: str):
    return json.loads(gh(*args).stdout)


def gh_items(path: str, items: str = ".[]") -> list:
    """Every item of a paginated GitHub REST list, or of the list `items` names in each page; --jq prints one JSON object per line across all pages."""
    output = gh("api", "--paginate", path, "--jq", items).stdout
    return [json.loads(line) for line in output.splitlines() if line.strip()]


@functools.cache
def github_login() -> str:
    return gh_json("api", "user")["login"]


def limit_reset(text: str) -> float:
    """When a limit resets: its resetsAt epoch, else its 'resets 7:50pm (Europe/Berlin)' clock, else an hour from now; never sooner than MIN_PAUSE_SECONDS."""
    moment = now()
    epoch = RESETS_AT.search(text)
    clock_match = RESETS_CLOCK.search(text)
    reset = moment + LIMIT_FALLBACK_SECONDS
    if epoch:
        reset = float(epoch[1])
    elif clock_match:
        with contextlib.suppress(KeyError, ValueError):
            reset = clock_reset(clock_match)
    return max(reset, moment + MIN_PAUSE_SECONDS)


def clock_reset(match: re.Match) -> float:
    """The next time the matched clock reads in its zone; a named date in the past by months means next year."""
    current = datetime.now(ZoneInfo(match["zone"].strip()))
    hour = int(match["hour"]) % 12 + (12 if match["meridiem"].lower() == "pm" else 0)
    moment = {"hour": hour, "minute": int(match["minute"] or 0), "second": 0, "microsecond": 0}
    if not match["month"]:
        reset = current.replace(**moment)
        return (reset if reset > current else reset + timedelta(days=1)).timestamp()
    month = datetime.strptime(match["month"], "%b").month
    reset = current.replace(month=month, day=int(match["day"]), **moment)
    if reset < current - timedelta(days=180):
        reset = reset.replace(year=current.year + 1)
    return reset.timestamp()


def empty_state() -> dict:
    return {"jobs": {}, "checkouts": {}, "plan_checks": {}, "paused": False, "limit_until": 0, "last_github_poll": 0}


def questions_as_text(hold: dict) -> None:
    """Turn a hold whose questions an older hub kept as objects into text questions with their `asks`."""
    asked = hold["questions"]
    if not any(isinstance(question, dict) for question in asked):
        return
    hold["asks"] = [question for question in asked if isinstance(question, dict)]
    hold["questions"] = [question_text(number, question) for number, question in enumerate(asked, 1)]


def load_state() -> dict:
    if not STATE_PATH.exists():
        return empty_state()
    state = empty_state() | json.loads(STATE_PATH.read_text())
    for job in state["jobs"].values():
        if job.get("hold") and job["hold"]["kind"] == "decision":
            questions_as_text(job["hold"])
    return state


def save_state(state: dict) -> None:
    temporary = STATE_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2) + "\n")
    temporary.replace(STATE_PATH)


@contextlib.contextmanager
def locked_state():
    """Hold the state lock, yield the state, and save it when the block ends without raising."""
    HUB_HOME.mkdir(parents=True, exist_ok=True)
    with LOCK_PATH.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load_state()
        yield state
        save_state(state)


def find_job(state: dict, job_id: str) -> dict:
    for key, job in state["jobs"].items():
        if key.lower() == job_id.lower():
            return job
    raise HubError(f"no job {job_id}; `status` lists them")


def ordered_jobs(state: dict) -> list:
    """Open jobs: those with a PR first, so finishing work gets a checkout before new work; then oldest first."""
    open_jobs = [job for job in state["jobs"].values() if job["state"] != MERGED]
    return sorted(open_jobs, key=lambda job: (job["pr"] is None, job["created"]))


def run_dir(job: dict) -> Path:
    path = RUNS_DIR / job["id"]
    path.mkdir(parents=True, exist_ok=True)
    return path


def trigger_path(job: dict, name: str) -> Path:
    """A file for the job's next spoke run, numbered like that run's own files."""
    return run_dir(job) / f"{job['seq'] + 1:02d}-{name}"


def body_of(plan: Path) -> str:
    """The plan file's text without the header the hub wrote."""
    return HEADER.sub("", plan.read_text(), count=1)


def body_hash(body: str) -> str:
    """The hash a plan check stamp holds; blank lines around the body don't count, because writing the header drops them."""
    return hashlib.sha256(body.strip().encode()).hexdigest()


def plan_body(job: dict) -> str:
    """The job's plan without the header the hub wrote."""
    return body_of(Path(job["plan"]))


def plan_copy(job: dict) -> Path:
    """The copy of the plan body the job last started from, for `plan-diff`."""
    return run_dir(job) / "plan.md"


def checkout_holder(state: dict, job: dict) -> str:
    """The id of the other job that holds the checkout of this job's repo, or ""."""
    holder = state["checkouts"].get(job["repo_path"])
    return "" if holder in (None, job["id"]) else holder


def checkout_free(state: dict, job: dict) -> bool:
    return not checkout_holder(state, job)


def held_checkout(state: dict, job: dict) -> str:
    """What `status` says while another job holds the checkout of this job's repo; "" when the checkout is free."""
    holder = checkout_holder(state, job)
    return f"waits for the checkout of {job['repo_path']}, held by {holder}" if holder else ""


def claim_checkout(state: dict, job: dict) -> None:
    state["checkouts"][job["repo_path"]] = job["id"]


def release_checkout(state: dict, job: dict) -> None:
    if state["checkouts"].get(job["repo_path"]) == job["id"]:
        del state["checkouts"][job["repo_path"]]


def spoke_run(role: str, *args: str, profile: str = "") -> dict:
    """A fresh run of the role; `profile` names the ROLES entry it runs with when that is not the role's own."""
    return {"role": role, "args": list(args), "resume": "", "profile": profile or role}


def resume_run(job: dict, prompt: str) -> dict:
    """A run that resumes the job's session, with the profile that session started with."""
    return {"role": job["session"]["role"], "args": [], "resume": prompt}


def session_profile(session: dict) -> str:
    """The ROLES entry the session started with; a session an older hub stored names none and has its role's."""
    return session.get("profile", session["role"])


def run_profile(job: dict, run: dict) -> str:
    """The ROLES entry the run uses: a resume keeps its session's; a run an older hub stored names none and has its role's."""
    if run["resume"]:
        return session_profile(job["session"])
    return run.get("profile", run["role"])


def publish_run() -> dict:
    return {"role": PUBLISH, "args": [], "resume": ""}


def advance(job: dict, step: tuple) -> None:
    job["state"], job["next_run"] = step


def go_effect(run: Optional[dict]) -> str:
    if not run:
        return "continues"
    if run["resume"]:
        return f"resumes the {run['role']} session"
    if run["role"] == PUBLISH:
        return "pushes and opens or updates the PR"
    return f"runs the {run['role']}" + (f" with {' '.join(run['args'])}" if run["args"] else "")


def wait_on_you(job: dict, reason: str, step: tuple) -> None:
    """Park the job until the user acts: `go` takes `step`, `requeue` starts over."""
    next_state, next_run = step
    job["waiting"] = {"reason": reason, "from": job["state"], "next_state": next_state, "next_run": next_run, "since": now()}
    job["state"] = WAITING
    job["next_run"] = None
    event(job["id"], f"waiting on you: {reason}. `go {job['id']}` {go_effect(next_run)}; `requeue {job['id']}` starts over", notice=True)


def schema_path(role: str) -> Path:
    return SCHEMAS_DIR / f"{role}.json"


def documenter_ready() -> bool:
    return DOCUMENTER_PROMPT.exists() and schema_path("documenter").exists()


def fill(template: str, job: dict) -> str:
    values = {"plan": job["plan"], "repo": job["repo_path"], "branch": job["branch"], "base": job["base"], "title": job["title"], "id": job["id"]}
    for key, value in values.items():
        template = template.replace("{" + key + "}", value)
    return template


def spoke_prompt(job: dict, run: dict) -> str:
    """The prompt each role starts with, per DESIGN.md's spoke invocations; a resume sends only its message."""
    if run["resume"]:
        return run["resume"]
    if run["role"] == "developer":
        return " ".join(["/tdd-ticket", "--plan", job["plan"], *run["args"]])
    if run["role"] == "reviewer":
        scope = f"auto --since {job['reviewed_sha']}" if job.get("reviewed_sha") else "--branch"
        return f"/local-review {scope} --headless --plan {job['plan']}"
    return fill(DOCUMENTER_PROMPT.read_text(), job)


def spoke_command(job: dict, role: str, profile: str, session_flags: list) -> list:
    """The claude -p command line: the role gives the schema, the profile the model, effort, budget and advisor.

    --add-dir takes several values, so another flag follows it.
    """
    flags = ROLES[profile]
    schema = json.dumps(json.loads(schema_path(role).read_text()))
    command = [
        CLAUDE, "-p", "--add-dir", str(run_dir(job)), str(Path(job["plan"]).parent),
        "--output-format", "json", "--json-schema", schema,
        "--permission-mode", "auto", "--permission-prompts", "none",
        "--model", flags.model, "--effort", flags.effort, "--max-budget-usd", flags.budget_usd,
        *session_flags,
    ]
    if flags.advisor:
        command += ["--settings", ADVISOR_SETTINGS]
    return command


def start_spoke(job: dict, run: dict) -> None:
    """Start the run's spoke in the job's repo with its prompt on stdin.

    A fresh run gets a new session id and its own profile; a resume reuses the session's id and profile.
    """
    role = run["role"]
    profile = run_profile(job, run)
    session_id = job["session"]["session_id"] if run["resume"] else str(uuid.uuid4())
    session_flags = ["--resume", session_id] if run["resume"] else ["--session-id", session_id]
    job["seq"] += 1
    stem = f"{job['seq']:02d}-{role}"
    prompt_path = run_dir(job) / f"{stem}.prompt.txt"
    output_path = run_dir(job) / f"{stem}.out.json"
    errors_path = run_dir(job) / f"{stem}.err.log"
    prompt_path.write_text(spoke_prompt(job, run) + "\n")
    command = spoke_command(job, role, profile, session_flags)
    with prompt_path.open() as stdin, output_path.open("w") as stdout, errors_path.open("w") as stderr:
        process = subprocess.Popen(command, cwd=job["repo_path"], stdin=stdin, stdout=stdout, stderr=stderr, start_new_session=True)
    PROCESSES[job["id"]] = process
    started = now()
    totals = job["session"].get("totals", NO_TOTALS) if run["resume"] else NO_TOTALS
    job["next_run"] = None
    job["session"] = {"role": role, "profile": profile, "session_id": session_id, "totals": totals}
    job["spoke"] = {
        "role": role, "session_id": session_id, "seq": job["seq"], "pid": process.pid, "resumed": bool(run["resume"]),
        "started": started, "deadline": started + ROLES[profile].timeout_minutes * 60,
        "output": str(output_path), "errors": str(errors_path),
    }
    with_args = f" with {' '.join(run['args'])}" if run["args"] else ""
    event(job["id"], f"{role} {'resumed' if run['resume'] else 'started'}{with_args} (session {session_id})")


def session_process_alive(pid: int, session_id: str) -> bool:
    """A pid recorded by an earlier hub run still names this spoke only while its command line carries the session id."""
    command = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
    return session_id in command


def spoke_alive(job: dict) -> bool:
    process = PROCESSES.get(job["id"])
    if process:
        return process.poll() is None
    return session_process_alive(job["spoke"]["pid"], job["spoke"]["session_id"])


def stop_spoke(job: dict) -> None:
    """Stop the spoke's process group: SIGTERM, then SIGKILL once KILL_GRACE_SECONDS pass."""
    pid = job["spoke"]["pid"]
    for signum in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signum)
        deadline = time.monotonic() + KILL_GRACE_SECONDS
        while spoke_alive(job) and time.monotonic() < deadline:
            time.sleep(0.2)
        if not spoke_alive(job):
            break
    PROCESSES.pop(job["id"], None)


def result_entries(session_id: str) -> list:
    """The session transcript's entries that can carry a structured result or end a turn, oldest first."""
    lines = (line for transcript in CLAUDE_PROJECTS.glob(f"*/{session_id}.jsonl") for line in read_text(str(transcript)).splitlines())
    return [session_output(line) for line in lines if '"structured_output"' in line or '"toolEndsTurn"' in line]


def ended_turns(entries: list) -> set:
    """The ids of the tool calls whose result ended the turn, such as the call that returns the structured result."""
    contents = [(entry.get("message") or {}).get("content") for entry in entries if entry.get("toolEndsTurn")]
    return {item.get("tool_use_id") for content in contents if isinstance(content, list) for item in content if isinstance(item, dict)}


def final_result(entry: dict, ended: set, since: float) -> Optional[dict]:
    """The entry's structured result when it is valid, its turn ended and it was written at or after `since`; else None."""
    attachment = entry.get("attachment") or {}
    data = attachment.get("data")
    if attachment.get("type") != "structured_output" or attachment.get("toolUseID") not in ended:
        return None
    if iso_epoch(entry.get("timestamp")) < since or not isinstance(data, dict) or data.get("status") not in STATUSES:
        return None
    return data


def transcript_result(spoke: dict) -> Optional[tuple]:
    """The structured result this run recorded in its session transcript, and when; None until its turn ends.

    claude -p prints the result only as it exits, so a run that hangs on its way out has it only in the transcript.
    """
    entries = result_entries(spoke["session_id"])
    ended = ended_turns(entries)
    for entry in reversed(entries):
        data = final_result(entry, ended, spoke["started"])
        if data:
            return data, iso_epoch(entry["timestamp"])
    return None


def hung_result(job: dict) -> Optional[dict]:
    """The result of a spoke still alive EXIT_GRACE_SECONDS after its transcript recorded it; the hub stops the spoke. Else None.

    The run's cost and model usage come only with the envelope, so the run records an unknown cost and they stay with the session's totals for the next resume.
    """
    spoke = job["spoke"]
    found = transcript_result(spoke)
    if not found or now() - found[1] < EXIT_GRACE_SECONDS:
        return None
    stop_spoke(job)
    event(job["id"], f"the {spoke['role']} returned its result but did not exit; the hub stopped it and took the result from its session transcript")
    return {**found[0], **NO_USAGE}


def spoke_result(job: dict) -> Optional[dict]:
    """The finished spoke's result, a failure once it passes its timeout, or None while it still runs."""
    spoke = job["spoke"]
    if spoke_alive(job):
        hung = hung_result(job)
        if hung:
            return hung
        if now() < spoke["deadline"]:
            return None
        stop_spoke(job)
        timeout = ROLES[session_profile(job["session"])].timeout_minutes
        return {"status": "failed", "summary": f"no result after {timeout} minutes; the hub stopped it"}
    process = PROCESSES.pop(job["id"], None)
    returncode = process.returncode if process else None
    return classify(read_text(spoke["output"]), read_text(spoke["errors"]), returncode)


def session_output(stdout: str) -> dict:
    with contextlib.suppress(ValueError):
        output = json.loads(stdout)
        if isinstance(output, dict):
            return output
    return {}


def advisor_call_ids(line: str) -> set:
    content = (session_output(line).get("message") or {}).get("content")
    if not isinstance(content, list):
        return set()
    return {
        item.get("id") for item in content
        if isinstance(item, dict) and item.get("type") == "server_tool_use" and item.get("name") == "advisor"
    }


def advisor_calls(session_id: str) -> int:
    """The session's advisor calls so far, from its transcript: the envelope's usage covers only the last turn."""
    calls = set()
    for transcript in CLAUDE_PROJECTS.glob(f"*/{session_id}.jsonl"):
        for line in read_text(str(transcript)).splitlines():
            calls |= advisor_call_ids(line)
    return len(calls)


def usage_delta(current: dict, before: dict) -> dict:
    """Each model's usage in one run: the session's counters now minus after the previous run; models with none are left out."""
    delta = {}
    for model, numbers in current.items():
        previous = before.get(model) or {}
        counted = {key: round(numbers[key] - previous.get(key, 0), 6) for key in USAGE_COUNTERS if key in numbers}
        if any(counted.values()):
            delta[model] = {**numbers, **counted}
    return delta


def run_share(job: dict, result: dict) -> dict:
    """The run's own cost, model usage and advisor calls.

    A resumed session's envelope reports the whole session's cost and modelUsage, and its transcript holds every
    earlier advisor call, so the hub keeps the session's totals and subtracts them. A run with no usage in an
    envelope (timeout, crash, a result taken from the transcript) has an unknown cost, None, and leaves the
    totals as they were; the next resume's share then includes its spend.
    """
    session = job["session"]
    before = session.get("totals", NO_TOTALS)
    if not result.get("model_usage"):
        return {**result, **NO_USAGE}
    totals = {"cost_usd": result["cost_usd"], "model_usage": result["model_usage"], "advisor_calls": advisor_calls(session["session_id"])}
    session["totals"] = totals
    return {
        **result,
        "cost_usd": round(totals["cost_usd"] - before["cost_usd"], 6),
        "model_usage": usage_delta(totals["model_usage"], before["model_usage"]),
        "advisor_calls": max(totals["advisor_calls"] - before["advisor_calls"], 0),
    }


def classify(stdout: str, stderr: str, returncode: Optional[int]) -> dict:
    """Turn a spoke's envelope into its result: the structured output, a usage-limit block, or a failure."""
    envelope = session_output(stdout)
    metrics = {"cost_usd": envelope.get("total_cost_usd") or 0, "model_usage": envelope.get("modelUsage") or {}}
    if envelope.get("subtype") == BUDGET_EXHAUSTED:
        return {"status": "failed", "summary": "stopped at its budget cap", **metrics}
    text = envelope.get("result") or ("" if envelope else stdout)
    for source in (text, stderr):
        if LIMIT_HIT.search(source or ""):
            reset = limit_reset(f"{stdout}\n{stderr}")
            return {"status": "blocked", "summary": last_line(source), "blocked_on": f"usage limit: {last_line(source)}", "resume_at": reset, **metrics}
    result = envelope.get("structured_output")
    if isinstance(result, dict) and result.get("status") in STATUSES:
        return {**result, **metrics}
    summary = last_line(text) or last_line(stderr) or f"exit status {returncode}"
    return {"status": "failed", "summary": summary, **metrics}


def record_run(job: dict, spoke: dict, result: dict) -> None:
    """Append the run's cost, advisor calls and modelUsage to runs.jsonl, for the trial's measurements; an unknown cost is null.

    A hub killed before it saved its state settles the same run again, so a run already in the file is not added twice.
    """
    path = run_dir(job) / "runs.jsonl"
    recorded = filter(None, map(session_output, read_text(str(path)).splitlines()))
    if any((run.get("session_id"), run.get("seq")) == (spoke["session_id"], spoke["seq"]) for run in recorded):
        return
    entry = {
        "job": job["id"], "seq": spoke["seq"], "role": spoke["role"], "session_id": spoke["session_id"],
        "resumed": spoke["resumed"], "started": spoke["started"], "ended": now(), "status": result["status"],
        "summary": result.get("summary", ""), "cost_usd": result["cost_usd"],
        "advisor_calls": result["advisor_calls"], "model_usage": result["model_usage"],
    }
    with path.open("a") as runs:
        runs.write(json.dumps(entry) + "\n")


def checkout_after(job: dict) -> dict:
    """The commit a finished spoke ended on, and whether it left uncommitted changes."""
    repo = job["repo_path"]
    return {"head": git_out(repo, "rev-parse", "HEAD"), "dirty": dirty(repo)}


def settle(state: dict, job: dict, result: dict) -> None:
    """Record the finished run and take the job's next step.

    The checkout is read before the job changes, so a git failure leaves the spoke in place and the next tick settles it again.
    """
    if result["status"] in ("done", "needs_fix"):
        result = {**result, "checkout": checkout_after(job)}
    spoke = job["spoke"]
    job["spoke"] = None
    result = run_share(job, result)
    role = spoke["role"]
    cost = result["cost_usd"]
    job["cost_usd"] = round(job["cost_usd"] + (cost or 0), 4)
    record_run(job, spoke, result)
    price = "cost unknown" if cost is None else f"${cost:.2f}"
    advisor = f", {result['advisor_calls']} advisor calls" if result.get("advisor_calls") else ""
    event(job["id"], f"{role} {result['status']} after {minutes(now() - spoke['started'])}, {price}{advisor}: {result.get('summary', '')}")
    if result["status"] in ("done", "needs_fix"):
        job["network_retried"] = job["docker_retried"] = False
    if result.get("replies"):
        keep_replies(job, result["replies"])
    SETTLERS[result["status"]](state, job, role, result)


def skips_documenter(job: dict) -> bool:
    """Log why the documenter's turn is skipped and return True; return False when it runs.

    Once the PR is open, the documenter runs only when the round's commits carry a `- ` bullet: the
    developer writes one per behavior change, so a round without one changed no behavior. The round's
    commits are those authored since the hub sent the round's PR problem to the developer; after a
    requeue they are the whole branch. The checkout must be on the job's branch.
    """
    if not documenter_ready():
        event(job["id"], "documenter skipped: prompts/documenter.md or schemas/documenter.json is missing (build list item 4)", notice=True)
        return True
    if job["pr"] and not branch_bullets(job, job.get("developing_since", 0)):
        event(job["id"], "documenter skipped: the round's commits carry no `- ` bullet, so the round changed no behavior")
        return True
    return False


def step_after(job: dict) -> tuple:
    """The stage and run that follow a finished step of the job's current stage.

    Before the PR opens the order is developer, reviewer, documenter, push. Once the PR is open, a
    round skips the reviewer: cubic and the PR's reviewers review it on GitHub. `start_next` turns a
    documenter run with nothing to document into the push.
    """
    if job["state"] == DOCUMENTING:
        return DOCUMENTING, publish_run()
    if job["state"] == DEVELOPING and not job["pr"]:
        return REVIEWING, spoke_run("reviewer")
    return DOCUMENTING, spoke_run("documenter")


def clean_after(job: dict, role: str, result: dict, step: tuple) -> bool:
    """A spoke that ends with done or needs_fix has committed its work; leftovers park the job."""
    if not result["checkout"]["dirty"]:
        return True
    wait_on_you(job, f"the {role} left uncommitted changes in {job['repo_path']}; commit or discard them", step)
    return False


def note_reviewed(job: dict, result: dict) -> None:
    """Remember the commit a finished review ended on, so the next review of this job covers only what came after."""
    job["reviewed_sha"] = result["checkout"]["head"]


def keep_tldr(job: dict, tldr: dict) -> None:
    """Keep the documenter's TL;DR of the change; one without a motivation and a fix leaves the last kept."""
    kept = {part: str(tldr.get(part) or "").strip() for part in TLDR_PARTS}
    kept["diagram"] = MERMAID_FENCE.sub("", kept["diagram"]).strip()
    if kept["motivation"] and kept["fix"]:
        job["tldr"] = kept


def tldr_lines(tldr: dict) -> list:
    """The TL;DR as the head of the PR body; GitHub draws the `mermaid` block."""
    lines = ["## TL;DR", "", f"**Why:** {tldr['motivation']}", "", f"**Fix:** {tldr['fix']}", ""]
    if tldr["diagram"]:
        lines += ["```mermaid", tldr["diagram"], "```", ""]
    return lines + ["## Changes", ""]


def on_done(state: dict, job: dict, role: str, result: dict) -> None:
    if result.get("tldr"):
        keep_tldr(job, result["tldr"])
    if result.get("report"):
        keep_report(job, result["report"])
    if role == "reviewer":
        note_reviewed(job, result)
    step = step_after(job)
    if not clean_after(job, role, result, step):
        return
    if role == "reviewer" and result.get("full_suite_on_final_tree") == "not run":
        tests = one_line(result.get("tests", ""), 300)
        wait_on_you(job, f"the reviewer returned done, but the full suite did not run on the committed tree ({tests})", step)
        return
    advance(job, step)


def keep_report(job: dict, report: str) -> None:
    """Copy the reviewer's report from its session scratchpad into the job's run folder, where a reboot can't clear it."""
    source = Path(report)
    kept = run_dir(job) / f"{job['seq']:02d}-review.md"
    if source.is_file():
        shutil.copyfile(source, kept)
    event(job["id"], f"review report: {kept if source.is_file() else report}")


def fix_requests_text(role: str, result: dict) -> str:
    lines = [f"# {role.capitalize()} findings: {result.get('summary', '')}", ""]
    for number, request in enumerate(result.get("fix_requests") or [], 1):
        lines += [
            f"{number}. {request.get('claim', '')} (`{request.get('location', '')}`)",
            f"   - Evidence: {request.get('evidence', '')}",
            f"   - Fix: {request.get('fix', '')}",
            "",
        ]
    if result.get("report"):
        lines.append(f"Full review report: {result['report']}")
    return "\n".join(lines) + "\n"


def on_needs_fix(state: dict, job: dict, role: str, result: dict) -> None:
    """Send the reviewer's or the documenter's findings to the developer; only a review counts as a review round."""
    if role == "developer":
        on_failed(state, job, role, {"summary": "the developer returned needs_fix, which only the reviewer and the documenter may return"})
        return
    reviewed = role == "reviewer"
    if result.get("report"):
        keep_report(job, result["report"])
    if reviewed:
        note_reviewed(job, result)
    findings = trigger_path(job, "findings.md")
    findings.write_text(fix_requests_text(role, result))
    step = (DEVELOPING, spoke_run("developer", "--findings", str(findings)))
    if not clean_after(job, role, result, step):
        return
    if reviewed:
        job["rounds"]["review"] += 1
    advance(job, step)


def question_text(number: int, question) -> str:
    """One question as text: a structured question with its evidence and options, or an older session's plain string."""
    if not isinstance(question, dict):
        return str(question)
    options = "; ".join(f"({option.get('label', '')}) {option.get('effect', '')}" for option in question.get("options") or [])
    parts = [
        f"{number}. {question.get('question', '')}",
        f"Evidence: {question['evidence']}" if question.get("evidence") else "",
        f"Options: {options}" if options else "",
        f"Recommended: {question['recommended']}" if question.get("recommended") else "",
    ]
    return " ".join(filter(None, parts))


def structured_asks(hold: dict) -> list:
    """The hold's questions as the agent's objects, or [] when any of them came as plain text."""
    asks = hold.get("asks") or []
    return asks if len(asks) == len(hold["questions"]) else []


def with_exceptions_shown(question):
    """The question with each option's effect naming the check annotations it leaves as is, so the user sees what a pick allows."""
    if not isinstance(question, dict):
        return question
    options = [
        {**option, "effect": f"{option.get('effect', '')} (leaves as is: {', '.join(option['leaves'])})"} if option.get("leaves") else option
        for option in question.get("options") or []
    ]
    return {**question, "options": options}


def on_needs_decision(state: dict, job: dict, role: str, result: dict) -> None:
    asked = [with_exceptions_shown(question) for question in result.get("questions") or [result.get("summary", "")]]
    questions = [question_text(number, question) for number, question in enumerate(asked, 1)]
    asks = [question for question in asked if isinstance(question, dict)]
    job["hold"] = {"kind": "decision", "questions": questions, "asks": asks, "since": now()}
    short = [question.get("question", "") if isinstance(question, dict) else question for question in asked]
    event(job["id"], f"the {role} asks: {' | '.join(short)} — answer with `decide {job['id']} <answer>`", notice=True)


def block_kind(result: dict) -> str:
    """What blocks the spoke. Text that names Docker is a Docker block only while `docker info` fails: when it answers, the daemon is not the cause."""
    detail = f"{result.get('blocked_on', '')} {result.get('summary', '')}"
    if result.get("resume_at") or LIMIT_HIT.search(detail):
        return "usage_limit"
    if "docker" in detail.lower() and not docker_answers():
        return "docker"
    if NETWORK_WORDS.search(detail):
        return "network"
    return "other"


def docker_retried(job: dict) -> bool:
    """Whether the job used its one automatic resume after a Docker block; a record written by an older hub lacks the key."""
    return job.get("docker_retried", False)


def block_plan(job: dict, hold: dict) -> str:
    if hold["on"] == "usage_limit":
        return f"No spoke starts before {clock(hold['resume_at'])}; then it resumes."
    if hold["on"] == "docker" and not docker_retried(job):
        return "It resumes once when `docker info` answers."
    if hold["on"] == "network" and not job["network_retried"]:
        return f"It retries once in {NETWORK_RETRY_SECONDS // 60} min."
    return f"`go {job['id']}` resumes it."


def on_blocked(state: dict, job: dict, role: str, result: dict) -> None:
    kind = block_kind(result)
    hold = {"kind": "blocked", "on": kind, "detail": result.get("blocked_on") or result.get("summary", ""), "since": now(), "resume_at": 0}
    if kind == "usage_limit":
        hold["resume_at"] = result.get("resume_at") or now() + LIMIT_FALLBACK_SECONDS
        state["limit_until"] = max(state["limit_until"], hold["resume_at"])
    job["hold"] = hold
    event(job["id"], f"the {role} is blocked: {hold['detail']}. {block_plan(job, hold)}", notice=True)


def on_failed(state: dict, job: dict, role: str, result: dict) -> None:
    summary = result.get("summary", "")
    resume = resume_run(job, f"Your previous run ended without a result: {summary}\n\nContinue from where you stopped, then return the result.")
    wait_on_you(job, f"the {role} failed: {summary}", (job["state"], resume))


SETTLERS = {
    "done": on_done,
    "needs_fix": on_needs_fix,
    "needs_decision": on_needs_decision,
    "blocked": on_blocked,
    "failed": on_failed,
}


def plural(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


def pr_record(job: dict) -> dict:
    """The job's PR record, with the keys a record written by an older hub lacks; its held review-bot replies become pending replies."""
    pr = job["pr"]
    for key, make in PR_EXTRAS.items():
        pr.setdefault(key, make())
    for url, body in pr.pop("bot_comments", {}).items():
        pr["pending_replies"].setdefault(url, {"inline": True, "body": body})
    return pr


def comment_id(text: str) -> str:
    """The number a comment's URL or id ends with, so a reply can name its comment either way."""
    match = COMMENT_ID.search(text)
    return match[1] if match else text.strip()


def reply_target(pending: dict, named: str) -> Optional[str]:
    """The pending reply that a reply names: by its exact URL, else, for a GitHub comment, by the number its URL or id ends with.

    A check annotation's URL is the service's page, whose last number is often the PR's, so it matches only exactly.
    """
    if named in pending:
        return named
    number = comment_id(named)
    return next((url for url, entry in pending.items() if "annotation" not in entry and comment_id(url) == number), None)


def keep_replies(job: dict, replies: list) -> None:
    """Hold the replies to the PR's review comments for the hub to post after the push.

    A reply to a review bot's summary is dropped: the summary asks for nothing. A reply to a
    comment the hub never sent is a draft for the user. A reply to a check annotation is the
    reason to leave it as is; it counts only after the user picked an option that leaves it.
    """
    pending = pr_record(job)["pending_replies"] if job["pr"] else {}
    sent = {comment_id(key) for key in job["pr"]["seen"]} if job["pr"] else set()
    drafts = []
    for reply in replies:
        named = (reply.get("comment") or "").strip()
        url = reply_target(pending, named)
        body = (reply.get("body") or "").strip()
        if url and "annotation" in pending[url]:
            pending[url].update(body=body, allowed=bool(body and pending[url].get("decided")))
        elif url:
            pending[url]["body"] = body
        elif comment_id(named) not in sent:
            drafts.append(reply)
    if drafts:
        write_replies(job, drafts)


def write_replies(job: dict, replies: list) -> None:
    number = job["pr"]["number"] if job["pr"] else "?"
    path = run_dir(job) / f"{job['seq']:02d}-replies.md"
    lines = [f"# Drafted replies for PR #{number}", "", "Send each one yourself; the hub posts nothing.", ""]
    for reply in replies:
        lines += [f"## {reply.get('comment', '')}", "", (reply.get("body") or "").strip(), ""]
    path.write_text("\n".join(lines))
    event(job["id"], f"{len(replies)} drafted PR replies to send: {path}", notice=True)


def docker_answers() -> bool:
    try:
        return subprocess.run(["docker", "info"], stdin=subprocess.DEVNULL, capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def block_cleared(state: dict, job: dict, hold: dict) -> bool:
    """Whether the hub itself can confirm the block is gone: a limit reset, Docker answering for the one Docker resume, or the one network retry."""
    if hold["on"] == "usage_limit":
        return now() >= max(hold["resume_at"], state["limit_until"])
    if hold["on"] == "docker":
        return not docker_retried(job) and docker_answers()
    if hold["on"] == "network":
        return not job["network_retried"] and now() >= hold["since"] + NETWORK_RETRY_SECONDS
    return False


def settle_spoke(state: dict, job: dict) -> None:
    if not job["spoke"]:
        return
    result = spoke_result(job)
    if result is not None:
        settle(state, job, result)


def clear_block(state: dict, job: dict) -> None:
    hold = job["hold"]
    if not hold or hold["kind"] != "blocked" or job["paused"] or not block_cleared(state, job, hold):
        return
    job["hold"] = None
    if hold["on"] == "network":
        job["network_retried"] = True
    if hold["on"] == "docker":
        job["docker_retried"] = True
    job["next_run"] = resume_run(job, f"The block is cleared ({hold['detail']}). Continue from where you stopped, then return the result.")
    event(job["id"], f"block cleared ({hold['on']}); resuming the {job['session']['role']}")


def switch_to_branch(job: dict) -> None:
    repo, branch, base = job["repo_path"], job["branch"], job["base"]
    if git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0:
        git(repo, "switch", "--quiet", branch)
        return
    git(repo, "fetch", "--quiet", "origin", base)
    git(repo, "switch", "--quiet", "--no-track", "--create", branch, f"origin/{base}")
    event(job["id"], f"created {branch} from origin/{base} in {repo}")


def take_remote_commits(job: dict) -> str:
    """Fast-forward onto commits others pushed to the PR branch and lease the next push on that head; return what blocks it, or "".

    Origin still at the hub's last push means nobody else pushed. The local branch can then be a
    rewrite of that head, such as a conflict round's rebase, and the next push replaces it under the lease.
    """
    repo, branch = job["repo_path"], job["branch"]
    git(repo, "fetch", "--quiet", "origin", branch)
    remote = git_out(repo, "rev-parse", f"refs/remotes/origin/{branch}")
    if remote == job["pushed_sha"]:
        return ""
    if git(repo, "merge-base", "--is-ancestor", remote, "HEAD", check=False).returncode != 0:
        if dirty(repo):
            return f"origin/{branch} has commits the local branch lacks, and {repo} has uncommitted changes"
        if git(repo, "merge", "--quiet", "--ff-only", remote, check=False).returncode != 0:
            return f"local {branch} and origin/{branch} diverged; reconcile them"
        event(job["id"], f"took the new commits on origin/{branch}")
    job["pushed_sha"] = remote
    return ""


def prepare_checkout(job: dict, fresh: bool) -> str:
    """Put the repo checkout on the job's branch; return what blocks that, or "".

    Switching needs a clean tree. A fresh run on a job with a PR first takes the commits others
    pushed to its branch. A resumed run stays on the tree its session left.
    """
    repo = job["repo_path"]
    current = git_out(repo, "branch", "--show-current")
    if current != job["branch"]:
        if dirty(repo):
            return f"uncommitted changes in {repo} on {current or 'a detached HEAD'}"
        switch_to_branch(job)
    if fresh and job["pr"]:
        return take_remote_commits(job)
    return ""


def push(job: dict) -> str:
    """Push the branch only if origin still holds what the hub last saw there (nothing, before the first push); return the error, or ""."""
    repo, branch = job["repo_path"], job["branch"]
    head = git_out(repo, "rev-parse", "HEAD")
    lease = f"--force-with-lease=refs/heads/{branch}:{job['pushed_sha']}"
    pushed = git(repo, "push", "--quiet", lease, "origin", f"{branch}:refs/heads/{branch}", check=False)
    if pushed.returncode:
        return last_line(pushed.stderr) or f"exit status {pushed.returncode}"
    job["pushed_sha"] = head
    return ""


def bullets(body: str) -> list:
    return [line.rstrip() for line in body.splitlines() if line.startswith("- ")]


def branch_bullets(job: dict, since: int) -> list:
    """The `- ` lines of the branch's commits authored at or after `since`.

    The author date survives a rebase; the commit date does not.
    """
    log = git_out(job["repo_path"], "log", "--reverse", f"--format=%at %b{COMMIT_END}", f"origin/{job['base']}..HEAD")
    commits = (entry.strip().partition(" ") for entry in log.split(COMMIT_END) if entry.strip())
    return [line for authored, _, body in commits if int(authored) >= since for line in bullets(body)]


def pr_bullets(job: dict) -> list:
    """The `- ` lines of the PR's commits, leaving out those authored before a requeue that closed the previous PR."""
    commits = gh_json("pr", "view", str(job["pr"]["number"]), "--repo", job["slug"], "--json", "commits")["commits"]
    return [line for commit in commits if iso_epoch(commit.get("authoredDate")) >= replanned_at(job) for line in bullets(commit.get("messageBody") or "")]


def replanned_at(job: dict) -> int:
    """When a requeue last closed the job's PR because its plan changed; 0 if never."""
    return job.get("replanned_at", 0)


def write_body(job: dict, bullets: list, tldr: Optional[dict] = None) -> Path:
    """The PR and squash body: the commits' `- ` bullets, or the title's subject when there are none.

    The PR body starts with the job's TL;DR when it has one; the squash body never does.
    """
    path = run_dir(job) / "pr-body.md"
    subject = job["title"].split(": ", 1)[1]
    head = tldr_lines(tldr) if tldr else []
    path.write_text("\n".join(head + (bullets or [f"- {subject}"])) + "\n")
    return path


def existing_pr(job: dict) -> str:
    """The URL of the one open PR from the repo's own branch into the base at the pushed commit; "" when none or several match.

    A hub killed between `gh pr create` and saving its state leaves such a PR behind.
    """
    listed = gh(
        "pr", "list", "--repo", job["slug"], "--state", "open", "--head", job["branch"],
        "--json", "url,headRefName,baseRefName,headRefOid,isCrossRepository", check=False,
    )
    if listed.returncode:
        return ""
    wanted = (job["branch"], job["base"], job["pushed_sha"], False)
    matches = [pr["url"] for pr in json.loads(listed.stdout) if (pr["headRefName"], pr["baseRefName"], pr["headRefOid"], pr["isCrossRepository"]) == wanted]
    return matches[0] if len(matches) == 1 else ""


def open_pr(job: dict, body: Path) -> str:
    """Open the job's PR, or take over the one a killed hub already opened; return the error, or ""."""
    created = gh(
        "pr", "create", "--repo", job["slug"], "--base", job["base"], "--head", job["branch"],
        "--title", job["title"], "--body-file", str(body), check=False,
    )
    found = existing_pr(job) if created.returncode else ""
    if created.returncode and not found:
        return last_line(created.stderr) or f"exit status {created.returncode}"
    url = found or last_line(created.stdout)
    job["pr"] = {"number": int(url.rstrip("/").rsplit("/", 1)[1]), "url": url, "head": "", "ready_sha": "", "seen": [], "reruns": {}, "handled": [], "note": ""}
    event(job["id"], f"{'took over the open' if found else 'opened'} PR #{job['pr']['number']}: {url}", notice=True)
    return ""


def publish(state: dict, job: dict) -> None:
    """Push the branch, then open its PR or refresh the PR's body; the job then waits on GitHub.

    The PR body lists the bullets of the commits authored since a requeue last closed the job's PR.
    """
    repo, base = job["repo_path"], job["base"]
    step = (DOCUMENTING, publish_run())
    if dirty(repo):
        wait_on_you(job, f"uncommitted changes in {repo} before the push; commit or discard them", step)
        return
    git(repo, "fetch", "--quiet", "origin", base)
    if git_out(repo, "rev-list", "--count", f"origin/{base}..HEAD") == "0":
        wait_on_you(job, f"{job['branch']} has no commits over origin/{base}", step)
        return
    error = push(job)
    if error:
        wait_on_you(job, f"the push failed: {error}", step)
        return
    body = write_body(job, branch_bullets(job, replanned_at(job)), job.get("tldr"))
    if job["pr"] is None:
        error = open_pr(job, body)
        if error:
            wait_on_you(job, f"opening the PR failed: {error}", step)
            return
    else:
        gh("pr", "edit", str(job["pr"]["number"]), "--repo", job["slug"], "--body-file", str(body), check=False)
        event(job["id"], f"pushed {job['pushed_sha'][:12]} to PR #{job['pr']['number']}", notice=True)
        answer_comments(job)
    job["pr"]["head"] = job["pushed_sha"]
    job["pr"]["ready_sha"] = ""
    job["rounds"]["review"] = 0
    advance(job, (PR_OPEN, None))
    release_checkout(state, job)


def start_next(state: dict, job: dict) -> None:
    """Start the job's next step when nothing holds it; a queued job first claims its repo's checkout.

    A fresh documenter run with nothing to document becomes the push, decided here, on the job's branch as it is now.
    """
    if state["paused"] or job["paused"] or job["hold"] or job["spoke"] or not checkout_free(state, job):
        return
    if job["state"] == QUEUED:
        claim_checkout(state, job)
        plan_copy(job).write_text(plan_body(job))
        advance(job, (DEVELOPING, spoke_run("developer")))
        event(job["id"], f"developing in {job['repo_path']}")
    run = job["next_run"]
    if not run or job["state"] not in ACTIVE:
        return
    claim_checkout(state, job)
    if run["role"] != PUBLISH and now() < state["limit_until"]:
        return
    blocker = prepare_checkout(job, fresh=not run["resume"])
    if blocker:
        job["hold"] = {"kind": "blocked", "on": "checkout", "detail": blocker, "since": now(), "resume_at": 0}
        event(job["id"], f"blocked: {blocker}. Fix it, then `go {job['id']}`", notice=True)
        return
    if run["role"] == "documenter" and not run["resume"] and skips_documenter(job):
        run = job["next_run"] = publish_run()
    if run["role"] == PUBLISH:
        publish(state, job)
    else:
        start_spoke(job, run)


def note_once(job: dict, text: str, slot: str = "note") -> None:
    """A notice about a PR that the hub retries every poll, shown again only when the text in its slot of the PR record changes.

    Two notices that can hold in the same poll need a slot each; in one slot they would replace each other and repeat every poll.
    """
    if job["pr"][slot] != text:
        job["pr"][slot] = text
        event(job["id"], text, notice=True)


def note_head(job: dict, head: str) -> None:
    pr = job["pr"]
    if head == pr["head"]:
        return
    if head != job["pushed_sha"]:
        event(job["id"], f"PR #{pr['number']} head moved to {head[:12]}, pushed outside the hub")
    pr["head"] = head


def rebase(state: dict, job: dict) -> Optional[Feedback]:
    """Rebase onto origin/<base> and push; a conflict becomes the developer's trigger. None means nothing more this poll.

    While another job holds the checkout, the rebase waits, and what the PR waits on says so.
    """
    held = held_checkout(state, job)
    if held:
        job["pr"]["waiting_on"].insert(0, f"the hub's rebase {held}")
        return None
    repo, base, number = job["repo_path"], job["base"], job["pr"]["number"]
    blocker = prepare_checkout(job, fresh=True) or (f"uncommitted changes in {repo}" if dirty(repo) else "")
    if blocker:
        note_once(job, f"cannot rebase PR #{number} yet: {blocker}")
        return None
    before = git_out(repo, "rev-parse", "HEAD")
    git(repo, "fetch", "--quiet", "origin", base)
    if git(repo, "rebase", f"origin/{base}", check=False).returncode:
        conflicts = git_out(repo, "diff", "--name-only", "--diff-filter=U").split()
        git(repo, "rebase", "--abort", check=False)
        return Feedback(f"conflict with origin/{base} in {', '.join(conflicts) or 'some files'}", ("--conflict",), ())
    error = push(job)
    if error:
        git(repo, "reset", "--quiet", "--hard", before)
        note_once(job, f"rebased PR #{number} onto origin/{base}, but the push failed, so the rebase was undone: {error}")
        return None
    job["pr"]["head"] = job["pushed_sha"]
    if job.get("reviewed_sha") == before:
        job["reviewed_sha"] = job["pushed_sha"]
    event(job["id"], f"rebased PR #{number} onto origin/{base} and pushed {job['pushed_sha'][:12]}")
    return None


def check_state(check: dict) -> str:
    """`passed`, `failed` or `pending`, for a check run or a commit status."""
    if check.get("__typename") == "StatusContext":
        state = check.get("state", "")
        return "passed" if state == "SUCCESS" else "failed" if state in ("FAILURE", "ERROR") else "pending"
    if check.get("status") != "COMPLETED":
        return "pending"
    conclusion = check.get("conclusion", "")
    return "passed" if conclusion in PASSED_CONCLUSIONS else "failed" if conclusion in FAILED_CONCLUSIONS else "pending"


def failing_runs(checks: list) -> dict:
    """Finished GitHub Actions runs with a failed check, by run id, with their failed check names and latest completion time.

    A run with a check still going is left out: GitHub refuses to re-run it and serves no log for it yet.
    """
    runs, busy = {}, set()
    for check in checks:
        match = ACTIONS_RUN.search(check.get("detailsUrl") or "")
        if not match:
            continue
        state = check_state(check)
        if state == "pending":
            busy.add(match[1])
        if state != "failed":
            continue
        failure = runs.setdefault(match[1], {"names": [], "completed": 0.0})
        failure["names"].append(check.get("name", "?"))
        failure["completed"] = max(failure["completed"], iso_epoch(check.get("completedAt")))
    return {run_id: failure for run_id, failure in runs.items() if run_id not in busy}


def rerun(job: dict, run_id: str, failure: dict, record: dict, key: str, why: str = "") -> None:
    """Re-run a run's failed jobs and note the time under `key` in `record`; a refusal notes 0, so the failure counts as repeated.

    A refusal because the run is still busy notes nothing, so the next poll tries again.
    """
    result = gh("run", "rerun", run_id, "--failed", "--repo", job["slug"], check=False)
    if result.returncode and RERUN_BUSY in result.stderr:
        return
    record[key] = now() if result.returncode == 0 else 0
    outcome = "re-ran its failed jobs" if result.returncode == 0 else f"could not re-run it: {last_line(result.stderr)}"
    event(job["id"], f"CI run {run_id} failed ({', '.join(failure['names'])}){why}; {outcome}")


def ci_log(job: dict, failures: dict) -> Path:
    parts = []
    for run_id, failure in failures.items():
        text = gh("run", "view", run_id, "--repo", job["slug"], "--log-failed", check=False).stdout
        parts.append(f"===== CI run {run_id}: {', '.join(failure['names'])} =====\n{text[-LOG_TAIL_CHARS:]}")
    path = trigger_path(job, "ci.log")
    path.write_text("\n".join(parts))
    return path


def failing_ci(job: dict, head: str, checks: list) -> Optional[Feedback]:
    """Re-run each newly failed Actions run once; the runs that fail again after it become the developer's trigger."""
    pr = job["pr"]
    repeated = {}
    for run_id, failure in failing_runs(checks).items():
        key = f"{head}:{run_id}"
        if key in pr["handled"]:
            continue
        if key not in pr["reruns"]:
            rerun(job, run_id, failure, pr["reruns"], key)
        elif failure["completed"] > pr["reruns"][key]:
            repeated[run_id] = failure
    if not repeated:
        return None
    names = ", ".join(name for failure in repeated.values() for name in failure["names"])
    marks = tuple(("handled", f"{head}:{run_id}") for run_id in repeated)
    return Feedback(f"CI failed again after a rerun ({names})", ("--ci-log", str(ci_log(job, repeated))), marks)


def unfixed_ci(job: dict, head: str, checks: list) -> str:
    """Re-run once more a failure the developer already had at this head, since its round pushed no change.

    Returns the reason to wait on you once that re-run fails too, or "".
    """
    pr = job["pr"]
    stuck = []
    for run_id, failure in failing_runs(checks).items():
        key = f"{head}:{run_id}"
        if key not in pr["handled"]:
            continue
        if key not in pr["retried"]:
            rerun(job, run_id, failure, pr["retried"], key, " at a head the developer left unchanged")
        elif failure["completed"] > pr["retried"][key]:
            stuck.append(f"CI run {run_id} ({', '.join(failure['names'])})")
    if not stuck:
        return ""
    verb = "fails" if len(stuck) == 1 else "fail"
    return f"{', '.join(stuck)} still {verb} at {head[:12]} after a developer round that pushed no change and one more re-run; fix it or re-run it on GitHub"


def comment(kind: str, item: dict) -> dict:
    user = item.get("user") or {}
    location = f"{item.get('path')}:{item.get('line') or item.get('original_line') or '?'}" if kind == "inline" else ""
    return {
        "key": f"{kind}:{item['id']}", "author": user.get("login", ""), "author_type": user.get("type", ""),
        "url": item.get("html_url", ""), "location": location, "body": item.get("body") or "",
        "at": item.get("created_at") or item.get("submitted_at") or "",
    }


def is_reviewer(author: str, author_type: str, me: str) -> bool:
    """A person other than me, or a service: any bot account, as GitHub types it. Only a service's inline comments and checks ask for work; see `asks_for_work`."""
    return author_type == "Bot" or (author_type == "User" and author != me)


def is_annotation(item: dict) -> bool:
    return item["key"].startswith("annotation:")


def service_checks(job: dict, head: str) -> list:
    """The finished check runs at the PR head of every service but GitHub Actions, whose failures take the CI path."""
    if not head:
        return []
    runs = gh_items(f"repos/{job['slug']}/commits/{head}/check-runs", ".check_runs[]")
    return [run for run in runs if run.get("status") == "completed" and (run.get("app") or {}).get("slug") != ACTIONS_APP]


def annotation_link(note: dict) -> str:
    """The service's own page for the annotation when its message names one, else the annotated line on GitHub."""
    found = LINK.search(note.get("message") or "")
    return found[0] if found else f"{note.get('blob_href', '')}#L{note.get('start_line') or ''}"


def annotation_items(job: dict, check: dict) -> list:
    """The check's warning and failure annotations as review items.

    The key holds the service, the file, the title and a repeat count but not the line, so an
    annotation keeps its key when a commit moves its line. The repeat count shifts when an earlier
    repeat goes away, so a user's exception uses the identity instead: the service, the file, the
    title and the link from the service's message. Without a link the identity is empty, and no
    exception can cover the annotation.
    """
    app = check["app"]["slug"]
    items, repeats = [], {}
    for note in gh_items(f"repos/{job['slug']}/check-runs/{check['id']}/annotations"):
        if note.get("annotation_level") not in ANNOTATION_LEVELS:
            continue
        title, message = (note.get("title") or "").strip(), (note.get("message") or "").strip()
        base = f"annotation:{app}:{note.get('path')}:{title or one_line(message, 120)}"
        repeats[base] = repeats.get(base, 0) + 1
        link = LINK.search(message)
        items.append({
            "key": f"{base}#{repeats[base]}", "identity": f"{base}@{link[0]}" if link else "", "author": app, "author_type": "Bot", "url": annotation_link(note),
            "location": f"{note.get('path')}:{note.get('start_line') or '?'}",
            "body": "\n\n".join(filter(None, (title, message, note.get("raw_details")))), "at": check.get("completed_at") or "",
        })
    return items


def failed_check_item(check: dict, head: str) -> dict:
    """A service's failed check as a review item, with the summary it reports; its key holds the head, so a later head's failure is new."""
    app, output = check["app"]["slug"], check.get("output") or {}
    headline = f"`{check.get('name')}` failed: {output.get('title') or check.get('conclusion')}"
    return {
        "key": f"check:{app}:{check.get('name')}:{head}", "author": app, "author_type": "Bot",
        "url": check.get("details_url") or check.get("html_url") or "", "location": "",
        "body": "\n\n".join(filter(None, (headline, output.get("summary"), output.get("text")))), "at": check.get("completed_at") or "",
    }


def without_shared_links(items: list) -> list:
    """The items, with an empty identity for each annotation that shares its link with another, so no exception can cover it."""
    counts = Counter(item["url"] for item in items if is_annotation(item))
    return [{**item, "identity": ""} if is_annotation(item) and counts[item["url"]] > 1 else item for item in items]


def service_findings(job: dict, head: str) -> list:
    """What services report on the PR head through their checks: each failed check, then each warning or failure annotation."""
    items = []
    for check in service_checks(job, head):
        if (check.get("conclusion") or "").upper() in FAILED_CONCLUSIONS:
            items.append(failed_check_item(check, head))
        if (check.get("output") or {}).get("annotations_count"):
            items += annotation_items(job, check)
    return without_shared_links(items)


def open_annotations(job: dict, findings: list) -> list:
    """The check annotations at the head that the user did not allow; each keeps the PR out of Ready."""
    return [item for item in findings if is_annotation(item) and item["identity"] not in job["pr"]["allowed"]]


def note_unfixed(job: dict, annotations: list) -> None:
    """One notice for the check annotations a developer round had and that a service still reports; a round never gets them twice."""
    pr = job["pr"]
    unfixed = [item["location"] for item in annotations if item["key"] in pr["seen"]]
    if not unfixed:
        pr["annotations_note"] = ""
        return
    text = (
        f"{plural(len(unfixed), 'check annotation')} still open on PR #{pr['number']} after a developer round ({', '.join(unfixed)}); "
        "fix it on the branch, or resolve it in the service that reports it"
    )
    note_once(job, text, "annotations_note")


def thread_starter(comments: list) -> tuple:
    """The login and account type of who started a review thread, its login spelled as the REST API spells it."""
    author = (comments[0].get("author") or {}) if comments else {}
    login, kind = author.get("login", ""), author.get("__typename", "")
    return (f"{login}[bot]" if kind == "Bot" else login), kind


def review_threads(job: dict) -> list:
    """Every review thread of the PR: its id, whether it is resolved, whether a reviewer started it, and its comments' URLs."""
    owner, name = job["slug"].split("/")
    data = gh_json(
        "api", "graphql", "-f", f"query={THREADS_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={job['pr']['number']}"
    )
    threads = []
    for node in data["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]:
        comments = node["comments"]["nodes"]
        threads.append({
            "id": node["id"], "resolved": node["isResolved"], "by_reviewer": is_reviewer(*thread_starter(comments), github_login()),
            "urls": [item["url"] for item in comments],
        })
    return threads


def open_review_threads(job: dict) -> list:
    """The unresolved threads a reviewer started, a review bot or a person other than me; each keeps the PR out of Ready."""
    return [thread for thread in review_threads(job) if thread["by_reviewer"] and not thread["resolved"]]


def answer_comments(job: dict) -> None:
    """After a push, post the developer's reply to each review comment it answered.

    A reply on a review thread also resolves the thread. A reply to a conversation comment or a
    review body goes out as a PR comment that links to it. A thread left without a reply stays
    open with a notice, so the user answers it. A check annotation is never posted to: one the
    user allowed stops counting against Ready, and the others count until the service drops them.
    """
    pr = pr_record(job)
    pending = pr["pending_replies"]
    if not pending:
        return
    for url in [url for url, entry in pending.items() if "annotation" in entry]:
        entry = pending.pop(url)
        if entry.get("allowed") and not entry["annotation"]:
            event(job["id"], f"check annotation at {entry['location']} still blocks PR #{pr['number']}: it has no link of its own, so the hub can't tell it from another annotation; fix it, or resolve it in the service", notice=True)
        elif entry.get("allowed"):
            pr["allowed"][entry["annotation"]] = entry["body"]
            event(job["id"], f"check annotation at {entry['location']} left as is on PR #{pr['number']}, as you decided: {entry['body']}", notice=True)
    resolved = posted = unanswered = 0
    for thread in review_threads(job):
        bodies = [pending[url]["body"] for url in thread["urls"] if url in pending and pending[url]["inline"]]
        if not bodies:
            continue
        body = next(filter(None, bodies), "")
        if not body and thread["resolved"]:
            continue
        fields = ("-f", f"query={RESOLVE_MUTATION}", "-f", f"thread={thread['id']}", "-f", f"body={body}")
        if body and gh("api", "graphql", *fields, check=False).returncode == 0:
            resolved += 1
        else:
            unanswered += 1
    for url, reply in pending.items():
        if reply["inline"] or not reply["body"]:
            continue
        path = f"repos/{job['slug']}/issues/{pr['number']}/comments"
        if gh("api", "--method", "POST", path, "-f", f"body=Re: {url}\n\n{reply['body']}", check=False).returncode == 0:
            posted += 1
        else:
            unanswered += 1
    pr["pending_replies"] = {}
    if resolved:
        event(job["id"], f"replied to and resolved {plural(resolved, 'review thread')} on PR #{pr['number']}")
    if posted:
        event(job["id"], f"replied to {plural(posted, 'comment')} on PR #{pr['number']}")
    if unanswered:
        text = f"{plural(unanswered, 'review comment')} on PR #{pr['number']} still open: the developer gave no reply, or GitHub refused it"
        event(job["id"], f"{text}; answer on GitHub: {pr['url']}", notice=True)


def read_migrations_path(slug: str) -> str:
    """The migrations path repos.json gives the repo, matched by slug without regard to case; "" when the file or the repo's entry is missing.

    Raises OSError or ValueError for a file that can't be read or parsed, or an entry of the wrong shape.
    """
    if not REPOS_PATH.exists():
        return ""
    repos = json.loads(REPOS_PATH.read_text())
    if not isinstance(repos, dict):
        raise ValueError("the file must hold one JSON object keyed by GitHub slug")
    entry = next((entry for key, entry in repos.items() if key.lower() == slug.lower()), {})
    path = entry.get("migrations", "") if isinstance(entry, dict) else None
    if not isinstance(path, str):
        raise ValueError(f'the entry of {slug} must be an object like {{"migrations": "db/versions"}}')
    return path


def migrations_path(job: dict) -> str:
    """The repo's migrations path from repos.json; "" when the file or the repo's entry is missing.

    A file the hub can't use also means no path for the poll, with one notice that names the file and the error. `merge` refuses on such a file.
    """
    try:
        return read_migrations_path(job["slug"])
    except (OSError, ValueError) as error:
        note_once(job, f"{REPOS_PATH} can't be used, so PR #{job['pr']['number']} gets no migration check: {describe(error)}", "repos_note")
        return ""


def base_migrations(job: dict, head: str) -> int:
    """How many commits of origin/<base> touch the repo's migrations path and are missing from the PR head; 0 for a repo without such a path."""
    path = migrations_path(job)
    if not path:
        return 0
    repo, base = job["repo_path"], job["base"]
    git(repo, "fetch", "--quiet", "origin", base, job["branch"])
    return int(git_out(repo, "rev-list", "--count", f"{head or job['pushed_sha']}..origin/{base}", "--", path))


def adds_migration(job: dict, head: str) -> bool:
    """Whether the branch adds a file under the repo's migrations path; a rebase onto a new base migration then leaves two migration heads."""
    path = migrations_path(job)
    span = f"origin/{job['base']}...{head or job['pushed_sha']}"
    return bool(path) and bool(git_out(job["repo_path"], "diff", "--name-only", "--diff-filter=A", span, "--", path))


def migration_gap(job: dict, lacking: int) -> str:
    return f"{plural(lacking, 'migration commit')} behind {job['base']}"


def new_comments(job: dict) -> list:
    """PR conversation comments, review bodies and inline comments by reviewers that no developer run has seen.

    The body of an approving review is left out: "LGTM" asks for nothing.
    """
    me = github_login()
    seen = set(job["pr"]["seen"])
    prefix, number = f"repos/{job['slug']}", job["pr"]["number"]
    sources = (
        ("issue", f"{prefix}/issues/{number}/comments"),
        ("review", f"{prefix}/pulls/{number}/reviews"),
        ("inline", f"{prefix}/pulls/{number}/comments"),
    )
    comments = [comment(kind, item) for kind, path in sources for item in gh_items(path) if item.get("state") != "APPROVED"]
    return [c for c in comments if c["key"] not in seen and is_reviewer(c["author"], c["author_type"], me) and c["body"].strip()]


def asks_for_work(item: dict) -> bool:
    """False for a service's conversation comment or review body: it is the service's summary, and its findings come as inline comments or check annotations."""
    return not (item["author_type"] == "Bot" and item["key"].startswith(("issue:", "review:")))


def round_label(items: list) -> str:
    """The items that ask for work, in words, such as `1 new comment, 2 new check annotations`."""
    counts = {}
    for item in filter(asks_for_work, items):
        noun = next((noun for prefix, noun in ROUND_NOUNS if item["key"].startswith(prefix)), "new comment")
        counts[noun] = counts.get(noun, 0) + 1
    return ", ".join(plural(number, noun) for noun, number in counts.items())


def settled(comments: list) -> bool:
    """No new comment for COMMENT_QUIET_SECONDS, so a reviewer's burst reaches the developer as one round."""
    return now() - max(iso_epoch(c["at"]) for c in comments) >= COMMENT_QUIET_SECONDS


def bot_text(body: str) -> str:
    """A review bot's comment without its hidden markers, its prompt for other agents, its buttons and its footer."""
    for noise in BOT_NOISE:
        body = noise.sub("", body)
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def item_heading(item: dict) -> str:
    """The heading of one review item in the developer's file; a service's item is marked as a claim to check."""
    where = f" on `{item['location']}`" if item["location"] else ""
    if item["author_type"] != "Bot":
        return f"## {item['author']}{where}"
    kind = " check annotation" if is_annotation(item) else " failed check" if item["key"].startswith("check:") else ""
    return f"## {item['author']}{kind} (a bot: check its claim){where}"


def comments_feedback(job: dict, comments: list) -> Feedback:
    """The round's review items in one file for the developer: comments, check annotations and failed checks.

    Each comment that asks for work, and each check annotation, gets a pending reply. A failed
    check gets none: the service reports again on the next push.
    """
    pr = job["pr"]
    path = trigger_path(job, "comments.md")
    lines = [f"# Review comments on PR #{pr['number']} ({pr['url']})", ""]
    for item in comments:
        body = bot_text(item["body"]) if item["author_type"] == "Bot" else item["body"].strip()
        if not body:
            continue
        lines += [item_heading(item), f"Comment: {item['url']}", "", body, ""]
        if is_annotation(item):
            pr["pending_replies"][item["url"]] = {"inline": False, "body": "", "annotation": item["identity"], "location": item["location"]}
        elif asks_for_work(item) and not item["key"].startswith("check:"):
            pr["pending_replies"][item["url"]] = {"inline": bool(item["location"]), "body": ""}
    path.write_text("\n".join(lines))
    return Feedback(round_label(comments), ("--comments", str(path)), tuple(("seen", c["key"]) for c in comments))


def request_developer(job: dict, feedback: Feedback) -> None:
    """Send one PR problem to the developer, on the PR_ROUND profile. A PR round starts here: the commits authored from now on are the round's."""
    pr = job["pr"]
    for list_name, key in feedback.marks:
        pr[list_name].append(key)
    pr["ready_sha"] = ""
    pr["waiting_on"] = []
    job["rounds"]["pr"] += 1
    job["developing_since"] = int(now())
    advance(job, (DEVELOPING, spoke_run("developer", *feedback.args, profile=PR_ROUND)))
    event(job["id"], f"PR #{pr['number']}: {feedback.label}; developer round {job['rounds']['pr']}", notice=True)


def build_gaps(checks: list) -> list:
    """What the build still lacks, in words: failed checks, running checks, or no checks at all."""
    names = {}
    for check in checks:
        names.setdefault(check_state(check), []).append(check.get("name") or check.get("context") or "?")
    gaps = [f"{plural(len(names[key]), 'check')} {word} ({', '.join(names[key])})" for key, word in (("failed", "failed"), ("pending", "running")) if key in names]
    return gaps if checks else ["no checks reported yet"]


def ready_gaps(view: dict, threads: list, annotations: list) -> list:
    """What keeps the PR from Ready, the merge state and the base's migrations aside: the build, the reviewers' open threads and the open check annotations."""
    gaps = build_gaps(view.get("statusCheckRollup") or [])
    if threads:
        gaps.append(f"{plural(len(threads), 'open review thread')}")
    if annotations:
        gaps.append(plural(len(annotations), "open check annotation"))
    return gaps


def approval_gap(view: dict) -> str:
    decision = view.get("reviewDecision")
    if decision == "APPROVED":
        return ""
    return CHANGES_REQUESTED if decision == "CHANGES_REQUESTED" else NO_APPROVAL


def lacks_approval(job: dict) -> bool:
    """Whether the last poll found the PR without an approval; a Ready PR that has one waits on GitHub's merge state."""
    return any(wait in (NO_APPROVAL, CHANGES_REQUESTED) for wait in job["pr"].get("waiting_on") or [])


def rebase_report(view: dict) -> str:
    """GitHub's report of a branch that is behind its base or in conflict with it, in words."""
    return f"GitHub reports the branch {view['mergeStateStatus'].lower()}"


def merge_state_gap(view: dict) -> str:
    """Why GitHub's merge state rules out a merge; "" for a state that allows one."""
    state = view.get("mergeStateStatus")
    if state in MERGEABLE_STATES:
        return ""
    if state == MERGE_STATE_UNKNOWN:
        return MERGE_STATE_WAIT
    if state in REBASE_STATES:
        return rebase_report(view)
    return f"GitHub reports the merge {state.lower()}" if state else "GitHub reports no merge state"


def waiting_on(job: dict, view: dict, gaps: list, lacking: int) -> list:
    """Everything the PR still waits on, for `status` and the board; `lacking` counts the base migration commits the head lacks."""
    waits = list(gaps)
    if view.get("mergeStateStatus") == MERGE_STATE_UNKNOWN:
        waits.append(MERGE_STATE_WAIT)
    if view.get("mergeStateStatus") in REBASE_STATES:
        waits.append(f"{rebase_report(view)}; the hub rebases it")
    elif lacking and adds_migration(job, view["headRefOid"]):
        waits.append(f"{migration_gap(job, lacking)}, and the branch adds a migration; the developer reorders the branch's migration once the rest is settled")
    elif lacking:
        waits.append(f"{migration_gap(job, lacking)}; the hub rebases once the rest is settled")
    return waits + list(filter(None, [approval_gap(view) or (not waits and merge_state_gap(view))]))


def set_pr_stage(job: dict, target: str, head: str, reason: str = "") -> None:
    """Move the job between pr_open, ready and done, with one notice per change."""
    pr, previous = job["pr"], job["state"]
    if target == PR_OPEN:
        if previous != PR_OPEN:
            job["state"] = PR_OPEN
            pr["ready_sha"] = ""
            lost = "ready to merge" if previous == DONE else "ready"
            event(job["id"], f"PR #{pr['number']} is no longer {lost}: {reason}", notice=True)
        return
    if previous == target and pr["ready_sha"] == head:
        return
    job["state"] = target
    pr["ready_sha"] = head
    if target == DONE:
        event(job["id"], f"ready to merge: PR #{pr['number']} at {head[:12]}; type `merge {job['id']}`", notice=True)
    elif previous == DONE:
        event(job["id"], f"PR #{pr['number']} is no longer ready to merge: {reason}", notice=True)
    else:
        text = "its build is green, no review thread or check annotation is open, it has no conflict and it lacks no base migration; it can't merge yet: " + reason
        event(job["id"], f"ready: PR #{pr['number']} at {head[:12]}: {text}", notice=True)


def request_rebase_round(job: dict, head: str, feedback: Feedback) -> None:
    """Send a conflict or a base migration to the developer, once per head.

    A round that left the head as it was did not settle its trigger. The same trigger at that head
    then parks the job, as `unfixed_ci` does for CI, so the same round never starts twice. The
    PR record's `rebase_rounds` holds each round requested; `requeue` empties it.
    """
    trigger = feedback.args[0]
    key = f"{head}:{trigger}"
    if key in job["pr"]["rebase_rounds"]:
        reason = f"{feedback.label}, still at {head[:12]} after a developer round with `{trigger}` that pushed no change; settle it on the branch and push"
        wait_on_you(job, reason, (PR_OPEN, None))
        return
    request_developer(job, feedback._replace(marks=(("rebase_rounds", key),)))


def bring_base_in(state: dict, job: dict, head: str, lacking: int) -> None:
    """Rebase the branch onto its base and push; a conflict goes to the developer with `--conflict`.

    A head that lacks a base migration while the branch adds a migration goes to the developer with
    `--migrations` instead: a rebase would leave two migration heads.
    """
    if lacking and adds_migration(job, head):
        label = f"{migration_gap(job, lacking)}, and the branch adds a migration"
        request_rebase_round(job, head, Feedback(label, ("--migrations",), ()))
        return
    conflict = rebase(state, job)
    if conflict:
        request_rebase_round(job, head, conflict)


def update_readiness(state: dict, job: dict, view: dict, gaps: list, lacking: int) -> None:
    """Ready: a green build, no open review thread or check annotation, no conflict and no base migration that the head lacks. Done: Ready, approved and in a merge state that `merge` accepts.

    GitHub's report of a conflict starts a rebase earlier in the poll. While GitHub has not computed
    the merge state, the PR can still have a conflict, and the next poll has the state. With nothing
    else missing, the job then keeps its stage: no promotion, no demotion and no notice.
    """
    head = view["headRefOid"]
    if gaps:
        set_pr_stage(job, PR_OPEN, head, "; ".join(gaps))
        return
    if lacking:
        set_pr_stage(job, PR_OPEN, head, migration_gap(job, lacking))
        bring_base_in(state, job, head, lacking)
        return
    if view.get("mergeStateStatus") == MERGE_STATE_UNKNOWN:
        return
    gap = approval_gap(view) or merge_state_gap(view)
    set_pr_stage(job, READY if gap else DONE, head, gap)


def finish(state: dict, job: dict, text: str) -> None:
    job["state"] = MERGED
    job["next_run"] = job["hold"] = job["waiting"] = None
    release_checkout(state, job)
    hours = (now() - job["created"]) / 3600
    event(job["id"], f"finished: {text}; ${job['cost_usd']:.2f} in spokes, {hours:.1f} h since queued", notice=True)


def poll_pr(state: dict, job: dict) -> None:
    """Act on the PR's GitHub state, one problem per poll: a branch GitHub reports behind or in conflict, a CI failure the developer left unchanged, a CI failure, then review comments with the services' check findings; else readiness, which takes in the base's new migrations first."""
    if job["state"] not in ON_GITHUB or job["paused"]:
        return
    pr = pr_record(job)
    view = gh_json("pr", "view", str(pr["number"]), "--repo", job["slug"], "--json", PR_FIELDS)
    if view["state"] != "OPEN":
        finish(state, job, "PR merged on GitHub" if view["state"] == "MERGED" else "PR closed without a merge")
        return
    head = view["headRefOid"]
    note_head(job, head)
    findings = service_findings(job, head)
    annotations = open_annotations(job, findings)
    gaps = ready_gaps(view, open_review_threads(job), annotations)
    lacking = base_migrations(job, head)
    pr["waiting_on"] = waiting_on(job, view, gaps, lacking)
    if view.get("mergeStateStatus") in REBASE_STATES:
        set_pr_stage(job, PR_OPEN, head, rebase_report(view))
        bring_base_in(state, job, head, lacking)
        return
    checks = view.get("statusCheckRollup") or []
    unfixed = unfixed_ci(job, head, checks)
    if unfixed:
        wait_on_you(job, unfixed, (PR_OPEN, None))
        return
    ci = failing_ci(job, head, checks)
    if ci:
        request_developer(job, ci)
        return
    comments = new_comments(job) + [item for item in findings if item["key"] not in pr["seen"]]
    if not any(asks_for_work(item) for item in comments):
        pr["seen"] += [item["key"] for item in comments]
        note_unfixed(job, annotations)
        update_readiness(state, job, view, gaps, lacking)
    elif settled(comments):
        request_developer(job, comments_feedback(job, comments))
    else:
        quiet_wait = f"{round_label(comments)}; the developer gets them after {COMMENT_QUIET_SECONDS // 60} quiet min"
        pr["waiting_on"].insert(0, quiet_wait)
        set_pr_stage(job, PR_OPEN, head, quiet_wait)


PHASES = (settle_spoke, clear_block, poll_pr, start_next)


def count_errors(job: dict, error: str) -> None:
    if not error:
        job["errors"] = 0
        return
    job["errors"] += 1
    if job["errors"] == MAX_ERRORS:
        event(job["id"], f"hub error {MAX_ERRORS} times in a row, still trying: {error}", notice=True)


def tick(state: dict) -> None:
    """One pass of the loop: the heartbeat, then each phase over each open job; a job's error stays with that job.

    A job's error count is the passes in a row that failed for it. Only the GitHub poll acts on a job
    in `pr_open`, `ready` or `done`, so a tick without the poll leaves that job's count as it is unless
    the tick failed for it: three failed polls in a row give the `hub error` notice.
    """
    HEARTBEAT_PATH.write_text(f"{now():.0f}\n")
    github_due = not state["paused"] and now() - state["last_github_poll"] >= GITHUB_POLL_SECONDS
    unpolled = set() if github_due else {job["id"] for job in ordered_jobs(state) if job["state"] in ON_GITHUB}
    errors = {}
    for phase in PHASES:
        if phase is poll_pr and not github_due:
            continue
        for job in ordered_jobs(state):
            try:
                phase(state, job)
            except Exception as error:
                errors[job["id"]] = f"{phase.__name__}: {describe(error)}"
                log(f"{job['id']}: {errors[job['id']]}")
    if github_due:
        state["last_github_poll"] = now()
    for job in ordered_jobs(state):
        error = errors.get(job["id"], "")
        if error or job["id"] not in unpolled:
            count_errors(job, error)


def interrupt(job: dict, reason: str) -> None:
    """Stop the job's spoke, record its run as interrupted with an unknown cost, and park the job for `go`."""
    spoke = job["spoke"]
    stop_spoke(job)
    job["spoke"] = None
    record_run(job, spoke, {"status": "interrupted", "summary": reason, **NO_USAGE})
    resume = resume_run(job, "The hub stopped during your previous run. Continue from where you stopped, then return the result.")
    wait_on_you(job, f"the hub stopped ({reason}) during the {spoke['role']} run", (job["state"], resume))


def shut_down(reason: str) -> None:
    """Stop every running spoke, park its job for `go`, and drop the heartbeat so the watcher reports nothing stale."""
    with locked_state() as state:
        running = [job for job in state["jobs"].values() if job["spoke"]]
        for job in running:
            interrupt(job, reason)
    HEARTBEAT_PATH.unlink(missing_ok=True)
    event("hub", f"{reason}; interrupted spokes: {', '.join(job['id'] for job in running) or 'none'}", notice=True)


def running_pid(path: Path, marker: str) -> Optional[int]:
    """The pid in a pid file when it is another live process whose command names `marker`, so a reused pid never counts."""
    with contextlib.suppress(OSError, ValueError):
        pid = int(path.read_text())
        if pid != os.getpid():
            command = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
            if marker in command:
                return pid
    return None


@contextlib.contextmanager
def pid_file():
    PID_PATH.write_text(str(os.getpid()))
    try:
        yield
    finally:
        PID_PATH.unlink(missing_ok=True)


def request_stop(signum: int, _frame) -> None:
    STOP["signal"] = signal.Signals(signum).name


def sleep_until_next_tick() -> None:
    deadline = time.monotonic() + TICK_SECONDS
    while not STOP["signal"] and time.monotonic() < deadline:
        time.sleep(1)


def run_hub() -> None:
    """Loop until a stop signal; the signal only sets a flag, so a tick always finishes and saves before the hub stops."""
    holder = running_pid(PID_PATH, "hub.py")
    if holder:
        print(f"already running as pid {holder}")
        return
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, request_stop)
    HUB_HOME.mkdir(parents=True, exist_ok=True)
    with pid_file():
        event("hub", f"started as pid {os.getpid()}", notice=True)
        try:
            while not STOP["signal"]:
                with locked_state() as state:
                    tick(state)
                sleep_until_next_tick()
        except Exception as error:
            shut_down(f"crashed: {describe(error)}")
            raise
        shut_down(f"stopped by {STOP['signal']}")


def repo_root(repo: str) -> str:
    try:
        return git(str(Path(repo).expanduser()), "rev-parse", "--show-toplevel").stdout.strip()
    except (subprocess.CalledProcessError, OSError) as error:
        raise HubError(f"{repo} is not a git repo: {describe(error)}")


def github_slug(repo: str) -> str:
    url = git(repo, "config", "--get", "remote.origin.url", check=False).stdout.strip()
    match = GITHUB_REMOTE.search(url)
    if not match:
        raise HubError(f"origin of {repo} is not a GitHub repo: {url or 'no origin'}")
    return match["slug"]


def default_branch(repo: str) -> str:
    ref = git(repo, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", check=False).stdout.strip()
    if not ref:
        raise HubError(f"cannot tell origin's default branch in {repo}; pass --base")
    return ref.removeprefix("origin/")


def words(text: str) -> list:
    return re.findall(r"[a-z0-9]+", text.lower())


def short_name(subject: str) -> str:
    """A job id for a job with no ticket: the subject's first three words that are not filler."""
    meaningful = [word for word in words(subject) if word not in STOPWORDS]
    return "-".join(meaningful[:3] or words(subject)[:3]) or "job"


def slugify(text: str, limit: int = 50) -> str:
    slug = ""
    for word in words(text):
        candidate = f"{slug}-{word}" if slug else word
        if len(candidate) > limit:
            break
        slug = candidate
    return slug or "change"


def branch_name(match: re.Match) -> str:
    prefix = f"{match['type']}/{match['ticket']}-" if match["ticket"] else f"{match['type']}/"
    return prefix + slugify(match["subject"])


def unique(name: str, taken) -> str:
    candidate, number = name, 1
    while candidate in taken:
        number += 1
        candidate = f"{name}-{number}"
    return candidate


def branch_taken(repo: str, branch: str, state: dict) -> bool:
    if any(job["branch"] == branch for job in state["jobs"].values()):
        return True
    refs = (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}")
    return any(git(repo, "rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0 for ref in refs)


def unique_branch(repo: str, name: str, state: dict) -> str:
    candidate, number = name, 1
    while branch_taken(repo, candidate, state):
        number += 1
        candidate = f"{name}-{number}"
    return candidate


def plan_header(job_id: str, match: re.Match, title: str, repo: str, base: str) -> str:
    """The YAML header DESIGN.md defines; the title is JSON-quoted, which is valid YAML."""
    lines = [
        "---", f"id: {job_id}", f"ticket: {match['ticket'] or 'null'}", f"title: {json.dumps(title, ensure_ascii=False)}",
        f"repo: {Path(repo).name}", f"base: {base}", "status: approved", "---", "", "",
    ]
    return "\n".join(lines)


def new_job(job_id: str, match: re.Match, title: str, plan: Path, repo: str, slug: str, base: str, branch: str) -> dict:
    return {
        "id": job_id, "ticket": match["ticket"], "title": title, "plan": str(plan), "repo": Path(repo).name,
        "repo_path": repo, "slug": slug, "base": base, "branch": branch, "state": QUEUED, "created": now(),
        "paused": False, "rounds": {"review": 0, "pr": 0}, "seq": 0, "cost_usd": 0.0, "next_run": None,
        "spoke": None, "session": None, "hold": None, "waiting": None, "pr": None, "pushed_sha": "",
        "network_retried": False, "docker_retried": False, "errors": 0, "replanned_at": 0,
    }


def plan_file(plan_arg: str) -> Path:
    """The plan's resolved path, which keys its plan check stamp; a path with no file is refused."""
    plan = Path(plan_arg).expanduser().resolve()
    if not plan.is_file():
        raise HubError(f"no plan at {plan}")
    return plan


def stamp(plan_arg: str) -> Path:
    """Record that the plan had its plan check: the hash of its body as it is now, under its resolved path. Return that path."""
    plan = plan_file(plan_arg)
    with locked_state() as state:
        state["plan_checks"][str(plan)] = body_hash(body_of(plan))
    return plan


def require_plan_check(state: dict, plan: Path, body: str) -> None:
    """Refuse a plan with no plan check stamp, or with a body that changed after its stamp."""
    stamped = state["plan_checks"].get(str(plan))
    if stamped is None:
        raise HubError(f"{plan} has no plan check; {PLAN_CHECK_WAYS_OUT}")
    if stamped != body_hash(body):
        raise HubError(f"{plan} changed after its plan check; {PLAN_CHECK_WAYS_OUT}")


def enqueue(plan_arg: str, repo_arg: str, title: str, base_arg: Optional[str] = None, unchecked: bool = False) -> dict:
    """Write the plan header, add the job to the queue, and return the job; `unchecked` queues a plan without its plan check."""
    plan = plan_file(plan_arg)
    body = body_of(plan)
    if not re.search(r"^## Tests\b", body, re.M):
        raise HubError(f"{plan} has no `## Tests` section; the developer implements it as written")
    match = TITLE.match(title)
    if not match:
        raise HubError(f"title {title!r} is not `<type>/<TICKET>: <subject>` or `<type>: <subject>`")
    repo = repo_root(repo_arg)
    slug = github_slug(repo)
    base = base_arg or default_branch(repo)
    with locked_state() as state:
        for job in state["jobs"].values():
            if job["plan"] == str(plan) and job["state"] != MERGED:
                raise HubError(f"{plan} is already job {job['id']} ({job['state']})")
        if not unchecked:
            require_plan_check(state, plan, body)
        job_id = unique(match["ticket"] or short_name(match["subject"]), state["jobs"])
        branch = unique_branch(repo, branch_name(match), state)
        plan.write_text(plan_header(job_id, match, title, repo, base) + body)
        job = new_job(job_id, match, title, plan, repo, slug, base, branch)
        state["jobs"][job_id] = job
        skipped = " (no plan check)" if unchecked else ""
        event(job_id, f"queued: {title}; branch {branch} in {repo}, from origin/{base}{skipped}", notice=True)
    return job


def answers_by_number(answer: str, count: int) -> dict:
    """The answer to each question number: the whole answer for one question, `1: yes; 2: no` for several."""
    if count == 1:
        return {1: answer.strip()}
    return {int(number): text for number, text in ANSWER_PART.findall(answer)}


def picked_option(ask: dict, answer: str) -> dict:
    """The option whose label is the answer, or {} for an answer in the user's own words."""
    return next((option for option in ask.get("options") or [] if option.get("label", "").strip().lower() == answer.strip().lower()), {})


def chosen(ask: dict, answer: str) -> str:
    """The answer with the effect of the option it names, so the decision reads without the question's menu."""
    option = picked_option(ask, answer)
    return f"{option['label']}: {option.get('effect', '')}" if option else answer


def decisions(hold: dict, answer: str) -> list:
    """One `question → answer` line per question.

    A plain-text question carries its options in its text, so it is kept whole; when the answer isn't
    numbered per question, the plain-text questions share one line with the answer as typed.
    """
    asks = structured_asks(hold)
    answers = answers_by_number(answer, len(hold["questions"]))
    if not asks and len(answers) == len(hold["questions"]):
        return [f"{one_line(question, PLAIN_QUESTION_CHARS)} → {answers[number]}" for number, question in enumerate(hold["questions"], 1)]
    if not asks:
        return [f"{one_line(' '.join(hold['questions']), PLAIN_QUESTION_CHARS)} → {answer}"]
    return [f"{one_line(ask.get('question', ''))} → {one_line(chosen(ask, answers.get(number, answer)))}" for number, ask in enumerate(asks, 1)]


def record_decision(plan: Path, decided: list) -> None:
    """Append the decided lines under the plan's `## Decisions`, adding the section when it is missing."""
    text = plan.read_text()
    entry = "\n".join(f"- {date.today():%Y-%m-%d}: {line}" for line in decided)
    heading = re.search(r"^## Decisions[^\n]*\n", text, re.M)
    if not heading:
        plan.write_text(text.rstrip("\n") + f"\n\n## Decisions\n\n{entry}\n")
        return
    following = re.compile(r"^## ", re.M).search(text, heading.end())
    end = following.start() if following else len(text)
    section = text[heading.end():end].rstrip("\n")
    tail = text[end:]
    updated = text[: heading.end()] + (section + "\n" if section else "\n") + entry + "\n"
    plan.write_text(updated + ("\n" + tail if tail else ""))


def note_decided_annotations(job: dict, hold: dict, answer: str) -> None:
    """Let a reply leave a check annotation as is only when an option the user picked lists it under `leaves`.

    Any other answer to a question that offered it withdraws an earlier permission.
    """
    if not job["pr"]:
        return
    answers = answers_by_number(answer, len(hold["questions"]))
    offered, granted = set(), set()
    for number, ask in enumerate(structured_asks(hold), 1):
        offered.update(url for option in ask.get("options") or [] for url in option.get("leaves") or [])
        granted.update(picked_option(ask, answers.get(number, answer)).get("leaves") or [])
    for url, entry in pr_record(job)["pending_replies"].items():
        if "annotation" in entry and url in offered:
            entry.update(decided=url in granted, allowed=url in granted and entry.get("allowed", False))


def decide(job: dict, answer: str) -> None:
    hold = job["hold"]
    if not hold or hold["kind"] != "decision":
        raise HubError(f"{job['id']} has no open question")
    decided = decisions(hold, answer)
    note_decided_annotations(job, hold, answer)
    record_decision(Path(job["plan"]), decided)
    if plan_copy(job).is_file():
        record_decision(plan_copy(job), decided)
    questions = "\n".join(hold["questions"])
    recorded = "\n".join(f"- {line}" for line in decided)
    job["hold"] = None
    job["next_run"] = resume_run(
        job,
        f"The user answered.\n\nYour questions:\n{questions}\n\nAnswer: {answer}\n\n"
        f"Recorded under `## Decisions` in the plan:\n{recorded}\n\nContinue from where you stopped, then return the result.",
    )
    event(job["id"], f"decided: {answer}")


def go(state: dict, job_id: Optional[str]) -> None:
    """Lift a pause or a block, or take the step a waiting job parked on."""
    if job_id is None:
        if not state["paused"]:
            raise HubError("the hub is not paused; `go` needs a job id")
        state["paused"] = False
        event("hub", "resumed", notice=True)
        return
    job = find_job(state, job_id)
    hold = job["hold"]
    if job["paused"]:
        job["paused"] = False
        event(job["id"], "resumed", notice=True)
    elif hold and hold["kind"] == "decision":
        raise HubError(f"{job['id']} waits on a question; answer it with `decide {job['id']} <answer>`")
    elif hold:
        job["hold"] = None
        if hold["on"] != "checkout":
            job["next_run"] = resume_run(job, f"The block is cleared ({hold['detail']}). Continue from where you stopped, then return the result.")
        event(job["id"], f"go: you cleared the block ({hold['detail']})")
    elif job["state"] == WAITING:
        waiting = job["waiting"]
        job["waiting"] = None
        advance(job, (waiting["next_state"], waiting["next_run"]))
        event(job["id"], f"go: {go_effect(waiting['next_run'])}")
    else:
        raise HubError(f"{job['id']} is {job['state']}; there is nothing for `go` to continue")


def pause(state: dict, job_id: Optional[str]) -> None:
    if job_id is None:
        state["paused"] = True
        event("hub", "paused: no spoke starts and no PR action until `go`; running spokes finish", notice=True)
        return
    job = find_job(state, job_id)
    job["paused"] = True
    event(job["id"], f"paused: a running spoke finishes, nothing else starts until `go {job['id']}`", notice=True)


def close_pr(job: dict, reason: str) -> None:
    """Close the job's PR with the reason as its comment; the branch stays, and the next round opens a new PR from it."""
    if not job["pr"]:
        raise HubError(f"{job['id']} has no open PR to close; requeue it without a reason")
    number = job["pr"]["number"]
    comment = f"Closed: the plan changed, so this work starts over in a new PR from `{job['branch']}`.\n\n{reason}"
    closed = gh("pr", "close", str(number), "--repo", job["slug"], "--comment", comment, check=False)
    if closed.returncode:
        raise HubError(f"closing PR #{number} failed, so {job['id']} was not requeued: {last_line(closed.stderr or closed.stdout)}")
    job["pr"] = None
    job["replanned_at"] = int(now())
    event(job["id"], f"closed PR #{number}: {reason}", notice=True)


def requeue(state: dict, job: dict, reason: str = "") -> None:
    """Start the job over with a fresh developer run; with a reason, first close its PR with it, so the next round is reviewed and opens a new PR.

    A PR that stays forgets the `--conflict` and `--migrations` rounds the hub requested: a round the requeue cut short did not leave the head unchanged.
    """
    if job["state"] == MERGED:
        raise HubError(f"{job['id']} is finished: its PR was merged or closed")
    if job["spoke"]:
        raise HubError(f"the {job['spoke']['role']} of {job['id']} is still running; `pause {job['id']}` and requeue once it ends")
    if reason:
        close_pr(job, reason)
    if job["pr"]:
        job["pr"]["rebase_rounds"] = []
    release_checkout(state, job)
    job.update(
        state=QUEUED, next_run=None, hold=None, waiting=None, paused=False, rounds={"review": 0, "pr": 0},
        network_retried=False, docker_retried=False, reviewed_sha="", developing_since=0,
    )
    event(job["id"], "requeued: it starts again with a fresh developer run", notice=True)


def plan_diff_text(job: dict) -> str:
    """Whether the job has an open PR, then how its plan changed since the job started, for the control session's requeue reason."""
    pr = f"PR #{job['pr']['number']} open" if job["pr"] and job["state"] != MERGED else "no open PR"
    copy = plan_copy(job)
    if not copy.is_file():
        return f"{pr}\nno copy of the plan {job['id']} started from"
    old, new = copy.read_text(), plan_body(job)
    if old == new:
        return f"{pr}\nplan unchanged since {job['id']} started"
    diff = difflib.unified_diff(old.splitlines(), new.splitlines(), "plan the job started from", "plan now", lineterm="")
    return "\n".join([pr, *diff])


def delete_branch(state: dict, job: dict) -> None:
    repo, branch = job["repo_path"], job["branch"]
    git(repo, "push", "--quiet", "origin", "--delete", branch, check=False)
    on_branch = git_out(repo, "branch", "--show-current") == branch
    if on_branch and checkout_free(state, job) and not dirty(repo):
        git(repo, "switch", "--quiet", job["base"], check=False)
    deleted = git(repo, "branch", "--quiet", "-D", branch, check=False)
    if deleted.returncode:
        event(job["id"], f"kept the local branch {branch}: {last_line(deleted.stderr)}")


def merge_gaps(job: dict) -> list:
    """What GitHub now reports against merging the head that was ready. It only reads: no rebase, no CI rerun and no developer round."""
    pr = job["pr"]
    view = gh_json("pr", "view", str(pr["number"]), "--repo", job["slug"], "--json", PR_FIELDS)
    if view["state"] != "OPEN":
        return [f"GitHub reports it {view['state'].lower()}"]
    head = view["headRefOid"]
    if head != pr["ready_sha"]:
        return [f"its head is {head[:12]}, and {pr['ready_sha'][:12]} was ready"]
    gaps = ready_gaps(view, open_review_threads(job), open_annotations(job, service_findings(job, head)))
    return gaps + list(filter(None, [merge_state_gap(view), round_label(new_comments(job)), approval_gap(view)]))


def merge_blocker(job: dict) -> str:
    """What keeps `merge` from running; "" when nothing does.

    Either the hub can't use repos.json, git or GitHub, so it can't check, or the head that was ready
    lacks a base migration, or the PR is no longer ready and approved.
    """
    pr = job["pr"]
    try:
        read_migrations_path(job["slug"])
    except (OSError, ValueError) as error:
        return f"{REPOS_PATH} can't be used, so the hub can't check PR #{pr['number']} for a base migration it lacks: {describe(error)}; fix the file, then `merge {job['id']}` again"
    try:
        lacking = base_migrations(job, pr["ready_sha"])
        gaps = merge_gaps(job)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return f"PR #{pr['number']} can't be checked, so it was not merged: {describe(error)}; `merge {job['id']}` again"
    if lacking:
        return f"PR #{pr['number']} is {migration_gap(job, lacking)}; the next poll takes the base migration in, and `merge {job['id']}` works once the PR is ready to merge again"
    if gaps:
        return f"PR #{pr['number']} is no longer ready to merge: {'; '.join(gaps)}; `merge {job['id']}` works once that is settled"
    return ""


def merge(state: dict, job: dict) -> None:
    """Squash-merge the PR at the head that was ready and approved; never --admin or --auto.

    The PR and its base can change after the last poll, so both are checked once more.
    A merge never runs unchecked: a repos.json, git or GitHub the hub can't use refuses it.
    """
    if job["state"] != DONE:
        raise HubError(f"{job['id']} is {job['state']}, not {DONE}; `merge` needs a ready and approved PR")
    pr = pr_record(job)
    blocker = merge_blocker(job)
    if blocker:
        raise HubError(blocker)
    body = write_body(job, pr_bullets(job))
    merged = gh(
        "pr", "merge", str(pr["number"]), "--repo", job["slug"], "--squash", "--subject", job["title"],
        "--body-file", str(body), "--match-head-commit", pr["ready_sha"], check=False,
    )
    if merged.returncode:
        raise HubError(f"the merge of PR #{pr['number']} failed: {last_line(merged.stderr or merged.stdout)}")
    delete_branch(state, job)
    finish(state, job, f"merged PR #{pr['number']} as {job['title']}")


def heartbeat_age() -> Optional[float]:
    with contextlib.suppress(OSError, ValueError):
        return now() - float(HEARTBEAT_PATH.read_text())
    return None


def hub_line() -> str:
    pid = running_pid(PID_PATH, "hub.py")
    age = heartbeat_age()
    beat = "no heartbeat" if age is None else f"heartbeat {int(age)} s ago"
    return f"hub: running as pid {pid}, {beat}" if pid else f"hub: not running ({beat})"


def review_watch_line() -> str:
    pid = running_pid(REVIEW_WATCH_PID, "poll.py")
    return f"review-watch: running as pid {pid}" if pid else "review-watch: not running"


def question_lines(hold: dict) -> list:
    """The open questions for `status`: each structured one with its evidence and options, which /hub turns into a menu."""
    asks = structured_asks(hold)
    if not asks:
        return [f"question: {question}" for question in hold["questions"]]
    lines = []
    for number, ask in enumerate(asks, 1):
        lines.append(f"question {number}: {ask.get('question', '')}")
        if ask.get("evidence"):
            lines.append(f"  evidence: {ask['evidence']}")
        for option in ask.get("options") or []:
            mark = " (recommended)" if option.get("label") == ask.get("recommended") else ""
            lines.append(f"  option{mark}: {option.get('label', '')} — {option.get('effect', '')}")
    return lines


def checkout_wait(state: dict, job: dict) -> str:
    """Why a queued job, or a job with a pending run, does not start: another job holds its repo's checkout. Else ""."""
    waits_to_start = job["state"] == QUEUED or job["next_run"]
    return held_checkout(state, job) if waits_to_start else ""


def job_details(state: dict, job: dict) -> list:
    hold, waiting = job["hold"], job["waiting"]
    checkout = checkout_wait(state, job)
    details = [checkout] if checkout else []
    if hold and hold["kind"] == "decision":
        details += question_lines(hold)
        details.append(f"answer with `decide {job['id']} <answer>`")
    elif hold:
        details.append(f"blocked ({hold['on']}): {hold['detail']}")
    if waiting:
        details.append(f"waiting: {waiting['reason']}; `go {job['id']}` {go_effect(waiting['next_run'])}")
    if job["pr"]:
        details.append(job["pr"]["url"])
        if job["state"] in ON_GITHUB and job["pr"].get("waiting_on"):
            details.append(f"waiting on: {'; '.join(job['pr']['waiting_on'])}")
    return details


def job_lines(state: dict, job: dict) -> list:
    parts = [job["id"], job["state"]]
    if job["spoke"]:
        parts.append(f"{job['spoke']['role']} running {minutes(now() - job['spoke']['started'])}")
    elif job["next_run"]:
        parts.append(f"next: {job['next_run']['role']}")
    if job["paused"]:
        parts.append("paused")
    parts.append(f"rounds: review {job['rounds']['review']}, PR {job['rounds']['pr']}")
    parts.append(f"${job['cost_usd']:.2f}")
    return ["  ".join(parts) + f"  {job['title']}"] + [f"    {detail}" for detail in job_details(state, job)]


def status_text(state: dict) -> str:
    lines = [hub_line(), review_watch_line()]
    if state["paused"]:
        lines.append("hub paused: no spoke starts and no PR action until `go`")
    if now() < state["limit_until"]:
        lines.append(f"usage limit: no spoke starts before {clock(state['limit_until'])}")
    jobs = ordered_jobs(state)
    lines += [line for job in jobs for line in job_lines(state, job)]
    merged = sum(1 for job in state["jobs"].values() if job["state"] == MERGED)
    lines.append(f"{len(jobs)} open, {merged} merged or closed")
    return "\n".join(lines)


def lines_from_end(path: Path):
    """The transcript's lines, last first, read backwards in chunks so a long session stays cheap."""
    with path.open("rb") as transcript:
        position = transcript.seek(0, os.SEEK_END)
        rest = b""
        while position > 0:
            step = min(TRANSCRIPT_CHUNK_BYTES, position)
            position -= step
            transcript.seek(position)
            lines = (transcript.read(step) + rest).split(b"\n")
            rest = lines.pop(0)
            for line in reversed(lines):
                yield line.decode(errors="replace")
        yield rest.decode(errors="replace")


def record_text(record: dict) -> str:
    """The text an assistant record says to the reader; empty for tool calls and other records."""
    content = (record.get("message") or {}).get("content")
    if record.get("type") != "assistant" or not isinstance(content, list):
        return ""
    return " ".join(item.get("text", "") for item in content if isinstance(item, dict) and item.get("type") == "text").strip()


def assistant_text(line: str) -> str:
    return record_text(session_output(line))


def latest_progress(session_id: str, limit: int = PROGRESS_CHARS) -> str:
    """The running spoke's last message to the reader, from its live transcript."""
    for transcript in CLAUDE_PROJECTS.glob(f"*/{session_id}.jsonl"):
        for line in lines_from_end(transcript):
            text = assistant_text(line)
            if text:
                return one_line(text, limit)
    return ""


def job_badge(job: dict) -> str:
    """One job in a few words, without costs."""
    hold, spoke, pr = job["hold"], job["spoke"], job["pr"]
    if spoke:
        progress = latest_progress(spoke["session_id"])
        text = f"{spoke['role']} {minutes(now() - spoke['started'])}" + (f": {progress}" if progress else "")
    elif hold and hold["kind"] == "decision":
        text = f"asks you: decide {job['id']}"
    elif hold:
        text = f"blocked on {hold['on']}"
    elif job["waiting"]:
        text = f"waiting on you: go {job['id']}"
    elif job["state"] == DONE:
        text = f"ready to merge: merge {job['id']}"
    elif job["state"] == READY:
        text = f"ready, PR #{pr['number']} " + ("needs an approval" if lacks_approval(job) else "can't merge yet")
    elif pr:
        text = f"PR #{pr['number']} open"
    elif job["next_run"]:
        text = f"next: {job['next_run']['role']}"
    else:
        text = job["state"]
    return f"{job['id']} {text}" + (" (paused)" if job["paused"] else "")


def hub_badge(state: dict, running: bool) -> str:
    age = heartbeat_age()
    if not running:
        return "hub stopped"
    if age is not None and age > STALE_SECONDS:
        return f"hub silent {minutes(age)}"
    if state["paused"]:
        return "hub paused"
    if now() < state["limit_until"]:
        return f"hub: usage limit until {clock(state['limit_until'])}"
    return "hub"


def statusline_text(state: dict) -> str:
    """Claude Code's status line: the hub and its first open job, then one row per other job; empty when the hub is stopped with nothing open."""
    jobs = ordered_jobs(state)
    running = bool(running_pid(PID_PATH, "hub.py"))
    if not jobs and not running:
        return ""
    badges = [job_badge(job) for job in jobs] or ["idle"]
    return "\n".join([f"{hub_badge(state, running)} · {badges[0]}"] + badges[1:])


def is_notice(line: str) -> bool:
    parts = line.split(" ", 3)
    return len(parts) == 4 and parts[2] == NOTICE


def print_notices(offset: int) -> int:
    """Print the notices written to events.log after `offset` and return the offset after the last whole line."""
    if not EVENTS_PATH.exists():
        return 0
    if EVENTS_PATH.stat().st_size < offset:
        offset = 0
    with EVENTS_PATH.open("rb") as events:
        events.seek(offset)
        chunk = events.read()
    complete = chunk[: chunk.rfind(b"\n") + 1]
    for line in complete.decode(errors="replace").splitlines():
        if is_notice(line):
            print(line, flush=True)
    offset += len(complete)
    WATCH_OFFSET_PATH.write_text(str(offset))
    return offset


def start_offset() -> int:
    """Where the last watcher stopped, so a re-armed watcher misses nothing; with none, the end of events.log."""
    size = EVENTS_PATH.stat().st_size if EVENTS_PATH.exists() else 0
    with contextlib.suppress(OSError, ValueError):
        saved = int(WATCH_OFFSET_PATH.read_text())
        if saved <= size:
            return saved
    return size


def watch() -> None:
    """Print each new notice and, once per silence, a stale-heartbeat warning; it runs until killed, and a Monitor re-arms it."""
    offset = start_offset()
    stale = False
    while True:
        offset = print_notices(offset)
        age = heartbeat_age()
        if age is not None and age > STALE_SECONDS:
            if not stale:
                print(f"hub silent for {int(age // 60)} min: last heartbeat {clock(now() - age)}", flush=True)
            stale = True
        else:
            stale = False
        time.sleep(WATCH_SECONDS)


def hub_note() -> str:
    return "" if running_pid(PID_PATH, "hub.py") else "The hub is not running; it acts on this once started with /hub."


STATE_COMMANDS = {
    "decide": lambda state, options: decide(find_job(state, options.job), " ".join(options.answer)),
    "go": lambda state, options: go(state, options.job),
    "pause": lambda state, options: pause(state, options.job),
    "requeue": lambda state, options: requeue(state, find_job(state, options.job), " ".join(options.reason)),
    "merge": lambda state, options: merge(state, find_job(state, options.job)),
}


def print_enqueued(job: dict) -> None:
    body = plan_body(job)
    missing = [section for section in ("## Decisions", "## Out of scope") if not re.search(rf"^{section}\b", body, re.M)]
    print(f"queued {job['id']}: {job['title']}")
    print(f"branch {job['branch']} in {job['repo_path']}, from origin/{job['base']}")
    print(f"plan header written to {job['plan']}")
    if missing:
        print(f"the plan has no {' or '.join(missing)} section; the developer and reviewer treat nothing as settled or out of scope")
    print(hub_note() or "The hub starts it when the checkout is free.")


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="hub.py", description="The agent hub; DESIGN.md is the spec.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="loop until stopped: settle and start spokes, poll PRs, write the heartbeat")
    stamp_parser = commands.add_parser("stamp", help="record that a plan had its plan check, as the plan is now (/scope and /handoff run this)")
    stamp_parser.add_argument("--plan", required=True)
    enqueue_parser = commands.add_parser("enqueue", help="write the plan header and queue the job (/handoff runs this)")
    enqueue_parser.add_argument("--plan", required=True)
    enqueue_parser.add_argument("--repo", required=True)
    enqueue_parser.add_argument("--title", required=True, help="`<type>/<TICKET>: <subject>` or `<type>: <subject>`")
    enqueue_parser.add_argument("--base", help="default: origin's default branch")
    enqueue_parser.add_argument("--unchecked", action="store_true", help="queue the plan without its plan check")
    commands.add_parser("status", help="the hub, review-watch and every open job")
    decide_parser = commands.add_parser("decide", help="answer a job's question and resume its spoke")
    decide_parser.add_argument("job")
    decide_parser.add_argument("answer", nargs="+")
    for name, text in (("go", "lift a pause or block, or take a waiting job's parked step"), ("pause", "pause one job, or the whole hub")):
        commands.add_parser(name, help=text).add_argument("job", nargs="?")
    requeue_parser = commands.add_parser("requeue", help="start a job over with a fresh developer run; with a reason, close its PR first")
    requeue_parser.add_argument("job")
    requeue_parser.add_argument("reason", nargs="*", help="the comment that closes the PR; the next round opens a new one")
    commands.add_parser("merge", help="squash-merge a ready job's PR").add_argument("job")
    commands.add_parser("plan-diff", help="whether a job has an open PR, and how its plan changed since it started").add_argument("job")
    commands.add_parser("watch", help="print new notices and stale-heartbeat warnings, for a Monitor")
    commands.add_parser("statusline", help="one line for Claude Code's status line: the hub and each open job, no costs")
    return parser.parse_args()


def main() -> None:
    options = parse_arguments()
    try:
        if options.command == "run":
            run_hub()
        elif options.command == "watch":
            watch()
        elif options.command == "statusline":
            print(statusline_text(load_state()))
        elif options.command == "status":
            print(status_text(load_state()))
        elif options.command == "plan-diff":
            print(plan_diff_text(find_job(load_state(), options.job)))
        elif options.command == "stamp":
            print(f"plan check recorded for {stamp(options.plan)}")
        elif options.command == "enqueue":
            print_enqueued(enqueue(options.plan, options.repo, options.title, options.base, options.unchecked))
        else:
            with locked_state() as state:
                STATE_COMMANDS[options.command](state, options)
            if options.command in ("decide", "go", "requeue") and hub_note():
                print(hub_note())
    except HubError as error:
        print(error)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
