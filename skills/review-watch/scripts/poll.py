"""Watch for PRs that need your review and review each one in its own headless Claude Code session.

Each cycle queues the open GitHub PRs requesting your review, yours or your teams', and, with
--slack-channel, the PRs linked in that Slack channel. It then reviews the queue one PR at a time
with `pr-review <effort> <url> --approve` in `claude -p`, so no interactive session wakes for it.
The effort comes from local-review's size tiers (local_review.py), the same ones pr-review and
local-review use.

A review that ends without a verdict is retried on later cycles, up to MAX_ATTEMPTS. One that
hits --budget is final. A spend or usage limit pauses every review until the limit resets, and
the queue waits for it. notify.py reports each review as it starts, its verdict (with any earlier
Must fix findings it withdrew), a review that gives up or pauses, MAX_FAILURES failed cycles in a
row, and every exit on a signal, a crash, or at midnight in loop mode: always in this script's
output, and as a Slack DM when REVIEW_WATCH_SLACK_BOT_TOKEN and REVIEW_WATCH_SLACK_USER_ID are
set. With REVIEW_WATCH_SLACK_USER_TOKEN, the Slack message that asked for a review carries your
👀 until the review ends.

A PR whose Slack request carries someone else's 👀 is skipped, with a notice: they are reviewing
it. The poster's 👀 and yours (REVIEW_WATCH_SLACK_USER_ID) claim nothing. The check runs right
before each review, so a 👀 added while the PR waits in the queue counts too; a PR requested only
on GitHub has no message to check.

The review-watch skill starts it in the background of a Claude Code session, where it loops every
10 minutes until midnight and dies with the session. With --once it runs one cycle and exits.

State lives in $XDG_STATE_HOME/review-watch (default ~/.local/state/review-watch): `last_ts` is
the newest Slack message handled, `gh_seen` the GitHub requests already queued, `queue` the PRs
waiting with their attempts, `paused_until` when a limit pause ends, and `poll_failures` the
failed cycles in a row.

Usage: poll.py [--once] [--slack-channel ID] [--workdir DIR] [--review-skill /SKILL] [--budget USD] [--dry-run]
"""

import argparse
import contextlib
import functools
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import NamedTuple, Optional
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).resolve().parent
NOTIFY_SCRIPT = SCRIPT_DIR / "notify.py"
LOCAL_REVIEW_SCRIPT = SCRIPT_DIR.parents[1] / "local-review" / "scripts" / "local_review.py"
PLUGIN_MANIFEST = SCRIPT_DIR.parents[2] / ".claude-plugin" / "plugin.json"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "review-watch"
STATE_PATH = STATE_DIR / "state.json"
PID_PATH = STATE_DIR / "poll.pid"
SLACK_VARIABLE_PREFIX = "REVIEW_WATCH_SLACK_"
BOT_TOKEN = "REVIEW_WATCH_SLACK_BOT_TOKEN"
USER_TOKEN = "REVIEW_WATCH_SLACK_USER_TOKEN"
USER_ID = "REVIEW_WATCH_SLACK_USER_ID"
CHANNEL = "REVIEW_WATCH_SLACK_CHANNEL"
POLL_SECONDS = 600
MAX_FAILURES = 3
MAX_ATTEMPTS = 3
REVIEW_TIMEOUT_SECONDS = 3600
REVIEW_BUDGET_USD = 15.0
BUDGET_EXHAUSTED = "error_max_budget_usd"
LIMIT_FALLBACK_SECONDS = 3600
MIN_PAUSE_SECONDS = 600
GH_FILE_LIMIT = 100
REVIEWING_EMOJI = "eyes"
REACTION_ALREADY_SET = frozenset({"already_reacted", "no_reaction"})
PR_URL = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
VERDICT = re.compile(r"(?:Ready to approve|Not ready): [^\n`]+")
WITHDRAWN = re.compile(r"^Withdrawn: .+$", re.M)
LIMIT_HIT = re.compile(r"hit your [\w -]*limit|limit reached", re.I)
RESETS_AT = re.compile(r"\bresetsAt\W{1,4}(\d{10})\b")
RESETS_CLOCK = re.compile(
    r"resets (?:at )?(?:(?P<month>[A-Z][a-z]{2}) (?P<day>\d{1,2}),? (?:at )?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<meridiem>[ap]m)\s*\((?P<zone>[^)]+)\)",
    re.I,
)
DONE, RETRY, FINAL, PAUSED = "done", "retry", "final", "paused"
NEXT_STEP = "Next: follow 'When the poller exits' in the review-watch skill."


class Outcome(NamedTuple):
    """How a review run ended: DONE, RETRY on a later cycle, FINAL without retry, or PAUSED until resume_at."""

    kind: str
    detail: str = ""
    resume_at: float = 0.0


class Stopped(BaseException):
    """Raised by a stop signal; a BaseException so `except Exception` never swallows it."""


def stop(signum: int, _frame) -> None:
    raise Stopped(signal.Signals(signum).name)


def log(text: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}", flush=True)


def default_review_skill() -> str:
    """`/<plugin>:pr-review` when this skill came with a plugin, `/pr-review` when it was copied into a skills directory."""
    if PLUGIN_MANIFEST.exists():
        return f"/{json.loads(PLUGIN_MANIFEST.read_text())['name']}:pr-review"
    return "/pr-review"


def slack(method: str, params: dict, token_variable: str = BOT_TOKEN, allowed_errors: frozenset = frozenset()) -> dict:
    """Call a Slack Web API method with the token in `token_variable`; raise when Slack answers with an error not in allowed_errors."""
    token = os.environ.get(token_variable)
    if not token:
        raise RuntimeError(f"{token_variable} is not set")
    request = urllib.request.Request(
        f"https://slack.com/api/{method}",
        data=urllib.parse.urlencode(params).encode(),
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        body = json.load(response)
    if not body.get("ok") and body.get("error") not in allowed_errors:
        raise RuntimeError(f"Slack {method} failed: {body.get('error')}")
    return body


@functools.cache
def workspace_url() -> str:
    return slack("auth.test", {})["url"].rstrip("/")


def notify(text: str) -> None:
    """Report through notify.py, the one place that knows where notices go, and keep a copy in this script's output."""
    result = subprocess.run([sys.executable, "-I", str(NOTIFY_SCRIPT), text], capture_output=True, text=True, check=True)
    print(result.stdout, end="", flush=True)


def tell(text: str) -> None:
    """Report, logging instead of raising when the DM fails, so a Slack outage never stops a review."""
    try:
        notify(text)
    except (subprocess.CalledProcessError, OSError) as error:
        log(f"notice failed: {text} — {describe(error)}")


def describe(error: BaseException) -> str:
    if isinstance(error, subprocess.CalledProcessError):
        return f"{' '.join(map(str, error.cmd))} failed: {(error.stderr or '').strip()}"
    return f"{type(error).__name__}: {error}"


@functools.cache
def local_review() -> ModuleType:
    """Load local-review's local_review.py, the source of the size tiers and the review cache, without writing bytecode next to it."""
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("local_review", LOCAL_REVIEW_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def gh_json(*args: str):
    result = subprocess.run(["gh", *args], capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


def github_login() -> str:
    return gh_json("api", "user")["login"]


def latest_ts(channel: str) -> str:
    latest = slack("conversations.history", {"channel": channel, "limit": 1})["messages"]
    return latest[0]["ts"] if latest else "0"


def load_state(channel: Optional[str]) -> dict:
    """Read the saved state; for a channel it has never watched, start from the channel's latest message so only new posts count."""
    state = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
    if channel and state.get("channel") != channel:
        state["last_ts"] = latest_ts(channel)
    defaults = {"last_ts": "0", "gh_seen": [], "queue": {}, "paused_until": 0, "poll_failures": 0}
    return defaults | state | {"channel": channel}


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    temporary = STATE_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2) + "\n")
    temporary.replace(STATE_PATH)


def queued_urls() -> list:
    """The queue on disk, read without raising, for exit reports."""
    with contextlib.suppress(OSError, ValueError, KeyError):
        return list(json.loads(STATE_PATH.read_text())["queue"])
    return []


def messages_after(channel: str, oldest: str) -> list:
    """Return the channel's messages posted after `oldest`, oldest first."""
    messages, params = [], {"channel": channel, "oldest": oldest, "limit": 200}
    while True:
        page = slack("conversations.history", params)
        messages += page["messages"]
        cursor = page.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
        params["cursor"] = cursor
    newer = [m for m in messages if Decimal(m["ts"]) > Decimal(oldest)]
    return sorted(newer, key=lambda m: Decimal(m["ts"]))


def first_links(messages: list) -> dict:
    """Map each PR URL linked in the messages to the ts of the earliest message linking it."""
    links = {}
    for message in messages:
        for url in PR_URL.findall(message.get("text", "")):
            links.setdefault(url, message["ts"])
    return links


def my_reviews(pr: dict, me: str) -> list:
    return [r for r in pr["reviews"] if (r.get("author") or {}).get("login") == me]


def linked_pr(url: str, fields: str = "state,author,reviews"):
    """Return a PR's fields, or None when it or its repository does not resolve for you.

    Skipping those keeps one bad link from failing every cycle, since its message would
    otherwise never be marked handled.
    """
    try:
        return gh_json("pr", "view", url, "--json", fields)
    except subprocess.CalledProcessError as error:
        if "Could not resolve to a" in (error.stderr or ""):
            return None
        raise


def needs_my_review(url: str, me: str) -> bool:
    """A PR linked in Slack needs you when it is open, not yours, and you have never reviewed it."""
    pr = linked_pr(url)
    if pr is None:
        return False
    author = (pr.get("author") or {}).get("login")
    return pr["state"] == "OPEN" and author != me and not my_reviews(pr, me)


def unreviewed_head(url: str, me: str) -> bool:
    """The PR is still open and you have not reviewed its current head."""
    pr = linked_pr(url, "state,headRefOid,reviews")
    if pr is None:
        return False
    reviewed = any((r.get("commit") or {}).get("oid") == pr["headRefOid"] for r in my_reviews(pr, me))
    return pr["state"] == "OPEN" and not reviewed


def poll(state: dict, me: str) -> tuple:
    """Return each new request as PR URL -> the ts of the Slack message asking for it (None when it came from GitHub), and the state marks that record them.

    `review-requested:@me` covers requests to you and to your teams. gh_seen becomes the current
    non-draft requests, so a request that goes away and comes back (a re-request after you review)
    is picked up again, and a draft is picked up once ready.
    """
    channel = state["channel"]
    messages = messages_after(channel, state["last_ts"]) if channel else []
    from_slack = {url: ts for url, ts in first_links(messages).items() if needs_my_review(url, me)}
    pending = gh_json("search", "prs", "review-requested:@me", "--state=open", "--limit=100", "--json", "url,isDraft")
    ready = [pr["url"] for pr in pending if not pr["isDraft"]]
    known = set(state["gh_seen"]) | set(state["queue"]) | set(from_slack)
    from_github = [url for url in ready if url not in known and unreviewed_head(url, me)]
    last_ts = messages[-1]["ts"] if messages else state["last_ts"]
    return from_slack | dict.fromkeys(from_github), {"last_ts": last_ts, "gh_seen": ready}


def enqueue(state: dict, me: str) -> list:
    """Add the new requests to the queue and record them as handled; return their URLs.

    A PR queued from GitHub takes the Slack message that later links it, so its 👀 can be checked.
    """
    requests, marks = poll(state, me)
    for url, slack_ts in requests.items():
        entry = state["queue"].setdefault(url, {"slack_ts": slack_ts, "attempts": 0, "last_error": ""})
        entry["slack_ts"] = entry["slack_ts"] or slack_ts
    state.update(marks)
    return list(requests)


def review_size(files: list) -> float:
    return local_review().weighted_size((file["path"], file["additions"]) for file in files)


def touches_risk_path(files: list) -> bool:
    return bool(local_review().risk_paths(file["path"] for file in files))


def review_effort(url: str) -> str:
    """Effort for a PR by size, raised for risk paths; when its size cannot be read, or gh's file list may be truncated, review at the large-change effort rather than skimp."""
    try:
        files = gh_json("pr", "view", url, "--json", "files")["files"]
    except subprocess.CalledProcessError:
        return local_review().LARGE_CHANGE_EFFORT
    if len(files) >= GH_FILE_LIMIT:
        return local_review().LARGE_CHANGE_EFFORT
    return local_review().effort_for_change(review_size(files), touches_risk_path(files))


def review_command(review_skill: str, url: str, effort: str) -> str:
    """Build the review command; the effort goes first because code-review reads its level from before the target."""
    return f"{review_skill} {effort} {url} --approve"


def message_link(channel: str, ts: str) -> str:
    return f"{workspace_url()}/archives/{channel}/p{ts.replace('.', '')}"


def request_message(channel: str, ts: str) -> dict:
    """The channel message posted at ts, with its reactions; empty when it was deleted."""
    params = {"channel": channel, "oldest": ts, "latest": ts, "inclusive": "true", "limit": 1}
    messages = slack("conversations.history", params)["messages"]
    return messages[0] if messages else {}


def claimed(channel: Optional[str], slack_ts: Optional[str]) -> bool:
    """Someone other than you or the poster has 👀 on the message that asked for the review, so they are reviewing it."""
    if not (channel and slack_ts):
        return False
    message = request_message(channel, slack_ts)
    eyes = [reaction for reaction in message.get("reactions", []) if reaction["name"] == REVIEWING_EMOJI]
    reviewers = {user for reaction in eyes for user in reaction["users"]}
    return bool(reviewers - {os.environ.get(USER_ID), message.get("user")})


def set_reviewing_reaction(action: str, channel: str, ts: str) -> None:
    """Add or remove your 👀 on a Slack message, when REVIEW_WATCH_SLACK_USER_TOKEN is set.

    A failure is reported instead of raised: the review matters more than the mark.
    """
    if not os.environ.get(USER_TOKEN):
        return
    params = {"channel": channel, "timestamp": ts, "name": REVIEWING_EMOJI}
    try:
        slack(f"reactions.{action}", params, token_variable=USER_TOKEN, allowed_errors=REACTION_ALREADY_SET)
    except (RuntimeError, OSError) as error:
        tell(f"Review watcher could not {action} :{REVIEWING_EMOJI}: on {message_link(channel, ts)} — {describe(error)}")


@contextlib.contextmanager
def reviewing(url: str, channel: Optional[str], entry: dict, effort: str):
    """Report that the review started, naming the attempt on a retry, and keep your 👀 on the Slack message that asked for it until the review ends."""
    slack_ts = entry["slack_ts"]
    source = "requested on GitHub." if slack_ts is None else f"request: {message_link(channel, slack_ts)}"
    lines = [f"Reviewing ({effort} effort): {url} — {source}"]
    if entry["attempts"]:
        lines.append(f"Attempt {entry['attempts'] + 1} of {MAX_ATTEMPTS}; last: {entry['last_error']}")
    tell("\n".join(lines))
    if slack_ts is not None:
        set_reviewing_reaction("add", channel, slack_ts)
    try:
        yield
    finally:
        if slack_ts is not None:
            set_reviewing_reaction("remove", channel, slack_ts)


def review_environment() -> dict:
    """This process's environment without the Slack settings, so the code under review can't reach the tokens."""
    return {name: value for name, value in os.environ.items() if not name.startswith(SLACK_VARIABLE_PREFIX)}


def run_review(url: str, effort: str, options: argparse.Namespace) -> Outcome:
    """Run one review in a headless Claude Code session and classify how it ended.

    --add-dir lets the session read the PR files local_review.py exports to its cache; it sits
    before another flag because it takes several values and would swallow the prompt.
    """
    cache = local_review().CACHE_DIR
    cache.mkdir(parents=True, exist_ok=True)
    command = [
        "claude", "-p", "--output-format", "json", "--add-dir", str(cache),
        "--permission-mode", "auto", "--permission-prompts", "none",
        "--max-budget-usd", str(options.budget), "--effort", effort,
        review_command(options.review_skill, url, effort),
    ]
    try:
        result = subprocess.run(
            command,
            cwd=options.workdir,
            env=review_environment(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=REVIEW_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return Outcome(RETRY, f"no verdict after {REVIEW_TIMEOUT_SECONDS // 60} minutes")
    output = session_output(result.stdout)
    outcome = classify(output, result.stdout, result.stderr, result.returncode, options.budget)
    log(f"{url}: {outcome.kind}, exit {result.returncode}, cost ${output.get('total_cost_usd', '?')}")
    return outcome


def session_output(stdout: str) -> dict:
    with contextlib.suppress(ValueError):
        output = json.loads(stdout)
        if isinstance(output, dict):
            return output
    return {}


def last_line(text: str) -> str:
    lines = text.strip().splitlines()
    return lines[-1][:300] if lines else ""


def classify(output: dict, stdout: str, stderr: str, returncode: int, budget: float) -> Outcome:
    """A verdict line means done; the review's Withdrawn line, when there is one, travels with it."""
    result = output.get("result") or ("" if output else stdout)
    verdict = VERDICT.search(result)
    if verdict:
        withdrawn = WITHDRAWN.search(result)
        return Outcome(DONE, "\n".join(match.group(0).strip() for match in (verdict, withdrawn) if match))
    if output.get("subtype") == BUDGET_EXHAUSTED:
        return Outcome(FINAL, f"stopped at the ${budget:g} budget")
    for text in (result, stderr):
        if LIMIT_HIT.search(text):
            return Outcome(PAUSED, last_line(text), limit_reset(f"{stdout}\n{stderr}"))
    return Outcome(RETRY, last_line(result) or last_line(stderr) or f"exit status {returncode}")


def limit_reset(text: str) -> float:
    """When a limit resets: its resetsAt epoch, else its 'resets 7:50pm (Europe/Berlin)' clock, else an hour from now; never sooner than MIN_PAUSE_SECONDS."""
    now = time.time()
    epoch = RESETS_AT.search(text)
    clock_match = RESETS_CLOCK.search(text)
    reset = now + LIMIT_FALLBACK_SECONDS
    if epoch:
        reset = float(epoch[1])
    elif clock_match:
        with contextlib.suppress(KeyError, ValueError):
            reset = clock_reset(clock_match)
    return max(reset, now + MIN_PAUSE_SECONDS)


def clock_reset(match: re.Match) -> float:
    """The next time the matched clock reads in its zone; a named date in the past by months means next year."""
    now = datetime.now(ZoneInfo(match["zone"].strip()))
    hour = int(match["hour"]) % 12 + (12 if match["meridiem"].lower() == "pm" else 0)
    moment = {"hour": hour, "minute": int(match["minute"] or 0), "second": 0, "microsecond": 0}
    if not match["month"]:
        reset = now.replace(**moment)
        return (reset if reset > now else reset + timedelta(days=1)).timestamp()
    month = datetime.strptime(match["month"], "%b").month
    reset = now.replace(month=month, day=int(match["day"]), **moment)
    if reset < now - timedelta(days=180):
        reset = reset.replace(year=now.year + 1)
    return reset.timestamp()


def clock(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).strftime("%a %H:%M")


def settle(state: dict, url: str, outcome: Outcome) -> None:
    """Update the queue for a review's outcome and report its verdict or what needs your attention."""
    queue = state["queue"]
    if outcome.kind == DONE:
        del queue[url]
        tell(outcome.detail)
    elif outcome.kind == FINAL:
        del queue[url]
        tell(f"Review failed: {url} — {outcome.detail}; not retried.")
    elif outcome.kind == PAUSED:
        state["paused_until"] = outcome.resume_at
        tell(f"Reviews paused until {clock(outcome.resume_at)}: {outcome.detail}. Queued: {', '.join(queue)}")
    else:
        entry = queue[url]
        entry["attempts"] += 1
        entry["last_error"] = outcome.detail
        if entry["attempts"] >= MAX_ATTEMPTS:
            del queue[url]
            tell(f"Review failed: {url} — gave up after {MAX_ATTEMPTS} attempts; last: {outcome.detail}")


def drain(state: dict, me: str, options: argparse.Namespace) -> None:
    """Review the queue in order, saving after each PR, until it is empty or a limit pauses it; drop the PRs someone else claimed with 👀."""
    channel = state["channel"]
    for url in list(state["queue"]):
        if time.time() < state["paused_until"]:
            return
        entry = state["queue"][url]
        if not unreviewed_head(url, me):
            log(f"{url}: closed or its head already reviewed, dropped")
            del state["queue"][url]
        elif claimed(channel, entry["slack_ts"]):
            del state["queue"][url]
            tell(f"Review skipped: {url} — someone else has :{REVIEWING_EMOJI}: on {message_link(channel, entry['slack_ts'])}")
        else:
            effort = review_effort(url)
            with reviewing(url, channel, entry, effort):
                outcome = run_review(url, effort, options)
            settle(state, url, outcome)
        save_state(state)


def cycle(options: argparse.Namespace) -> None:
    """Queue new requests and review the queue; count failed cycles and report when they pile up or clear."""
    state = load_state(options.slack_channel)
    try:
        me = github_login()
        new = enqueue(state, me)
        save_state(state)
        drain(state, me, options)
    except Exception as error:
        state["poll_failures"] += 1
        log(f"cycle failed: {describe(error)}")
        if state["poll_failures"] == MAX_FAILURES:
            tell(f"Review watcher failed {MAX_FAILURES} cycles in a row and keeps trying: {describe(error)}")
    else:
        if state["poll_failures"] >= MAX_FAILURES:
            tell("Review watcher works again.")
        state["poll_failures"] = 0
        log(f"cycle done: {len(new)} new, {len(state['queue'])} queued")
    save_state(state)
    if time.time() < state["paused_until"]:
        log(f"paused until {clock(state['paused_until'])}")


def run(options: argparse.Namespace) -> None:
    if options.once:
        cycle(options)
        return
    today = date.today()
    while date.today() == today:
        cycle(options)
        time.sleep(POLL_SECONDS)
    report_exit("ended for the day")


def running_poller() -> Optional[int]:
    """The pid in poll.pid when it is another live poll.py, so a reused pid never blocks a run."""
    with contextlib.suppress(OSError, ValueError):
        pid = int(PID_PATH.read_text())
        if pid != os.getpid():
            command = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
            if "poll.py" in command:
                return pid
    return None


@contextlib.contextmanager
def pid_file():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    PID_PATH.write_text(str(os.getpid()))
    try:
        yield
    finally:
        PID_PATH.unlink(missing_ok=True)


def report_exit(reason: str) -> None:
    queued = ", ".join(queued_urls()) or "none"
    tell(f"Review watcher {reason}. Queued for the next run: {queued}")


def dry_run(options: argparse.Namespace) -> None:
    state = load_state(options.slack_channel)
    requests, marks = poll(state, github_login())
    pending = {url: entry["slack_ts"] for url, entry in state["queue"].items()} | requests
    for url, slack_ts in pending.items():
        if claimed(state["channel"], slack_ts):
            print(f"skip {url}: someone else has :{REVIEWING_EMOJI}: on {message_link(state['channel'], slack_ts)}")
        else:
            print(review_command(options.review_skill, url, review_effort(url)))
    if time.time() < state["paused_until"]:
        print(f"paused until {clock(state['paused_until'])}")
    print(f"{len(state['queue'])} queued, {len(requests)} new")
    print(f"state after: {json.dumps(marks)}")


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="poll.py", description="Review each PR that needs your review.")
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--slack-channel", default=os.environ.get(CHANNEL), help=f"also review PRs linked in this Slack channel ID (default: ${CHANNEL})")
    parser.add_argument("--workdir", type=Path, default=Path.cwd(), help="directory the reviews run in, ideally where your repos are checked out (default: the current one)")
    parser.add_argument("--review-skill", default=default_review_skill(), help="skill that reviews one PR (default: %(default)s)")
    parser.add_argument("--budget", type=float, default=REVIEW_BUDGET_USD, help="maximum USD per review (default: %(default)s)")
    parser.add_argument("--dry-run", action="store_true", help="poll once, print the reviews it would run, and leave the state untouched")
    return parser.parse_args()


def watch(options: argparse.Namespace) -> None:
    """Run unless another poller holds poll.pid, and report every exit that is not a clean --once cycle."""
    holder = running_poller()
    if holder:
        print(f"already running as pid {holder}")
        return
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, stop)
    try:
        with pid_file():
            run(options)
    except Stopped as stopped:
        report_exit(f"stopped by {stopped}")
        raise SystemExit(1)
    except Exception as error:
        report_exit(f"crashed: {describe(error)}")
        raise


def main() -> None:
    options = parse_arguments()
    if shutil.which("claude") is None:
        raise SystemExit("error: the claude CLI is not on PATH")
    if options.dry_run:
        dry_run(options)
        return
    try:
        watch(options)
    finally:
        if not options.once:
            print(NEXT_STEP)


if __name__ == "__main__":
    main()
