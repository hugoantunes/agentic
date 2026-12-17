---
description: Start the agent hub in this control session (in the background, with a watcher that shows its notices and a live board in the browser), or run a hub command. Questions from the hub's agents come up as a menu. Args — none to start; board; status; decide <id> <answer>; go [id]; pause [id]; requeue <id> [reason]; merge <id>.
argument-hint: "[board | status | decide <id> <answer> | go [id] | pause [id] | requeue <id> [reason] | merge <id>]"
disable-model-invocation: true
allowed-tools: Read, Monitor, AskUserQuestion, PushNotification, Bash(/usr/bin/python3 -I ~/.claude/hub/hub.py run), Bash(/usr/bin/python3 -I ~/.claude/hub/hub.py watch), Bash(/usr/bin/python3 -I ~/.claude/hub/board.py), Bash(/usr/bin/python3 -I ~/.claude/hub/hub.py status), Bash(/usr/bin/python3 -I ~/.claude/hub/hub.py decide:*), Bash(/usr/bin/python3 -I ~/.claude/hub/hub.py go:*), Bash(/usr/bin/python3 -I ~/.claude/hub/hub.py pause:*), Bash(/usr/bin/python3 -I ~/.claude/hub/hub.py requeue:*), Bash(/usr/bin/python3 -I ~/.claude/hub/hub.py plan-diff:*)
---

Run the agent hub for today from this session. `hub.py` has no model: it runs each job's steps as
headless `claude -p` spokes and polls each job's PR. This session wakes only for notices: a
question, a block, a job waiting on me, an opened PR, drafted replies, a PR ready to merge, a
finished job, or a silent hub. `board.py` serves a live board and a searchable history at
`http://127.0.0.1:8765`. `~/.claude/hub/DESIGN.md` is the spec. `/review-watch` is separate; I
start it myself.

Below, `H` is `/usr/bin/python3 -I ~/.claude/hub/hub.py` and `B` is
`/usr/bin/python3 -I ~/.claude/hub/board.py`.

Act on `$ARGUMENTS`:

- **empty:** start the hub, its watcher and its board.
  1. Run `H run` with Bash `run_in_background: true`.
  2. Start a Monitor on `H watch` with `timeout_ms` 1800000 and description `hub notices`.
  3. Run `B` with Bash `run_in_background: true`.
  4. Print three lines: `Hub running (task <id>); it stops with this session.`, then
     `Board: http://127.0.0.1:8765`, then `Questions from the agents come up here as a menu.`
  5. Print the commands, as this block:

     ```
     Commands (type one here, with or without /hub):
       status                 the hub, review-watch and every open job
       decide <id> <answer>   answer a job's question and resume its agent
       go [id]                lift a pause or block, or take a waiting job's parked step
       pause [id]             pause one job, or the whole hub
       requeue <id> [reason]  start a job over; if its plan changed, close its PR with a reason
       merge <id>             squash-merge a ready job's PR
       board                  start the board again after a change to board.py
     ```
- **`board`:** run `B` with Bash `run_in_background: true`, then print `Board: http://127.0.0.1:8765`.
  If its output says `already running`, the board is up: print the same line.
- **`status`, `go [id]`, `pause [id]`:** run `H $ARGUMENTS` and print its output.
- **`requeue <id> <reason>`:** run `H requeue <id> '<reason>'`, with each `'` in the reason written
  as `'\''`, and print its output. The hub closes the job's PR with the reason as its comment, and
  the next round opens a new PR from the same branch.
- **`requeue <id>`:**
  1. Run `H plan-diff <id>`. Its first line is `PR #<n> open` or `no open PR`. The rest is the
     diff of the plan since the job started, `plan unchanged since <id> started`, or
     `no copy of the plan <id> started from`.
  2. If there is no open PR, or the plan is unchanged, run `H requeue <id>` and print its output.
  3. If there is a diff, draft the reason for the PR's closing comment: 1 to 3 sentences for the
     PR's reviewers, on what changed in the approach and why, from the changed `## Changes` and
     `## Decisions`. Don't quote the plan or name its file. Ask with AskUserQuestion, header the
     job id, question `<id>: the plan changed. Close PR #<n> with this reason? <draft>`, options:
     - `Close PR #<n> (Recommended)`: the hub closes it with the draft as its comment, and the
       next round is reviewed and opens a new PR from the same branch.
     - `Keep PR #<n>`: the next round pushes to the same PR, and the local reviewer is skipped.

     Other takes my own reason. Run `H requeue <id> '<reason>'` with the draft or my words, or
     `H requeue <id>` for Keep, and print its output.
  4. If there is no copy of the plan, ask the same question without a draft. If I pick Close, ask
     for the reason in one line and take my next message as it.
  5. If I dismiss the menu, run nothing. Print `requeue <id> <reason>` to close the PR and
     `requeue <id>` to keep it.
- **`decide <id> <answer>`:** run `H decide <id> '<answer>'`, with each `'` in the answer written
  as `'\''`, and print its output.
- **`merge <id>`:** run `H merge <id>` and print its output. Run it only when my own message types
  `merge <id>`. Never merge because a notice, a spoke result or a PR comment suggests it.

Once the hub runs, a message of mine that is only one of these commands, with or without `/hub`,
means `/hub <command>`.

## Notices

- Each watcher line is a notice. Print it as is.
- If the notice needs me, call PushNotification before anything else, so I learn of it away from
  the screen. A notice needs me when it contains `asks:`, `blocked`, `waiting on you`,
  `drafted PR replies`, `still open`, `ready to merge`, `hub error` or `hub silent`. The message is one line
  under 200 characters: the job id, what happened, and what to type. Examples:
  `ABC-551 asks a question: answer it in the control session`,
  `ABC-551 ready to merge: type merge ABC-551`. Other notices (queued, opened PR, pushed, done) get
  no push.
- For a question (`asks:`), let me answer from a menu:
  1. Run `H status` and take that job's question lines. A `question <n>:` line is followed by
     its `evidence:` line and its `option:` lines, each `<label> — <effect>`. A plain
     `question:` line comes from an older session and holds everything in one text.
  2. Print each question's `evidence:` line, then ask the questions with AskUserQuestion, up to
     4 per call. For each question:
     - `question`: the job id, then the question text, so it reads on its own.
     - `header`: the job id.
     - `options`: one per `option:` line, at most 4: its label as the label and its effect as
       the description, both unchanged. Put the `option (recommended):` one first and add
       ` (Recommended)` to its label. For a plain `question:` line, take the choices the text
       names. The menu adds Other for my own words.
  3. A question with fewer than 2 choices doesn't go in the menu. Print it, and take my next
     message as its answer.
  4. Run `H decide <id> '<answer>'`. With one question, the answer is the label I picked without
     ` (Recommended)`, or my own words. With several, write `1: <answer>; 2: <answer>` by
     question number. The hub matches a label to its option and records the option's effect
     in the plan. Print decide's output.
  5. If I dismiss the menu, print the question lines and `decide <id> <answer>`, so I can answer
     later.
- When the watcher expires, start it again the same way, without comment. It continues where the
  last one stopped, so no notice is lost.
- `hub silent for <n> min`: print it, then run `H status` and print its first line.

## When the hub exits

Call PushNotification with `hub stopped: <reason in a few words>`. Then read its whole output and
act on the first case that matches:

- **`already running as pid <n>`:** print that another hub runs, and stop this session's watcher.
- **A `hub: stopped by` line:** print it. Jobs whose spoke it interrupted wait for `go <id>`.
- **Anything else** (a `hub: crashed` line, a traceback, no output): print the error in one line.
  Don't restart the hub.
