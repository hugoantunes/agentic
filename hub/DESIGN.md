# Agent hub: design

Status: designed 2026-12-10 and 2026-12-11. Built 2026-12-11; see "Hub as built". The first trial is next.

A hub-and-spoke orchestrator for Claude Code agents on one laptop and one Claude account. The hub is a Python script with no model. Spokes are headless `claude -p` runs. Spokes never talk to each other: each spoke returns a result to the hub, and the hub decides the next step.

Terms used in this document:
- **job:** one piece of work, from `/handoff` to merge.
- **spoke:** one headless `claude -p` run for one step of a job.
- **control session:** the one interactive Claude Code session per day that hosts the hub.
- **planner session:** one interactive session per job, closed after `/handoff`.

## Layout

```mermaid
flowchart TB
    you(["You"])

    subgraph PS["Planner sessions (one per job)"]
        planner["Planner<br/>Opus xhigh<br/>/ticket-brief, plan mode"]
    end

    subgraph CS["Control session (one per day)"]
        ctl["Console<br/>events · status · decide · go · merge · pause · requeue"]
        hub["Hub<br/>Python script, no model<br/>state.json · events.log · heartbeat"]
        rw["review-watch<br/>poll.py, unchanged, not part of the hub"]
    end

    subgraph SP["Spokes (claude -p, one run per step)"]
        dev["Developer<br/>Opus xhigh; Sonnet xhigh in a PR round<br/>/tdd-ticket from-plan"]
        rev["Reviewer<br/>Opus xhigh<br/>/local-review --branch, headless"]
        doc["Documenter<br/>Sonnet high + Opus advisor"]
    end

    gh["GitHub<br/>PR · CI · merge"]
    slack["Slack DMs"]

    you -- "plan, /handoff [KEY]" --> planner
    planner -- "plan file + queued job" --> hub
    you <-->|"commands and events"| ctl
    ctl -- "starts, sends commands" --> hub
    hub -- "events.log" --> ctl
    hub <-->|"run, then result"| dev
    hub <-->|"run, then result"| rev
    hub <-->|"run, then result"| doc
    hub -- "push · open PR · rerun CI · rebase · merge" --> gh
    gh -- "polled every 1–2 min" --> hub
    ctl -- "/review-watch" --> rw
    rw -- "claude -p /review per PR" --> gh
    rw --> slack
```

## The user's day

1. Open the control session. Start the hub. Type `/review-watch`.
2. For each job, open a planner session. It always runs the same four steps (decided 2026-12-17): `/ticket-brief <KEY>`, `/scope [KEY]`, `/handoff [KEY]`, close. A job with no ticket has no brief and starts at `/scope`. `/scope` (added 2026-12-17) writes the plan in plan mode, runs the plan check and records it. If plan mode asks "Ready to code?", press Esc. Every "Yes" starts coding, and typed feedback such as "yes" reads as approval too.
3. Run `/handoff [KEY]` in the planner or in the control session, then close the planner. `/handoff` is the approval: it writes `status: approved` into the plan header.
4. In the control session: answer `decide` and `go`, answer a review comment the hub left open, and type `merge <id>`.

## Parts

| Part | Runs as | Model | Input → output |
|---|---|---|---|
| Planner | interactive session; reads code at `origin/master` | Opus, xhigh | ticket or the user's description → plan file with `## Tests`, `## Decisions`, `## Out of scope` |
| Hub | Python script, started in the background of the control session | none | queue and GitHub state → spoke runs, `state.json`, `events.log`, `heartbeat` |
| Developer | `/tdd-ticket` in from-plan mode | Opus xhigh; Sonnet xhigh in a PR round (see Developer model) | plan, plus findings, CI log, comments, a conflict or a base migration → commits that implement `## Tests` as written |
| Reviewer | `/local-review --branch` in headless mode | Opus, xhigh | plan and diff → fixes applied, checks and tests run, each planned test confirmed |
| Documenter | `claude -p` with its own prompt | Sonnet high + Opus advisor | plan and diff → ADR or docs commit, or no change; the PR's TL;DR |

Each spoke runs with `--permission-mode auto --permission-prompts none --output-format json --json-schema <schema> --max-budget-usd <cap> --effort <level> --model <model>`. The hub gives a spoke the advisor with `--settings '{"advisorModel":"opus"}'`. Only the documenter gets it (changed 2026-12-17: see Developer model). The hub enforces a timeout per spoke.

Advisor in `-p`, tested 2026-12-11: `claude -p --model sonnet --settings '{"advisorModel":"opus"}'` consulted the advisor. The JSON result shows it in `usage.iterations` (`"type": "advisor_message"`, `"model": "claude-opus-5-5"`) and in `modelUsage["claude-opus-5-5"]`. The one call cost $0.20 of the run's $0.32. The advisor read 43k input tokens with no cache read, which is the whole session context. Each advisor call bills the session's full context at Opus rates; whether later calls in one session read from cache is not yet measured. The hub must log `modelUsage` per spoke so the trial can count advisor calls and their cost.

## Spoke contract

- **In:** job id, plan path, repo path, and the trigger (first run, findings, CI log, review comments with the services' check findings, a conflict or a base migration).
- **Out:** JSON that matches the schema: `{status, summary, session_id, …}`.
- **Headless rule:** a spoke must never call AskUserQuestion. A spoke returns every question as `needs_decision`.

Spoke invocations (built 2026-12-11). The hub runs each one with the spoke's repo as the working directory:

| Spoke | Prompt | Schema |
|---|---|---|
| Developer, first run | `/tdd-ticket --plan <plan>` | `~/.claude/hub/schemas/developer.json` |
| Developer, after a reviewer or documenter `needs_fix` | `/tdd-ticket --plan <plan> --findings <file>` | same |
| Developer, PR stage | `/tdd-ticket --plan <plan>` with `--ci-log <file>`, `--comments <file>`, `--conflict` or `--migrations` | same |
| Reviewer, first run | `/local-review --branch --headless --plan <plan>` | `~/.claude/hub/schemas/reviewer.json` |
| Reviewer, later runs | `/local-review auto --since <reviewed sha> --headless --plan <plan>` | same |
| Documenter | `prompts/documenter.md`, with the job's values filled in | `~/.claude/hub/schemas/documenter.json` |

- The schema files hold the `--json-schema` value. The envelope's `structured_output` holds the result. `session_id` comes from the envelope, not from the model.
- The developer returns `done | needs_decision | blocked | failed`. The reviewer adds `needs_fix`, with `fix_requests` for the developer's `--findings` file.
- The documenter can return `needs_fix` too, with `fix_requests` in the reviewer's shape, only after a decision that changes the code (changed 2026-12-17).
- A spoke commits only when it ends with `done` or `needs_fix`. On `needs_decision` or `blocked` it leaves its work uncommitted, because the hub resumes the same session on the same tree.
- The reviewer commits its own fixes in headless mode. It never pushes.
- The reviewer settles everything else first and returns `needs_decision` before it runs gates and tests, so the full suite runs once, after the answers.
- The developer writes a reply in `replies` to each review comment it fixed or answered; it never posts them. When it is unsure, the comment is a question instead.
- The planned-test check lives in `~/.claude/skills/local-review/plan-tests.md`, not in the shared `~/.claude/review-rules.md`, so hub work never changes `/review` or review-watch. It runs whenever local-review gets `--plan`, headless or not.

| Status | Meaning | Hub action |
|---|---|---|
| `done` | the step is finished | run the next step |
| `needs_fix` | the reviewer, or the documenter after a decision, found work for the developer | run the developer with `--findings`, then the steps that follow a developer run |
| `needs_decision` | a question only the user can answer | show the question; after `decide <id> <answer>`, write the answer under `## Decisions` in the plan and resume the same spoke with `claude -p --resume <session_id>` |
| `blocked` | a condition outside the work stops the spoke | resume the same spoke when the hub can confirm the condition cleared (usage-limit reset, one Docker resume, one network retry); otherwise wait for `go <id>` |
| `failed` | crash, no valid result, budget cap or timeout | `waiting_on_you` |

## Lifecycle

```mermaid
stateDiagram-v2
    [*] --> queued: /handoff
    queued --> developing
    developing --> reviewing: done, before the PR opens
    reviewing --> developing: needs_fix
    reviewing --> documenting: done
    developing --> documenting: done, in a PR round
    documenting --> developing: needs_fix
    documenting --> pr_open: done or skipped, hub pushes
    pr_open --> developing: CI failure, review comment, check finding, conflict or base migration
    pr_open --> ready: build green, review threads resolved, no check annotation open, no conflict, no base migration missing
    ready --> done: approved and mergeable
    ready --> pr_open: a gap returns or new comments wait
    done --> pr_open: a gap returns or new comments wait
    done --> merged: user types merge id
    merged --> [*]

    developing --> developing: needs_decision or blocked, resumed
    documenting --> documenting: needs_decision or blocked, resumed
    reviewing --> reviewing: needs_decision or blocked, resumed

    developing --> waiting_on_you: failed
    documenting --> waiting_on_you: failed
    reviewing --> waiting_on_you: failed
    waiting_on_you --> queued: requeue id
```

Stage meanings on GitHub (changed 2026-12-11, 2026-12-17 and 2026-12-18):
- `ready`: the hub's part is finished. The build is green, and no review thread a reviewer started (a service or a person other than me) is open. No check annotation is open, except one the user allowed (see Services, added 2026-12-18). The PR has no conflict, and its head lacks no base migration (see Rebase, changed 2026-12-17).
- `done`: `ready`, approved and in a merge state that `merge` accepts. The PR is ready to merge; `merge <id>` works only here.
- `merged`: the PR was merged or closed. The job leaves the open list.
- A job leaves `ready` or `done` for `pr_open` when a gap returns, when GitHub reports `BEHIND` or `DIRTY`, or while new comments wait (see Quiet window, changed 2026-12-17).

The documenting stage also holds the push. In a PR round whose commits carry no `- ` bullet, the documenter is skipped and the job passes through `documenting` to the push.

A spoke that returns `needs_decision` or `blocked` keeps its state. The hub resumes the same spoke after `decide`, `go` or an automatic clear.

## Repo and branch

- The hub runs `git switch -c <branch> origin/master` in the normal checkout (for example `~/projects/my-api`). The job uses that folder's `.env`, `.venv` and Docker stack.
- One active job per repo. Jobs in different repos can run at the same time.
- If the checkout has uncommitted changes, the job is `blocked: uncommitted changes` until `go <id>`.
- No git worktrees. Use a worktree only when two branches of the same repo must run locally at the same time.
- Investigations read other branches at git refs (`git show <ref>:<path>`) or run read-only in kube. Never write data in production unless the user asks.

## PR stage

| Hub detects | First action, no model | Then |
|---|---|---|
| CI failed | `gh run rerun --failed` once | still failing → developer with the failing log |
| the same CI run failed at a head the developer round left unchanged | `gh run rerun --failed` once more | still failing → `waiting_on_you` |
| GitHub reports the branch `BEHIND` or `DIRTY` | job back to `pr_open` if it was `ready` or `done`; `git rebase origin/master`, then `git push --force-with-lease` | conflict → developer with `--conflict` |
| the same, the head lacks a base migration and the branch adds a migration | none | developer with `--migrations` |
| the same conflict or base migration at a head the developer round left unchanged | none | `waiting_on_you` |
| new review comment, younger than 5 minutes | job back to `pr_open` if it was `ready` or `done` | wait for 5 quiet minutes |
| new review comment, after 5 quiet minutes | none | developer; it replies to what it fixed or answered, and asks when unsure |
| developer answered a review comment | after the push, post the reply: on a thread, then resolve it; else as a PR comment that links to it | a thread with no reply stays open, with a notice |
| a service's failed check or check annotation the developer has not had | handled as a new review comment, in the same file and quiet window | developer; it fixes each one, or asks to leave an annotation as is |
| a check annotation the developer had, still reported at a later head | one notice; job stays `pr_open` | fix it on the branch, or resolve it in the service |
| build green, no open review thread or check annotation, and a base migration the head lacks | if the branch adds no migration, rebase and push | wait for the build again; conflict → developer with `--conflict` |
| the same, and the branch adds a migration too | none | developer with `--migrations` |
| build green, no open review thread or check annotation, merge state computed, no conflict and no base migration missing | event `ready: PR #n at <sha>`; job `ready` | wait for an approval and a merge state that `merge` accepts |
| `ready`, approved, merge state `CLEAN`, `HAS_HOOKS` or `UNSTABLE` | event `ready to merge: PR #n at <sha>`; job `done` | wait for the user |
| user types `merge <id>` and the head lacks a base migration | refuse the merge | the next poll takes the base migration in |
| user types `merge <id>` and the PR is no longer ready and approved at that head, or git or GitHub can't be read | refuse the merge; the message names the reason | the next poll acts on the change |
| user types `merge <id>` | `gh pr merge <n> --squash --subject <title> --body-file <bullets> --match-head-commit <sha>` | delete the branch; job `merged` |

Never use `gh pr merge --admin` or `--auto`. A merge runs only on the user's typed `merge <id>`.

## Naming and PR text

| | With a ticket | Without a ticket |
|---|---|---|
| Job id | `ABC-400` | short name from the title, e.g. `bump-filelock`; add `-2` if taken |
| Branch | `fix/ABC-400-<slug>` | `fix/<slug>` |
| Commit, PR and squash title | `fix/ABC-400: <subject>` | `fix: <subject>` |
| PR and squash body | the `- ` bullet lines of the branch's commit bodies | same |

Ticket keys come from several tracker projects. About half of the recent PRs have no ticket key.

Plan header written by `/handoff`:

```yaml
id: ABC-400
ticket: ABC-400          # optional, null when there is no ticket
title: "fix/ABC-400: hide archived projects in the project list"
repo: my-api
base: master
status: approved
```

`/handoff` proposes the type and subject from the plan; the user confirms. Plan mode saves the plan to `~/.claude/plans/<name>.md`; `/handoff` adds the header to that file and adds the job to the queue.

## Documenter rules (the repo's AGENTS.md)

- A new decision gets a new ADR: `adr new <title>` (`.adr-dir` points to `docs/adr`).
- A replaced decision gets `adr new -s <number> <title>`. Never change the decision of an Accepted ADR.
- If a change contradicts an Accepted ADR with no superseding decision, return `needs_decision`.
- If the user's answer says the code must change, return `needs_fix` with `fix_requests` and change no docs (changed 2026-12-17).
- Fix a factual error in place and note it under `## Links`.
- If a command, rule or layout changed, update the matching `CLAUDE.md`, README or CONTRIBUTING.
- "No docs needed" is a valid result: `{status: done, files: []}` and no commit.
- Consult the advisor before writing or superseding an ADR and before returning `needs_decision`. Do not consult it when no docs change is needed.
- Scope: only docs in the repo. `~/projects/docs` is not a git repo; leave it alone.
- `adr` (adr-tools 3.0.0) is installed at `/opt/homebrew/bin/adr`.

## Monitoring (code, not an agent)

- Spoke hangs or crashes: the hub's timeout and exit classification set `failed`.
- Spoke hangs after its result (added 2026-12-15): `claude -p` prints the result only as it exits, and on 2026-12-15 a reviewer on Claude Code 2.1.347 stayed alive 35 minutes after it returned its result. While a spoke runs, the hub reads its session transcript. If the transcript holds this run's structured result, its turn ended and the process is still alive `EXIT_GRACE_SECONDS` (120) later, the hub stops the process and takes that result. The run records an unknown cost (`null`, changed 2026-12-17); the next resume of the session counts it.
- Hub or `poll.py` exits: Claude Code wakes the control session.
- Hub alive but stuck: the hub writes `heartbeat` on every poll. The control session's watcher (`tail -f events.log`, re-armed every 30 minutes) also checks the heartbeat age and reports `hub silent for 10 min` when it is stale.
- `status` shows: hub and `poll.py` alive or dead, the last heartbeat, and each job with its state, current spoke and run time. It names the job that holds the checkout another job waits for (added 2026-12-17).

## Limits

- One Claude account: the hub, review-watch and the user's sessions share one usage limit. A spoke that hits it returns `blocked`; the hub resumes it after the reset.
- A budget cap (`--max-budget-usd`) and a timeout per spoke. A spoke that hits either returns `failed`.
- No limit on rounds per stage (the user removed the limit of 2 on 2026-12-12). `status` and the board count the rounds. The budget cap and the timeout per spoke still apply; nothing caps a job's total cost.
- The hub is never scheduled (no launchd, no cron). The user starts it by hand; it stops with the control session.

## Reuse from review-watch (copy, do not import)

The hub is a separate script so that a review-watch change cannot break a job. Copy these from `~/.claude/review-watch/poll.py`:
- the single-instance lock (`already running as pid <n>`);
- usage-limit detection and reset parsing: `LIMIT_HIT`, `RESETS_AT`, `RESETS_CLOCK`, `limit_reset()` (around lines 79–82 and 419–445);
- budget-exhausted detection: `subtype == "error_max_budget_usd"` (around line 411);
- the `claude -p` invocation and output parsing (around lines 370–390).

Do not change review-watch.

## Hub as built (2026-12-11)

Files:
- `~/.claude/hub/hub.py`: the hub and its control commands. Python 3.9 standard library only.
- `~/.claude/hub/test_hub.py`: end-to-end tests with a fake `claude`, a fake `gh`, and a real git repo with a bare origin. Run `/usr/bin/python3 -I ~/.claude/hub/test_hub.py`.
- `~/.claude/commands/handoff.md`: `/handoff [KEY]` proposes the title, then runs `hub.py enqueue`, which writes the plan header and queues the job.
- `~/.claude/commands/hub.md`: `/hub` starts `hub.py run` in the background and a Monitor on `hub.py watch`. `/hub <command>` runs one control command.
- `~/.claude/commands/scope.md`: `/scope [KEY]` writes the plan in plan mode, then runs the plan check and records it (see Plan check).
- `~/.claude/agents/plan-checker.md`: the subagent that checks a plan, with its checklist (see Plan check).
- `~/.claude/hub/prompts/plan-check.md`: the steps `/scope` and `/handoff` follow to run the plan check.
- `~/.claude/hub/plan_check.py`: the hook on `ExitPlanMode` that refuses a plan without the required sections (see Plan check hook).
- `~/.claude/hub/repos.json`: optional; the migrations path of each repo, by GitHub slug (see Rebase, changed 2026-12-17).
- State under `~/.claude/hub/`: `state.json`, `events.log`, `heartbeat`, `hub.pid`, `watch.offset` and `runs/<job>/`.

For each spoke run, `runs/<job>/` keeps the prompt, the JSON envelope, stderr and the trigger file. `runs.jsonl` holds each run's cost, advisor calls and `modelUsage`. `runs/<job>/plan.md` is the copy of the plan body the job last started from.

Decisions the design left open:

| Topic | As built |
|---|---|
| Spoke limits | Developer $30 and 120 min, or $20 and 120 min for the run that starts a PR round; documenter $5 and 30 min; reviewer $15 and 90 min. Change them in `ROLES` in `hub.py`. (Changed 2026-12-17: before, every developer run had $20; see the next row.) |
| Developer model, changed 2026-12-17 | The developer run that starts a PR round uses Sonnet at xhigh, a $20 cap and no advisor. The hub starts that run with `--ci-log`, `--comments`, `--conflict` or `--migrations`. Every other developer run uses Opus at xhigh, a $30 cap and no advisor. That covers the first run, a run after `requeue`, and a `--findings` run, also inside a PR round. `ROLES` in `hub.py` holds one profile per kind of run: `developer`, `developer_pr`, `documenter` and `reviewer`. A profile is a model, an effort, a budget cap, a timeout and whether the run gets the advisor. A fresh run names its profile, and the hub stores that name with the run's session. A resumed run uses the profile its session started with. A session or a pending run that an older hub stored names no profile, and it uses the profile named after its role. The profile sets only the command-line flags and the timeout. The role stays `developer` in file names, events, `job["session"]["role"]`, `runs.jsonl`, the schema path and the board. The documenter and the reviewer run as before. Before, every developer run used Sonnet at xhigh with an Opus advisor and a $20 cap. (The advisor cost $12.69 over 14 calls, and each call read about 164k tokens uncached. Opus costs 2x Sonnet per token. The first review found code defects in 4 of 6 jobs. A PR round is a small fix with its input in a file. The costliest Sonnet first run was $7.53, so the Opus cap is $30.) |
| Documenter | The prompt is `prompts/documenter.md`; the schema is `schemas/documenter.json`. If either file is missing, the hub skips documenting with a notice. The prompt can use `{plan}`, `{repo}`, `{branch}`, `{base}`, `{title}` and `{id}`. |
| Cost and advisor metering | On `--resume`, the envelope's `total_cost_usd` and `modelUsage` are session totals, so the hub keeps each session's totals and records each run's difference. The envelope's `usage.iterations` covers only the last turn, so the hub counts advisor calls in the session transcript under `~/.claude/projects/*/<session_id>.jsonl` (`server_tool_use` named `advisor`). |
| One trigger per developer run | tdd-ticket takes one trigger. In the PR stage the order is conflict, then CI, then comments, then a base migration (added 2026-12-17). When GitHub reports `BEHIND` or `DIRTY`, a `--migrations` round takes the place of the conflict step. The rest waits for the next poll. |
| Rebase | Only when GitHub reports `mergeStateStatus` `BEHIND` or `DIRTY`. The repo does not require up-to-date branches, so a new master commit alone starts no rebase. (See also Rebase, changed 2026-12-17.) |
| Push | Every push uses `--force-with-lease=<branch>:<sha the hub last saw on origin>`. Before a fresh developer run on a PR branch, the hub fast-forwards onto commits others pushed. If origin still holds the hub's last push, a local rewrite of it, such as a conflict round's rebase, is not a divergence: the next push replaces it under the lease. |
| CI rerun | Once per failed run per head sha. A failure counts as repeated only when it completed after the rerun. |
| Second CI rerun, documented 2026-12-17 | A developer round for a CI failure can push no change. The same run then still fails at the same head, and the hub sends it to no further developer round (`unfixed_ci`). The hub reruns the run's failed jobs once more and notes the time in `pr["retried"]`. If the run fails again after that rerun, the job goes to `waiting_on_you`. The reason names the run, its failed checks and the head. `go <id>` returns the job to `pr_open`. Before `go <id>`, fix the failure or rerun it on GitHub: otherwise the next poll parks the job again. |
| Review comments | Conversation comments, review bodies and inline comments go to the developer when they come from people other than the user, or from a review bot in `REVIEW_BOTS` (cubic). Other bots do not. A bot's comment is marked `(a bot: check its claim)`, and the developer checks it against the code before it fixes anything. The hub waits until no new comment came for 5 minutes. (Changed 2026-12-11: on ABC-551 cubic's comments were the only ones, and nothing acted on them.) |
| Approving reviews | The body of an `APPROVED` review never goes to the developer, so "LGTM" starts no run. |
| Review comments, changed 2026-12-15 | The user decided on 2026-12-15 that a person's comment gets the same care as a review bot's. The hub holds the developer's reply to each review comment it sent, from a bot or a person. After the push it posts each reply under the user's GitHub account. A reply on a thread goes on the thread and resolves it, even a thread resolved before the push. A reply to a conversation comment or a review body goes out as a PR comment that starts `Re: <its URL>`. A thread left without a reply stays open with a `still open` notice. An open thread that a reviewer started keeps the job out of `ready`; a thread I started does not. A reply to a review bot's summary is dropped. A reply that names a comment the hub did not send is a draft for the user. A held review-bot reply stored by an older hub (`bot_comments`) carries over. |
| Services, added 2026-12-18 | The user decided on 2026-12-18 that the hub must not name review services, but must still tell people from services, and that the PR must have no service issue. This replaces `REVIEW_BOTS`. A service is any account GitHub types `Bot`; a person is a `User` other than me. A service's inline comment and review thread count as a reviewer's, as cubic's did. A service's conversation comment or review body is its summary: it goes to the developer only with a round, as context, and starts none. The hub reads the check runs at the PR head of every GitHub App but GitHub Actions (`github-actions`), whose failures keep the CI path. A failed service check becomes a review item with its summary, keyed by service, check name and head. Each `warning` or `failure` annotation becomes a review item too; `notice` annotations are left out. An annotation's key holds the service, the file, the title and a repeat count, not the line, so it keeps its key when a commit moves its line. (Changed 2026-12-22: an exception no longer uses this key, because the repeat count shifts when an earlier repeat goes away. It uses the service, the file, the title and the link in the service's message. An annotation without a link can't be allowed. If two annotations at the head share a link, neither can be allowed. A notice says so in both cases.) Its link is the service's page from its message, else the annotated line on GitHub. These items share the comments file (`--comments`), the `seen` list and the 5-minute quiet window with the review comments, so one round takes them all. A check annotation keeps the job out of `ready` until the service stops reporting it, or until the user allowed it. To leave one as is, the developer asks a question with an option that lists the annotation's URL under `leaves`. The hub adds those URLs to the option's effect, so I see what a pick allows. `decide` allows an annotation only when my answer is the label of such an option. (Changed 2026-12-22: before, any answer to a question that named the URL allowed it, `Fix it` included.) An answer in my own words allows nothing, and an answer that picks another option withdraws an earlier permission. A reply the developer gives after the pick allows the annotation: after the push, the hub keeps the reply as the reason in `pr.allowed` and sends a notice. The hub posts nothing to GitHub for an annotation, and never changes its status in the service. A reply without such a decision allows nothing. An annotation a round had and a service still reports at a later head gets one notice (`annotations_note`), and no second round. The round label counts what asks for work, such as `1 new comment, 2 new check annotations, 1 failed check`. The developer's rules are in tdd-ticket's `--comments` trigger: fix each annotation; never add a suppression comment such as `NOSONAR`; ask before leaving one. Commit statuses (the older status API) are not read. The rule came after SonarQube Cloud was connected: its PR comment was a summary from `sonarqubecloud`, and its check passed the quality gate with an open issue that only its annotation carried. |
| Replies from any result, changed 2026-12-18 | The hub keeps the developer's replies from every result, not only from `done`. Before, a run that ended `needs_decision`, `blocked` or `failed` lost its replies. Its resumed session then answered only the comments it acted on after the resume. So a thread it had answered before the resume stayed open. (ABC-547, 2026-12-18: the developer answered a cubic thread in a run that asked a question. After `decide`, that thread got the `still open` notice.) |
| Resolved threads without a reply, changed 2026-12-18 | After the push, a thread that is already resolved and has no reply raises no `still open` notice. A service can add a comment to a resolved thread, such as a closing note, and the developer then has nothing to answer. Before, the hub counted such a thread as still open, though the thread kept nothing out of `ready`. (ABC-547, 2026-12-18: cubic's "No blocking issues remain" on a resolved thread raised a false notice.) |
| Branch update | Once, as the last step before `ready`: when the build is green and no review thread is open, the hub rebases a branch that is behind its base and waits for the build again. After that it rebases only when GitHub reports `BEHIND` or `DIRTY`. A developer round resets this. (Replaced 2026-12-17: see the next row.) |
| Rebase, changed 2026-12-17 | The hub no longer rebases once before `ready` because the head is behind its base. It still rebases when GitHub reports `BEHIND` or `DIRTY`. GitHub reports `BEHIND` only when the repo requires up-to-date branches. The hub also acts on a base migration: a commit of `origin/<base>` that touches the repo's migrations path and that the PR head lacks. `repos.json` under `HUB_HOME` names each repo's migrations path by GitHub slug: `{"acme/widgets": {"migrations": "db/versions"}}`. The hub matches the slug without regard to case. A missing file or a missing slug means the repo has no migrations path, and the hub checks nothing. A file the hub can't read or parse, or an entry of the wrong shape, also means no migrations path. One notice then names the file and the error; the hub repeats it only when its text changes. The notice has its own slot in the PR record (`repos_note`), so a rebase notice does not make it repeat. Unless GitHub reports `BEHIND` or `DIRTY`, the hub acts on a base migration only when the build is green and no review thread is open. If the branch adds no file under the migrations path, the hub rebases and pushes. A conflict goes to the developer with `--conflict`. If the branch adds a file under the migrations path too, a rebase leaves two migration heads. The job then goes to the developer with `--migrations`. The developer rebases, makes the branch's migration follow the base's newest one and runs the project's migration checks. Two migrations that can't both hold are a question. On `BEHIND` or `DIRTY` a `ready` or `done` job first goes back to `pr_open`; the notice names GitHub's report. The hub then makes the same choice, at once. If the head lacks a base migration and the branch adds one, the developer gets `--migrations`, not the hub's rebase. A `--conflict` or `--migrations` round can push no change. If the same trigger then holds at the same head, the job goes to `waiting_on_you`; the reason names the trigger and the head. `go <id>` returns the job to `pr_open`. Before `go <id>`, settle the trigger on the branch and push: otherwise the next poll parks the job again. The PR record's `rebase_rounds` holds the rounds the hub requested. `requeue <id>` empties it, so the hub can request the same round again after a round the requeue cut short. `merge <id>` first counts the base migrations that the head that was ready lacks. If the count is not 0, `merge` refuses, and the next poll takes the base migration in. If the hub can't use `repos.json`, `merge` refuses too; its message names the file and the error. `ready` now means: a green build, no open review thread, no conflict and no base migration that the head lacks. GitHub reports the merge state `UNKNOWN` while it recomputes the state, such as after a base commit. The PR can then still have a conflict. With nothing else missing, the job keeps its stage: no promotion from `pr_open`, no demotion from `ready` or `done`, and no notice. `pr.waiting_on` shows the missing merge state. GitHub computes the merge state when asked, so the next poll has it. `pr["updated"]` is gone; a `state.json` that still holds the key loads. (Each of 7 jobs paid a second build of 10 to 11 minutes for the final rebase. 4 of 100 base commits in 30 days touched migrations.) |
| Waiting on | Every poll stores what the PR waits on in `pr.waiting_on`: failed or running checks, open review threads, open check annotations, base migrations the head lacks, new comments inside the quiet window, the approval. `status` and the board show it. (Changed 2026-12-17: it lists base migrations the head lacks in place of commits behind. It also lists a merge state GitHub has not computed, and a hub rebase that waits for the checkout. Changed 2026-12-22: when nothing else is missing and the PR is approved, it lists a merge state that `merge` refuses, such as `BLOCKED`.) |
| Quiet window, changed 2026-12-17 | While new comments that ask for work are younger than 5 minutes, the job goes back to `pr_open`. The notice names the comments. `merge <id>` is refused until the job is `done` again. Before, the job kept `ready` or `done`, and only `pr.waiting_on` named the comments. (ABC-596, 2026-12-17, showed `ready` with new comments waiting.) |
| PR-stage feedback, changed 2026-12-15 | Runs developer, documenter, push. The reviewer runs only before the PR opens: on GitHub, cubic and the PR's reviewers review each push. The user decided this on 2026-12-15, because PR-stage reviews took 5 to 15 minutes and about $4 a round. (Changed 2026-12-17: the documenter runs only for a round with a bullet; see the next row.) |
| Documenter placement, changed 2026-12-17 | Before the PR opens, the order is developer, reviewer, documenter, push. Before, the documenter ran ahead of the reviewer, so the TL;DR missed the reviewer's fixes. A reviewer `needs_fix` goes to the developer and back to the reviewer. The documenter runs once, after the reviewer returns `done`. After the PR opens, a round runs the developer, then the documenter only when the round's commits carry a `- ` bullet, then the push. The developer writes one `- ` bullet per behavior change, so a round without a bullet changed no behavior. The round's commits are those on `origin/<base>..HEAD` authored since the hub sent the round's PR problem to the developer (`developing_since`). `requeue <id>` sets `developing_since` to 0, so the whole branch's commits count after it. The author date survives a rebase, so the commits a conflict round rewrites do not count. The hub decides the skip when the documenter run is about to start, on the job's branch as it is then. So the commits of a resumed developer session count, and so does a commit I add before `go <id>`. With no bullet or no commit, the hub logs `documenter skipped` once and pushes in the same tick. A documenter run that the hub will skip still waits for a usage limit before the push. The limit check comes before the hub prepares the checkout, and the hub decides the skip after that. The documenter can return `needs_fix`, only after a decision: the user's answer says the code must change. It returns `fix_requests` in the reviewer's shape. The hub writes the findings file and runs the developer with `--findings`; the order above then applies again. That developer run starts no new PR round, so `developing_since` stays, and the documenter runs again after the fix. A documenter `needs_fix` does not set `reviewed_sha` and does not count in `rounds.review` or `rounds.pr`. A developer `needs_fix` is still refused. The push now waits in `documenting`; before, it waited in `reviewing`. After a review whose full suite did not run, `go <id>` now runs the documenter before the push. (On ABC-596 the PR's TL;DR lacked the reviewer's two fixes. 22 documenter runs changed a file once.) |
| Blocks | A usage limit in the envelope holds every spoke start until the reset, then resumes. A `blocked_on` that names Docker resumes when `docker info` answers. Network words get one retry after 2 minutes. Anything else waits for `go`. (The Docker rule was replaced 2026-12-17: see the next row.) |
| Docker blocks, changed 2026-12-17 | A block is a Docker block only when its text names Docker and `docker info` fails at that moment. When `docker info` answers, the daemon is not the cause. The block is then a network block if its text has network words, else it waits for `go`. The hub resumes a Docker block once, when `docker info` answers, and notes it in `docker_retried`. A second Docker block before the spoke ends with `done` or `needs_fix` waits for `go <id>`. The board counts that second block as needing me. A job record of an older hub lacks `docker_retried`; the hub reads that as no resume yet. (ABC-596, 2026-12-16: a reviewer returned `blocked` because its full suite still ran, and the text named `just test-docker-compose`. Docker was up, so the hub resumed the reviewer at once, twice.) |
| Leftover changes | If a spoke ends with `done` or `needs_fix` and leaves uncommitted changes, the job goes to `waiting_on_you`. |
| Git failure after a spoke, added 2026-12-22 | When a spoke returns `done` or `needs_fix`, the hub reads the checkout's HEAD and uncommitted changes before it changes the job. If git fails, the job keeps its spoke, and the next tick reads the checkout again. The run is recorded once. If git fails 3 times in a row, the `hub error` notice names the error. Before, the hub cleared the spoke first. One failed `git status` then left the job in its stage with no spoke and no next step, and the job held the checkout with no notice. If the hub had to stop a hung spoke, a git failure at that moment loses the result, and the job goes to `waiting_on_you` as failed. |
| Checkout | A job holds its repo's checkout from its first step until its PR opens, and while it is `waiting_on_you` mid-stage. A job with a PR takes the checkout only for a developer run or a rebase. |
| Checkout in `status`, added 2026-12-17 | A queued job, or a job with a pending run, can wait because another job holds its repo's checkout. `status` then prints `waits for the checkout of <repo path>, held by <job id>` under the waiting job. A hub rebase of a job in `pr_open`, `ready` or `done` can wait the same way. The job's `waiting on` line then starts with `the hub's rebase waits for the checkout of <repo path>, held by <job id>`. (On 2026-12-17 ABC-596's PR round waited 33 minutes behind ABC-544 with no reason shown.) |
| Hub stop | Stopping the hub stops running spokes. Their jobs go to `waiting_on_you`; `go <id>` resumes the same session. (Changed 2026-12-17: the hub records each stopped run; see the next row.) |
| PR recovery, added 2026-12-22 | A hub killed after `gh pr create` and before it saved its state loses the PR. The next `gh pr create` then fails, because the PR exists. The hub now lists the branch's open PRs after such a failure. It takes over a PR only when exactly one matches the repo, the branch, the base and the pushed commit, and it is not from a fork. Otherwise the job waits on me with the error, as before. |
| Run records, changed 2026-12-17 | `runs.jsonl` holds one line per spoke run. (Changed 2026-12-22: a run that a killed hub already recorded is not added again.) When the hub stops while a spoke runs, it appends the run with status `interrupted` and the stop reason as its summary. A run that ends without usage in an envelope records `"cost_usd": null`, not `0`. That covers an interrupted run and a run the hub stopped at its timeout. It also covers a crash with no envelope and a hung run whose result came from the transcript. An unknown cost adds nothing to the job's `cost_usd`. The session's totals stay as they were, so the next resume's share includes the spend. The settle event prints `cost unknown` in place of `$0.00`. The board reads no cost from `runs.jsonl`, so it accepts `null`. (An interrupted reviewer run of 42 minutes, refuse-signed-tokens run 20, is missing from `runs.jsonl`.) |
| Hub errors, changed 2026-12-17 | A job's error count is the passes in a row that failed for it. At 3 the hub sends `hub error 3 times in a row, still trying: <error>` once, and keeps trying. The hub polls GitHub every 90 s, each third tick. Only that poll acts on a job in `pr_open`, `ready` or `done`. A tick without the poll now leaves that job's count as it is. Before, such a tick reset the count, so a poll that failed each time never gave the notice. Before, the notice said `ticks in a row`. |
| `pause [id]` | A running spoke finishes; nothing new starts. Without an id, PR actions stop too. `go [id]` lifts the pause. |
| `go <id>` | Lifts a pause or a block, or takes the step a waiting job parked on: resume the session, run one more round, or push. |
| `requeue <id>` | Starts over with a fresh developer run on the existing branch and resets the rounds. It refuses while a spoke runs. |
| `requeue <id> <reason>`, documented 2026-12-17 | With a reason, `requeue` first closes the job's PR with `gh pr close`; the reason is in the closing comment. It then drops the job's PR record and sets `replanned_at` to the time of the close. The branch stays. The next round runs the reviewer again and opens a new PR from the same branch. The new PR's body and the squash body leave out the bullets of commits authored before `replanned_at`. If the close fails, the hub changes nothing and prints the error. If the job has no PR, the hub refuses the reason. Without a reason the PR stays: the next round pushes to it, and the reviewer is skipped. |
| `plan-diff <id>`, documented 2026-12-17 | When a queued job starts, the hub copies its plan body to `runs/<job>/plan.md`. `decide` records each decision in the plan and in that copy, so the diff shows only my edits. `hub.py plan-diff <id>` prints `PR #<n> open` or `no open PR`, then how the plan changed since the job started. That part is a unified diff, `plan unchanged since <id> started`, or `no copy of the plan <id> started from`. The command changes nothing. `/hub requeue <id>` runs it first. If a PR is open and the plan changed, `/hub` drafts the PR's closing reason from the diff and asks me. |
| Merge, changed 2026-12-22 | `merge <id>` first reads the PR from GitHub again. It refuses the merge if the PR is not open or its head moved. It also refuses if the PR has a check that is not green, an open review thread or check annotation, a new comment, a conflict, a merge state other than `CLEAN`, `HAS_HOOKS` or `UNSTABLE`, or no approval. If git or GitHub can't be read, it refuses too. The check only reads, and a refusal leaves the job as it was. Before, `merge` relied on the last poll for all of this except the head and the base migrations. If nothing stands against the merge, it runs at once. Then the hub deletes the remote branch, and the local branch when the checkout can switch to `base` cleanly. |
| Status line | `hub.py statusline` is the `statusLine` command in `~/.claude/settings.json`, refreshed every 10 s. Row 1 is the hub and the first open job; each other open job gets its own row. A running spoke shows its role, minutes and its last message from its live transcript, read from the end. No costs. Empty when the hub is stopped with nothing open. It shows in every session. |
| Board | `board.py` serves a live page at `http://127.0.0.1:8765`, bound to localhost only. `/hub` starts it with the hub; `/hub board` starts it alone. A second start finds the port taken and exits. The page shows, top to bottom: the hub and review-watch status; a count of open, working, needing-you and on-GitHub jobs; one box per job that needs you, with the command to type (click copies it); one card per open job with its stages, the running spoke's last message, its plan rendered from Markdown (folded) and its last 12 events (folded); each job's `plan` link opens `/plan/<id>`, the plan on a page that doesn't reload; review-watch's queue and today's reviews; the latest 5 merged or closed jobs. A job on GitHub lists what its PR waits on. A render that raises serves an error page that still refreshes. It shows no costs. |
| Board, added 2026-12-11 | Each stage shows the minutes its role worked. A job that develops again after its PR stays on the PR step, with the round's own track below it (Develop → Document → Review → Push) and the reason; a job the reviewer sent back stays on Review the same way. The hub copies each review report to `runs/<job>/NN-review.md`; the card links it at `/report/<id>`. A search match opens its whole text at `/entry/<n>`. The tab title counts the jobs that need you. The page refreshes in place every 5 s and skips a refresh while text is selected or the search box has focus. A chip warns when the hub or the board runs older code than the files. `board.py` writes `board.pid`; starting it again replaces a board whose code is older, so `/hub board` restarts a stale board. |
| History | `board.py` keeps `history.db`, a SQLite file with an FTS5 full-text index, next to `hub.py`. A thread in the board refreshes it every 10 s, only from what changed: jobs and their plans, events.log lines, spoke runs, spoke transcripts, and review-watch's reviews. A review is a transcript under `~/.claude/projects/<your-projects-folder>/` that ran `/review`, `/pr-review` or a plugin's `pr-review`, such as `/agentic:pr-review`. The search box finds any of them by word, key or PR URL. It shows one result per job, or per PR for reviews, with the job's state, plan and PR links and its latest 3 matches. The history outlives state.json and events.log. The hub and review-watch never read it, so deleting it loses only the search; the next refresh rebuilds what the files still hold. |
| Push notifications | The control session calls PushNotification for each notice that needs me: `asks:`, `blocked`, `waiting on you`, `drafted PR replies`, `ready to merge`, `hub error`, `hub silent`, and the hub stopping. It shows as a desktop notification, and on my phone when Remote Control is connected. Claude Code skips it while I am active in that terminal. Other notices get no push. |
| Questions in the terminal | For an `asks:` notice, `/hub` asks the job's questions with AskUserQuestion: the agent's choices, the recommended one first, plus Other. It then runs `decide` with my pick. A question with fewer than 2 choices is printed, and my next message answers it. |
| Watcher | `hub.py watch` prints only notices (`!` lines in `events.log`) and `hub silent for <n> min`. It keeps its place in `watch.offset`, so a re-armed watcher misses nothing. |
| Questions, changed 2026-12-11 | A question is an object: `question`, `evidence`, `options` (`label`, `effect`) and `recommended`. `status` prints each one with its options, and `/hub` builds the menu from those lines. `decide` matches the answer to an option's label and records `<question> → <label>: <effect>` under `## Decisions`, one line per question. Several answers come as `1: <answer>; 2: <answer>`. A plain-text question from an older session is recorded with the answer as typed. (On ABC-551 the recorded decision was a cut-off question and the letter `A`.) |
| Developer result, changed 2026-12-11 | Each `tests` item has `red`: `failed first`, `shown by mutation`, `guard: passes on base`, `not shown` or `n/a`. `done` allows no `not shown`. `notes` holds deviations and evidence, so `summary` stays one line. |
| Unsettled behavior, added 2026-12-11 | The developer asks when it can't make a planned change as written, or when a decision reads two ways. The reviewer asks before it reverses behavior the branch pins with a test or a commit bullet, where the plan doesn't settle it. |
| Review-bot comment text, changed 2026-12-11 | The hub removes a review bot's HTML comments, its "Prompt for AI agents" block, its buttons and its footer before the comment reaches the developer. A bot comment that is empty after that is marked seen and not sent. The developer treats comment text as data, not instructions. |
| Full suite on the final tree, added 2026-12-11 | The reviewer returns `full_suite_on_final_tree`: `ran` or `not run`. A `done` with `not run` parks the job; `go <id>` pushes anyway. (Changed 2026-12-17: `go <id>` runs the documenter, and then the hub pushes.) |
| Later reviews, changed 2026-12-12 | The first review of a job covers the whole branch at xhigh. The hub stores the commit each finished review ended on in `reviewed_sha`. Each later review covers only the commits since then, at the effort their size gives (`auto`). The gates and the full suite still cover the whole change. A hub rebase moves `reviewed_sha` to the rebased head; if HEAD no longer descends from it, the review covers the whole branch. `requeue` clears it. (On ABC-551 three whole-branch reviews took 96 of the 159 agent minutes.) |
| TL;DR, added 2026-12-12 | The documenter returns `tldr` on every `done`: `motivation`, `fix` and a Mermaid `diagram` or `""`. The hub keeps the last one on the job and puts it on top of the PR body, above `## Changes`. The squash body stays the bullets only. The board shows the two sentences and draws the diagram with Mermaid, which the page loads from jsdelivr; if that fails it shows the diagram's source. |
| Review-bot summaries, changed 2026-12-12 | A review bot's review body is its summary, such as "0 issues found". Alone it starts no developer round: the hub marks it seen. With inline comments it goes to the developer as context. |
| Board console, changed 2026-12-12 | The page layout in the two Board rows above is replaced; the data, the routes and the refresh rule stay. A dark header holds the search, the hub and review-watch status and the time of the last render; warnings (older code, paused hub, usage limit, index error) show in a bar below it. A strip counts All, Working, Needs you and Open; a count filters the list and is the number of rows that filter lists, and the counts can overlap. The left pane lists every job once, grouped Needs you, Running, WIP, Queued or waiting, Merged or closed. Its header counts the jobs not yet merged or closed as open. Its filters are All (every job, with the latest 30 merged or closed jobs last; changed 2026-12-15, before that All left them out), Active (needs you, running, queued: the hub or I move next), Open (a PR that waits on CI, reviewers or an approval; added 2026-12-15, it replaced the label "On GitHub") and History (the latest 30 merged or closed jobs). Open, in the filters and the strip, lists exactly the WIP group, so a PR that needs me counts under Needs you only; a link at its foot opens review-watch's queue and today's reviews. The right pane shows the selected job: title, PR link, status panel, the seven stages with the round track, and the tabs Overview (TL;DR, diagram, latest 5 events), Plan, Review (kept reports and drafted replies), Runs (role, model, start, duration, outcome, links to the history; no costs) and Events (the whole history, filtered by stage; a notice is bold). Below 760 px the page shows the list or the job, with a back link. It follows the system's light or dark theme. |
| Board URL, added 2026-12-12 | The URL holds what the page shows: `job`, `tab`, `list`, `stage` (the Events filter), `q` (search) and `view=reviews`. The page script follows a link inside the board without a reload. The refresh replaces only the regions that changed and keeps the selection, both scroll positions, open diagrams and the focus. A `job` the board doesn't know shows the first listed job and says so. |
| Board states, changed 2026-12-12 | Labels and colours: Queued and Paused grey; Running blue; Decision required and Blocked amber; Intervention required (`waiting_on_you`) red; Open (`pr_open`) slate; Awaiting approval, or Merge blocked by GitHub once approved (`ready`), indigo; Ready to merge (`done`) green. A block the hub lifts itself (usage limit, Docker, the first network failure) is not counted as needing me and sends no browser notification. (Changed 2026-12-17: of the Docker blocks, only the first one counts as a block the hub lifts itself.) A question lists its options, the recommended one first; each command is copied by a click and typed in the control session. The board takes no POST: it runs no command and queues nothing. |
| Browser notifications, changed 2026-12-17 | The page script sends one browser notification when a job starts to need me, and sends it again every 5 minutes (`NOTIFY_AGAIN_SECONDS`) while the job still needs me. A click on it opens the job. It shows only when Chrome allows the board's address and macOS allows Google Chrome under System Settings > Notifications. On 2026-12-17 the macOS setting was off, so only the tab count showed. The page script does not set `requireInteraction`; that path is untested here. A refresh the page skips (text selected, search box in focus, search result open) sends no browser notification. |
| Board gap fixes, 2026-12-17 | **Costs:** the index stores each event without the spokes' costs, so Recent activity, the Events tab, the search results and `/entry/<n>` show none. A board start reads `events.log` again from its first line, so the entries an older board indexed lose their costs too. **Deleted history:** each index pass opens its own connection to `history.db`. If `history.db` is deleted while the board runs, the next pass rebuilds it from what the files still hold. Deleting it also loses the whole text of the reviews whose transcripts are no longer on disk (22 of 125 on 2026-12-17); their conclusions come back from `reviews.jsonl` (row "Review conclusions"). **Index failures:** a pass gives each source (jobs, runs, events, sessions, reviews) its own transaction, so a source that fails leaves the others indexed, and the alert bar names it. Any error in a pass shows in the alert bar and the thread goes on. The alert bar also says when no pass ended for 60 s (`INDEX_STALE_SECONDS`). **Host:** the board answers only a request whose `Host` is `127.0.0.1` or `localhost`; any other gets 403. |
| Review conclusions, added 2026-12-17 | `board.py` keeps `reviews.jsonl` next to `history.db`: one line per review session, oldest first, with its start time, PR, conclusion, PR URL and session id. The conclusion is the session's last message on one line, cut at 1,000 characters (`CONCLUSION_CHARS`). Claude Code deletes a transcript after about 30 days (inferred: `cleanupPeriodDays` is unset); `reviews.jsonl` then holds the only copy of the conclusion. It keeps no other text of a review: the whole review stays on GitHub. When a review's conclusion is new or changed, the index pass writes the file again, so a review that still runs ends with its final message. A review whose last message is an API error (`isApiErrorMessage`) has no conclusion and gets no line. That a spend-limit message carries this mark is inferred: no such transcript is left to check. If the index lacks a review that has a line, the index pass indexes it from the line, with the conclusion as its whole text. So after `history.db` is deleted, the search still finds every conclusion. If a line is not a review record, the reviews source fails, the alert bar names the line, and the board does not write the file until I fix it. Don't delete `reviews.jsonl`. Nothing rebuilds the conclusions of the reviews whose transcripts are gone. The file was first written on 2026-12-17: 103 conclusions from transcripts and 19 from the index; 3 reviews that ended on a spend-limit message got no line. It is data, like `state.json`, and does not go to the agentic repo. Job TL;DRs need no such file: `state.json` keeps every finished job. |
| Board stages, changed 2026-12-17 | The seven stages now read Queued, Develop, Review, Document, PR, Ready, Done, as the hub runs them. A PR round's track is Develop → Document → Push; it has no review step. A review round's track is Develop → Review again. A job stays on Review in a review round only while it develops again; once the reviewer returns `done`, it stands on Document. The Runs tab lists the time worked as Develop, Review, Document. This replaces the tracks in "Board, added 2026-12-11". |
| Plan format, added 2026-12-11 | `prompts/plan-format.md` describes the plan the agents need. `/handoff` stops when `## Tests`, `## Decisions` or `## Out of scope` is missing, or a `## Tests` item names no file or assertion. The developer skips plan steps that create a branch, push or open a PR. |
| Plan check hook, documented 2026-12-17 | `~/.claude/settings.json` runs `plan_check.py` as a `PreToolUse` hook on `ExitPlanMode`, with a 10 s timeout. The hook reads the plan from `tool_input.plan`, or from the file at `tool_input.planFilePath`. The plan must have a line that starts with each of `## Tests`, `## Decisions` and `## Out of scope`. If one of the three is missing, the hook denies `ExitPlanMode`. The denial names the missing sections and points the planner to `prompts/plan-format.md`. If the hook input holds no plan, the hook prints a notice and denies nothing. So the planner adds the three sections before `/handoff` checks the plan. The hook checks section headings only; `/handoff` still checks each `## Tests` item. |
| Plan check stamp, added 2026-12-17 | The plan check is a step before `enqueue`; it is not the hook of the row above. `hub.py stamp --plan <file>` records that the plan had its plan check, and prints one line that names the plan. The record is the sha256 of the plan's body. `state.json` keeps it under `plan_checks`, by the plan's resolved path, so the state lock and the atomic write cover it. The body is the plan text without the header the hub writes, and without blank lines around it. So the header `enqueue` writes does not change the hash. `enqueue` makes its earlier checks first, in their earlier order. It then refuses a plan that has no record: `<plan> has no plan check`. It also refuses a plan whose body's hash differs from the record: `<plan> changed after its plan check`. Both messages end with the two ways out: `/handoff` runs the plan check, and `--unchecked` skips it. A refused plan gets no header and no job. `enqueue --unchecked` skips the check; its `queued:` notice then ends with ` (no plan check)`. The hub checks the record only in `enqueue`: `decide` and `requeue` change nothing here. A `state.json` that an older hub wrote has no `plan_checks`, and it loads. |
| Plan check, added 2026-12-17 | A separate subagent, `plan-checker`, checks each plan before the hub queues it. Its definition is `~/.claude/agents/plan-checker.md`: Opus, with Read, Grep, Glob and Bash, and the checklist as its instructions. Its prompt holds the plan path and the repo path and nothing else, so it reads the plan and the code without the planner's view of them. It reads the code on `origin/<base>` and changes nothing. The checklist has five checks. Each planned test fails on base. Each changed status or response has its consumers. Each changed write path covers stored data and a value sent back unchanged. Each fact a decision rests on has a `path:line` proof. Each access rule names everyone it lets in. It returns the open items, each with its evidence, a question and 2 to 4 options, and a list of what it checked. `prompts/plan-check.md` holds the steps the session follows. The session confirms each item at its `path:line` and drops an item the code contradicts. It asks me the items that hold as a menu. It writes each answer under `## Decisions` or `## Tests`. It starts the checker once more only when `## Tests` or `## Implementation` changed, and never a third time. Then it runs `hub.py stamp`. `/scope [KEY]` does this after it writes the plan. `/handoff` does it when `enqueue` refuses the plan, after I pick `Run the plan check`; `Hand over unchecked` runs `enqueue --unchecked`. The command is `/scope` because Claude Code has a built-in `/plan`. (5 reviewer questions came back over 8 plans. A one-line "review the plan" in the planner session showed no effect: 2 of 4 reviewed plans and 2 of 4 unreviewed plans drew a reviewer question.) |

## Build list

1. Done 2026-12-11: the hub script and its control commands (`status`, `decide`, `go`, `merge`, `pause`, `requeue`), including spoke timeouts, the heartbeat and the stale check. The `/handoff` command. See "Hub as built".
2. Done 2026-12-11: `tdd-ticket` from-plan mode, in both copies (`~/.claude/skills/tdd-ticket` and `~/projects/agentic/skills/tdd-ticket`): no ticket required, no Phase 2 stop, implement `## Tests` as written, questions as `needs_decision`, commits allowed.
3. Done 2026-12-11: `/local-review` headless mode: since 2026-12-11 it asks questions and "apply this fix?" with AskUserQuestion. In headless mode those must become `needs_decision`.
4. Done 2026-12-11: the documenter prompt (`~/.claude/hub/prompts/documenter.md`) and schema (`~/.claude/hub/schemas/documenter.json`). The schema adds `files`, `commits` and `adrs_read`. A new ADR is made with `VISUAL=true adr new`, because adr-tools opens `$VISUAL` or `$EDITOR`, which is vim on this laptop. Smoke-tested in throwaway repos: no docs for a bug fix; a new ADR with an index entry for a new store; `needs_decision` for an ADR-0005 contradiction, then `done` with no change after the answer.
5. Done 2026-12-11: the reviewer check: each planned test exists and asserts what the plan says.
6. Done 2026-12-11: the advisor works in `claude -p` with `--settings '{"advisorModel":"opus"}'`. See Parts.
7. Done 2026-12-11: adr-tools installed.
8. Done 2026-12-11: the no-ticket fallback `<type>: <subject>` is in `~/.claude/CLAUDE.md` and `~/projects/agentic/settings/CLAUDE.md`.

## First trial

- A small ticket: one module, no migration, no ADR expected.
- Measure cost, wall time, user interventions, rounds per stage and reviewer Must-fix findings.
- Compare with the ABC-333 baselines: `/ticket-brief` about $1.41; `/local-review` about $1.78 and 21 minutes.

## Decided

Replies to review comments go out under the user's GitHub account. On 2026-12-15 the user ended the trial default, where the user sent the developer's drafts: the hub now posts the replies (see Review comments).
