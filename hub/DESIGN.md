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
        dev["Developer<br/>Sonnet xhigh + Opus advisor<br/>/tdd-ticket from-plan"]
        doc["Documenter<br/>Sonnet high + Opus advisor"]
        rev["Reviewer<br/>Opus xhigh<br/>/local-review --branch, headless"]
    end

    gh["GitHub<br/>PR · CI · merge"]
    slack["Slack DMs"]

    you -- "plan, /handoff [KEY]" --> planner
    planner -- "plan file + queued job" --> hub
    you <-->|"commands and events"| ctl
    ctl -- "starts, sends commands" --> hub
    hub -- "events.log" --> ctl
    hub <-->|"run, then result"| dev
    hub <-->|"run, then result"| doc
    hub <-->|"run, then result"| rev
    hub -- "push · open PR · rerun CI · rebase · merge" --> gh
    gh -- "polled every 1–2 min" --> hub
    ctl -- "/review-watch" --> rw
    rw -- "claude -p /review per PR" --> gh
    rw --> slack
```

## The user's day

1. Open the control session. Start the hub. Type `/review-watch`.
2. For each job, open a planner session: `/ticket-brief` (optional), then plan mode. When plan mode asks "Ready to code?", press Esc. Every "Yes" starts coding, and typed feedback such as "yes" reads as approval too.
3. Run `/handoff [KEY]` in the planner or in the control session, then close the planner. `/handoff` is the approval: it writes `status: approved` into the plan header.
4. In the control session: answer `decide` and `go`, answer a review comment the hub left open, and type `merge <id>`.

## Parts

| Part | Runs as | Model | Input → output |
|---|---|---|---|
| Planner | interactive session; reads code at `origin/master` | Opus, xhigh | ticket or the user's description → plan file with `## Tests`, `## Decisions`, `## Out of scope` |
| Hub | Python script, started in the background of the control session | none | queue and GitHub state → spoke runs, `state.json`, `events.log`, `heartbeat` |
| Developer | `/tdd-ticket` in from-plan mode | Sonnet xhigh + Opus advisor | plan, plus findings, CI log or comments → commits that implement `## Tests` as written |
| Documenter | `claude -p` with its own prompt | Sonnet high + Opus advisor | plan and diff → ADR or docs commit, or no change |
| Reviewer | `/local-review --branch` in headless mode | Opus, xhigh | plan and diff → fixes applied, checks and tests run, each planned test confirmed |

Each spoke runs with `--permission-mode auto --permission-prompts none --output-format json --json-schema <schema> --max-budget-usd <cap> --effort <level> --model <model>`. The hub sets the advisor per spoke with `--settings '{"advisorModel":"opus"}'`. The hub enforces a timeout per spoke.

Advisor in `-p`, tested 2026-12-11: `claude -p --model sonnet --settings '{"advisorModel":"opus"}'` consulted the advisor. The JSON result shows it in `usage.iterations` (`"type": "advisor_message"`, `"model": "claude-opus-5-5"`) and in `modelUsage["claude-opus-5-5"]`. The one call cost $0.20 of the run's $0.32. The advisor read 43k input tokens with no cache read, which is the whole session context. Each advisor call bills the session's full context at Opus rates; whether later calls in one session read from cache is not yet measured. The hub must log `modelUsage` per spoke so the trial can count advisor calls and their cost.

## Spoke contract

- **In:** job id, plan path, repo path, and the trigger (first run, reviewer findings, CI log or review comments).
- **Out:** JSON that matches the schema: `{status, summary, session_id, …}`.
- **Headless rule:** a spoke must never call AskUserQuestion. A spoke returns every question as `needs_decision`.

Spoke invocations (built 2026-12-11). The hub runs each one with the spoke's repo as the working directory:

| Spoke | Prompt | Schema |
|---|---|---|
| Developer, first run | `/tdd-ticket --plan <plan>` | `~/.claude/hub/schemas/developer.json` |
| Developer, after the reviewer | `/tdd-ticket --plan <plan> --findings <file>` | same |
| Developer, PR stage | `/tdd-ticket --plan <plan>` with `--ci-log <file>`, `--comments <file>` or `--conflict` | same |
| Reviewer, first run | `/local-review --branch --headless --plan <plan>` | `~/.claude/hub/schemas/reviewer.json` |
| Reviewer, later runs | `/local-review auto --since <reviewed sha> --headless --plan <plan>` | same |

- The schema files hold the `--json-schema` value. The envelope's `structured_output` holds the result. `session_id` comes from the envelope, not from the model.
- The developer returns `done | needs_decision | blocked | failed`. The reviewer adds `needs_fix`, with `fix_requests` for the developer's `--findings` file.
- A spoke commits only when it ends with `done` or `needs_fix`. On `needs_decision` or `blocked` it leaves its work uncommitted, because the hub resumes the same session on the same tree.
- The reviewer commits its own fixes in headless mode. It never pushes.
- The reviewer settles everything else first and returns `needs_decision` before it runs gates and tests, so the full suite runs once, after the answers.
- The developer writes a reply in `replies` to each review comment it fixed or answered; it never posts them. When it is unsure, the comment is a question instead.
- The planned-test check lives in `~/.claude/skills/local-review/plan-tests.md`, not in the shared `~/.claude/review-rules.md`, so hub work never changes `/review` or review-watch. It runs whenever local-review gets `--plan`, headless or not.

| Status | Meaning | Hub action |
|---|---|---|
| `done` | the step is finished | run the next step |
| `needs_fix` | the reviewer found work for the developer | run the developer, then the documenter and the reviewer again |
| `needs_decision` | a question only the user can answer | show the question; after `decide <id> <answer>`, write the answer under `## Decisions` in the plan and resume the same spoke with `claude -p --resume <session_id>` |
| `blocked` | a condition outside the work stops the spoke | resume the same spoke when the hub can confirm the condition cleared (usage-limit reset, Docker free, one network retry); otherwise wait for `go <id>` |
| `failed` | crash, no valid result, budget cap or timeout | `waiting_on_you` |

## Lifecycle

```mermaid
stateDiagram-v2
    [*] --> queued: /handoff
    queued --> developing
    developing --> documenting: done
    documenting --> reviewing: done
    reviewing --> developing: needs_fix
    reviewing --> pr_open: done, hub pushes
    pr_open --> developing: CI failure, review comment or conflict
    pr_open --> ready: build green, review threads resolved, branch updated
    ready --> done: approved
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

Stage meanings on GitHub (changed 2026-12-11):
- `ready`: the hub's part is finished. The build is green, no review thread a reviewer started (cubic or a person other than me) is open, and the branch was updated onto its base.
- `done`: `ready` and approved. The PR is ready to merge; `merge <id>` works only here.
- `merged`: the PR was merged or closed. The job leaves the open list.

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
| branch behind master | `git rebase origin/master`, then `git push --force-with-lease` | conflict → developer |
| new review comment | none | developer; it replies to what it fixed or answered, and asks when unsure |
| developer answered a review comment | after the push, post the reply: on a thread, then resolve it; else as a PR comment that links to it | a thread with no reply stays open, with a notice |
| build green and no open review thread | if the branch is behind its base, rebase and push once | wait for the build again |
| the above, and the branch updated | event `ready: PR #n at <sha>`; job `ready` | wait for an approval |
| `ready` and approved | event `ready to merge: PR #n at <sha>`; job `done` | wait for the user |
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
- Fix a factual error in place and note it under `## Links`.
- If a command, rule or layout changed, update the matching `CLAUDE.md`, README or CONTRIBUTING.
- "No docs needed" is a valid result: `{status: done, files: []}` and no commit.
- Consult the advisor before writing or superseding an ADR and before returning `needs_decision`. Do not consult it when no docs change is needed.
- Scope: only docs in the repo. `~/projects/docs` is not a git repo; leave it alone.
- `adr` (adr-tools 3.0.0) is installed at `/opt/homebrew/bin/adr`.

## Monitoring (code, not an agent)

- Spoke hangs or crashes: the hub's timeout and exit classification set `failed`.
- Spoke hangs after its result (added 2026-12-15): `claude -p` prints the result only as it exits, and on 2026-12-15 a reviewer on Claude Code 2.1.347 stayed alive 35 minutes after it returned its result. While a spoke runs, the hub reads its session transcript. If the transcript holds this run's structured result, its turn ended and the process is still alive `EXIT_GRACE_SECONDS` (120) later, the hub stops the process and takes that result. The run records no cost; the next resume of the session counts it.
- Hub or `poll.py` exits: Claude Code wakes the control session.
- Hub alive but stuck: the hub writes `heartbeat` on every poll. The control session's watcher (`tail -f events.log`, re-armed every 30 minutes) also checks the heartbeat age and reports `hub silent for 10 min` when it is stale.
- `status` shows: hub and `poll.py` alive or dead, the last heartbeat, and each job with its state, current spoke and run time.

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
- State under `~/.claude/hub/`: `state.json`, `events.log`, `heartbeat`, `hub.pid`, `watch.offset` and `runs/<job>/`.

For each spoke run, `runs/<job>/` keeps the prompt, the JSON envelope, stderr and the trigger file. `runs.jsonl` holds each run's cost, advisor calls and `modelUsage`.

Decisions the design left open:

| Topic | As built |
|---|---|
| Spoke limits | Developer $20 and 120 min; documenter $5 and 30 min; reviewer $15 and 90 min. Change them in `ROLES` in `hub.py`. |
| Documenter | The prompt is `prompts/documenter.md`; the schema is `schemas/documenter.json`. If either file is missing, the hub skips documenting with a notice. The prompt can use `{plan}`, `{repo}`, `{branch}`, `{base}`, `{title}` and `{id}`. |
| Cost and advisor metering | On `--resume`, the envelope's `total_cost_usd` and `modelUsage` are session totals, so the hub keeps each session's totals and records each run's difference. The envelope's `usage.iterations` covers only the last turn, so the hub counts advisor calls in the session transcript under `~/.claude/projects/*/<session_id>.jsonl` (`server_tool_use` named `advisor`). |
| One trigger per developer run | tdd-ticket takes one trigger. In the PR stage the order is conflict, then CI, then comments. The rest waits for the next poll. |
| Rebase | Only when GitHub reports `mergeStateStatus` `BEHIND` or `DIRTY`. The repo does not require up-to-date branches, so a new master commit alone starts no rebase. |
| Push | Every push uses `--force-with-lease=<branch>:<sha the hub last saw on origin>`. Before a fresh developer run on a PR branch, the hub fast-forwards onto commits others pushed. If origin still holds the hub's last push, a local rewrite of it, such as a conflict round's rebase, is not a divergence: the next push replaces it under the lease. |
| CI rerun | Once per failed run per head sha. A failure counts as repeated only when it completed after the rerun. |
| Review comments | Conversation comments, review bodies and inline comments go to the developer when they come from people other than the user, or from a review bot in `REVIEW_BOTS` (cubic). Other bots do not. A bot's comment is marked `(a bot: check its claim)`, and the developer checks it against the code before it fixes anything. The hub waits until no new comment came for 5 minutes. (Changed 2026-12-11: on ABC-551 cubic's comments were the only ones, and nothing acted on them.) |
| Approving reviews | The body of an `APPROVED` review never goes to the developer, so "LGTM" starts no run. |
| Review comments, changed 2026-12-15 | The user decided on 2026-12-15 that a person's comment gets the same care as a review bot's. The hub holds the developer's reply to each review comment it sent, from a bot or a person. After the push it posts each reply under the user's GitHub account. A reply on a thread goes on the thread and resolves it, even a thread resolved before the push. A reply to a conversation comment or a review body goes out as a PR comment that starts `Re: <its URL>`. A thread left without a reply stays open with a `still open` notice. An open thread that a reviewer started keeps the job out of `ready`; a thread I started does not. A reply to a review bot's summary is dropped. A reply that names a comment the hub did not send is a draft for the user. A held review-bot reply stored by an older hub (`bot_comments`) carries over. |
| Branch update | Once, as the last step before `ready`: when the build is green and no review thread is open, the hub rebases a branch that is behind its base and waits for the build again. After that it rebases only when GitHub reports `BEHIND` or `DIRTY`. A developer round resets this. |
| Waiting on | Every poll stores what the PR waits on in `pr.waiting_on`: failed or running checks, open review threads, commits behind, the approval. `status` and the board show it. |
| PR-stage feedback, changed 2026-12-15 | Runs developer, documenter, push. The reviewer runs only before the PR opens: on GitHub, cubic and the PR's reviewers review each push. The user decided this on 2026-12-15, because PR-stage reviews took 5 to 15 minutes and about $4 a round. |
| Blocks | A usage limit in the envelope holds every spoke start until the reset, then resumes. A `blocked_on` that names Docker resumes when `docker info` answers. Network words get one retry after 2 minutes. Anything else waits for `go`. |
| Leftover changes | If a spoke ends with `done` or `needs_fix` and leaves uncommitted changes, the job goes to `waiting_on_you`. |
| Checkout | A job holds its repo's checkout from its first step until its PR opens, and while it is `waiting_on_you` mid-stage. A job with a PR takes the checkout only for a developer run or a rebase. |
| Hub stop | Stopping the hub stops running spokes. Their jobs go to `waiting_on_you`; `go <id>` resumes the same session. |
| `pause [id]` | A running spoke finishes; nothing new starts. Without an id, PR actions stop too. `go [id]` lifts the pause. |
| `go <id>` | Lifts a pause or a block, or takes the step a waiting job parked on: resume the session, run one more round, or push. |
| `requeue <id>` | Starts over with a fresh developer run on the existing branch and resets the rounds. It refuses while a spoke runs. |
| Merge | `merge <id>` runs at once. Then the hub deletes the remote branch, and the local branch when the checkout can switch to `base` cleanly. |
| Status line | `hub.py statusline` is the `statusLine` command in `~/.claude/settings.json`, refreshed every 10 s. Row 1 is the hub and the first open job; each other open job gets its own row. A running spoke shows its role, minutes and its last message from its live transcript, read from the end. No costs. Empty when the hub is stopped with nothing open. It shows in every session. |
| Board | `board.py` serves a live page at `http://127.0.0.1:8765`, bound to localhost only. `/hub` starts it with the hub; `/hub board` starts it alone. A second start finds the port taken and exits. The page shows, top to bottom: the hub and review-watch status; a count of open, working, needing-you and on-GitHub jobs; one box per job that needs you, with the command to type (click copies it); one card per open job with its stages, the running spoke's last message, its plan rendered from Markdown (folded) and its last 12 events (folded); each job's `plan` link opens `/plan/<id>`, the plan on a page that doesn't reload; review-watch's queue and today's reviews; the latest 5 merged or closed jobs. A job on GitHub lists what its PR waits on. A render that raises serves an error page that still refreshes. It shows no costs. |
| Board, added 2026-12-11 | Each stage shows the minutes its role worked. A job that develops again after its PR stays on the PR step, with the round's own track below it (Develop → Document → Review → Push) and the reason; a job the reviewer sent back stays on Review the same way. The hub copies each review report to `runs/<job>/NN-review.md`; the card links it at `/report/<id>`. A search match opens its whole text at `/entry/<n>`. The tab title counts the jobs that need you. The page refreshes in place every 5 s and skips a refresh while text is selected or the search box has focus. A chip warns when the hub or the board runs older code than the files. `board.py` writes `board.pid`; starting it again replaces a board whose code is older, so `/hub board` restarts a stale board. |
| History | `board.py` keeps `history.db`, a SQLite file with an FTS5 full-text index, next to `hub.py`. A thread in the board refreshes it every 10 s, only from what changed: jobs and their plans, events.log lines, spoke runs, spoke transcripts, and review-watch's reviews. A review is a transcript under `~/.claude/projects/<your-projects-folder>/` that ran `/review`. The search box finds any of them by word, key or PR URL. It shows one result per job, or per PR for reviews, with the job's state, plan and PR links and its latest 3 matches. The history outlives state.json and events.log. The hub and review-watch never read it, so deleting it loses only the search; the next refresh rebuilds what the files still hold. |
| Push notifications | The control session calls PushNotification for each notice that needs me: `asks:`, `blocked`, `waiting on you`, `drafted PR replies`, `ready to merge`, `hub error`, `hub silent`, and the hub stopping. It shows as a desktop notification, and on my phone when Remote Control is connected. Claude Code skips it while I am active in that terminal. Other notices get no push. |
| Questions in the terminal | For an `asks:` notice, `/hub` asks the job's questions with AskUserQuestion: the agent's choices, the recommended one first, plus Other. It then runs `decide` with my pick. A question with fewer than 2 choices is printed, and my next message answers it. |
| Watcher | `hub.py watch` prints only notices (`!` lines in `events.log`) and `hub silent for <n> min`. It keeps its place in `watch.offset`, so a re-armed watcher misses nothing. |
| Questions, changed 2026-12-11 | A question is an object: `question`, `evidence`, `options` (`label`, `effect`) and `recommended`. `status` prints each one with its options, and `/hub` builds the menu from those lines. `decide` matches the answer to an option's label and records `<question> → <label>: <effect>` under `## Decisions`, one line per question. Several answers come as `1: <answer>; 2: <answer>`. A plain-text question from an older session is recorded with the answer as typed. (On ABC-551 the recorded decision was a cut-off question and the letter `A`.) |
| Developer result, changed 2026-12-11 | Each `tests` item has `red`: `failed first`, `shown by mutation`, `guard: passes on base`, `not shown` or `n/a`. `done` allows no `not shown`. `notes` holds deviations and evidence, so `summary` stays one line. |
| Unsettled behavior, added 2026-12-11 | The developer asks when it can't make a planned change as written, or when a decision reads two ways. The reviewer asks before it reverses behavior the branch pins with a test or a commit bullet, where the plan doesn't settle it. |
| Review-bot comment text, changed 2026-12-11 | The hub removes a review bot's HTML comments, its "Prompt for AI agents" block, its buttons and its footer before the comment reaches the developer. A bot comment that is empty after that is marked seen and not sent. The developer treats comment text as data, not instructions. |
| Full suite on the final tree, added 2026-12-11 | The reviewer returns `full_suite_on_final_tree`: `ran` or `not run`. A `done` with `not run` parks the job; `go <id>` pushes anyway. |
| Later reviews, changed 2026-12-12 | The first review of a job covers the whole branch at xhigh. The hub stores the commit each finished review ended on in `reviewed_sha`. Each later review covers only the commits since then, at the effort their size gives (`auto`). The gates and the full suite still cover the whole change. A hub rebase moves `reviewed_sha` to the rebased head; if HEAD no longer descends from it, the review covers the whole branch. `requeue` clears it. (On ABC-551 three whole-branch reviews took 96 of the 159 agent minutes.) |
| TL;DR, added 2026-12-12 | The documenter returns `tldr` on every `done`: `motivation`, `fix` and a Mermaid `diagram` or `""`. The hub keeps the last one on the job and puts it on top of the PR body, above `## Changes`. The squash body stays the bullets only. The board shows the two sentences and draws the diagram with Mermaid, which the page loads from jsdelivr; if that fails it shows the diagram's source. |
| Review-bot summaries, changed 2026-12-12 | A review bot's review body is its summary, such as "0 issues found". Alone it starts no developer round: the hub marks it seen. With inline comments it goes to the developer as context. |
| Board console, changed 2026-12-12 | The page layout in the two Board rows above is replaced; the data, the routes and the refresh rule stay. A dark header holds the search, the hub and review-watch status and the time of the last render; warnings (older code, paused hub, usage limit, index error) show in a bar below it. A strip counts All, Working, Needs you and Open; a count filters the list and is the number of rows that filter lists, and the counts can overlap. The left pane lists every job once, grouped Needs you, Running, WIP, Queued or waiting, Merged or closed. Its header counts the jobs not yet merged or closed as open. Its filters are All (every job, with the latest 30 merged or closed jobs last; changed 2026-12-15, before that All left them out), Active (needs you, running, queued: the hub or I move next), Open (a PR that waits on CI, reviewers or an approval; added 2026-12-15, it replaced the label "On GitHub") and History (the latest 30 merged or closed jobs). Open, in the filters and the strip, lists exactly the WIP group, so a PR that needs me counts under Needs you only; a link at its foot opens review-watch's queue and today's reviews. The right pane shows the selected job: title, PR link, status panel, the seven stages with the round track, and the tabs Overview (TL;DR, diagram, latest 5 events), Plan, Review (kept reports and drafted replies), Runs (role, model, start, duration, outcome, links to the history; no costs) and Events (the whole history, filtered by stage; a notice is bold). Below 760 px the page shows the list or the job, with a back link. It follows the system's light or dark theme. |
| Board URL, added 2026-12-12 | The URL holds what the page shows: `job`, `tab`, `list`, `stage` (the Events filter), `q` (search) and `view=reviews`. The page script follows a link inside the board without a reload. The refresh replaces only the regions that changed and keeps the selection, both scroll positions, open diagrams and the focus. A `job` the board doesn't know shows the first listed job and says so. |
| Board states, changed 2026-12-12 | Labels and colours: Queued and Paused grey; Running blue; Decision required and Blocked amber; Intervention required (`waiting_on_you`) red; Open (`pr_open`) slate; Awaiting approval (`ready`) indigo; Ready to merge (`done`) green. A block the hub lifts itself (usage limit, Docker, the first network failure) is not counted as needing me and sends no browser notification. A question lists its options, the recommended one first; each command is copied by a click and typed in the control session. The board takes no POST: it runs no command and queues nothing. |
| Plan format, added 2026-12-11 | `prompts/plan-format.md` describes the plan the agents need. `/handoff` stops when `## Tests`, `## Decisions` or `## Out of scope` is missing, or a `## Tests` item names no file or assertion. The developer skips plan steps that create a branch, push or open a PR. |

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
