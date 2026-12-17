---
description: Hand a plan to the agent hub, from the planner session or the control session — propose the commit and PR title, write the plan header, and queue the job. Args — optional ticket key, optional plan file.
argument-hint: "[TICKET-KEY] [plan file]"
disable-model-invocation: true
allowed-tools: Read, Grep, Glob, Agent, AskUserQuestion, Bash(git rev-parse:*), Bash(git log:*), Bash(/usr/bin/python3 -I ~/.claude/hub/hub.py enqueue:*), Bash(/usr/bin/python3 -I ~/.claude/hub/hub.py stamp:*)
---

Hand a plan to the agent hub. The hub runs the developer, reviewer and documenter, then opens the
PR. `~/.claude/hub/DESIGN.md` is the spec. Running `/handoff` is my approval of the plan: it
doesn't matter whether plan mode's "Ready to code?" dialog was approved, rejected or dismissed.
Never implement the plan in this session.

1. **Plan.** Take the first that applies:
   1. a plan file path in `$ARGUMENTS`;
   2. the file plan mode saved in this session under `~/.claude/plans/`;
   3. the newest file in `~/.claude/plans/` whose first heading names the ticket key.

   If none applies, or several files name the key, ask me with AskUserQuestion, listing the
   newest plans by first heading.
2. **Format.** Read the plan against `~/.claude/hub/prompts/plan-format.md`.
   - If it has no `## Tests`, `## Decisions` or `## Out of scope` section, stop and name the
     missing section: the developer implements `## Tests` as written, and the agents treat the
     other two as settled.
   - If a `## Tests` item names no test file or doesn't say what the test asserts, stop and
     name the item.
   - If a step creates a branch, commits, pushes or opens a pull request, say which one in one
     line and go on: the hub does those, and the developer skips them.
3. **Repo.** Run `git rev-parse --show-toplevel` in this session's working directory. If it fails,
   or the plan changes a different repo, ask me for the repo path.
4. **Title.** Propose the commit, PR and squash title:
   - With a ticket: `<type>/<KEY>: <subject>`. The key is the ticket key in `$ARGUMENTS`,
     uppercased. With none, use the key the plan's first heading names, if it names one.
   - With no ticket: `<type>: <subject>`. Never invent a key.
   - `<type>`: `fix`, `feat`, `refactor`, `chore`, `docs`, `test`, `perf`, `build` or `ci`, by
     what the plan changes.
   - `<subject>`: one line that says what changes for the code's users, in the style of the
     repo's recent subjects (`git log --format=%s -15`).

   Ask with AskUserQuestion: the recommended title first, one alternative second. I can type my
   own as Other.
5. **Queue.** Run
   `/usr/bin/python3 -I ~/.claude/hub/hub.py enqueue --plan <plan> --repo <repo> --title '<title>'`.
   Write each `'` in the title as `'\''`.
6. **Plan check.** The script refuses a plan that has no plan check, or that changed after its
   check. `/plan-job` records the check; a plan written without it has none. If the script
   refuses for one of these two reasons, ask with AskUserQuestion. The header is `Plan check`,
   the question is the script's message, and the options are:
   - `Run the plan check (Recommended)`: follow `~/.claude/hub/prompts/plan-check.md` with the
     plan and the repo of steps 1 and 3, then run the command of step 5 again.
   - `Hand over unchecked`: run the command of step 5 again with `--unchecked` added.

   If I dismiss the menu, queue nothing.
7. **Report.** Print the script's output as is, then one line: close this session. If the script
   fails for another reason, print its message and stop.
