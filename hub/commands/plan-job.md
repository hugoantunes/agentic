---
description: Plan one job for the agent hub — write the plan with me in plan mode, in the hub's plan format, then have a separate agent check it and record the check, so /handoff can queue it. Args — optional ticket key, optional words on what to build.
argument-hint: "[TICKET-KEY] [what to build]"
disable-model-invocation: true
allowed-tools: Read, Grep, Glob, Agent, AskUserQuestion, EnterPlanMode, Bash(git rev-parse:*), Bash(git symbolic-ref:*), Bash(git log:*), Bash(git show:*), Bash(git grep:*), Bash(/usr/bin/python3 -I ~/.claude/hub/hub.py stamp:*)
---

Write the plan for one hub job with me, check it, and leave it ready for `/handoff`. The hub's
developer, reviewer and documenter build it headless and can't ask me anything, so the plan must
settle each behavior. `~/.claude/hub/DESIGN.md` is the spec. Never implement the plan in this
session.

1. **Plan mode.** If this session is not in plan mode, call EnterPlanMode. If that tool is not
   available, ask me to switch to plan mode and stop.
2. **Format.** Read `~/.claude/hub/prompts/plan-format.md` and follow it.
3. **Job.** Take what to build from `$ARGUMENTS` and from this session: a ticket brief or my own
   words. If `$ARGUMENTS` names a ticket key and this session holds nothing about that ticket,
   ask me to run `/ticket-brief <KEY>` or to describe the job, and stop.
4. **Code.** Read the code on the base branch, not in the checkout: another job's branch may be
   checked out. `git symbolic-ref --short refs/remotes/origin/HEAD` names the base. Read a file
   with `git show origin/<base>:<path>` and search with `git grep -n <pattern> origin/<base>`.
5. **Plan.** Write the plan in the plan file. Its first heading is `# <KEY>: <subject>` with a
   ticket and `# <subject>` without one. When the job leaves a behavior open, ask me with
   AskUserQuestion, the recommended choice first, and record my answer under `## Decisions`.
   Never pick silently.
6. **Check.** Follow `~/.claude/hub/prompts/plan-check.md`, with the repo of this session's
   working directory (`git rev-parse --show-toplevel`).
7. **Report.** Print the plan file's path, the output of the `stamp` command, and the line
   `Type /handoff [KEY] to queue it.` Don't call ExitPlanMode: `/handoff` is my approval, and
   "Ready to code?" would start the work in this session.
