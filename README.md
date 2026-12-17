# agentic

Claude Code skills for everyday engineering work. They work with any stack: each skill reads the
project's commands, conventions and environments from the repo and your `CLAUDE.md`.

## Install

```
/plugin marketplace add hugoantunes/agentic
/plugin install agentic@agentic
```

Run them inside Claude Code. Skills are then available as `/agentic:<skill>`.

Without the plugin system, run `cp -R skills output-styles ~/.claude/` from a clone, then use
`/<skill>`.

## Skills

| Skill | What it does | Side effects |
|---|---|---|
| `ticket-brief` | Gathers verified context on a ticket or PR before you plan it | None. Read-only |
| `pr-review` | Reviews a PR or diff and posts the findings as one GitHub review | One `COMMENT` review. Never approves |
| `local-review` | Reviews unpushed changes, applies the fixes, runs lint and tests | Working tree only. Never commits |
| `tdd-ticket` | Implements a ticket test-first, after you approve the test plan | Code and tests. Commits only if asked |
| `release-notes` | Writes release notes from what actually runs in production | DM to yourself on Slack, or printed |
| `review-watch` | Runs `pr-review` on each PR that requests your review, until midnight | One `COMMENT` review per PR, $15 cap each. Never approves |

```
/agentic:ticket-brief ABC-123
/agentic:pr-review 42 [--no-comment] [--approve]
/agentic:local-review [--no-tests]
/agentic:tdd-ticket ABC-123
/agentic:release-notes [2026-W42]
/agentic:review-watch [--slack-channel C0123456789] [--dry-run]
```

The plugin also adds the **Review Responder** output style (pick it with `/output-style`): it
checks each PR review comment before acting on it and drafts paste-ready replies.

## How to

### Work one ticket

1. Run `/agentic:ticket-brief ABC-123`. It gathers the ticket, its links and the code they touch.
2. Run `/agentic:tdd-ticket ABC-123`. It proposes a test list and stops for your review.
3. Approve or edit the test list. It then writes one failing test at a time and makes it pass.
4. Run `/agentic:local-review`. It reviews the unpushed changes, applies the fixes, then runs lint
   and tests.
5. Commit and push yourself: `local-review` never commits, and `tdd-ticket` commits only if asked.

### Review a PR

1. Run `/agentic:pr-review 42`. It posts the findings as one `COMMENT` review.
2. To read the findings without posting them, add `--no-comment`.
3. To review each PR that requests your review, run `/agentic:review-watch`.
4. To answer the comments on your own PR, pick the Review Responder output style with
   `/output-style`.

### Run the agent hub

The [agent hub](#agent-hub) takes a plan you approved to a PR that is ready to merge. A job is one
plan, from `/handoff` to merge.

Set it up once, from a clone of this repo:

1. Run `cp -R skills ~/.claude/`. The hub calls `/tdd-ticket` and `/local-review` by these names,
   so the plugin install is not enough.
2. Run `cp -R hub ~/.claude/hub`.
3. Copy `hub/commands/hub.md`, `hub/commands/scope.md` and `hub/commands/handoff.md` to
   `~/.claude/commands/`.
4. Copy `hub/agents/plan-checker.md` to `~/.claude/agents/`. `/scope` and `/handoff` start this
   agent to check a plan against the code.
5. In the three command files and in `~/.claude/hub/prompts/plan-check.md`, replace `~` with the
   absolute path of your home folder. I run them with absolute paths; `~` in `allowed-tools` is
   untested.
6. Add this line to `~/.claude/CLAUDE.md`: "Before writing a plan in plan mode, read
   `~/.claude/hub/prompts/plan-format.md` and follow it."
7. Add the plan sections hook to `~/.claude/settings.json`, with your own path. It refuses to
   leave plan mode while the plan lacks `## Tests`, `## Decisions` or `## Out of scope`:

   ```json
   "hooks": {
     "PreToolUse": [
       {
         "matcher": "ExitPlanMode",
         "hooks": [
           {"type": "command", "command": "python3 -I /home/you/.claude/hub/plan_check.py", "timeout": 10}
         ]
       }
     ]
   }
   ```
8. If the `claude` CLI is not at `~/.local/bin/claude`, set the `HUB_CLAUDE` environment variable
   to its path.
9. If a repo keeps database migrations, name their folder in `~/.claude/hub/repos.json`, for
   example `{"acme/widgets": {"migrations": "db/versions"}}`. The hub then rebases a PR when the
   base branch gains a migration.
10. Run `python3 -I ~/.claude/hub/test_hub.py`. Every test must pass.

Then, each day:

1. Open a session, the control session, and type `/hub`. It starts the hub and a board at
   `http://127.0.0.1:8765`. The hub stops when this session ends.
2. For each job, open a second session inside the repo and type `/scope ABC-123`, or
   `/scope` and what to build. It writes the plan with you in plan mode, in the format of
   [`hub/prompts/plan-format.md`](hub/prompts/plan-format.md).
3. `/scope` then starts a separate agent, the plan checker. It reads the plan and the code on
   the base branch, and lists each behavior the plan leaves open or gets wrong. The agents run
   headless, so each of those would come back to you later as a question.
4. Answer each item in the menu. The session writes your answers into the plan and records the
   plan check.
5. If plan mode asks "Ready to code?", press Esc. "Yes" starts coding in that session.
6. Type `/handoff ABC-123`, or `/handoff` when there is no ticket. It stops when a `## Tests` item
   names no test file or no assertion. If the plan has no plan check, or changed after it,
   `/handoff` offers to run the check or to hand the plan over unchecked.
7. Confirm the title, then close that session.
8. The hub runs the developer, the reviewer and the documenter, then pushes the branch and opens
   the PR.
9. The hub then watches the PR. It reruns a failed CI run once and sends CI failures and review
   comments to the developer.
10. Answer the hub in the control session. A question comes as a menu, and `go <id>` lifts a
    block.
11. When the hub says `ready to merge`, type `merge <id>`. The hub never merges on its own.

To get a browser notification when a job needs you, press `Notify me in the browser` on the board.

Don't edit a repo's checkout while its job runs. The hub works in that checkout, one job per repo
at a time.

## Requirements

- `git` and `python3`
- `gh` and `jq` for `pr-review`; `gh` and the `claude` CLI for `review-watch`
- Optional: a tracker (MCP server or CLI), an observability tool, `kubectl`, the Slack connector,
  and [Slack env vars](skills/review-watch/SKILL.md#settings) for `review-watch`. Skills skip
  what isn't available and say so.

## Project setup

Skills ask once for what they can't find. To skip the questions, add these to your project's
`CLAUDE.md`:

- tracker and project key
- related repos and where they're checked out
- environments, kube contexts, observability service names
- release model and feature-flag provider
- commit message convention

## My settings

My global setup, in [`settings/`](settings). Optional; the plugin doesn't load it.

- `CLAUDE.md`: response style, accuracy, code review, code style and shell rules. Copy to
  `~/.claude/CLAUDE.md`.
- `settings.json`: auto permission mode, a read-only allowlist, auto-mode rules, effort and UI
  preferences. Merge into `~/.claude/settings.json`.

## Agent hub

My orchestrator for headless Claude Code agents, in [`hub/`](hub). Optional; the plugin doesn't
load it.

- `hub.py`: a Python script with no model. It runs a developer, a reviewer and a documenter per
  job with `claude -p`, opens the PR, and watches CI and review comments until the PR is ready.
- `board.py`: a live status page on `http://127.0.0.1:8765`, with a search over past jobs, runs
  and reviews.
- `commands/`: `/hub` starts the hub and runs its commands; `/scope` writes a plan and has it
  checked; `/handoff` queues it.
- `agents/plan-checker.md`: the agent that checks a plan against the code. The hub queues a plan
  only after this plan check, unless you hand it over unchecked.
- `plan_check.py`: a hook that refuses to leave plan mode while the plan lacks the sections the
  agents need.
- `DESIGN.md`: the design and the decisions as built.

On GitHub the hub pushes the job's branch, opens the PR, reruns failed CI, rebases the branch on a
conflict, and posts the developer's replies to review comments under your account. It merges only
when you type `merge <id>`.

The hub and the board keep their data in `~/.claude/hub`: `state.json`, `events.log`, `runs/`,
`history.db` and `reviews.jsonl`. Don't delete `reviews.jsonl`. It holds the only copy of a review's
conclusion once Claude Code has deleted the review's transcript.

It needs `gh`, the `claude` CLI and Python 3.9; it uses the standard library only.
[Run the agent hub](#run-the-agent-hub) has the setup and the daily steps.

## License

[MIT](LICENSE)
