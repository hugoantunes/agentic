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
| `prepare-release` | Cuts a release candidate, checks each ticket in it on staging, and says go or no-go | One rc tag, pushed after you say go. Staging test data, deleted after. Never tags prod |
| `release-notes` | Writes release notes from what actually runs in production | DM to yourself on Slack, or printed |
| `review-watch` | Runs `pr-review` on each PR that requests your review, until midnight | One `COMMENT` review per PR, $15 cap each. Never approves |
| `weekly-eval` | Compares a week of the agent hub's merged jobs with the week before and proposes at most one workflow change | One private report under the hub home. No posts or repo edits |

```
/agentic:ticket-brief ABC-123
/agentic:pr-review 42 [--no-comment] [--approve]
/agentic:local-review [--no-tests]
/agentic:tdd-ticket ABC-123
/agentic:prepare-release [1.4.1]
/agentic:release-notes [2026-W42]
/agentic:review-watch [--slack-channel C0123456789] [--dry-run]
/agentic:weekly-eval [2026-W51]
```

The plugin also adds the **Review Responder** output style (pick it with `/output-style`): it
checks each PR review comment before acting on it and drafts paste-ready replies.

## How to

### Work one ticket

One session per ticket, always the same four steps:

1. Run `/ticket-brief ABC-123`. It gathers the ticket, its links and the code they touch.
2. Run `/scope ABC-123`. It writes the plan with you, then a separate agent checks the plan
   against the code.
3. Run `/handoff ABC-123`. It queues the plan for the [agent hub](#agent-hub), which builds it,
   reviews the change and opens the PR.
4. Close the session.

- With no ticket, skip step 1 and tell `/scope` what to build.
- If plan mode asks "Ready to code?", press Esc. "Yes" starts coding in that session.
- Without the hub, run `/agentic:tdd-ticket ABC-123` after the brief, then `/agentic:local-review`.

### Review a PR

1. Run `/agentic:pr-review 42`. It posts the findings as one `COMMENT` review.
2. To read the findings without posting them, add `--no-comment`.
3. To review each PR that requests your review, run `/agentic:review-watch`.
4. To answer the comments on your own PR, pick the Review Responder output style with
   `/output-style`.

### Cut a release

1. Run `/agentic:prepare-release`. It shows the next rc tag, the tickets in it and a staging
   check plan per ticket.
2. Say "push it". It pushes the rc tag and waits until every staging pod runs it.
3. Run your critical flow on staging when it asks. Its agents run the other checks.
4. Read the go/no-go report. It ends with the prod tag command, which you run yourself.

- With no version, it takes the last prod tag plus one minor. For a hotfix, pass the version.
- It asks once for the deploy chain, staging access and test fixtures. See
  [Project setup](#project-setup).

### Run the agent hub

1. Open one session, the control session, and type `/hub`. It starts the hub and a board at
   `http://127.0.0.1:8765`. The hub stops when this session ends.
2. Work each ticket in its own session, as in [Work one ticket](#work-one-ticket).
3. Answer the hub in the control session. A question comes as a menu, and `go <id>` lifts a block.
4. When the hub says `ready to merge`, type `merge <id>`. The hub never merges on its own.

Don't edit a repo's checkout while its job runs. The hub works in that checkout, one job per repo
at a time. [Set up the hub](#set-up-the-hub) has the one-time setup.

### Evaluate a week

1. After the week ends, run `/agentic:weekly-eval`. For an earlier week, pass it, such as `2026-W51`.
   It compares the hub's merged jobs with the week before.
2. Read the evidence and decide whether to try the proposed change. The skill changes nothing itself.
3. Run it again the next week. It checks the last proposed change against the new jobs.

Reports stay in `~/.claude/hub/evaluations/`, or under `HUB_HOME` if you set it. To add your own weekly
questions, write them in `prompt.md` in that folder.

## Requirements

- `git` and `python3`
- `gh` and `jq` for `pr-review`; `gh` and the `claude` CLI for `review-watch`; `gh` for
  `prepare-release`, plus `kubectl` if staging runs on Kubernetes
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
- for `prepare-release`: the deploy chain from a tag to staging, the staging write tool, test
  fixtures, and the critical flow you run by hand
- commit message convention

## My settings

My global setup, in [`settings/`](settings). Optional; the plugin doesn't load it.

- `CLAUDE.md`: response style, accuracy, code review, code style and shell rules. Copy to
  `~/.claude/CLAUDE.md`.
- `settings.json`: auto permission mode, an allowlist of read commands, auto-mode rules, effort
  and UI preferences. Merge into `~/.claude/settings.json`.
  - Some allowed commands have flags that run a program or write a file: `git grep -O`,
    `git fetch --upload-pack`, `git diff|log|show --output` and `tar --use-compress-program`.
    Deny rules block these flags as written.
  - Git also accepts abbreviated long options, such as `--upload` for `--upload-pack`. The deny
    rules don't catch those, so the allowlist is not a read-only boundary.

## Agent hub

My orchestrator for headless Claude Code agents, in [`hub/`](hub). Optional; the plugin doesn't
load it. It takes a plan from `/handoff` to a PR that is ready to merge.

- `hub.py`: a Python script with no model. It runs a developer, a reviewer and a documenter per
  job with `claude -p`, opens the PR, and watches CI and review comments until the PR is ready.
- `board.py`: a live status page on `http://127.0.0.1:8765`, with a search over past jobs, runs
  and reviews, and a browser notification when a job needs you.
- `commands/`: `/hub` starts the hub and runs its commands; `/scope` writes a plan and has it
  checked; `/handoff` queues it.
- `agents/plan-checker.md`: the agent that checks a plan against the code. The hub queues a plan
  only after this plan check, unless you hand it over unchecked.
- `plan_check.py`: an optional hook that refuses to leave plan mode while the plan lacks the
  sections the agents need. `DESIGN.md` describes its settings entry.
- `DESIGN.md`: the design and the decisions as built.

On GitHub the hub pushes the job's branch, opens the PR, reruns failed CI, rebases the branch on a
conflict, and posts the developer's replies to review comments under your account. It merges only
when you type `merge <id>`.

The hub and the board keep their data in `~/.claude/hub`. Don't delete `reviews.jsonl` there. It
holds the only copy of a review's conclusion once Claude Code has deleted the review's transcript.

The board shows only the reviews that ran in `~/projects`. To see review-watch's reviews there, start
review-watch from `~/projects`, or give it `--workdir ~/projects`.

### Set up the hub

The hub needs `gh`, the `claude` CLI and Python 3.9; it uses the standard library only. From a
clone of this repo:

1. Run `cp -R skills ~/.claude/`. The hub calls `/tdd-ticket` and `/local-review` by these names,
   so the plugin install is not enough.
2. Run `cp -R hub ~/.claude/hub`.
3. Copy `hub/commands/*.md` to `~/.claude/commands/`.
4. Copy `hub/agents/plan-checker.md` to `~/.claude/agents/`.
5. In the three command files and in `~/.claude/hub/prompts/plan-check.md`, replace `~` with the
   absolute path of your home folder. `~` in `allowed-tools` is untested.
6. Run `python3 -I ~/.claude/hub/test_hub.py`. Every test must pass.

Two settings are optional:

- If the `claude` CLI is not at `~/.local/bin/claude`, set the `HUB_CLAUDE` environment variable
  to its path.
- If a repo keeps database migrations, name their folder in `~/.claude/hub/repos.json`, for
  example `{"acme/widgets": {"migrations": "db/versions"}}`. The hub then rebases a PR when the
  base branch gains a migration.

## License

[MIT](LICENSE)
