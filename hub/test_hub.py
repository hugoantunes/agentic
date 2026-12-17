"""End-to-end tests for hub.py against a real git repo with a bare origin, a fake `claude` and a fake `gh`.

Each test loads a fresh hub module with HUB_HOME in a temporary folder. The fake claude takes its
next scripted step per role from script.json, may write files and commit in the repo, and prints an
envelope like `claude -p --output-format json`. The fake gh keeps PRs, comments and merges in
gh.json. Run: /usr/bin/python3 -I ~/.claude/hub/test_hub.py
"""

import contextlib
import http.client
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HUB_DIR = Path(__file__).resolve().parent
SLUG_URL = "https://github.com/acme/widgets.git"
TITLE = "fix/ABC-400: hide archived projects in the list"
DIAGRAM = 'flowchart LR\n  A["GET /projects"] --> B["skip archived"]'
TLDR = {"motivation": "Archived projects cluttered the list.", "fix": " The list leaves them out.", "diagram": f"```mermaid\n{DIAGRAM}\n```\n"}
PLAN_BODY = "# ABC-400: hide archived projects\n\n## Changes\n\nFilter them.\n\n## Tests\n\n- test_archived_hidden\n\n## Decisions\n\n- keep the endpoint\n\n## Out of scope\n\n- the UI\n"
FAKE_CLAUDE = r'''#!/usr/bin/python3 -I
import json, os, subprocess, sys, time
from datetime import datetime, timezone
from pathlib import Path

home = Path(os.environ["FAKE_HOME"])
args = sys.argv[1:]
prompt = sys.stdin.read()
resumed = "--resume" in args
session = args[args.index("--resume" if resumed else "--session-id") + 1]
sessions_path = home / "sessions.json"
sessions = json.loads(sessions_path.read_text()) if sessions_path.exists() else {}
if resumed:
    role = sessions[session]["role"]
elif prompt.startswith("/tdd-ticket"):
    role = "developer"
elif prompt.startswith("/local-review"):
    role = "reviewer"
else:
    role = "documenter"
totals = sessions.get(session) or {"role": role, "runs": 0}
totals["runs"] += 1
sessions[session] = totals
sessions_path.write_text(json.dumps(sessions))
transcript = home / "projects" / "-fake-project" / f"{session}.jsonl"
transcript.parent.mkdir(parents=True, exist_ok=True)
advisor_use = {"type": "server_tool_use", "id": f"srvtoolu_{session}_{totals['runs']}", "name": "advisor", "input": {}}
with transcript.open("a") as lines:
    for _ in range(2):
        lines.write(json.dumps({"type": "assistant", "message": {"content": [advisor_use]}}) + "\n")
    lines.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}]}}) + "\n")
with (home / "calls.jsonl").open("a") as calls:
    calls.write(json.dumps({"role": role, "session": session, "resumed": resumed, "prompt": prompt, "args": args}) + "\n")
script_path = home / "script.json"
script = json.loads(script_path.read_text())
step = script[role].pop(0)
script_path.write_text(json.dumps(script))
time.sleep(step.get("sleep", 0))
for name, content in step.get("write", {}).items():
    Path(name).parent.mkdir(parents=True, exist_ok=True)
    Path(name).write_text(content)
for command in step.get("git", []):
    subprocess.run(["git", *command], check=True)
if "commit" in step:
    subprocess.run(["git", "add", "--all"], check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", step["commit"]], check=True)
if "raw" in step:
    sys.stdout.write(step["raw"])
    sys.exit(step.get("exit", 1))
result = {"summary": f"{role} step", **step["result"]}
if step.get("hang"):
    stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    with transcript.open("a") as lines:
        lines.write(json.dumps({"type": "attachment", "timestamp": stamp, "attachment": {"type": "structured_output", "data": result, "toolUseID": "toolu_out"}}) + "\n")
        lines.write(json.dumps({"type": "user", "timestamp": stamp, "toolEndsTurn": True, "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_out"}]}}) + "\n")
    time.sleep(600)
runs = totals["runs"]
envelope = {
    "type": "result", "subtype": step.get("subtype", "success"), "session_id": session, "total_cost_usd": 0.5 * runs,
    "result": json.dumps(result), "structured_output": result,
    "modelUsage": {
        "claude-sonnet-5-5": {"costUSD": 0.3 * runs, "inputTokens": 10 * runs, "contextWindow": 1000000},
        "claude-opus-5-5": {"costUSD": 0.2 * runs, "inputTokens": 100 * runs, "contextWindow": 1000000},
    },
    "usage": {"iterations": [{"type": "message"}]},
}
print(json.dumps(envelope))
'''

FAKE_GH = r'''#!/usr/bin/python3 -I
import json, os, sys
from pathlib import Path

path = Path(os.environ["FAKE_HOME"]) / "gh.json"
state = json.loads(path.read_text())
args = sys.argv[1:]


def option(name):
    return args[args.index(name) + 1]


def save():
    path.write_text(json.dumps(state, indent=1))


state["log"].append(args)
if args[:2] == ["api", "user"]:
    print(json.dumps({"login": state["login"]}))
elif args[:2] == ["api", "graphql"]:
    fields = dict(arg.split("=", 1) for arg in args[2:] if "=" in arg)
    if "resolveReviewThread" in fields["query"]:
        for thread in state["threads"]:
            if thread["id"] == fields["thread"]:
                thread["isResolved"] = True
        state["thread_replies"].append([fields["thread"], fields["body"]])
        print("{}")
    else:
        print(json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": state["threads"]}}}}}))
elif args[:3] == ["api", "--method", "POST"]:
    fields = dict(arg.split("=", 1) for arg in args[4:] if "=" in arg)
    state["posted"].append([args[3], fields["body"]])
    print("{}")
elif args[0] == "api":
    for item in state["api"].get(args[2], []):
        print(json.dumps(item))
elif args[:2] == ["pr", "create"]:
    number = str(state["next_number"])
    state["next_number"] += 1
    url = f"https://github.com/{option('--repo')}/pull/{number}"
    view = {"state": "OPEN", "headRefOid": "", "mergeStateStatus": "BLOCKED", "reviewDecision": "REVIEW_REQUIRED", "statusCheckRollup": []}
    state["prs"][number] = {"url": url, "title": option("--title"), "base": option("--base"), "head": option("--head"),
                            "body": Path(option("--body-file")).read_text(), "view": view, "commits": []}
    print(url)
elif args[:2] == ["pr", "view"]:
    pr = state["prs"][args[2]]
    print(json.dumps({"commits": pr["commits"]} if option("--json") == "commits" else pr["view"]))
elif args[:2] == ["pr", "edit"]:
    state["prs"][args[2]]["body"] = Path(option("--body-file")).read_text()
elif args[:2] == ["pr", "close"]:
    if state.get("close_exit"):
        save()
        sys.stderr.write("close refused: network\n")
        sys.exit(1)
    state["prs"][args[2]]["view"]["state"] = "CLOSED"
    state["prs"][args[2]]["close_comment"] = option("--comment")
elif args[:2] == ["pr", "merge"]:
    state["merges"].append({"args": args, "body": Path(option("--body-file")).read_text()})
    if state.get("merge_exit"):
        save()
        sys.stderr.write("merge refused: head moved\n")
        sys.exit(1)
    state["prs"][args[2]]["view"]["state"] = "MERGED"
elif args[:2] == ["run", "rerun"]:
    if state.get("rerun_busy"):
        save()
        sys.stderr.write(f"run {args[2]} cannot be rerun; This workflow is already running\n")
        sys.exit(1)
    state["reruns"].append(args[2])
elif args[:2] == ["run", "view"]:
    print(state["run_logs"].get(args[2], f"log of run {args[2]}"))
else:
    save()
    sys.stderr.write(f"fake gh: unknown command {args}\n")
    sys.exit(2)
save()
'''


def run(*args, cwd=None) -> str:
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def load_hub():
    spec = importlib.util.spec_from_file_location("hub_under_test", HUB_DIR / "hub.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HubTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="hub-test-")).resolve()
        self.home = self.root / "hub"
        self.fake = self.root / "fake"
        self.fake.mkdir()
        (self.home / "schemas").mkdir(parents=True)
        (self.home / "prompts").mkdir()
        for name in ("developer.json", "documenter.json", "reviewer.json"):
            shutil.copy(HUB_DIR / "schemas" / name, self.home / "schemas" / name)
        shutil.copy(HUB_DIR / "prompts" / "documenter.md", self.home / "prompts" / "documenter.md")
        for name, source in (("claude", FAKE_CLAUDE), ("gh", FAKE_GH)):
            path = self.fake / name
            path.write_text(source)
            path.chmod(0o755)
        gitconfig = self.root / "gitconfig"
        gitconfig.write_text("[user]\n\tname = Hub Test\n\temail = hub@example.com\n[init]\n\tdefaultBranch = master\n[commit]\n\tgpgsign = false\n")
        environment = {
            "HUB_HOME": str(self.home), "HUB_CLAUDE": str(self.fake / "claude"), "HUB_GH": str(self.fake / "gh"),
            "FAKE_HOME": str(self.fake), "GIT_CONFIG_GLOBAL": str(gitconfig), "GIT_CONFIG_NOSYSTEM": "1",
            "HUB_CLAUDE_PROJECTS": str(self.fake / "projects"),
        }
        self.environment = mock.patch.dict(os.environ, environment)
        self.environment.start()
        self.hub = load_hub()
        self.hub.GITHUB_POLL_SECONDS = 0
        self.hub.KILL_GRACE_SECONDS = 2
        self.repo, self.origin = self.make_repo()
        self.plan = self.make_plan("plan.md")
        self.script()
        self.write_gh({"login": "me", "next_number": 100, "prs": {}, "api": {}, "reruns": [], "merges": [], "run_logs": {}, "log": [], "threads": [], "thread_replies": [], "posted": []})
        self.output = io.StringIO()
        self.quiet = contextlib.redirect_stdout(self.output)
        self.quiet.__enter__()

    def tearDown(self):
        self.quiet.__exit__(None, None, None)
        for process in self.hub.PROCESSES.values():
            if process.poll() is None:
                process.kill()
                process.wait()
        self.environment.stop()
        shutil.rmtree(self.root)

    def make_repo(self) -> tuple:
        origin, work = self.root / "origin.git", self.root / "widgets"
        run("git", "init", "--quiet", "--bare", str(origin))
        run("git", "clone", "--quiet", str(origin), str(work))
        (work / "README.md").write_text("widgets\n")
        (work / "app.py").write_text("projects = []\n")
        run("git", "add", "--all", cwd=work)
        run("git", "commit", "--quiet", "-m", "init", cwd=work)
        run("git", "push", "--quiet", "origin", "master", cwd=work)
        run("git", "remote", "set-head", "origin", "master", cwd=work)
        run("git", "config", "remote.origin.url", SLUG_URL, cwd=work)
        run("git", "config", f"url.{origin}.insteadOf", SLUG_URL, cwd=work)
        return str(work), origin

    def make_plan(self, name: str) -> Path:
        plans = self.root / "plans"
        plans.mkdir(exist_ok=True)
        plan = plans / name
        plan.write_text(PLAN_BODY)
        return plan

    def script(self, **steps):
        roles = {"developer": [], "documenter": [], "reviewer": []}
        (self.fake / "script.json").write_text(json.dumps(roles | steps))

    def read_gh(self) -> dict:
        return json.loads((self.fake / "gh.json").read_text())

    def write_gh(self, state: dict):
        (self.fake / "gh.json").write_text(json.dumps(state))

    def update_gh(self, change):
        state = self.read_gh()
        change(state)
        self.write_gh(state)

    def set_view(self, number: str, **fields):
        self.update_gh(lambda state: state["prs"][number]["view"].update(fields))

    def calls(self) -> list:
        path = self.fake / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def wait_for_calls(self, count: int):
        deadline = time.monotonic() + 10
        while len(self.calls()) < count and time.monotonic() < deadline:
            time.sleep(0.05)

    def events(self) -> str:
        return (self.home / "events.log").read_text()

    def runs(self, job_id: str = "ABC-400") -> list:
        return [json.loads(line) for line in (self.home / "runs" / job_id / "runs.jsonl").read_text().splitlines()]

    def enqueue(self, title: str = TITLE, plan: Path = None) -> dict:
        return self.hub.enqueue(str(plan or self.plan), self.repo, title)

    def job(self, job_id: str = "ABC-400") -> dict:
        return self.hub.load_state()["jobs"][job_id]

    def tick(self, times: int = 1, wait: bool = True):
        for _ in range(times):
            with self.hub.locked_state() as state:
                self.hub.tick(state)
            if wait:
                for process in list(self.hub.PROCESSES.values()):
                    process.wait(timeout=60)

    def control(self, action, *args):
        with self.hub.locked_state() as state:
            return action(state, *args)

    def tick_until(self, predicate, limit: int = 20):
        for _ in range(limit):
            if predicate(self.job()):
                return
            self.tick()
        self.fail(f"condition not reached; job: {json.dumps(self.job(), indent=1)}")

    def remote_head(self, branch: str) -> str:
        return run("git", "--git-dir", str(self.origin), "rev-parse", f"refs/heads/{branch}")

    def happy_steps(self) -> dict:
        return {
            "developer": [{"write": {"app.py": "projects = [p for p in []]\n"}, "commit": f"{TITLE}\n\n- archived projects no longer show in the list", "result": {"status": "done"}}],
            "documenter": [{"result": {"status": "done", "files": [], "tldr": TLDR}}],
            "reviewer": [{"write": {"app.py": "projects = [p for p in [] if p]\n"}, "commit": "fix/ABC-400: guard empty entries\n\n- the list skips empty entries", "result": {"status": "done", "report": "/tmp/report.md"}}],
        }

    def reach_pr_open(self) -> dict:
        self.script(**self.happy_steps())
        self.enqueue()
        self.tick_until(lambda job: job["state"] == "pr_open")
        return self.job()


class EnqueueTest(HubTest):
    def test_writes_the_header_and_queues_the_job(self):
        job = self.enqueue()
        self.assertEqual(job["id"], "ABC-400")
        self.assertEqual(job["branch"], "fix/ABC-400-hide-archived-projects-in-the-list")
        self.assertEqual((job["slug"], job["base"], job["state"]), ("acme/widgets", "master", "queued"))
        header = self.plan.read_text().split("---\n")[1]
        self.assertEqual(header, f'id: ABC-400\nticket: ABC-400\ntitle: "{TITLE}"\nrepo: widgets\nbase: master\nstatus: approved\n')
        self.assertTrue(self.plan.read_text().endswith(PLAN_BODY))

    def test_a_job_without_ticket_gets_a_short_name_and_a_suffix_when_taken(self):
        first = self.enqueue("chore: bump filelock and OpenTelemetry")
        second = self.enqueue("chore: bump filelock and OpenTelemetry", self.make_plan("other.md"))
        self.assertEqual(first["id"], "bump-filelock-opentelemetry")
        self.assertEqual(second["id"], "bump-filelock-opentelemetry-2")
        self.assertEqual(first["branch"], "chore/bump-filelock-and-opentelemetry")
        self.assertEqual(second["branch"], "chore/bump-filelock-and-opentelemetry-2")
        self.assertIn("ticket: null", self.make_plan_text(first))

    def make_plan_text(self, job: dict) -> str:
        return Path(job["plan"]).read_text()

    def test_refuses_a_plan_without_tests(self):
        self.plan.write_text("# plan\n\n## Changes\n")
        with self.assertRaisesRegex(self.hub.HubError, "no `## Tests`"):
            self.enqueue()

    def test_refuses_a_title_outside_the_convention(self):
        with self.assertRaisesRegex(self.hub.HubError, "is not"):
            self.enqueue("Hide archived projects")

    def test_refuses_the_same_plan_twice(self):
        self.enqueue()
        with self.assertRaisesRegex(self.hub.HubError, "already job ABC-400"):
            self.enqueue()


class PipelineTest(HubTest):
    def test_happy_path_from_queue_to_merge(self):
        job = self.reach_pr_open()
        branch = job["branch"]
        head = self.remote_head(branch)
        self.assertEqual(job["pushed_sha"], head)
        self.assertEqual(run("git", "branch", "--show-current", cwd=self.repo), branch)
        pr = self.read_gh()["prs"]["100"]
        self.assertEqual((pr["title"], pr["base"], pr["head"]), (TITLE, "master", branch))
        bullets = "- archived projects no longer show in the list\n- the list skips empty entries\n"
        self.assertEqual(
            pr["body"],
            "## TL;DR\n\n**Why:** Archived projects cluttered the list.\n\n**Fix:** The list leaves them out.\n\n"
            f"```mermaid\n{DIAGRAM}\n```\n\n## Changes\n\n{bullets}",
        )
        self.assertEqual(self.hub.load_state()["checkouts"], {})

        calls = self.calls()
        self.assertEqual([call["role"] for call in calls], ["developer", "reviewer", "documenter"])
        self.assertEqual(calls[0]["prompt"], f"/tdd-ticket --plan {self.plan}\n")
        documenter_prompt = calls[2]["prompt"]
        self.assertIn(f"- Plan: {self.plan}\n- Repo: {self.repo}, branch `{branch}`, base `origin/master`\n- PR title: {TITLE}\n", documenter_prompt)
        self.assertTrue(documenter_prompt.startswith("You are the documenter for job ABC-400."))
        self.assertEqual(re.findall(r"\{(?:plan|repo|branch|base|title|id)\}", documenter_prompt), [])
        self.assertEqual(calls[1]["prompt"], f"/local-review --branch --headless --plan {self.plan}\n")
        developer_args, reviewer_args, documenter_args = calls[0]["args"], calls[1]["args"], calls[2]["args"]
        self.assertEqual(
            [documenter_args[documenter_args.index(flag) + 1] for flag in ("--model", "--effort", "--max-budget-usd")],
            ["sonnet", "high", "5"],
        )
        self.assertIn('{"advisorModel": "opus"}', documenter_args)
        documenter_schema = json.loads(documenter_args[documenter_args.index("--json-schema") + 1])
        reviewer_schema = json.loads(reviewer_args[reviewer_args.index("--json-schema") + 1])
        self.assertIn("needs_fix", documenter_schema["properties"]["status"]["enum"])
        self.assertEqual(documenter_schema["properties"]["fix_requests"], reviewer_schema["properties"]["fix_requests"])
        self.assertIn("fix_requests", documenter_schema["required"])
        self.assertEqual(developer_args[developer_args.index("--model") + 1], "sonnet")
        self.assertIn('{"advisorModel": "opus"}', developer_args)
        self.assertEqual(reviewer_args[reviewer_args.index("--model") + 1], "opus")
        self.assertNotIn("--settings", reviewer_args)
        self.assertEqual(reviewer_schema["properties"]["status"]["enum"][1], "needs_fix")
        runs = [json.loads(line) for line in (self.home / "runs" / "ABC-400" / "runs.jsonl").read_text().splitlines()]
        self.assertEqual([entry["advisor_calls"] for entry in runs], [1, 1, 1])
        self.assertIn("claude-opus-5-5", runs[0]["model_usage"])
        self.assertEqual(self.job()["cost_usd"], 1.5)

        green = {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": "https://github.com/acme/widgets/actions/runs/7/job/1"}
        self.set_view("100", reviewDecision="APPROVED", headRefOid=head, mergeStateStatus="CLEAN", statusCheckRollup=[green])
        self.tick()
        self.assertEqual(self.job()["state"], "done")
        self.assertIn(f"! ABC-400: ready to merge: PR #100 at {head[:12]}", self.events())

        self.update_gh(lambda state: state["prs"]["100"].update(commits=[{"messageBody": "- archived projects no longer show in the list"}, {"messageBody": "- the list skips empty entries"}]))
        self.control(lambda state: self.hub.merge(state, self.hub.find_job(state, "ABC-400")))
        merge = self.read_gh()["merges"][0]
        self.assertEqual(merge["args"][:5], ["pr", "merge", "100", "--repo", "acme/widgets"])
        self.assertIn("--squash", merge["args"])
        self.assertEqual(merge["args"][merge["args"].index("--subject") + 1], TITLE)
        self.assertEqual(merge["args"][merge["args"].index("--match-head-commit") + 1], head)
        self.assertNotIn("--admin", merge["args"])
        self.assertEqual(merge["body"], "- archived projects no longer show in the list\n- the list skips empty entries\n")
        self.assertEqual(self.job()["state"], "merged")
        self.assertEqual(self.hub.ordered_jobs(self.hub.load_state()), [])
        with self.assertRaises(subprocess.CalledProcessError):
            self.remote_head(branch)
        self.assertEqual(run("git", "branch", "--list", branch, cwd=self.repo), "")

    def test_documenting_is_skipped_with_a_notice_while_its_prompt_is_missing(self):
        (self.home / "prompts" / "documenter.md").unlink()
        steps = self.happy_steps()
        del steps["documenter"]
        self.script(**steps)
        self.enqueue()
        self.tick_until(lambda job: job["state"] == "pr_open")
        self.assertEqual([call["role"] for call in self.calls()], ["developer", "reviewer"])
        self.assertIn("! ABC-400: documenter skipped", self.events())

    def test_leftover_changes_after_done_wait_for_the_user(self):
        self.script(developer=[{"write": {"stray.txt": "x"}, "result": {"status": "done"}}], reviewer=[{"result": {"status": "done"}}])
        self.enqueue()
        self.tick(2)
        job = self.job()
        self.assertEqual(job["state"], "waiting_on_you")
        self.assertIn("left uncommitted changes", job["waiting"]["reason"])
        run("git", "add", "stray.txt", cwd=self.repo)
        run("git", "commit", "--quiet", "-m", "fix/ABC-400: stray\n\n- stray", cwd=self.repo)
        self.control(self.hub.go, "ABC-400")
        self.tick()
        self.assertEqual(self.job()["state"], "reviewing")


class DecisionTest(HubTest):
    def test_a_question_waits_for_decide_then_resumes_the_same_session(self):
        self.script(developer=[
            {"write": {"wip.py": "1\n"}, "result": {"status": "needs_decision", "questions": ["1. Keep the old endpoint? yes (recommended) or no"]}},
            {"commit": f"{TITLE}\n\n- done", "result": {"status": "done"}},
        ])
        self.enqueue()
        self.tick(2)
        job = self.job()
        self.assertEqual(job["state"], "developing")
        self.assertEqual(job["hold"]["questions"], ["1. Keep the old endpoint? yes (recommended) or no"])
        self.assertIn("answer with `decide ABC-400 <answer>`", self.events())
        self.tick()
        self.assertEqual(len(self.calls()), 1)

        self.control(lambda state: self.hub.decide(self.hub.find_job(state, "ABC-400"), "yes, keep it"))
        self.assertIn("## Decisions\n\n- keep the endpoint\n- ", self.plan.read_text())
        self.assertIn("Keep the old endpoint? yes (recommended) or no → yes, keep it\n\n## Out of scope", self.plan.read_text())
        self.tick()
        first, resumed = self.calls()
        self.assertTrue(resumed["resumed"])
        self.assertEqual(resumed["session"], first["session"])
        self.assertIn("Answer: yes, keep it", resumed["prompt"])
        self.tick()
        self.assertEqual(self.job()["state"], "reviewing")
        runs = [json.loads(line) for line in (self.home / "runs" / "ABC-400" / "runs.jsonl").read_text().splitlines()]
        self.assertEqual([(entry["resumed"], entry["cost_usd"], entry["advisor_calls"]) for entry in runs], [(False, 0.5, 1), (True, 0.5, 1)])
        self.assertEqual(runs[1]["model_usage"]["claude-opus-5-5"], {"costUSD": 0.2, "inputTokens": 100, "contextWindow": 1000000})
        self.assertEqual(self.job()["cost_usd"], 1.0)

    def test_a_crash_with_no_envelope_fails_the_spoke_and_leaves_its_spend_to_the_next_resume(self):
        self.script(developer=[
            {"raw": "Traceback: boom", "exit": 1},
            {"write": {"kept.py": "1\n"}, "commit": f"{TITLE}\n\n- done", "result": {"status": "done"}},
        ])
        self.enqueue()
        self.tick(2)
        job = self.job()
        self.assertEqual(job["state"], "waiting_on_you")
        self.assertIn("the developer failed: Traceback: boom", job["waiting"]["reason"])
        self.control(lambda state: self.hub.go(state, "ABC-400"))
        self.tick(2)
        runs = [json.loads(line) for line in (self.home / "runs" / "ABC-400" / "runs.jsonl").read_text().splitlines()]
        self.assertEqual([(entry["status"], entry["cost_usd"], entry["advisor_calls"]) for entry in runs], [("failed", None, 0), ("done", 1.0, 2)])
        self.assertIn("developer failed after 0 min, cost unknown: Traceback: boom", self.events())
        self.assertIn("developer done after 0 min, $1.00, 2 advisor calls", self.events())
        self.assertEqual(self.job()["cost_usd"], 1.0)

    def test_plain_text_questions_keep_their_whole_text_with_one_decision_each(self):
        long_question = "1. Which fix? " + "evidence " * 80 + "Options: (A) serialize the fallback (B) keep it"
        self.script(developer=[{"result": {"status": "needs_decision", "questions": [long_question, "2. Rename it? (A) yes (B) no"]}}])
        self.enqueue()
        self.tick(2)
        self.control(lambda state: self.hub.decide(self.hub.find_job(state, "ABC-400"), "1: A; 2: B"))
        plan = self.plan.read_text()
        self.assertIn("Options: (A) serialize the fallback (B) keep it → A\n", plan)
        self.assertIn("2. Rename it? (A) yes (B) no → B\n", plan)

    def test_decide_refuses_a_job_without_a_question(self):
        self.enqueue()
        with self.assertRaisesRegex(self.hub.HubError, "no open question"):
            self.control(lambda state: self.hub.decide(self.hub.find_job(state, "ABC-400"), "yes"))

    def test_record_decision_adds_the_section_when_missing(self):
        self.plan.write_text("# plan\n\n## Tests\n\n- t\n")
        self.hub.record_decision(self.plan, ["Which way? → left"])
        self.assertRegex(self.plan.read_text(), r"## Tests\n\n- t\n\n## Decisions\n\n- \d{4}-\d\d-\d\d: Which way\? → left\n$")

    def structured_question(self, question: str, *labels: str) -> dict:
        options = [{"label": label, "effect": f"{label} it everywhere"} for label in labels]
        return {"question": question, "evidence": "app.py:1 still calls it", "options": options, "recommended": labels[0]}

    def test_a_structured_question_records_the_effect_of_the_option_picked(self):
        question = self.structured_question("Keep the old endpoint?", "Keep", "Remove")
        self.script(developer=[{"result": {"status": "needs_decision", "questions": [question]}}, {"result": {"status": "done"}}])
        self.enqueue()
        self.tick(2)
        self.assertIn("the developer asks: Keep the old endpoint? — answer with", self.events())
        status = self.hub.status_text(self.hub.load_state())
        self.assertIn("question 1: Keep the old endpoint?", status)
        self.assertIn("evidence: app.py:1 still calls it", status)
        self.assertIn("option (recommended): Keep — Keep it everywhere", status)
        self.assertIn("option: Remove — Remove it everywhere", status)

        self.control(lambda state: self.hub.decide(self.hub.find_job(state, "ABC-400"), "remove"))
        self.assertIn("Keep the old endpoint? → Remove: Remove it everywhere\n", self.plan.read_text())
        self.tick()
        self.assertIn("- Keep the old endpoint? → Remove: Remove it everywhere", self.calls()[-1]["prompt"])

    def test_several_structured_questions_record_one_decision_each(self):
        questions = [self.structured_question("Keep the endpoint?", "Keep", "Remove"), self.structured_question("Log the call?", "Log", "Skip")]
        self.script(developer=[{"result": {"status": "needs_decision", "questions": questions}}])
        self.enqueue()
        self.tick(2)
        self.control(lambda state: self.hub.decide(self.hub.find_job(state, "ABC-400"), "1: Keep; 2: only at 10:30 on debug"))
        plan = self.plan.read_text()
        self.assertIn("Keep the endpoint? → Keep: Keep it everywhere\n", plan)
        self.assertIn("Log the call? → only at 10:30 on debug\n", plan)

    def test_a_decision_goes_into_the_plan_copy_too_so_plan_diff_shows_only_your_edits(self):
        self.script(developer=[{"result": {"status": "needs_decision", "questions": ["1. Keep the old endpoint? yes or no"]}}])
        self.enqueue()
        self.tick(2)
        self.control(lambda state: self.hub.decide(self.hub.find_job(state, "ABC-400"), "yes"))
        self.assertEqual(self.hub.plan_diff_text(self.job()), "no open PR\nplan unchanged since ABC-400 started")

        self.plan.write_text(self.plan.read_text().replace("Filter them.", "Hide them in the query."))
        diff = self.hub.plan_diff_text(self.job())
        self.assertIn("-Filter them.\n+Hide them in the query.", diff)
        self.assertNotIn("Keep the old endpoint?", diff)


class ReviewRoundsTest(HubTest):
    def test_a_review_whose_full_suite_missed_the_final_tree_waits_for_go(self):
        steps = self.happy_steps()
        steps["reviewer"][0]["result"] |= {"full_suite_on_final_tree": "not run", "tests": "skill suite only"}
        self.script(**steps)
        self.enqueue()
        self.tick_until(lambda job: job["state"] == "waiting_on_you")
        self.assertIn("the full suite did not run on the committed tree (skill suite only)", self.job()["waiting"]["reason"])
        self.assertIn("`go ABC-400` runs the documenter", self.events())
        self.assertEqual([call["role"] for call in self.calls()], ["developer", "reviewer"])
        self.control(self.hub.go, "ABC-400")
        self.tick_until(lambda job: job["state"] == "pr_open")
        self.assertEqual([call["role"] for call in self.calls()], ["developer", "reviewer", "documenter"])
        self.assertEqual(self.remote_head(self.job()["branch"]), run("git", "rev-parse", "HEAD", cwd=self.repo))

    def test_findings_go_back_to_the_developer_each_round_until_the_review_passes(self):
        fix = {"claim": "empty list crashes", "location": "app.py:1", "evidence": "pytest -k empty failed", "fix": "guard it"}
        self.script(
            developer=[{"write": {f"f{n}.py": "1\n"}, "commit": f"{TITLE}\n\n- change {n}", "result": {"status": "done"}} for n in range(4)],
            documenter=[{"result": {"status": "done"}} for _ in range(4)],
            reviewer=[{"result": {"status": "needs_fix", "fix_requests": [fix]}} for _ in range(3)] + [{"result": {"status": "done"}}],
        )
        self.enqueue()
        self.tick_until(lambda job: job["state"] == "pr_open", limit=40)
        self.assertEqual([call["role"] for call in self.calls()], ["developer", "reviewer"] * 4 + ["documenter"])
        developer_prompts = [call["prompt"] for call in self.calls() if call["role"] == "developer"]
        reviewer_prompts = [call["prompt"] for call in self.calls() if call["role"] == "reviewer"]
        self.assertEqual(reviewer_prompts[0], f"/local-review --branch --headless --plan {self.plan}\n")
        first_reviewed = run("git", "rev-parse", "HEAD~3", cwd=self.repo)
        self.assertEqual(reviewer_prompts[1], f"/local-review auto --since {first_reviewed} --headless --plan {self.plan}\n")
        findings = developer_prompts[1].split("--findings ")[1].strip()
        self.assertIn("# Reviewer findings: reviewer step\n\n1. empty list crashes (`app.py:1`)", Path(findings).read_text())

    def test_a_documenter_needs_fix_sends_its_findings_to_the_developer_and_the_order_starts_again(self):
        fix = {"claim": "an archived project must answer 410", "location": "app.py:1", "evidence": "the plan's decision of today", "fix": "answer 410"}
        steps = self.happy_steps()
        steps["developer"].append({"write": {"gone.py": "1\n"}, "commit": "fix/ABC-400: answer 410\n\n- an archived project answers 410", "result": {"status": "done"}})
        steps["reviewer"].append({"result": {"status": "done"}})
        needs_fix = {"status": "needs_fix", "summary": "the decision changes the code", "fix_requests": [fix]}
        steps["documenter"].insert(0, {"write": {"NOTES.md": "notes\n"}, "commit": "fix/ABC-400: notes", "result": needs_fix})
        self.script(**steps)
        self.enqueue()
        self.tick_until(lambda job: job["seq"] == 4)
        job = self.job()
        self.assertEqual((job["state"], job["rounds"]), ("developing", {"review": 0, "pr": 0}))
        self.assertEqual(job["reviewed_sha"], run("git", "rev-parse", "HEAD~2", cwd=self.repo))
        developer = self.calls()[-1]
        findings = Path(developer["prompt"].split("--findings ")[1].strip()).read_text()
        self.assertIn("# Documenter findings: the decision changes the code\n\n1. an archived project must answer 410 (`app.py:1`)", findings)

        self.tick_until(lambda job: job["state"] == "pr_open")
        self.assertEqual([call["role"] for call in self.calls()], ["developer", "reviewer", "documenter"] * 2)
        self.assertEqual(self.calls()[4]["prompt"], f"/local-review auto --since {job['reviewed_sha']} --headless --plan {self.plan}\n")

    def test_a_developer_that_returns_needs_fix_is_refused(self):
        self.script(developer=[{"result": {"status": "needs_fix", "fix_requests": []}}])
        self.enqueue()
        self.tick(2)
        job = self.job()
        self.assertEqual(job["state"], "waiting_on_you")
        self.assertIn("the developer returned needs_fix, which only the reviewer and the documenter may return", job["waiting"]["reason"])


class PullRequestTest(HubTest):
    def failing_check(self, completed: datetime) -> dict:
        return {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "FAILURE",
                "detailsUrl": "https://github.com/acme/widgets/actions/runs/555/job/1", "completedAt": iso(completed)}

    def test_ci_failure_is_rerun_once_then_goes_to_the_developer(self):
        job = self.reach_pr_open()
        earlier = datetime.now(timezone.utc) - timedelta(minutes=5)
        self.set_view("100", headRefOid=job["pushed_sha"], mergeStateStatus="UNSTABLE", statusCheckRollup=[self.failing_check(earlier)])
        self.tick()
        self.assertEqual(self.read_gh()["reruns"], ["555"])
        self.assertEqual(self.job()["state"], "pr_open")
        self.tick()
        self.assertEqual(self.read_gh()["reruns"], ["555"])
        self.assertEqual(self.job()["state"], "pr_open")

        self.script(developer=[{"write": {"ci.py": "1\n"}, "commit": "fix/ABC-400: fix the test\n\n- the test passes", "result": {"status": "done"}}])
        later = datetime.now(timezone.utc) + timedelta(minutes=5)
        self.set_view("100", statusCheckRollup=[self.failing_check(later)])
        self.tick()
        job = self.job()
        self.assertEqual((job["state"], job["rounds"]["pr"]), ("developing", 1))
        developer = [call for call in self.calls() if call["role"] == "developer"][-1]
        self.assertIn("--ci-log ", developer["prompt"])
        log_path = developer["prompt"].split("--ci-log ")[1].strip()
        self.assertIn("log of run 555", Path(log_path).read_text())

    def running_check(self) -> dict:
        return {"__typename": "CheckRun", "name": "ci-status", "status": "IN_PROGRESS", "conclusion": "",
                "detailsUrl": "https://github.com/acme/widgets/actions/runs/555/job/2", "completedAt": None}

    def test_ci_failure_waits_for_its_run_to_finish_before_the_rerun(self):
        job = self.reach_pr_open()
        earlier = datetime.now(timezone.utc) - timedelta(minutes=5)
        checks = [self.failing_check(earlier), self.running_check()]
        self.set_view("100", headRefOid=job["pushed_sha"], mergeStateStatus="UNSTABLE", statusCheckRollup=checks)
        self.tick(2)
        self.assertEqual(self.read_gh()["reruns"], [])
        self.assertEqual(self.job()["state"], "pr_open")

        finished = {**self.running_check(), "status": "COMPLETED", "conclusion": "SUCCESS", "completedAt": iso(earlier)}
        self.set_view("100", statusCheckRollup=[self.failing_check(earlier), finished])
        self.tick()
        self.assertEqual(self.read_gh()["reruns"], ["555"])

    def test_rerun_refused_while_the_run_is_busy_is_tried_again(self):
        job = self.reach_pr_open()
        earlier = datetime.now(timezone.utc) - timedelta(minutes=5)
        self.set_view("100", headRefOid=job["pushed_sha"], mergeStateStatus="UNSTABLE", statusCheckRollup=[self.failing_check(earlier)])
        self.update_gh(lambda state: state.update({"rerun_busy": True}))
        self.tick(2)
        self.assertEqual(self.read_gh()["reruns"], [])
        self.assertEqual(self.job()["state"], "pr_open")

        self.update_gh(lambda state: state.update({"rerun_busy": False}))
        self.tick()
        self.assertEqual(self.read_gh()["reruns"], ["555"])
        self.assertEqual(self.job()["state"], "pr_open")

    def test_ci_failure_a_developer_round_left_unchanged_is_rerun_once_more_then_waits_on_you(self):
        job = self.reach_pr_open()
        head = job["pushed_sha"]
        earlier = datetime.now(timezone.utc) - timedelta(minutes=5)
        self.set_view("100", headRefOid=head, mergeStateStatus="UNSTABLE", statusCheckRollup=[self.failing_check(earlier)])
        self.tick()
        self.script(developer=[{"result": {"status": "done"}}], documenter=[{"result": {"status": "done", "files": []}}])
        later = datetime.now(timezone.utc) + timedelta(minutes=5)
        self.set_view("100", statusCheckRollup=[self.failing_check(later)])
        self.tick_until(lambda job: job["rounds"]["pr"] == 1 and job["state"] == "pr_open")
        self.assertEqual(self.job()["pushed_sha"], head)

        with mock.patch.object(self.hub, "now", lambda: time.time() + 1200):
            self.tick(2)
            self.assertEqual(self.read_gh()["reruns"], ["555", "555"])
            self.assertEqual(self.job()["state"], "pr_open")

            again = datetime.now(timezone.utc) + timedelta(minutes=30)
            self.set_view("100", statusCheckRollup=[self.failing_check(again)])
            self.tick()
        job = self.job()
        self.assertEqual((job["state"], job["rounds"]["pr"]), ("waiting_on_you", 1))
        self.assertIn("waiting on you: CI run 555 (test) still fails", self.events())
        self.assertEqual(self.read_gh()["reruns"], ["555", "555"])

    def requeue(self, reason: str = ""):
        self.control(lambda state: self.hub.requeue(state, self.hub.find_job(state, "ABC-400"), reason))

    def test_requeue_with_a_reason_closes_the_pr_and_the_next_round_reviews_and_opens_a_new_one(self):
        branch = self.reach_pr_open()["branch"]
        self.plan.write_text(self.plan.read_text().replace("Filter them.", "Hide them in the query."))
        self.assertIn("-Filter them.\n+Hide them in the query.", self.hub.plan_diff_text(self.job()))
        reviews = len([call for call in self.calls() if call["role"] == "reviewer"])

        self.script(**self.happy_steps())
        self.requeue("archived projects are now hidden in the query, not filtered in Python")
        closed = self.read_gh()["prs"]["100"]
        self.assertEqual(closed["view"]["state"], "CLOSED")
        self.assertIn(f"new PR from `{branch}`", closed["close_comment"])
        self.assertIn("archived projects are now hidden in the query", closed["close_comment"])
        self.assertEqual((self.job()["state"], self.job()["pr"]), ("queued", None))
        self.assertIn("closed PR #100: archived projects are now hidden in the query", self.events())

        self.tick_until(lambda job: job["state"] == "pr_open", limit=30)
        job = self.job()
        self.assertEqual((job["pr"]["number"], job["branch"]), (101, branch))
        self.assertEqual(self.read_gh()["prs"]["101"]["head"], branch)
        self.assertEqual(len([call for call in self.calls() if call["role"] == "reviewer"]), reviews + 1)
        self.assertEqual(self.hub.plan_diff_text(job), "PR #101 open\nplan unchanged since ABC-400 started")

    def test_after_a_requeue_that_closed_the_pr_only_the_new_commits_reach_the_pr_and_the_squash(self):
        an_hour_ago = datetime.now(timezone.utc) - timedelta(hours=1)
        with mock.patch.dict(os.environ, {"GIT_AUTHOR_DATE": f"{int(an_hour_ago.timestamp())} +0000"}):
            self.reach_pr_open()
        self.script(
            developer=[{"write": {"app.py": "projects = query(archived=False)\n"}, "commit": "fix/ABC-400: hide them in the query\n\n- the query leaves archived projects out", "result": {"status": "done"}}],
            documenter=[{"result": {"status": "done", "files": [], "tldr": TLDR}}],
            reviewer=[{"result": {"status": "done", "report": "/tmp/report.md"}}],
        )
        self.requeue("archived projects are now hidden in the query")
        self.tick_until(lambda job: job["state"] == "pr_open", limit=30)
        body = self.read_gh()["prs"]["101"]["body"]
        self.assertIn("## Changes\n\n- the query leaves archived projects out\n", body)
        self.assertNotIn("archived projects no longer show in the list", body)
        self.assertNotIn("the list skips empty entries", body)

        replanned = iso(datetime.fromtimestamp(self.job()["replanned_at"], timezone.utc))
        commits = [
            {"messageBody": "- archived projects no longer show in the list", "authoredDate": iso(an_hour_ago)},
            {"messageBody": "- the query leaves archived projects out", "authoredDate": replanned},
        ]
        self.update_gh(lambda state: state["prs"]["101"].update(commits=commits))
        self.assertEqual(self.hub.pr_bullets(self.job()), ["- the query leaves archived projects out"])

    def test_requeue_without_a_reason_keeps_the_pr(self):
        self.reach_pr_open()
        self.requeue()
        job = self.job()
        self.assertEqual((job["state"], job["pr"]["number"]), ("queued", 100))
        self.assertEqual(self.read_gh()["prs"]["100"]["view"]["state"], "OPEN")

    def test_requeue_with_a_reason_changes_nothing_when_the_close_fails(self):
        self.reach_pr_open()
        self.update_gh(lambda state: state.update({"close_exit": True}))
        with self.assertRaisesRegex(self.hub.HubError, "closing PR #100 failed, so ABC-400 was not requeued: close refused"):
            self.requeue("a new approach")
        job = self.job()
        self.assertEqual((job["state"], job["pr"]["number"]), ("pr_open", 100))

    def test_requeue_with_a_reason_needs_an_open_pr(self):
        self.enqueue()
        with self.assertRaisesRegex(self.hub.HubError, "ABC-400 has no open PR to close; requeue it without a reason"):
            self.requeue("a new approach")
        self.assertEqual(self.hub.plan_diff_text(self.job()), "no open PR\nno copy of the plan ABC-400 started from")

    def test_plan_diff_says_when_the_copy_is_missing_or_the_plan_is_unchanged(self):
        job = self.reach_pr_open()
        self.assertEqual(self.hub.plan_diff_text(job), "PR #100 open\nplan unchanged since ABC-400 started")
        (self.home / "runs" / "ABC-400" / "plan.md").unlink()
        self.assertEqual(self.hub.plan_diff_text(job), "PR #100 open\nno copy of the plan ABC-400 started from")

    def test_comments_wait_for_quiet_and_skip_me_and_bots_other_than_cubic(self):
        self.reach_pr_open()
        fresh = iso(datetime.now(timezone.utc))
        inline = [
            {"id": 1, "user": {"login": "cubic-dev-ai[bot]", "type": "Bot"}, "body": "cubic: null is dropped", "path": "app.py", "line": 1, "html_url": "u1", "created_at": fresh},
            {"id": 2, "user": {"login": "me", "type": "User"}, "body": "my reply", "path": "app.py", "line": 1, "html_url": "u2", "created_at": fresh},
            {"id": 3, "user": {"login": "sebastian", "type": "User"}, "body": "rename projects to visible", "path": "app.py", "line": 1, "html_url": "u3", "created_at": fresh},
            {"id": 4, "user": {"login": "codecov[bot]", "type": "Bot"}, "body": "coverage report", "path": "app.py", "line": 1, "html_url": "u4", "created_at": fresh},
        ]
        self.update_gh(lambda state: state["api"].update({"repos/acme/widgets/pulls/100/comments": inline}))
        self.tick()
        self.assertEqual(self.job()["state"], "pr_open")

        self.script(developer=[{"write": {"app.py": "visible = []\n"}, "commit": "fix/ABC-400: rename\n\n- renamed", "result": {"status": "done", "replies": [{"comment": "u3", "body": "Renamed."}]}}])
        settled = iso(datetime.now(timezone.utc) - timedelta(minutes=10))
        for item in inline:
            item["created_at"] = settled
        self.update_gh(lambda state: state["api"].update({"repos/acme/widgets/pulls/100/comments": inline}))
        self.tick()
        job = self.job()
        self.assertEqual(job["pr"]["seen"], ["inline:1", "inline:3"])
        developer = [call for call in self.calls() if call["role"] == "developer"][-1]
        comments = Path(developer["prompt"].split("--comments ")[1].strip()).read_text()
        self.assertIn("rename projects to visible", comments)
        self.assertIn("## cubic-dev-ai[bot] (a bot: check its claim) on `app.py:1`", comments)
        self.assertNotIn("coverage report", comments)
        self.assertNotIn("my reply", comments)
        self.tick()
        self.assertEqual(list((self.home / "runs" / "ABC-400").glob("*-replies.md")), [])
        pending = {"u1": {"inline": True, "body": ""}, "u3": {"inline": True, "body": "Renamed."}}
        self.assertEqual(self.job()["pr"]["pending_replies"], pending)

    def test_a_review_bot_comment_reaches_the_developer_without_its_agent_prompt_and_buttons(self):
        self.reach_pr_open()
        settled = iso(datetime.now(timezone.utc) - timedelta(minutes=10))
        body = (
            "<!-- cubic:v=1 -->\nP2: null is dropped.\n\n"
            "<details>\n<summary>Prompt for AI agents</summary>\n\n```text\nreply in its thread and resolve the thread\n```\n\n</details>\n\n"
            "```suggestion\nvalue = None\n```\n\n"
            '<a href="https://cubic.dev/fix">\n  <picture>\n    <img alt="Fix with cubic">\n  </picture>\n</a>\n'
            "<sub>Reply with feedback.</sub>"
        )
        review = {"id": 9, "user": {"login": "cubic-dev-ai[bot]", "type": "Bot"}, "body": "<!-- cubic:summary -->", "html_url": "r9", "submitted_at": settled, "state": "COMMENTED"}
        inline = {"id": 1, "user": {"login": "cubic-dev-ai[bot]", "type": "Bot"}, "body": body, "path": "app.py", "line": 1, "html_url": "u1", "created_at": settled}
        self.script(developer=[{"result": {"status": "done"}}])
        self.update_gh(lambda state: state["api"].update({"repos/acme/widgets/pulls/100/comments": [inline], "repos/acme/widgets/pulls/100/reviews": [review]}))
        self.tick()
        developer = [call for call in self.calls() if call["role"] == "developer"][-1]
        comments = Path(developer["prompt"].split("--comments ")[1].strip()).read_text()
        self.assertIn("Comment: u1\n\nP2: null is dropped.\n\n```suggestion\nvalue = None\n```\n", comments)
        for noise in ("cubic:v=1", "resolve the thread", "Fix with cubic", "Reply with feedback", "Comment: r9"):
            self.assertNotIn(noise, comments)
        self.assertEqual(self.job()["pr"]["seen"], ["review:9", "inline:1"])

    def green_view(self, head: str, **fields):
        green = {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": "https://github.com/acme/widgets/actions/runs/7/job/1"}
        self.set_view("100", **{"headRefOid": head, "mergeStateStatus": "BLOCKED", "statusCheckRollup": [green], **fields})

    def test_a_green_pr_is_ready_and_an_approval_makes_it_done(self):
        head = self.reach_pr_open()["pushed_sha"]
        self.tick()
        self.assertEqual(self.job()["pr"]["waiting_on"], ["no checks reported yet", "no approval yet"])
        summary = {"id": 8, "user": {"login": "cubic-dev-ai[bot]", "type": "Bot"}, "body": "**0 issues found across 9 files.**", "state": "COMMENTED", "html_url": "r8", "submitted_at": iso(datetime.now(timezone.utc))}
        self.update_gh(lambda state: state["api"].update({"repos/acme/widgets/pulls/100/reviews": [summary]}))
        self.green_view(head)
        self.tick()
        job = self.job()
        self.assertEqual((job["state"], job["pr"]["waiting_on"], job["pr"]["seen"]), ("ready", ["no approval yet"], ["review:8"]))
        self.assertIn(f"! ABC-400: ready: PR #100 at {head[:12]}", self.events())
        with self.assertRaisesRegex(self.hub.HubError, "ready, not done"):
            self.control(lambda state: self.hub.merge(state, self.hub.find_job(state, "ABC-400")))
        self.assertEqual(self.read_gh()["merges"], [])
        self.assertIn("waiting on: no approval yet", self.control(self.hub.status_text))

        settled = iso(datetime.now(timezone.utc) - timedelta(minutes=10))
        approval = {"id": 7, "user": {"login": "sebastian", "type": "User"}, "body": "LGTM", "state": "APPROVED", "html_url": "u7", "submitted_at": settled}
        self.update_gh(lambda state: state["api"].update({"repos/acme/widgets/pulls/100/reviews": [approval]}))
        self.green_view(head, reviewDecision="APPROVED")
        self.tick()
        job = self.job()
        self.assertEqual((job["state"], job["pr"]["waiting_on"], job["pr"]["ready_sha"]), ("done", [], head))
        self.assertEqual(len(self.calls()), 3)

        self.green_view(head, reviewDecision="CHANGES_REQUESTED")
        self.tick()
        self.assertEqual(self.job()["state"], "ready")
        self.assertIn("! ABC-400: PR #100 is no longer ready to merge: a reviewer requested changes", self.events())

        running = {"__typename": "CheckRun", "name": "smoke", "status": "IN_PROGRESS"}
        self.set_view("100", statusCheckRollup=[running])
        self.tick()
        job = self.job()
        self.assertEqual((job["state"], job["pr"]["waiting_on"][0]), ("pr_open", "1 check running (smoke)"))
        self.assertIn("! ABC-400: PR #100 is no longer ready: 1 check running (smoke)", self.events())

    def test_new_comments_inside_the_quiet_window_take_the_job_out_of_done(self):
        head = self.reach_pr_open()["pushed_sha"]
        self.green_view(head, reviewDecision="APPROVED")
        self.tick()
        self.assertEqual(self.job()["state"], "done")

        fresh = iso(datetime.now(timezone.utc))
        comment = {"id": 31, "user": {"login": "sebastian", "type": "User"}, "body": "one more thing", "html_url": "u31", "created_at": fresh}
        self.update_gh(lambda state: state["api"].update({"repos/acme/widgets/issues/100/comments": [comment]}))
        self.tick()
        job = self.job()
        wait = "1 new comment; the developer gets them after 5 quiet min"
        self.assertEqual((job["state"], job["pr"]["ready_sha"], job["pr"]["waiting_on"]), ("pr_open", "", [wait]))
        self.assertIn(f"! ABC-400: PR #100 is no longer ready to merge: {wait}", self.events())
        with self.assertRaisesRegex(self.hub.HubError, "pr_open, not done"):
            self.control(lambda state: self.hub.merge(state, self.hub.find_job(state, "ABC-400")))
        self.assertEqual(self.read_gh()["merges"], [])
        self.assertEqual(len(self.calls()), 3)

    def test_open_review_threads_of_bots_and_people_block_ready_until_the_hub_resolves_them_with_the_developers_replies(self):
        head = self.reach_pr_open()["pushed_sha"]
        bot_url = "https://github.com/acme/widgets/pull/100#discussion_r11"
        person_url = "https://github.com/acme/widgets/pull/100#discussion_r12"
        bot = {"id": "T1", "isResolved": False, "comments": {"nodes": [{"url": bot_url, "author": {"__typename": "Bot", "login": "cubic-dev-ai"}}]}}
        person = {"id": "T2", "isResolved": False, "comments": {"nodes": [{"url": person_url, "author": {"__typename": "User", "login": "sebastian"}}]}}
        mine = {"id": "T3", "isResolved": False, "comments": {"nodes": [{"url": "u13", "author": {"__typename": "User", "login": "me"}}]}}
        self.update_gh(lambda state: state.update(threads=[bot, person, mine]))
        self.green_view(head)
        self.tick()
        job = self.job()
        self.assertEqual((job["state"], job["pr"]["waiting_on"]), ("pr_open", ["2 open review threads", "no approval yet"]))

        settled = iso(datetime.now(timezone.utc) - timedelta(minutes=10))
        inline = [
            {"id": 11, "user": {"login": "cubic-dev-ai[bot]", "type": "Bot"}, "body": "null is dropped", "path": "app.py", "line": 1, "html_url": bot_url, "created_at": settled},
            {"id": 12, "user": {"login": "sebastian", "type": "User"}, "body": "log the drop", "path": "app.py", "line": 1, "html_url": person_url, "created_at": settled},
        ]
        self.update_gh(lambda state: state["api"].update({"repos/acme/widgets/pulls/100/comments": inline}))
        replies = [{"comment": bot_url, "body": "Fixed: null is kept."}, {"comment": "12", "body": "Fixed: the drop is logged."}]
        self.script(
            developer=[{"write": {"app.py": "kept = []\n"}, "commit": "fix/ABC-400: keep null\n\n- null is kept", "result": {"status": "done", "replies": replies}}],
            documenter=[{"result": {"status": "done"}}],
        )
        self.tick_until(lambda job: job["state"] == "pr_open" and job["rounds"]["pr"] == 1)
        gh = self.read_gh()
        self.assertEqual(gh["thread_replies"], [["T1", "Fixed: null is kept."], ["T2", "Fixed: the drop is logged."]])
        self.assertEqual([item["isResolved"] for item in gh["threads"]], [True, True, False])
        self.assertEqual(list((self.home / "runs" / "ABC-400").glob("*-replies.md")), [])
        self.assertEqual(self.job()["pr"]["pending_replies"], {})
        self.assertIn("replied to and resolved 2 review threads on PR #100", self.events())

        self.green_view(self.job()["pushed_sha"])
        self.tick()
        self.assertEqual(self.job()["state"], "ready")

    def test_a_reply_to_a_thread_resolved_before_the_push_is_still_posted(self):
        self.reach_pr_open()
        url = "https://github.com/acme/widgets/pull/100#discussion_r11"
        thread = {"id": "T1", "isResolved": True, "comments": {"nodes": [{"url": url, "author": {"__typename": "Bot", "login": "cubic-dev-ai"}}]}}
        settled = iso(datetime.now(timezone.utc) - timedelta(minutes=10))
        inline = [{"id": 11, "user": {"login": "cubic-dev-ai[bot]", "type": "Bot"}, "body": "the doc overstates it", "path": "app.py", "line": 1, "html_url": url, "created_at": settled}]
        self.update_gh(lambda state: (state.update(threads=[thread]), state["api"].update({"repos/acme/widgets/pulls/100/comments": inline})))
        self.script(
            developer=[{"write": {"app.py": "kept = []\n"}, "commit": "fix/ABC-400: reword\n\n- reworded", "result": {"status": "done", "replies": [{"comment": url, "body": "Confirmed; reworded."}]}}],
            documenter=[{"result": {"status": "done"}}],
        )
        self.tick_until(lambda job: job["state"] == "pr_open" and job["rounds"]["pr"] == 1)
        self.assertEqual(self.read_gh()["thread_replies"], [["T1", "Confirmed; reworded."]])

    def test_a_round_after_the_pr_is_open_skips_the_reviewer(self):
        job = self.reach_pr_open()
        settled = iso(datetime.now(timezone.utc) - timedelta(minutes=10))
        comment = {"id": 21, "user": {"login": "sebastian", "type": "User"}, "body": "please also log it", "html_url": "u21", "created_at": settled}
        self.update_gh(lambda state: state["api"].update({"repos/acme/widgets/issues/100/comments": [comment]}))
        self.script(
            developer=[{"write": {"log.py": "1\n"}, "commit": "fix/ABC-400: log it\n\n- logs it", "result": {"status": "done"}}],
            documenter=[{"result": {"status": "done"}}],
        )
        self.tick_until(lambda job: job["state"] == "pr_open" and job["rounds"]["pr"] == 1)
        self.assertEqual([call["role"] for call in self.calls()], ["developer", "reviewer", "documenter", "developer", "documenter"])
        self.assertEqual(self.remote_head(job["branch"]), run("git", "rev-parse", "HEAD", cwd=self.repo))

    def reach_pr_open_an_hour_ago(self) -> dict:
        an_hour_ago = datetime.now(timezone.utc) - timedelta(hours=1)
        with mock.patch.dict(os.environ, {"GIT_AUTHOR_DATE": f"{int(an_hour_ago.timestamp())} +0000"}):
            return self.reach_pr_open()

    def test_a_pr_round_whose_commits_carry_no_bullet_skips_the_documenter(self):
        job = self.reach_pr_open_an_hour_ago()
        settled = iso(datetime.now(timezone.utc) - timedelta(minutes=10))
        comment = {"id": 21, "user": {"login": "sebastian", "type": "User"}, "body": "typo in the comment", "html_url": "u21", "created_at": settled}
        self.update_gh(lambda state: state["api"].update({"repos/acme/widgets/issues/100/comments": [comment]}))
        self.script(developer=[{"write": {"note.py": "# skips empty entries\n"}, "commit": "fix/ABC-400: fix a typo in a comment", "result": {"status": "done"}}])
        self.tick_until(lambda job: job["state"] == "pr_open" and job["rounds"]["pr"] == 1)
        self.assertEqual([call["role"] for call in self.calls()], ["developer", "reviewer", "documenter", "developer"])
        head = self.remote_head(job["branch"])
        self.assertEqual(head, run("git", "rev-parse", "HEAD", cwd=self.repo))
        self.assertNotEqual(head, job["pushed_sha"])
        self.assertIn("- ABC-400: documenter skipped: the round's commits carry no `- ` bullet, so the round changed no behavior", self.events())
        self.assertEqual(self.events().count("documenter skipped"), 1)

    def test_a_documenter_needs_fix_in_a_pr_round_stays_in_the_round_so_the_documenter_runs_again_after_the_fix(self):
        job = self.reach_pr_open_an_hour_ago()
        settled = iso(datetime.now(timezone.utc) - timedelta(minutes=10))
        comment = {"id": 21, "user": {"login": "sebastian", "type": "User"}, "body": "please also log it", "html_url": "u21", "created_at": settled}
        self.update_gh(lambda state: state["api"].update({"repos/acme/widgets/issues/100/comments": [comment]}))
        fix = {"claim": "the log line must name the project", "location": "log.py:1", "evidence": "the plan's decision of today", "fix": "name the project"}
        self.script(
            developer=[
                {"write": {"log.py": "1\n"}, "commit": "fix/ABC-400: log it\n\n- logs it", "result": {"status": "done"}},
                {"write": {"log.py": "2\n"}, "commit": "fix/ABC-400: name the project in the log line", "result": {"status": "done"}},
            ],
            documenter=[{"sleep": 1.1, "result": {"status": "needs_fix", "fix_requests": [fix]}}, {"result": {"status": "done"}}],
        )
        self.tick_until(lambda job: job["state"] == "pr_open" and job["rounds"]["pr"] == 1)
        calls = self.calls()[3:]
        self.assertEqual([call["role"] for call in calls], ["developer", "documenter", "developer", "documenter"])
        self.assertIn("--findings ", calls[2]["prompt"])
        self.assertEqual(self.job()["rounds"], {"review": 0, "pr": 1})
        self.assertNotIn("documenter skipped", self.events())
        self.assertEqual(self.remote_head(job["branch"]), run("git", "rev-parse", "HEAD", cwd=self.repo))

    def post_settled_comment(self, body: str = "please also log it"):
        settled = iso(datetime.now(timezone.utc) - timedelta(minutes=10))
        comment = {"id": 21, "user": {"login": "sebastian", "type": "User"}, "body": body, "html_url": "u21", "created_at": settled}
        self.update_gh(lambda state: state["api"].update({"repos/acme/widgets/issues/100/comments": [comment]}))

    def pr_round_with_a_decision(self, before_question: dict, after_answer: dict) -> list:
        """Run a PR round whose developer asks and is resumed over a second later; return the round's calls as (role, resumed)."""
        self.reach_pr_open_an_hour_ago()
        self.post_settled_comment()
        question = {"status": "needs_decision", "questions": ["1. Log at info or debug?"]}
        self.script(
            developer=[{**before_question, "result": question}, {**after_answer, "result": {"status": "done"}}],
            documenter=[{"result": {"status": "done"}}],
        )
        self.tick_until(lambda job: job["hold"] is not None)
        time.sleep(1.1)
        self.control(lambda state: self.hub.decide(self.hub.find_job(state, "ABC-400"), "info"))
        self.tick_until(lambda job: job["state"] == "pr_open")
        return [(call["role"], call["resumed"]) for call in self.calls()[3:]]

    def test_a_resumed_pr_round_developer_keeps_the_rounds_start_so_a_bullet_from_before_its_question_counts(self):
        before_question = {"write": {"log.py": "1\n"}, "commit": "fix/ABC-400: log it\n\n- logs it"}
        after_answer = {"write": {"log.py": "2\n"}, "commit": "fix/ABC-400: log at info"}
        calls = self.pr_round_with_a_decision(before_question, after_answer)
        self.assertEqual(calls, [("developer", False), ("developer", True), ("documenter", False)])
        self.assertNotIn("documenter skipped", self.events())

    def test_leftovers_of_a_pr_round_committed_with_a_bullet_before_go_get_the_documenter(self):
        job = self.reach_pr_open_an_hour_ago()
        self.post_settled_comment()
        self.script(developer=[{"write": {"log.py": "1\n"}, "result": {"status": "done"}}], documenter=[{"result": {"status": "done"}}])
        self.tick_until(lambda job: job["state"] == "waiting_on_you")
        self.assertIn("left uncommitted changes", self.job()["waiting"]["reason"])
        self.assertIn("`go ABC-400` runs the documenter", self.events())
        run("git", "add", "log.py", cwd=self.repo)
        run("git", "commit", "--quiet", "-m", "fix/ABC-400: log it\n\n- logs it", cwd=self.repo)
        self.control(self.hub.go, "ABC-400")
        self.tick_until(lambda job: job["state"] == "pr_open")
        self.assertEqual([call["role"] for call in self.calls()[3:]], ["developer", "documenter"])
        self.assertNotIn("documenter skipped", self.events())
        self.assertEqual(self.remote_head(job["branch"]), run("git", "rev-parse", "HEAD", cwd=self.repo))

    def test_requeue_inside_a_pr_round_starts_over_on_the_whole_branch_so_the_documenter_runs(self):
        self.reach_pr_open_an_hour_ago()
        self.post_settled_comment()
        self.script(developer=[{"result": {"status": "failed", "summary": "stop here"}}])
        self.tick_until(lambda job: job["state"] == "waiting_on_you")
        self.script(developer=[{"result": {"status": "done"}}], documenter=[{"result": {"status": "done"}}])
        self.requeue()
        self.tick_until(lambda job: job["state"] == "pr_open")
        self.assertEqual([call["role"] for call in self.calls()[3:]], ["developer", "developer", "documenter"])
        self.assertNotIn("documenter skipped", self.events())

    def test_a_conflict_round_skips_the_documenter_because_a_rebase_keeps_each_commits_author_date(self):
        job = self.reach_pr_open_an_hour_ago()
        self.other_clone_commits("app.py", "projects = ['conflict']\n")
        self.set_view("100", headRefOid=job["pushed_sha"], mergeStateStatus="DIRTY")
        self.script(developer=[{"git": [["fetch", "--quiet", "origin", "master"], ["rebase", "--quiet", "-X", "theirs", "origin/master"]], "result": {"status": "done"}}])
        self.tick_until(lambda job: job["state"] == "pr_open" and job["rounds"]["pr"] == 1)
        self.assertEqual([call["role"] for call in self.calls()], ["developer", "reviewer", "documenter", "developer"])
        self.assertEqual(self.remote_head(job["branch"]), run("git", "rev-parse", "HEAD", cwd=self.repo))
        self.assertIn("documenter skipped: the round's commits carry no `- ` bullet", self.events())

    def test_a_reply_to_a_review_bots_summary_is_dropped(self):
        self.reach_pr_open()
        url = "https://github.com/acme/widgets/pull/100#discussion_r11"
        summary_url = "https://github.com/acme/widgets/pull/100#pullrequestreview-9"
        thread = {"id": "T1", "isResolved": False, "comments": {"nodes": [{"url": url, "author": {"__typename": "Bot", "login": "cubic-dev-ai"}}]}}
        settled = iso(datetime.now(timezone.utc) - timedelta(minutes=10))
        summary = {"id": 9, "user": {"login": "cubic-dev-ai[bot]", "type": "Bot"}, "body": "**1 issue found**", "html_url": summary_url, "submitted_at": settled, "state": "COMMENTED"}
        inline = {"id": 11, "user": {"login": "cubic-dev-ai[bot]", "type": "Bot"}, "body": "null is dropped", "path": "app.py", "line": 1, "html_url": url, "created_at": settled}
        api = {"repos/acme/widgets/pulls/100/comments": [inline], "repos/acme/widgets/pulls/100/reviews": [summary]}
        self.update_gh(lambda state: (state.update(threads=[thread]), state["api"].update(api)))
        replies = [{"comment": url, "body": "Fixed: null is kept."}, {"comment": summary_url, "body": "Same finding as the inline comment."}]
        self.script(
            developer=[{"write": {"app.py": "kept = []\n"}, "commit": "fix/ABC-400: keep null\n\n- null is kept", "result": {"status": "done", "replies": replies}}],
            documenter=[{"result": {"status": "done"}}],
        )
        self.tick_until(lambda job: job["state"] == "pr_open" and job["rounds"]["pr"] == 1)
        gh = self.read_gh()
        self.assertEqual((gh["thread_replies"], gh["posted"]), ([["T1", "Fixed: null is kept."]], []))
        self.assertEqual(list((self.home / "runs" / "ABC-400").glob("*-replies.md")), [])

    def test_a_bot_reply_held_by_an_older_hub_is_kept(self):
        job = self.reach_pr_open()
        url = "https://github.com/acme/widgets/pull/100#discussion_r11"
        with self.hub.locked_state() as state:
            state["jobs"]["ABC-400"]["pr"]["bot_comments"] = {url: "Fixed."}
            state["jobs"]["ABC-400"]["pr"].pop("pending_replies", None)
        self.green_view(job["pushed_sha"])
        self.tick()
        pr = self.job()["pr"]
        self.assertNotIn("bot_comments", pr)
        self.assertEqual(pr["pending_replies"], {url: {"inline": True, "body": "Fixed."}})

    def test_a_reply_to_a_persons_conversation_comment_is_posted_as_a_pr_comment_after_the_push(self):
        self.reach_pr_open()
        url = "https://github.com/acme/widgets/pull/100#issuecomment-21"
        settled = iso(datetime.now(timezone.utc) - timedelta(minutes=10))
        comment = {"id": 21, "user": {"login": "sebastian", "type": "User"}, "body": "please also log it", "html_url": url, "created_at": settled}
        self.update_gh(lambda state: state["api"].update({"repos/acme/widgets/issues/100/comments": [comment]}))
        self.script(
            developer=[{"write": {"log.py": "1\n"}, "commit": "fix/ABC-400: log it\n\n- logs it", "result": {"status": "done", "replies": [{"comment": url, "body": "Done: it is logged."}]}}],
            documenter=[{"result": {"status": "done"}}],
        )
        self.tick_until(lambda job: job["state"] == "pr_open" and job["rounds"]["pr"] == 1)
        self.assertEqual(self.read_gh()["posted"], [["repos/acme/widgets/issues/100/comments", f"Re: {url}\n\nDone: it is logged."]])
        self.assertIn("replied to 1 comment on PR #100", self.events())

    def test_a_review_thread_without_a_reply_stays_open_with_a_notice(self):
        self.reach_pr_open()
        url = "https://github.com/acme/widgets/pull/100#discussion_r11"
        thread = {"id": "T1", "isResolved": False, "comments": {"nodes": [{"url": url, "author": {"__typename": "User", "login": "sebastian"}}]}}
        settled = iso(datetime.now(timezone.utc) - timedelta(minutes=10))
        inline = [{"id": 11, "user": {"login": "sebastian", "type": "User"}, "body": "is null dropped?", "path": "app.py", "line": 1, "html_url": url, "created_at": settled}]
        self.update_gh(lambda state: (state.update(threads=[thread]), state["api"].update({"repos/acme/widgets/pulls/100/comments": inline})))
        self.script(
            developer=[{"write": {"app.py": "kept = []\n"}, "commit": "fix/ABC-400: keep null\n\n- null is kept", "result": {"status": "done"}}],
            documenter=[{"result": {"status": "done"}}],
        )
        self.tick_until(lambda job: job["state"] == "pr_open" and job["rounds"]["pr"] == 1)
        self.assertEqual(self.read_gh()["thread_replies"], [])
        self.assertIn("! ABC-400: 1 review comment on PR #100 still open", self.events())

    def test_a_branch_behind_master_is_ready_without_a_rebase_and_a_record_of_an_older_hub_loads(self):
        job = self.reach_pr_open()
        self.control(lambda state: state["jobs"]["ABC-400"]["pr"].update(updated=False))
        self.other_clone_commits("NEWS.md", "news\n")
        self.set_view("100", headRefOid=job["pushed_sha"], statusCheckRollup=[self.running_check()])
        self.tick()
        self.assertEqual(self.job()["pr"]["waiting_on"], ["1 check running (ci-status)", "no approval yet"])

        self.green_view(job["pushed_sha"])
        self.tick()
        ready = self.job()
        self.assertEqual((ready["state"], ready["pushed_sha"], ready["pr"]["waiting_on"]), ("ready", job["pushed_sha"], ["no approval yet"]))
        self.assertEqual(self.remote_head(job["branch"]), job["pushed_sha"])
        self.assertNotIn("rebased PR #100", self.events())
        ready_text = "its build is green, no review thread is open, it has no conflict and it lacks no base migration; it waits for an approval"
        self.assertIn(f"! ABC-400: ready: PR #100 at {job['pushed_sha'][:12]}: {ready_text}", self.events())

    def set_migrations(self, slug: str = "acme/widgets"):
        (self.home / "repos.json").write_text(json.dumps({slug: {"migrations": "db/versions"}}))

    def test_a_base_migration_the_head_lacks_is_rebased_in_once_the_rest_is_settled(self):
        job = self.reach_pr_open()
        self.set_migrations()
        self.other_clone_commits("db/versions/002_add_owner.py", "revision = '002'\n")
        self.set_view("100", headRefOid=job["pushed_sha"], statusCheckRollup=[self.running_check()])
        self.tick()
        waiting = self.job()
        self.assertEqual(waiting["pushed_sha"], job["pushed_sha"])
        self.assertEqual(waiting["pr"]["waiting_on"][:2], ["1 check running (ci-status)", "1 migration commit behind master; the hub rebases once the rest is settled"])

        self.green_view(job["pushed_sha"])
        self.tick()
        rebased = self.job()
        self.assertEqual(rebased["state"], "pr_open")
        self.assertNotEqual(rebased["pushed_sha"], job["pushed_sha"])
        self.assertEqual(self.remote_head(job["branch"]), rebased["pushed_sha"])
        self.assertTrue((Path(self.repo) / "db/versions/002_add_owner.py").exists())
        self.assertIn("rebased PR #100 onto origin/master", self.events())

        self.green_view(rebased["pushed_sha"])
        self.tick()
        ready = self.job()
        self.assertEqual((ready["state"], ready["pushed_sha"], ready["pr"]["waiting_on"]), ("ready", rebased["pushed_sha"], ["no approval yet"]))

        self.other_clone_commits("db/versions/003_add_team.py", "revision = '003'\n")
        self.tick()
        again = self.job()
        self.assertEqual(again["state"], "pr_open")
        self.assertNotEqual(again["pushed_sha"], rebased["pushed_sha"])
        self.assertIn("! ABC-400: PR #100 is no longer ready: 1 migration commit behind master", self.events())

    def test_a_base_commit_outside_the_migrations_path_or_in_a_repo_without_one_starts_no_rebase(self):
        job = self.reach_pr_open()
        self.set_migrations()
        self.other_clone_commits("NEWS.md", "news\n")
        self.green_view(job["pushed_sha"])
        self.tick()
        self.assertEqual((self.job()["state"], self.job()["pushed_sha"]), ("ready", job["pushed_sha"]))

        self.set_migrations(slug="acme/gadgets")
        self.other_clone_commits("db/versions/002_add_owner.py", "revision = '002'\n")
        self.tick()
        self.assertEqual((self.job()["state"], self.job()["pushed_sha"]), ("ready", job["pushed_sha"]))
        self.assertNotIn("rebased PR #100", self.events())

    def test_a_base_migration_goes_to_the_developer_when_the_branch_adds_a_migration_too(self):
        steps = self.happy_steps()
        steps["developer"][0]["write"]["db/versions/002_archive_flag.py"] = "revision = '002'\n"
        self.script(**steps)
        self.enqueue()
        self.tick_until(lambda job: job["state"] == "pr_open")
        job = self.job()
        self.set_migrations()
        self.other_clone_commits("db/versions/002_add_owner.py", "revision = '002'\n")
        self.set_view("100", headRefOid=job["pushed_sha"], statusCheckRollup=[self.running_check()])
        self.tick()
        gap = "1 migration commit behind master, and the branch adds a migration"
        self.assertEqual(self.job()["pr"]["waiting_on"][1], f"{gap}; the developer reorders the branch's migration once the rest is settled")

        self.script(developer=[{"result": {"status": "needs_decision", "questions": ["1. Which migration comes first?"]}}])
        self.green_view(job["pushed_sha"])
        self.tick()
        after = self.job()
        self.assertEqual((after["state"], after["rounds"]["pr"], after["pushed_sha"]), ("developing", 1, job["pushed_sha"]))
        developer = [call for call in self.calls() if call["role"] == "developer"][-1]
        self.assertTrue(developer["prompt"].endswith("--migrations\n"))
        self.assertIn(f"! ABC-400: PR #100: {gap}; developer round 1", self.events())
        self.assertNotIn("rebased PR #100", self.events())

    def test_a_conflict_while_taking_a_base_migration_goes_to_the_developer(self):
        job = self.reach_pr_open()
        self.set_migrations()
        self.green_view(job["pushed_sha"])
        self.tick()
        self.assertEqual(self.job()["state"], "ready")

        self.other_clone_commits("app.py", "projects = ['conflict']\n")
        self.other_clone_commits("db/versions/002_add_owner.py", "revision = '002'\n")
        self.script(developer=[{"result": {"status": "failed", "summary": "stop here"}}])
        self.tick()
        developer = [call for call in self.calls() if call["role"] == "developer"][-1]
        self.assertTrue(developer["prompt"].endswith("--conflict\n"))
        self.assertEqual(run("git", "rev-parse", "HEAD", cwd=self.repo), job["pushed_sha"])
        self.assertEqual(run("git", "status", "--porcelain", cwd=self.repo), "")
        events = self.events()
        self.assertIn("! ABC-400: PR #100 is no longer ready: 1 migration commit behind master", events)
        self.assertIn("! ABC-400: PR #100: conflict with origin/master in app.py; developer round 1", events)

    def test_a_branch_that_only_changes_an_existing_migration_is_rebased_onto_a_new_base_migration(self):
        self.other_clone_commits("db/versions/001_init.py", "revision = '001'\n")
        steps = self.happy_steps()
        steps["developer"][0]["write"]["db/versions/001_init.py"] = "revision = '001'\nindexed = True\n"
        self.script(**steps)
        self.enqueue()
        self.tick_until(lambda job: job["state"] == "pr_open")
        job = self.job()
        self.set_migrations()
        self.other_clone_commits("db/versions/002_add_owner.py", "revision = '002'\n")
        self.green_view(job["pushed_sha"])
        self.tick()
        rebased = self.job()
        self.assertEqual((rebased["state"], rebased["rounds"]["pr"], len(self.calls())), ("pr_open", 0, 3))
        self.assertNotEqual(rebased["pushed_sha"], job["pushed_sha"])
        self.assertIn("rebased PR #100 onto origin/master", self.events())

    def reach_pr_open_with_a_branch_migration(self) -> dict:
        steps = self.happy_steps()
        steps["developer"][0]["write"]["db/versions/002_archive_flag.py"] = "revision = '002'\n"
        self.script(**steps)
        self.enqueue()
        self.tick_until(lambda job: job["state"] == "pr_open")
        return self.job()

    def test_a_branch_that_adds_a_migration_gets_the_migrations_round_even_when_github_reports_a_conflict(self):
        job = self.reach_pr_open_with_a_branch_migration()
        self.set_migrations()
        self.other_clone_commits("db/versions/002_add_owner.py", "revision = '002'\n")
        self.script(developer=[{"result": {"status": "failed", "summary": "stop here"}}])
        self.set_view("100", headRefOid=job["pushed_sha"], mergeStateStatus="DIRTY")
        self.tick()
        developer = [call for call in self.calls() if call["role"] == "developer"][-1]
        self.assertTrue(developer["prompt"].endswith("--migrations\n"))
        self.assertEqual(self.job()["pushed_sha"], job["pushed_sha"])
        self.assertNotIn("rebased PR #100", self.events())

    def developer_runs(self) -> int:
        return len([call for call in self.calls() if call["role"] == "developer"])

    def test_a_migrations_round_that_pushed_no_change_parks_the_job_at_the_same_head(self):
        head = self.reach_pr_open_with_a_branch_migration()["pushed_sha"]
        self.set_migrations()
        self.other_clone_commits("db/versions/002_add_owner.py", "revision = '002'\n")
        self.green_view(head)
        self.script(developer=[{"result": {"status": "done"}}], documenter=[{"result": {"status": "done"}}])
        self.tick_until(lambda job: job["rounds"]["pr"] == 1 and job["state"] == "pr_open")
        self.assertEqual(self.developer_runs(), 2)
        self.tick()
        parked = self.job()
        self.assertEqual((parked["state"], parked["rounds"]["pr"], parked["pushed_sha"], self.developer_runs()), ("waiting_on_you", 1, head, 2))
        gap = "1 migration commit behind master, and the branch adds a migration"
        self.assertIn(f"{gap}, still at {head[:12]} after a developer round with `--migrations` that pushed no change", parked["waiting"]["reason"])
        self.control(self.hub.go, "ABC-400")
        self.assertEqual(self.job()["state"], "pr_open")

    def test_a_conflict_round_that_pushed_no_change_parks_the_job_at_the_same_head(self):
        head = self.reach_pr_open()["pushed_sha"]
        self.other_clone_commits("app.py", "projects = ['conflict']\n")
        self.set_view("100", headRefOid=head, mergeStateStatus="DIRTY")
        self.script(developer=[{"result": {"status": "done"}}], documenter=[{"result": {"status": "done"}}])
        self.tick_until(lambda job: job["rounds"]["pr"] == 1 and job["state"] == "pr_open")
        self.assertEqual(self.developer_runs(), 2)
        self.tick()
        parked = self.job()
        self.assertEqual((parked["state"], parked["rounds"]["pr"], parked["pushed_sha"], self.developer_runs()), ("waiting_on_you", 1, head, 2))
        conflict = "conflict with origin/master in app.py"
        self.assertIn(f"{conflict}, still at {head[:12]} after a developer round with `--conflict` that pushed no change", parked["waiting"]["reason"])
        self.assertEqual(run("git", "status", "--porcelain", cwd=self.repo), "")

    def test_merge_is_refused_while_the_head_that_was_ready_lacks_a_base_migration(self):
        head = self.reach_pr_open()["pushed_sha"]
        self.set_migrations()
        self.green_view(head, reviewDecision="APPROVED")
        self.tick()
        self.assertEqual(self.job()["state"], "done")
        self.other_clone_commits("db/versions/002_add_owner.py", "revision = '002'\n")
        with self.assertRaisesRegex(self.hub.HubError, "PR #100 is 1 migration commit behind master; the next poll takes the base migration in"):
            self.control(lambda state: self.hub.merge(state, self.hub.find_job(state, "ABC-400")))
        self.assertEqual(self.read_gh()["merges"], [])
        self.assertEqual(self.job()["state"], "done")

    def test_a_merge_state_github_has_not_computed_yet_keeps_the_pr_out_of_ready(self):
        head = self.reach_pr_open()["pushed_sha"]
        self.green_view(head, reviewDecision="APPROVED", mergeStateStatus="UNKNOWN")
        self.tick()
        job = self.job()
        self.assertEqual((job["state"], job["pr"]["waiting_on"]), ("pr_open", ["GitHub has not computed the merge state yet"]))
        self.assertNotIn("ABC-400: ready", self.events())
        self.green_view(head, reviewDecision="APPROVED", mergeStateStatus="CLEAN")
        self.tick()
        self.assertEqual(self.job()["state"], "done")

    def reach_done(self) -> str:
        head = self.reach_pr_open()["pushed_sha"]
        self.green_view(head, reviewDecision="APPROVED")
        self.tick()
        self.assertEqual(self.job()["state"], "done")
        return head

    def merge(self):
        self.control(lambda state: self.hub.merge(state, self.hub.find_job(state, "ABC-400")))

    def test_a_done_job_keeps_its_stage_while_github_has_not_computed_the_merge_state(self):
        head = self.reach_done()
        events = self.events()
        self.green_view(head, reviewDecision="APPROVED", mergeStateStatus="UNKNOWN")
        self.tick()
        job = self.job()
        held = ("done", head, ["GitHub has not computed the merge state yet"])
        self.assertEqual((job["state"], job["pr"]["ready_sha"], job["pr"]["waiting_on"]), held)
        self.assertEqual(self.events(), events)

    def test_a_done_job_that_github_reports_behind_goes_back_to_pr_open_before_the_rebase(self):
        head = self.reach_done()
        self.other_clone_commits("other.py", "1\n")
        self.green_view(head, reviewDecision="APPROVED", mergeStateStatus="BEHIND")
        self.tick()
        job = self.job()
        self.assertEqual((job["state"], job["pr"]["ready_sha"]), ("pr_open", ""))
        self.assertNotEqual(job["pushed_sha"], head)
        events = self.events()
        self.assertIn("! ABC-400: PR #100 is no longer ready to merge: GitHub reports the branch behind", events)
        self.assertLess(events.index("is no longer ready to merge"), events.index("rebased PR #100 onto origin/master"))
        with self.assertRaisesRegex(self.hub.HubError, "pr_open, not done"):
            self.merge()

    def test_requeue_after_an_unfinished_conflict_round_lets_the_hub_request_the_round_again(self):
        head = self.reach_pr_open()["pushed_sha"]
        self.other_clone_commits("app.py", "projects = ['conflict']\n")
        self.set_view("100", headRefOid=head, mergeStateStatus="DIRTY")
        stop = {"result": {"status": "failed", "summary": "stop here"}}
        self.script(developer=[stop])
        self.tick_until(lambda job: job["state"] == "waiting_on_you")
        self.script(developer=[{"result": {"status": "done"}}, stop], documenter=[{"result": {"status": "done"}}])
        self.requeue()
        self.tick_until(lambda job: job["state"] == "pr_open")
        self.assertEqual((self.job()["pushed_sha"], self.developer_runs()), (head, 3))
        self.tick()
        developer = [call for call in self.calls() if call["role"] == "developer"][-1]
        self.assertEqual((self.developer_runs(), developer["prompt"].endswith("--conflict\n")), (4, True))
        events = self.events()
        self.assertEqual(events.count("! ABC-400: PR #100: conflict with origin/master in app.py; developer round 1"), 2)
        self.assertNotIn("that pushed no change", events)

    def test_merge_is_refused_while_the_hub_cannot_use_the_repos_file(self):
        self.reach_done()
        repos = self.home / "repos.json"
        repos.write_text("{not json")
        refusal = re.escape(f"{repos} can't be used, so the hub can't check PR #100 for a base migration it lacks: JSONDecodeError")
        with self.assertRaisesRegex(self.hub.HubError, refusal):
            self.merge()
        self.assertEqual(self.read_gh()["merges"], [])
        self.assertEqual(self.job()["state"], "done")

    def test_the_repos_notice_and_a_rebase_notice_are_each_shown_once_while_both_hold(self):
        job = self.reach_pr_open()
        self.assertNotIn("repos_note", job["pr"])
        repos = self.home / "repos.json"
        repos.write_text("{not json")
        (Path(self.repo) / "README.md").write_text("my own edit\n")
        self.set_view("100", headRefOid=job["pushed_sha"], mergeStateStatus="BEHIND")
        self.tick(3)
        events = self.events()
        self.assertEqual(events.count(f"! ABC-400: {repos} can't be used, so PR #100 gets no migration check: JSONDecodeError"), 1)
        self.assertEqual(events.count("! ABC-400: cannot rebase PR #100 yet: uncommitted changes"), 1)
        self.assertEqual(self.job()["errors"], 0)

    def test_a_repos_file_the_hub_cannot_use_means_no_migration_check_and_one_notice_per_error(self):
        job = self.reach_pr_open()
        repos = self.home / "repos.json"
        repos.write_text("{not json")
        self.other_clone_commits("db/versions/002_add_owner.py", "revision = '002'\n")
        self.green_view(job["pushed_sha"])
        self.tick(2)
        polled = self.job()
        self.assertEqual((polled["state"], polled["errors"], polled["pushed_sha"]), ("ready", 0, job["pushed_sha"]))
        notice = f"! ABC-400: {repos} can't be used, so PR #100 gets no migration check: "
        self.assertEqual(self.events().count(f"{notice}JSONDecodeError"), 1)

        repos.write_text(json.dumps({"acme/widgets": "db/versions"}))
        self.tick(2)
        polled = self.job()
        self.assertEqual((polled["state"], polled["errors"], polled["pushed_sha"]), ("ready", 0, job["pushed_sha"]))
        self.assertEqual(self.events().count(notice), 2)
        self.assertIn(f'{notice}ValueError: the entry of acme/widgets must be an object like {{"migrations": "db/versions"}}', self.events())

    def test_the_repos_file_matches_the_slug_without_regard_to_case(self):
        job = self.reach_pr_open()
        self.set_migrations(slug="Acme/Widgets")
        self.other_clone_commits("db/versions/002_add_owner.py", "revision = '002'\n")
        self.set_view("100", headRefOid=job["pushed_sha"], statusCheckRollup=[self.running_check()])
        self.tick()
        self.assertEqual(self.job()["pr"]["waiting_on"][1], "1 migration commit behind master; the hub rebases once the rest is settled")

    def other_clone_commits(self, name: str, content: str):
        other = self.root / "other"
        shutil.rmtree(other, ignore_errors=True)
        run("git", "clone", "--quiet", str(self.origin), str(other))
        (other / name).parent.mkdir(parents=True, exist_ok=True)
        (other / name).write_text(content)
        run("git", "add", "--all", cwd=other)
        run("git", "commit", "--quiet", "-m", f"master changes {name}", cwd=other)
        run("git", "push", "--quiet", "origin", "master", cwd=other)

    def test_a_rebase_conflict_goes_to_the_developer(self):
        job = self.reach_pr_open()
        self.other_clone_commits("app.py", "projects = ['conflict']\n")
        self.set_view("100", headRefOid=job["pushed_sha"], mergeStateStatus="DIRTY")
        self.script(developer=[{"result": {"status": "failed", "summary": "stop here"}}])
        self.tick()
        developer = [call for call in self.calls() if call["role"] == "developer"][-1]
        self.assertTrue(developer["prompt"].endswith("--conflict\n"))
        self.assertEqual(run("git", "rev-parse", "HEAD", cwd=self.repo), job["pushed_sha"])
        self.assertEqual(run("git", "status", "--porcelain", cwd=self.repo), "")

    def test_a_conflict_round_that_rebases_the_branch_is_pushed_without_a_block(self):
        job = self.reach_pr_open()
        self.other_clone_commits("app.py", "projects = ['conflict']\n")
        self.set_view("100", headRefOid=job["pushed_sha"], mergeStateStatus="DIRTY")
        self.script(
            developer=[{"git": [["fetch", "--quiet", "origin", "master"], ["rebase", "--quiet", "-X", "theirs", "origin/master"]], "result": {"status": "done"}}],
            documenter=[{"result": {"status": "done"}}],
        )
        self.tick_until(lambda job: job["state"] == "pr_open" and job["rounds"]["pr"] == 1)
        head = self.remote_head(job["branch"])
        self.assertIsNone(self.job()["hold"])
        self.assertNotIn("diverged", self.events())
        self.assertEqual(head, run("git", "rev-parse", "HEAD", cwd=self.repo))
        self.assertEqual(run("git", "--git-dir", str(self.origin), "merge-base", "--is-ancestor", "master", head), "")

    def test_commits_pushed_by_others_are_taken_before_the_next_developer_run(self):
        job = self.reach_pr_open()
        other = self.root / "other"
        run("git", "clone", "--quiet", "--branch", job["branch"], str(self.origin), str(other))
        (other / "suggestion.py").write_text("1\n")
        run("git", "add", "--all", cwd=other)
        run("git", "commit", "--quiet", "-m", "apply suggestion", cwd=other)
        run("git", "push", "--quiet", "origin", job["branch"], cwd=other)
        suggestion = run("git", "rev-parse", "HEAD", cwd=other)
        settled = iso(datetime.now(timezone.utc) - timedelta(minutes=10))
        comment = {"id": 5, "user": {"login": "sebastian", "type": "User"}, "body": "please also log it", "html_url": "u5", "created_at": settled}
        self.update_gh(lambda state: state["api"].update({"repos/acme/widgets/issues/100/comments": [comment]}))
        self.set_view("100", headRefOid=suggestion)
        self.script(
            developer=[{"write": {"log.py": "1\n"}, "commit": "fix/ABC-400: log it\n\n- logs it", "result": {"status": "done"}}],
            documenter=[{"result": {"status": "done"}}],
        )
        self.tick_until(lambda job: job["state"] == "pr_open" and job["rounds"]["pr"] == 1)
        head = self.remote_head(job["branch"])
        self.assertEqual(run("git", "merge-base", "--is-ancestor", suggestion, head, cwd=self.repo), "")
        self.assertTrue((Path(self.repo) / "suggestion.py").exists())


class BlockTest(HubTest):
    def test_a_dirty_checkout_blocks_the_start_until_go(self):
        (Path(self.repo) / "README.md").write_text("my own edit\n")
        self.enqueue()
        self.tick()
        job = self.job()
        self.assertEqual((job["hold"]["on"], self.calls()), ("checkout", []))
        self.assertIn("uncommitted changes", job["hold"]["detail"])
        run("git", "checkout", "README.md", cwd=self.repo)
        self.script(developer=[{"result": {"status": "failed", "summary": "stop"}}])
        self.control(self.hub.go, "ABC-400")
        self.tick()
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(run("git", "branch", "--show-current", cwd=self.repo), job["branch"])

    def test_one_active_job_per_repo(self):
        self.script(developer=[{"result": {"status": "needs_decision", "questions": ["which?"]}}])
        self.enqueue()
        self.enqueue("fix/ABC-401: another change", self.make_plan("second.md"))
        self.tick(3)
        self.assertEqual(self.job("ABC-401")["state"], "queued")
        self.assertEqual(len(self.calls()), 1)
        status = self.control(self.hub.status_text)
        self.assertIn("ABC-401  queued", status)
        self.assertIn("question: which?", status)

    def test_status_names_the_job_that_holds_the_checkout_a_queued_job_or_a_pending_run_waits_for(self):
        self.reach_pr_open()
        self.script(developer=[{"result": {"status": "needs_decision", "questions": ["which?"]}}])
        self.enqueue("fix/ABC-401: another change", self.make_plan("second.md"))
        self.tick(2)
        self.enqueue("fix/ABC-402: a third change", self.make_plan("third.md"))
        settled = iso(datetime.now(timezone.utc) - timedelta(minutes=10))
        comment = {"id": 21, "user": {"login": "sebastian", "type": "User"}, "body": "please also log it", "html_url": "u21", "created_at": settled}
        self.update_gh(lambda state: state["api"].update({"repos/acme/widgets/issues/100/comments": [comment]}))
        self.tick()
        lines = self.control(self.hub.status_text).splitlines()
        wait = f"    waits for the checkout of {self.repo}, held by ABC-401"
        waiting = [lines[index - 1].split("  ")[:3] for index, line in enumerate(lines) if line == wait]
        self.assertEqual(waiting, [["ABC-400", "developing", "next: developer"], ["ABC-402", "queued", "rounds: review 0, PR 0"]])

    def test_status_names_the_job_whose_checkout_the_hubs_rebase_waits_for(self):
        job = self.reach_pr_open()
        self.script(developer=[{"result": {"status": "needs_decision", "questions": ["which?"]}}])
        self.enqueue("fix/ABC-401: another change", self.make_plan("second.md"))
        self.tick(2)
        self.set_view("100", headRefOid=job["pushed_sha"], mergeStateStatus="BEHIND")
        self.tick()
        wait = f"the hub's rebase waits for the checkout of {self.repo}, held by ABC-401"
        waiting = self.job()
        self.assertEqual((waiting["pr"]["waiting_on"][0], waiting["pushed_sha"]), (wait, job["pushed_sha"]))
        self.assertIn(f"    waiting on: {wait}; no checks reported yet; GitHub reports the branch behind; the hub rebases it", self.control(self.hub.status_text))

    def test_a_usage_limit_blocks_every_spoke_until_the_reset(self):
        envelope = {"type": "result", "subtype": "success", "is_error": True, "result": "You've hit your session limit · resets 7:50pm (Europe/Berlin)"}
        self.script(developer=[{"raw": json.dumps(envelope), "exit": 1}, {"result": {"status": "failed", "summary": "stop"}}])
        self.enqueue()
        self.tick(2)
        job, state = self.job(), self.hub.load_state()
        self.assertEqual(job["hold"]["on"], "usage_limit")
        self.assertGreater(state["limit_until"], self.hub.now())
        self.tick()
        self.assertEqual(len(self.calls()), 1)
        later = state["limit_until"] + 1
        self.hub.now = lambda: later
        self.tick()
        first, resumed = self.calls()
        self.assertTrue(resumed["resumed"])
        self.assertEqual(resumed["session"], first["session"])

    def test_a_network_block_is_retried_once_then_waits_for_go(self):
        blocked = {"result": {"status": "blocked", "blocked_on": "connection refused by pypi.org (uv sync)"}}
        self.script(developer=[blocked, blocked])
        self.enqueue()
        self.tick(2)
        self.assertEqual(self.job()["hold"]["on"], "network")
        start = self.hub.now()
        self.hub.now = lambda: start + self.hub.NETWORK_RETRY_SECONDS + 1
        self.tick(2)
        self.assertEqual(len(self.calls()), 2)
        self.hub.now = lambda: start + 10 * self.hub.NETWORK_RETRY_SECONDS
        self.tick(2)
        self.assertEqual(len(self.calls()), 2)
        self.assertIn("`go ABC-400` resumes it", self.events())

    def test_a_block_that_names_docker_while_docker_answers_is_not_a_docker_block(self):
        self.hub.docker_answers = lambda: True
        self.script(developer=[{"result": {"status": "blocked", "blocked_on": "the full suite still runs: `just test-docker-compose`"}}])
        self.enqueue()
        self.tick(2)
        self.assertEqual(self.job()["hold"]["on"], "other")
        self.tick(2)
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("`go ABC-400` resumes it", self.events())
        self.assertEqual(self.hub.block_kind({"blocked_on": "connection reset while docker pulled the image"}), "network")

    def test_a_docker_block_is_resumed_once_when_docker_answers_then_waits_for_go(self):
        docker = {"up": False}
        self.hub.docker_answers = lambda: docker["up"]
        blocked = {"result": {"status": "blocked", "blocked_on": "Cannot connect to the Docker daemon (docker compose up)"}}
        done = {"write": {"kept.py": "1\n"}, "commit": f"{TITLE}\n\n- done", "result": {"status": "done"}}
        self.script(developer=[blocked, blocked, done], reviewer=[{"result": {"status": "failed", "summary": "stop"}}])
        self.enqueue()
        self.control(lambda state: state["jobs"]["ABC-400"].pop("docker_retried"))
        self.tick(2)
        self.assertEqual(self.job()["hold"]["on"], "docker")
        self.assertIn("It resumes once when `docker info` answers.", self.events())
        self.tick()
        self.assertEqual(len(self.calls()), 1)

        docker["up"] = True
        self.tick()
        self.assertEqual(len(self.calls()), 2)
        docker["up"] = False
        self.tick()
        self.assertEqual(self.job()["hold"]["on"], "docker")
        self.assertIn("`go ABC-400` resumes it", self.events())
        docker["up"] = True
        self.tick(2)
        self.assertEqual(len(self.calls()), 2)

        self.control(self.hub.go, "ABC-400")
        self.tick(2)
        job = self.job()
        self.assertEqual([call["role"] for call in self.calls()], ["developer", "developer", "developer", "reviewer"])
        self.assertEqual((job["state"], job["docker_retried"]), ("reviewing", False))

    def test_requeue_gives_the_job_its_one_docker_resume_back(self):
        docker = {"up": False}
        self.hub.docker_answers = lambda: docker["up"]
        blocked = {"result": {"status": "blocked", "blocked_on": "Cannot connect to the Docker daemon (docker compose up)"}}
        self.script(developer=[blocked, blocked])
        self.enqueue()
        self.tick(2)
        docker["up"] = True
        self.tick()
        docker["up"] = False
        self.tick()
        job = self.job()
        self.assertEqual((job["hold"]["on"], job["docker_retried"], len(self.calls())), ("docker", True, 2))
        self.control(lambda state: self.hub.requeue(state, self.hub.find_job(state, "ABC-400")))
        job = self.job()
        self.assertEqual((job["state"], job["hold"], job["docker_retried"]), ("queued", None, False))

    def test_a_spoke_past_its_timeout_is_stopped_and_go_resumes_it(self):
        self.hub.ROLES["developer"] = self.hub.ROLES["developer"]._replace(timeout_minutes=0)
        self.script(developer=[{"sleep": 30, "result": {"status": "done"}}, {"result": {"status": "failed", "summary": "stop"}}])
        self.enqueue()
        self.tick(wait=False)
        self.wait_for_calls(1)
        self.tick(wait=False)
        job = self.job()
        self.assertEqual(job["state"], "waiting_on_you")
        self.assertIn("no result after 0 minutes", job["waiting"]["reason"])
        self.assertEqual([(entry["status"], entry["cost_usd"]) for entry in self.runs()], [("failed", None)])
        self.control(self.hub.go, "ABC-400")
        self.tick()
        first, resumed = self.calls()
        self.assertTrue(resumed["resumed"])
        self.assertEqual(resumed["session"], first["session"])

    def wait_for_transcript(self, text: str, count: int = 1):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if sum(path.read_text().count(text) for path in (self.fake / "projects").glob("*/*.jsonl")) >= count:
                return
            time.sleep(0.05)
        self.fail(f"no {count} x {text!r} in the transcripts")

    def test_a_spoke_that_does_not_exit_after_its_result_is_stopped_and_its_result_used(self):
        self.hub.EXIT_GRACE_SECONDS = 0
        self.script(developer=[{"hang": True, "result": {"status": "done", "summary": "built it"}}], reviewer=[{"result": {"status": "failed", "summary": "stop"}}])
        self.enqueue()
        self.tick(wait=False)
        pid = self.job()["spoke"]["pid"]
        self.wait_for_transcript("structured_output")
        self.tick()
        self.assertEqual(self.job()["state"], "reviewing")
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        events = self.events()
        self.assertIn("developer done after 0 min, cost unknown: built it", events)
        self.assertEqual([(entry["status"], entry["cost_usd"]) for entry in self.runs()], [("done", None)])
        self.assertIn("the developer returned its result but did not exit; the hub stopped it and took the result from its session transcript", events)

    def test_a_result_from_an_earlier_run_of_the_session_does_not_end_a_resumed_run(self):
        self.hub.EXIT_GRACE_SECONDS = 0
        question = {"status": "needs_decision", "questions": ["1. Keep the old endpoint? yes or no"]}
        self.script(developer=[{"hang": True, "result": question}, {"sleep": 30, "result": {"status": "done"}}])
        self.enqueue()
        self.tick(wait=False)
        self.wait_for_transcript("structured_output")
        self.tick(wait=False)
        self.control(lambda state: self.hub.decide(self.hub.find_job(state, "ABC-400"), "yes"))
        self.tick(wait=False)
        self.wait_for_calls(2)
        self.tick(wait=False)
        job = self.job()
        self.assertEqual((job["state"], job["spoke"]["role"], job["spoke"]["resumed"]), ("developing", "developer", True))

    def test_a_budget_stop_fails_the_spoke(self):
        self.script(developer=[{"subtype": "error_max_budget_usd", "result": {"status": "done"}}])
        self.enqueue()
        self.tick(2)
        self.assertIn("budget cap", self.job()["waiting"]["reason"])


class ControlTest(HubTest):
    def test_pause_holds_a_job_and_go_releases_it(self):
        self.enqueue()
        self.control(self.hub.pause, "ABC-400")
        self.tick()
        self.assertEqual(self.job()["state"], "queued")
        self.script(developer=[{"result": {"status": "failed", "summary": "stop"}}])
        self.control(self.hub.go, "ABC-400")
        self.tick()
        self.assertEqual(len(self.calls()), 1)

    def test_a_global_pause_stops_starts(self):
        self.enqueue()
        self.control(self.hub.pause, None)
        self.tick()
        self.assertEqual(self.job()["state"], "queued")
        self.control(self.hub.go, None)
        with self.assertRaisesRegex(self.hub.HubError, "not paused"):
            self.control(self.hub.go, None)

    def poll_then_tick_twice(self):
        self.control(lambda state: state.update(last_github_poll=0))
        self.tick(3)

    def test_three_failed_polls_in_a_row_give_the_hub_error_notice_though_ticks_without_a_poll_come_between(self):
        self.reach_pr_open()
        self.hub.GITHUB_POLL_SECONDS = 3600
        pull = self.read_gh()["prs"]["100"]
        self.update_gh(lambda state: state["prs"].clear())
        for failed_polls in (1, 2, 3):
            self.poll_then_tick_twice()
            self.assertEqual(self.job()["errors"], failed_polls)
        notice = "! ABC-400: hub error 3 times in a row, still trying: poll_pr: "
        self.assertEqual(self.events().count(notice), 1)

        self.update_gh(lambda state: state["prs"].update({"100": pull}))
        self.poll_then_tick_twice()
        self.assertEqual((self.job()["errors"], self.events().count(notice)), (0, 1))

    def test_stopping_the_hub_interrupts_a_running_spoke_and_requeue_starts_it_over(self):
        self.script(developer=[{"sleep": 30, "result": {"status": "done"}}])
        self.enqueue()
        self.tick(wait=False)
        with self.assertRaisesRegex(self.hub.HubError, "still running"):
            self.control(lambda state: self.hub.requeue(state, self.hub.find_job(state, "ABC-400")))
        process = self.hub.PROCESSES["ABC-400"]
        self.hub.shut_down("stopped by SIGHUP")
        self.assertIsNotNone(process.poll())
        job = self.job()
        self.assertEqual(job["state"], "waiting_on_you")
        self.assertTrue(job["waiting"]["next_run"]["resume"])
        self.assertIn("interrupted spokes: ABC-400", self.events())
        recorded = [(entry["seq"], entry["role"], entry["status"], entry["summary"], entry["cost_usd"]) for entry in self.runs()]
        self.assertEqual(recorded, [(1, "developer", "interrupted", "stopped by SIGHUP", None)])
        self.assertEqual(job["cost_usd"], 0)
        self.control(lambda state: self.hub.requeue(state, self.hub.find_job(state, "ABC-400")))
        job = self.job()
        self.assertEqual((job["state"], job["waiting"], job["rounds"]), ("queued", None, {"review": 0, "pr": 0}))

    def test_watch_prints_only_new_notices(self):
        self.hub.event("ABC-1", "an info line")
        self.hub.event("ABC-1", "needs you", notice=True)
        first, second = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(first):
            offset = self.hub.print_notices(0)
        self.hub.event("ABC-2", "another", notice=True)
        with contextlib.redirect_stdout(second):
            self.hub.print_notices(offset)
        self.assertEqual(first.getvalue().splitlines()[0][20:], "! ABC-1: needs you")
        self.assertEqual(len(first.getvalue().splitlines()), 1)
        self.assertEqual(second.getvalue().splitlines()[0][20:], "! ABC-2: another")
        self.assertEqual(self.hub.start_offset(), (self.home / "events.log").stat().st_size)

    def test_status_reports_the_hub_and_each_job_and_the_statusline_leaves_the_costs_out(self):
        self.assertEqual(self.hub.statusline_text(self.hub.load_state()), "")
        self.enqueue()
        status = self.control(self.hub.status_text)
        self.assertIn("hub: not running", status)
        self.assertIn(f"ABC-400  queued  rounds: review 0, PR 0  $0.00  {TITLE}", status)
        self.assertIn("1 open, 0 merged or closed", status)
        self.enqueue("fix: tidy the list", self.make_plan("second.md"))
        self.assertEqual(self.hub.statusline_text(self.hub.load_state()), "hub stopped · ABC-400 queued\ntidy-list queued")

    def test_lines_from_end_reads_lines_across_chunks(self):
        path = self.root / "transcript.jsonl"
        path.write_text("first line\nsecond\n\nthe fourth, longer line\n")
        self.hub.TRANSCRIPT_CHUNK_BYTES = 7
        self.assertEqual(list(self.hub.lines_from_end(path)), ["", "the fourth, longer line", "", "second", "first line"])

    def test_statusline_shows_the_running_spoke_last_message(self):
        self.script(developer=[{"sleep": 30, "result": {"status": "done"}}])
        self.enqueue()
        self.tick(wait=False)
        self.wait_for_calls(1)
        session = self.job()["spoke"]["session_id"]
        transcript = self.fake / "projects" / "-fake-project" / f"{session}.jsonl"
        with transcript.open("a") as lines:
            lines.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Step 2 of 5:\n test 2 is red"}]}}) + "\n")
            lines.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}}) + "\n")
        line = self.hub.statusline_text(self.hub.load_state())
        self.hub.shut_down("test")
        self.assertEqual(line, "hub stopped · ABC-400 developer 0 min: Step 2 of 5: test 2 is red")


def load_board():
    spec = importlib.util.spec_from_file_location("board_under_test", HUB_DIR / "board.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BoardTest(HubTest):
    def setUp(self):
        super().setUp()
        self.watch_home = self.root / "review-watch"
        self.watch_home.mkdir()
        self.watch_environment = mock.patch.dict(os.environ, {"HUB_REVIEW_WATCH_HOME": str(self.watch_home)})
        self.watch_environment.start()
        self.board = load_board()
        self.history = self.board.connect()

    def tearDown(self):
        self.history.close()
        self.watch_environment.stop()
        super().tearDown()

    def page(self, query: str = "", **selected) -> str:
        self.board.index_all(self.history)
        return self.board.page(self.history, self.board.View(query=query, **selected))

    def step(self, page: str, label: str) -> tuple:
        """The (state, time shown) of the lifecycle step with this label in the detail pane."""
        pattern = rf'<li class="step ([\w ]+)" data-stage="\w+">(?:<a[^>]*>|<span>)<span class="node"><span>.</span></span><span class="label">{label}</span><span class="time">([^<]*)</span>'
        return re.search(pattern, page).groups()

    def body(self, page: str) -> str:
        """The page without its stylesheet and script."""
        return page.split("<script>")[0].split("</style>")[1]

    def write_review(self, number: int, text: str):
        folder = self.board.REVIEW_SESSIONS
        folder.mkdir(parents=True, exist_ok=True)
        moment = iso(datetime.now(timezone.utc))
        command = f"<command-message>review</command-message>\n<command-name>/review</command-name>\n<command-args>xhigh https://github.com/acme/widgets/pull/{number} --approve --notify</command-args>"
        records = [
            {"type": "user", "timestamp": moment, "message": {"role": "user", "content": command}},
            {"type": "assistant", "timestamp": moment, "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}},
        ]
        (folder / f"review-{number}.jsonl").write_text("".join(json.dumps(record) + "\n" for record in records))

    def test_a_queued_job_shows_its_stages_history_and_plan_without_costs(self):
        self.enqueue()
        page = self.page()
        self.assertEqual((self.step(page, "Queued"), self.step(page, "Develop")), (("current idle", ""), ("todo", "")))
        self.assertIn('data-stage="queued"><a data-nav href="/?job=ABC-400&amp;tab=events&amp;stage=queued">', page)
        self.assertIn('data-stage="developer"><span><span class="node">', page)
        self.assertIn("Hub stopped", page)
        self.assertIn('<section class="group group-queued"><h3>Queued or waiting · 1</h3><a data-nav href="/?job=ABC-400" id="row-ABC-400" class="job selected current" aria-current="true">', page)
        self.assertIn('<b>1</b>All', page)
        self.assertIn('<h2>Jobs</h2><span class="small">1 open</span>', page)
        events = self.page(job="ABC-400", tab="events")
        self.assertRegex(
            events,
            r'<li class="notice" data-stage="queued"><span class="dot" title="notice"></span><time>\d\d:\d\d</time>'
            r'<span class="text">queued: fix/ABC-400: hide archived projects in the list',
        )
        self.assertRegex(page, r'<p class="meta">started \d\d:\d\d · branch <code>')
        self.assertNotIn("$", self.body(page))
        self.assertNotIn("location.reload", page)
        self.assertRegex(page, r'<span class="extra" id="updated">updated \d\d:\d\d:\d\d</span>')
        self.assertNotIn("<details", page)
        self.assertNotIn("<form class=\"handoff\"", page)
        self.assertIn('<a href="/plan/ABC-400" target="_blank">plan</a>', page)
        self.assertIn("<li>keep the endpoint</li>", self.page(job="ABC-400", tab="plan"))
        self.assertNotIn("status: approved", self.page(job="ABC-400", tab="plan"))
        plan = self.board.BoardHandler.render(self.board.urllib.parse.urlsplit("/plan/ABC-400"))
        self.assertIn("<li>keep the endpoint</li>", plan)
        self.assertNotIn("status: approved", plan)
        self.assertNotIn("<script>", plan)
        self.assertIsNone(self.board.BoardHandler.render(self.board.urllib.parse.urlsplit("/plan/ABC-999")))

    def test_a_question_shows_on_top_on_its_stage_and_in_the_tab_title(self):
        self.script(developer=[{"result": {"status": "needs_decision", "questions": ["1. Keep the old endpoint?"]}}])
        self.enqueue()
        self.assertIn("<title>Agent hub</title>", self.page())
        self.tick(2)
        page = self.page()
        self.assertIn("<title>(1) Agent hub</title>", page)
        self.assertEqual((self.step(page, "Queued"), self.step(page, "Develop")), (("done", ""), ("current attention", "0 min")))
        self.assertRegex(page, r'<span data-need="ABC-400:attention:\d+" data-href="/\?job=ABC-400" data-title="Needs you: ABC-400" data-body="1. Keep the old endpoint\?"></span>')
        self.assertRegex(self.page(job="ABC-400", tab="events"), r'<span class="text">the developer asks: 1. Keep the old endpoint\?')
        self.assertIn('<button type="button" id="notify">Notify me in the browser</button>', page)
        self.assertIn("new Notification(need.dataset.title", page)
        self.assertIn('<section class="group group-needs"><h3>Needs you · 1</h3>', page)
        self.assertIn('<b>1</b>Needs you', page)
        self.assertIn('<p class="lead attention"><span class="dot"></span><span>Decision required</span></p>', page)
        self.assertIn('<p class="question">1. Keep the old endpoint?</p>', page)
        self.assertIn('<code class="cmd" tabindex="0" title="Click to copy">decide ABC-400 &lt;answer&gt;</code>', page)

    def test_a_question_kept_as_an_object_by_an_older_hub_still_renders(self):
        self.script(developer=[{"result": {"status": "needs_decision", "questions": ["1. Keep it?"]}}])
        self.enqueue()
        self.tick(2)
        question = {"question": "Keep the endpoint?", "evidence": "app.py:1 calls it", "options": [{"label": "Keep", "effect": "no change"}], "recommended": "Keep"}
        self.control(lambda state: self.hub.find_job(state, "ABC-400")["hold"].update(questions=[question]))
        page = self.page()
        self.assertIn("question 1: Keep the endpoint?", self.hub.status_text(self.hub.load_state()))
        self.assertEqual(self.hub.load_state()["jobs"]["ABC-400"]["hold"]["asks"], [question])
        self.assertNotIn("could not render", page)
        self.assertIn(
            '<p class="question">1. Keep the endpoint?</p><p class="small">Evidence: app.py:1 calls it</p>'
            '<div class="option"><div><span class="tag">Recommended</span><strong>Keep</strong><span class="small">no change</span></div>'
            '<code class="cmd" tabindex="0" title="Click to copy">decide ABC-400 Keep</code></div>',
            page,
        )

    def test_several_questions_copy_one_numbered_answer_and_unsafe_text_stays_text(self):
        self.script(developer=[{"result": {"status": "needs_decision", "questions": ["1. Keep it?"]}}])
        self.enqueue()
        self.tick(2)
        first = {"question": "Keep <b>it</b>?", "options": [{"label": "Drop", "effect": "gone"}, {"label": '"><script>x</script>', "effect": "kept"}], "recommended": '"><script>x</script>'}
        second = {"question": "Rename it?", "options": [{"label": "Yes", "effect": "new name"}]}
        self.control(lambda state: self.hub.find_job(state, "ABC-400")["hold"].update(questions=[first, second]))
        page = self.body(self.page())
        self.assertIn('<p class="question">1. Keep &lt;b&gt;it&lt;/b&gt;?</p>', page)
        self.assertIn('<span class="tag">Recommended</span><strong>&quot;&gt;&lt;script&gt;x&lt;/script&gt;</strong>', page)
        self.assertLess(page.index("&lt;script&gt;x"), page.index("<strong>Drop</strong>"))
        self.assertNotIn("<script>x", page)
        self.assertEqual(page.count('title="Click to copy">decide ABC-400'), 1)
        self.assertIn("decide ABC-400 1: &lt;answer&gt;; 2: &lt;answer&gt;</code>", page)
        self.assertIn('<span class="why" title="2 questions">2 questions</span>', page)

    def test_a_block_that_clears_itself_does_not_ask_for_the_user(self):
        self.enqueue()
        hold = {"kind": "blocked", "on": "usage_limit", "detail": "the limit resets at 3pm", "since": time.time(), "resume_at": time.time() + 3600}
        self.control(lambda state: self.hub.find_job(state, "ABC-400").update(hold=dict(hold)))
        page = self.page()
        self.assertIn("<title>Agent hub</title>", page)
        self.assertIn('<b>0</b>Needs you', page)
        self.assertIn("<h3>Queued or waiting · 1</h3>", page)
        self.assertIn("<span>Blocked: usage limit</span>", page)
        self.assertIn("then it resumes.</p>", page)
        self.assertNotIn("go ABC-400", self.body(page))
        self.control(lambda state: self.hub.find_job(state, "ABC-400").update(hold=dict(hold, on="other")))
        page = self.page()
        self.assertIn("<title>(1) Agent hub</title>", page)
        self.assertIn("<h3>Needs you · 1</h3>", page)
        self.assertIn('Fix it, then type <code class="cmd" tabindex="0" title="Click to copy">go ABC-400</code>', page)
        self.control(lambda state: self.hub.find_job(state, "ABC-400").update(hold=dict(hold, on="docker")))
        page = self.page()
        self.assertIn("<title>Agent hub</title>", page)
        self.assertIn("<p>It resumes once when `docker info` answers.</p>", page)
        self.control(lambda state: self.hub.find_job(state, "ABC-400").update(docker_retried=True))
        self.assertIn("<title>(1) Agent hub</title>", self.page())

    def test_a_job_waiting_on_the_user_shows_the_commands_that_move_it(self):
        self.enqueue()
        self.control(lambda state: self.hub.wait_on_you(self.hub.find_job(state, "ABC-400"), "the developer failed: boom", ("developing", None)))
        page = self.page()
        self.assertIn('<p class="lead error"><span class="dot"></span><span>Intervention required</span></p><p>the developer failed: boom</p>', page)
        self.assertIn('go ABC-400</code> continues; <code class="cmd" tabindex="0" title="Click to copy">requeue ABC-400</code> starts over', page)
        self.assertRegex(page, r'data-need="ABC-400:error:\d+" data-href="/\?job=ABC-400" data-title="Intervention required: ABC-400"')
        self.assertEqual(self.step(page, "Queued"), ("current error", ""))

    def test_the_url_selects_the_job_the_tab_and_the_list(self):
        view = self.board.view_of("job=ABC-1&tab=nope&list=nope&stage=pr&view=nope&q=+a+b+")
        self.assertEqual(view, self.board.View(job="ABC-1", stage="pr", query="a b"))
        self.assertEqual(self.board.href(view, tab="runs", stage="", query=""), "/?job=ABC-1&amp;tab=runs")
        self.assertEqual(self.board.href(self.board.View()), "/")
        self.assertIn("No open jobs.", self.page())
        self.enqueue()
        page = self.page(job="ABC-999")
        self.assertIn('<p class="note">ABC-999 is not on the board: showing ABC-400 instead.</p>', page)
        self.assertIn('<div class="shell" data-pane="detail">', page)
        self.assertIn('<div class="shell" data-pane="list">', self.page())
        self.assertIn('<a data-nav href="/?job=ABC-400&amp;tab=runs" id="tab-runs" class="current" aria-current="true">Runs</a>', self.page(job="ABC-400", tab="runs"))
        self.assertIn("No spoke has run yet.", self.page(job="ABC-400", tab="runs"))
        self.assertIn("No job matches this filter.", self.page(show="working"))
        for name in ("health", "alerts", "stats", "list", "detail", "needs"):
            self.assertEqual(page.count(f'data-region="{name}"'), 1, name)

    def test_a_pr_waiting_on_others_is_listed_under_open_and_not_under_active(self):
        self.reach_pr_open()
        opened, active = self.page(show="open"), self.page(show="active")
        self.assertIn('id="row-ABC-400"', opened)
        self.assertNotIn('id="row-ABC-400"', active)
        tabs = re.search(r'<div class="filters">(.*?)</div>', opened)[1]
        self.assertEqual(re.findall(r">([^<>]+)</a>", tabs), ["All", "Active", "Open", "History"])
        self.assertIn('class="current" aria-current="true">Open</a>', tabs)
        self.assertIn('<b>1</b>Open', opened)
        self.assertNotIn("On GitHub", opened)

    def test_a_pr_that_needs_me_counts_under_needs_you_and_not_under_open(self):
        self.reach_pr_open()
        self.control(lambda state: state["jobs"]["ABC-400"].update(state="done"))
        self.assertNotIn('id="row-ABC-400"', self.page(show="open"))
        self.assertIn('<b>0</b>Open', self.page())

    def test_history_finds_jobs_runs_and_reviews(self):
        self.reach_pr_open()
        self.write_review(7, "Posted one COMMENT review with 2 findings.")
        self.assertIn('<span>Review-watch</span><span class="idle">off</span>', self.page())
        page = self.page(panel="reviews")
        self.assertIn('<a href="https://github.com/acme/widgets/pull/7">acme/widgets#7</a>', page)
        self.assertIn("Review-watch not running: type /review-watch in the control session", page)
        kinds = {row["kind"] for row in self.board.search(self.history, "ABC-400")}
        self.assertTrue({"job", "run", "event"} <= kinds, kinds)
        reviews = self.board.search(self.history, "findings")
        self.assertEqual([(row["kind"], row["url"]) for row in reviews], [("review", "https://github.com/acme/widgets/pull/7")])
        self.assertIn("<mark>findings</mark>", self.page("findings"))
        results = self.page("ABC-400")
        self.assertEqual(results.count('<div class="group-match">'), 1)
        self.assertIn("<strong>ABC-400 fix/ABC-400: hide archived projects in the list</strong>", results)
        self.assertIn("Search · 1 job, 0 reviews match", results)

    def test_a_pr_card_says_what_github_waits_on_then_asks_for_the_merge_and_leaves_once_merged(self):
        job = self.reach_pr_open()
        self.set_view("100", headRefOid=job["pushed_sha"], statusCheckRollup=[{"__typename": "CheckRun", "name": "smoke", "status": "IN_PROGRESS"}])
        self.tick()
        page = self.page()
        self.assertIn('<p>The PR is open on GitHub.</p><p>Waiting on:</p><ul class="waits"><li>1 check running (smoke)</li><li>no approval yet</li></ul>', page)
        self.assertEqual(self.step(page, "PR"), ("current github", ""))
        self.assertIn('<span class="why" title="1 check running (smoke) +1">1 check running (smoke) +1</span>', page)
        self.assertIn("<h3>WIP · 1</h3>", page)
        self.assertIn('<span class="state github">Open</span>', page)

        green = {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}
        self.set_view("100", headRefOid=job["pushed_sha"], statusCheckRollup=[green])
        self.tick_until(lambda job: job["state"] == "ready")
        page = self.page()
        self.assertIn("<span>Awaiting approval</span></p><p>Green build, no open review thread, no conflict, no base migration missing. It waits for an approval; it cannot merge before that.</p>", page)
        self.assertEqual((self.step(page, "Ready"), self.step(page, "Done")), (("current approval", ""), ("todo", "")))
        self.assertIn("<title>Agent hub</title>", page)
        self.assertNotIn("merge ABC-400", self.body(page))

        self.set_view("100", headRefOid=job["pushed_sha"], reviewDecision="APPROVED", statusCheckRollup=[green])
        self.tick()
        page = self.page()
        self.assertIn("<span>Ready to merge</span>", page)
        self.assertIn('<code class="cmd" tabindex="0" title="Click to copy">merge ABC-400</code>', page)
        self.assertEqual(self.step(page, "Done"), ("done", ""))
        self.assertIn('<b>0</b>Needs you', page)
        self.assertIn("<title>(1) Agent hub</title>", page)
        self.set_view("100", state="MERGED")
        self.tick()
        self.assertEqual(self.job()["state"], "merged")
        page = self.page()
        self.assertIn('<section class="group group-history"><h3>Merged or closed · 1</h3><a data-nav href="/?job=ABC-400" id="row-ABC-400"', page)
        self.assertIn('<b>1</b>All', page)
        self.assertIn('<b>0</b>Open', page)
        self.assertIn("<span>Merged or closed</span></p><p>PR merged on GitHub</p>", page)
        history = self.page(show="history")
        self.assertIn('<section class="group group-history"><h3>Merged or closed · 1</h3><a data-nav href="/?job=ABC-400&amp;list=history" id="row-ABC-400"', history)
        self.assertEqual(self.step(history, "Done"), ("done", ""))

    def test_a_render_error_still_serves_a_page_that_reloads(self):
        with mock.patch.object(self.board, "page", side_effect=KeyError("waiting")):
            status, text = self.board.BoardHandler.respond(self.board.urllib.parse.urlsplit("/"))
        self.assertEqual(status, 500)
        self.assertIn("The board could not render", text)
        self.assertIn("KeyError", text)
        self.assertIn("setInterval(refresh, 5000)", text)
        self.assertEqual(self.board.BoardHandler.respond(self.board.urllib.parse.urlsplit("/nope")), (404, None))

    def test_the_board_takes_no_posts(self):
        server = self.board.http.server.ThreadingHTTPServer(("127.0.0.1", 0), self.board.BoardHandler)
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            connection.request("POST", "/handoff", "what=ABC-552", {"Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual(connection.getresponse().status, 501)
        finally:
            connection.close()
            thread.join()
            server.server_close()

    def test_the_card_shows_how_long_each_role_worked_and_links_the_kept_review_report(self):
        report = self.root / "scratch-report.md"
        report.write_text("# Review\n\n- **Must fix:** guard empty entries\n")
        steps = self.happy_steps()
        steps["reviewer"][0]["result"]["report"] = str(report)
        self.script(**steps)
        self.enqueue()
        self.tick_until(lambda job: job["state"] == "pr_open")
        report.unlink()
        kept = self.home / "runs" / "ABC-400" / "02-review.md"
        self.assertTrue(kept.is_file())
        self.assertIn(f"ABC-400: review report: {kept}", self.events())
        page = self.page()
        self.assertEqual((self.step(page, "Develop"), self.step(page, "PR")), (("done", "0 min"), ("current github", "")))
        self.assertIn(
            '<div class="summary"><b>Why</b><span>Archived projects cluttered the list.</span><b>Fix</b><span>The list leaves them out.</span></div>'
            '<details id="diagram-ABC-400"><summary>Implementation diagram</summary>'
            '<div class="diagram" data-source="flowchart LR\n  A[&quot;GET /projects&quot;] --&gt; B[&quot;skip archived&quot;]"></div></details>',
            page,
        )
        self.assertIn("mermaid.render(", page)
        event = r'<li class="(notice|event)" data-stage="(\w+)"><span class="dot" title="\w+"></span><time>[^<]*</time><span class="text">([^<]{0,13})'
        recent = re.findall(event, page)
        self.assertEqual(len(recent), 5)
        self.assertEqual(recent[0], ("notice", "pr", "opened PR #10"))
        stages = re.findall(event, self.page(job="ABC-400", tab="events"))
        self.assertGreater(len(stages), 5)
        self.assertEqual([stage for _, stage, _ in stages[:4]], ["queued", "queued", "queued", "developer"])
        self.assertEqual(stages[-2:], [("event", "documenter", "documenter do"), ("notice", "pr", "opened PR #10")])
        reviewer = re.findall(event, self.page(job="ABC-400", tab="events", stage="reviewer"))
        self.assertEqual({stage for _, stage, _ in reviewer}, {"reviewer"})
        self.assertLess(len(reviewer), len(stages))
        runs = self.page(job="ABC-400", tab="runs")
        self.assertIn("Time worked: Develop 0 min · Review 0 min · Document 0 min", runs)
        self.assertEqual(re.findall(r'<td class="mono">(\d+)</td><td>(\w+)</td>', runs), [("1", "developer"), ("2", "reviewer"), ("3", "documenter")])
        self.assertRegex(runs, r'done<br><span class="small">[^<]*</span></td><td><a href="/entry/\d+" target="_blank">result</a>')
        self.assertNotIn("$", self.body(runs))
        review = self.page(job="ABC-400", tab="review")
        self.assertIn("<li><strong>Must fix:</strong> guard empty entries</li>", review)
        self.assertIn(f'<p class="small">{kept}</p>', review)
        self.assertIn('<a href="/report/ABC-400" target="_blank">review report</a>', page)
        shown = self.board.BoardHandler.render(self.board.urllib.parse.urlsplit("/report/ABC-400"))
        self.assertIn("<li><strong>Must fix:</strong> guard empty entries</li>", shown)
        self.assertIsNone(self.board.BoardHandler.render(self.board.urllib.parse.urlsplit("/report/ABC-999")))

    def test_the_runs_tab_lists_an_interrupted_run_whose_cost_is_unknown(self):
        self.script(developer=[{"sleep": 30, "result": {"status": "done"}}])
        self.enqueue()
        self.tick(wait=False)
        self.hub.shut_down("stopped by SIGTERM")
        runs = self.page(job="ABC-400", tab="runs")
        self.assertRegex(runs, r'<td class="mono">1</td><td>developer</td><td>—</td>.*?<td>interrupted<br><span class="small">stopped by SIGTERM</span></td>')
        self.assertIn("Time worked: Develop 0 min", runs)
        self.assertEqual([row["title"] for row in self.board.search(self.history, "SIGTERM") if row["kind"] == "run"], ["ABC-400 developer: interrupted"])

    def test_a_job_developing_again_after_its_pr_stays_on_the_pr_step_and_shows_the_round(self):
        self.reach_pr_open()
        settled = iso(datetime.now(timezone.utc) - timedelta(minutes=10))
        comment = {"id": 9, "user": {"login": "sebastian", "type": "User"}, "body": "one more", "html_url": "u9", "created_at": settled}
        self.update_gh(lambda state: state["api"].update({"repos/acme/widgets/issues/100/comments": [comment]}))
        self.script(developer=[{"result": {"status": "needs_decision", "questions": ["1. Which one?"]}}])
        self.tick(2)
        self.assertEqual(self.job()["state"], "developing")
        page = self.page()
        self.assertEqual((self.step(page, "Review"), self.step(page, "PR")), (("done", "0 min"), ("current attention", "")))
        self.assertIn(
            '<div class="round"><p><strong>Fixing PR feedback, round 1</strong> · 1 new review comment(s)</p><div class="roundsteps">'
            '<span class="current">Develop</span><span class="todo">Document</span><span class="todo">Push</span></div></div>',
            page,
        )
        self.assertIn("· 1 PR fix round · branch", page)

    def test_a_job_the_reviewer_sent_back_stays_on_the_review_step(self):
        fix = {"claim": "empty list crashes", "location": "app.py:1", "evidence": "failed", "fix": "guard it"}
        self.script(
            developer=[{"write": {"a.py": "1\n"}, "commit": f"{TITLE}\n\n- a", "result": {"status": "done"}}, {"result": {"status": "needs_decision", "questions": ["1. How?"]}}],
            reviewer=[{"result": {"status": "needs_fix", "fix_requests": [fix]}}],
        )
        self.enqueue()
        self.tick_until(lambda job: job["hold"] is not None)
        page = self.page()
        self.assertEqual((self.step(page, "Review"), self.step(page, "Document")), (("current attention", "0 min"), ("todo", "")))
        self.assertLess(page.index('data-stage="reviewer"'), page.index('data-stage="documenter"'))
        self.assertIn("<strong>Fixing review findings, round 1</strong> · the reviewer asked for fixes", page)
        self.assertIn('<div class="roundsteps"><span class="current">Develop</span><span class="todo">Review again</span></div>', page)

    def test_a_job_the_reviewer_passed_after_a_fix_round_stands_on_the_document_step(self):
        fix = {"claim": "empty list crashes", "location": "app.py:1", "evidence": "failed", "fix": "guard it"}
        self.script(
            developer=[{"write": {f"f{n}.py": "1\n"}, "commit": f"{TITLE}\n\n- change {n}", "result": {"status": "done"}} for n in range(2)],
            reviewer=[{"result": {"status": "needs_fix", "fix_requests": [fix]}}, {"result": {"status": "done"}}],
            documenter=[{"result": {"status": "needs_decision", "questions": ["1. Supersede ADR-0005?"]}}],
        )
        self.enqueue()
        self.tick_until(lambda job: job["hold"] is not None)
        page = self.page()
        self.assertEqual((self.step(page, "Review"), self.step(page, "Document")), (("done", "0 min"), ("current attention", "0 min")))
        self.assertNotIn('<div class="round">', page)

    def test_a_search_match_opens_its_whole_text(self):
        self.reach_pr_open()
        self.board.index_all(self.history)
        run_entry = next(row for row in self.board.search(self.history, "reviewer") if row["kind"] == "run")
        self.assertIn(f'<a class="match" href="/entry/{run_entry["id"]}"', self.page("reviewer"))
        self.assertIn('<a data-nav href="/?job=ABC-400">open</a>', self.page("reviewer"))
        entry = self.board.BoardHandler.render(self.board.urllib.parse.urlsplit(f"/entry/{run_entry['id']}"))
        self.assertIn("<h1>ABC-400 reviewer: done</h1>", entry)
        self.assertIn('<pre class="entry">reviewer step</pre>', entry)
        self.assertNotIn("<script>", entry)
        for missing in ("/entry/999999", "/entry/abc"):
            self.assertIsNone(self.board.BoardHandler.render(self.board.urllib.parse.urlsplit(missing)))

    def test_chips_say_when_the_hub_or_the_board_runs_older_code(self):
        self.assertNotIn("runs older code", self.page())
        self.board.STARTED = 0
        self.assertIn("the board runs older code: run /hub board", self.page())
        self.board.STARTED = time.time()
        self.hub.PID_PATH.write_text("1")
        os.utime(self.hub.PID_PATH, (1, 1))
        with mock.patch.object(self.board.hub, "running_pid", return_value=1):
            page = self.page()
        self.assertIn("the hub runs an older hub.py: stop it, then run /hub", page)
        self.assertNotIn("the board runs older code", page)

    def test_each_pass_indexes_only_what_changed(self):
        self.enqueue()
        self.board.index_all(self.history)
        count = self.history.execute("SELECT count(*) FROM entries").fetchone()[0]
        self.board.index_all(self.history)
        self.assertEqual(self.history.execute("SELECT count(*) FROM entries").fetchone()[0], count)
        self.hub.event("ABC-400", "one more thing")
        self.board.index_all(self.history)
        self.assertEqual(self.history.execute("SELECT count(*) FROM entries").fetchone()[0], count + 1)
        self.assertEqual(len(self.board.search(self.history, "one more thing")), 1)

    def test_markdown_renders_what_plans_use(self):
        text = (
            "# Title\n\nSome **bold**, *slanted* and `a <b>` code. <script>\n\n"
            "- **Without `id`:**\n  - one\n  - two\n- three\n\n1. first\n   1. nested\n2. second\n\n"
            "```py\nx = 1 < 2\n```\n\n| a | b |\n|---|---|\n| 1 | *x* |\n"
        )
        self.assertEqual(
            self.board.markdown_html(text),
            "<h1>Title</h1>"
            "<p>Some <strong>bold</strong>, <em>slanted</em> and <code>a &lt;b&gt;</code> code. &lt;script&gt;</p>"
            "<ul><li><strong>Without <code>id</code>:</strong><ul><li>one</li><li>two</li></ul></li><li>three</li></ul>"
            "<ol><li>first<ol><li>nested</li></ol></li><li>second</li></ol>"
            "<pre><code>x = 1 &lt; 2</code></pre>"
            "<table><thead><tr><th>a</th><th>b</th></tr></thead><tbody><tr><td>1</td><td><em>x</em></td></tr></tbody></table>",
        )


if __name__ == "__main__":
    unittest.main()
