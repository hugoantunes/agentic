---
name: review-watch
description: Watch for PRs that need your review and review each one with pr-review in its own headless Claude Code session. Every 10 minutes it queues your GitHub review requests (yours and your teams', in any repo) and, optionally, PR links posted in a Slack channel; retries reviews that fail, pauses on spend limits, and reports each review's start and verdict by Slack DM or in its output. Runs in this session until midnight, or one cycle with --once. Never approves.
argument-hint: "[--once] [--slack-channel <id>] [--workdir <dir>] [--review-skill </skill>] [--budget <usd>] [--dry-run]"
disable-model-invocation: true
allowed-tools: Read, Bash(python3 -I ${CLAUDE_SKILL_DIR}/scripts/poll.py *), Bash(python3 -I ${CLAUDE_SKILL_DIR}/scripts/notify.py *)
---

# Review watch

`poll.py` polls without the model and runs each review in its own headless `claude -p` session,
so this session never wakes for a PR and its context stays small. Each cycle:

- queues the open, non-draft PRs requesting your review or your teams' (`review-requested:@me`),
  in any repo `gh` can read, cloned or not, plus the PRs linked in the Slack channel when one is
  set, skipping PRs whose current head you already reviewed;
- reviews the queue one PR at a time with `pr-review <effort> <url> --approve`, at the effort
  local-review's size tiers name (weighted added lines: under 200 `medium`, under 600 `high`,
  else `xhigh`; tests count a quarter, lockfiles and snapshots nothing), and at least `high` when
  the PR touches auth, audit, migration, event, task or worker code. The tiers and the review
  rules live in local-review and pr-review, so the watcher picks up every change to them;
- retries a review that ends without a verdict on later cycles, up to 3 attempts; one that hits
  `--budget` is not retried; a spend or usage limit pauses the queue until it resets;
- skips a PR whose Slack request carries someone else's 👀 (they are reviewing it), checked right
  before each review; the poster's 👀 and yours don't count, and a PR requested only on GitHub
  has no message to check.

It reports each review's start and its verdict (with any earlier **Must fix** findings the
review withdrew), a review that gives up, is skipped or pauses, 3 failed cycles in a row, and every exit on
a signal, a crash, or at midnight, naming what is still queued. The queue lives in the state
file, so a restart picks it up.

## Start

1. With `--dry-run` in `$ARGUMENTS`: run `python3 -I ${CLAUDE_SKILL_DIR}/scripts/poll.py $ARGUMENTS`
   in the foreground, print its output (the reviews it would run, the queue, or why it failed),
   and stop.
2. With `--once` in `$ARGUMENTS`: run the same command in the foreground and print its last line.
3. Otherwise run the same command with Bash `run_in_background: true`, and print one line: the
   background task id, and that it polls every 10 minutes until midnight and stops with the
   session.

## When the poller exits

The script has already reported its exit (the notice names the reason and the queue). Read its
whole output and act on the first case that matches:

- **`already running as pid <n>`:** print that another poller already watches.
- **`Review watcher ended for the day` or `stopped by`:** print that line.
- **Anything else** (an `error:` line, a traceback, no output): print the error in one line and,
  when it names a missing setting below, which one to set. Do not restart.

## Settings

Needs `gh` (authenticated) and `claude` on `PATH`. Reviews run from the directory the session
started in, or `--workdir`. Repos without a local clone still get reviewed: pr-review prepares
them from a bare cache clone and checks consumers with `gh search code`. Starting where your repos
are checked out lets it reuse those clones.

Slack is optional. Read from the environment:

- `REVIEW_WATCH_SLACK_BOT_TOKEN`: bot token with `chat:write`, plus `channels:history` (or
  `groups:history` for a private channel) to watch a channel the bot was invited to.
- `REVIEW_WATCH_SLACK_USER_ID`: your Slack member ID; notices go to the bot's DM with you, and
  your own 👀 on a request never counts as someone else claiming it.
- `REVIEW_WATCH_SLACK_CHANNEL`: channel ID to watch for PR links, instead of `--slack-channel`.
- `REVIEW_WATCH_SLACK_USER_TOKEN`: user token with `reactions:write`, to put your 👀 on the
  message that asked for a review while it runs.

Without them, notices go only to the script's output. Reviews never see these variables.

State lives in `$XDG_STATE_HOME/review-watch` (default `~/.local/state/review-watch`).
