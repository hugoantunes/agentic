---
name: local-review
description: Review local, not-yet-pushed changes the way pr-review reviews a PR, prove or disprove every possible failure (locally, or read-only against the real environments), ask the user right away what only they can decide, apply and verify each fix in the working tree, then run the project's own quality gates and full test suite, so the user only reads the final diff, commits and pushes. Project-agnostic, it learns each repo's standards, gates and test command at run time. Posts nothing and never commits. With --plan it also checks each planned test; with --headless it runs in claude -p for an orchestrator, returns questions as needs_decision and commits its fixes.
argument-hint: "[low|medium|high|xhigh|max|auto] [path] [--branch] [--since <rev>] [--no-tests] [--plan <file>] [--headless]"
disable-model-invocation: true
effort: high
allowed-tools: Skill, Read, Edit, Write, Grep, Glob, AskUserQuestion, Bash(kubectl config get-contexts *), Bash(kubectl get *), Bash(kubectl describe *), Bash(kubectl logs *), Bash(git diff *), Bash(git status *), Bash(git log *), Bash(git show *), Bash(git blame *), Bash(git rev-parse *), Bash(git grep *), Bash(git ls-files *), Bash(gh search code *), Bash(gh issue view *), Bash(python3 -I ${CLAUDE_SKILL_DIR}/scripts/local_review.py *)
---

# Local review

Review the changes the user hasn't pushed, fix what the review finds, and prove the result with
the project's own gates and tests. The working tree is the only output: the user reads
`git diff <before> <after>`, then commits and pushes.

## Ground rules

- **Working tree only.** Never commit, stage, stash, reset, checkout, rebase or push, and post
  nothing to a code host, chat or issue tracker. The script's snapshots are unreferenced commits:
  they don't move HEAD, the index or any local branch. Its fetch of the default branch moves only
  that remote-tracking ref. The one exception: `--headless` commits this run's fixes (Headless
  mode).
- **The project's standards win.** Its instruction files, CI config and task runner decide how
  code is written and checked; the user's own `CLAUDE.md` fills the gaps. When the two conflict,
  follow the project and list the conflict in the report.
- **Change only what a finding or a failing check needs.** No drive-by refactors, renames or
  reformatting of lines nothing asked you to touch.
- **Change code with Edit or Write only**, never a shell script, heredoc or `sed -i`: Claude Code
  hooks fire only on Edit and Write, so a script edit skips the project's checks. The project's
  own formatters and generators are the exception.
- **Settled decisions stand.** When this conversation, or a plan doc the user points to
  (`--plan`), already decided something, a finding that would reverse it is a question for the
  user (step 4) naming the decision, and one the decision put out of scope is dropped with that
  reason.
- **Never weaken a gate to get green:** no new lint-suppression or type-ignore comments,
  skipped or expected-failure tests, baseline or exemption entries, or loosened config. The
  exception is an escape hatch the project's docs sanction for that exact case; name the doc in
  the report.
- **Gates and tests stay local.** Run what the project documents for local use, including
  starting its own services the documented way (its compose file, its recipe). No system
  installs, container runtime or OS setting changes, or deploys. A gate that needs a remote
  environment is "not run" with the reason.
- **Remote environments are read-only evidence.** To settle a finding, read the deployed
  reality: `kubectl get|describe|logs <args> --context <ctx>` (subcommand first, so the allow
  rules match) for config, env vars, images, jobs and errors; read-only database queries; the
  project's observability tool for logs, traces and error rates; HTTP GETs. Find contexts and namespaces in the project's docs, your memory of it,
  or `kubectl config get-contexts`. Start with staging; read production when the finding is
  about production data or config. Never mutate: no `kubectl
  apply|delete|patch|scale|rollout|edit`, no database writes, no queue publishes, no deploys.
  `kubectl exec` only runs a read-only command or query.
- **Report only what ran.** A gate or test you did not run is `not run — <reason>`, never a pass.
- **Keep it cheap.** Batch independent calls in one turn, read large files by section, and use
  the runner's quiet output flags (e.g. `-q --tb=short` for pytest, `--silent` for npm) so
  results stay small.

## 1. Scope and snapshot

Parse `$ARGUMENTS`: an effort level for `code-review` (none: `xhigh`, whatever the `effort:` line
in `## Size` says; `auto`: the level that `effort:` line gives), an
optional path that narrows the review (gates and tests still cover the whole change),
`--branch`, `--since <rev>` (review only the commits since `<rev>`, for a branch whose earlier
commits a previous run reviewed; gates and tests still cover the whole change),
`--no-tests`, `--plan <file>` (a plan whose `## Decisions` and `## Out of scope` are
settled, and whose `## Tests` the review checks), `--headless` (see Headless mode).

Run, from the repo you're working in (add `--repo <dir>` when the session's working directory is
outside it, `--branch` or `--since <rev>` when given):

```
python3 -I ${CLAUDE_SKILL_DIR}/scripts/local_review.py prepare
```

It snapshots the working tree, untracked files included, as the `before` commit and picks the
scope:

- uncommitted changes exist: those, against `HEAD`
- clean tree, unpushed commits: those, against the upstream
- `--since <rev>`: the commits since `<rev>`, plus uncommitted changes. If HEAD does not descend
  from `<rev>` (a rebase moved it), the scope is the whole branch, and the `scope:` line says so
- `--branch`, or clean with nothing unpushed: the branch since it left the default branch
- nothing: print its line and stop

The diff under review is `git diff <base> <before>` (append `-- <path>` when a path was given).
Unlike plain `git diff`, it includes untracked files. Use it everywhere a diff is needed,
including the hunks in `<file context>`. When the script notes unpushed commits outside the
scope, say so in one line.

`## Size` and `## Merge with <default>` feed the review rules in step 3. A `merge` finding's fix
needs a rebase, which this skill never does, so its status is `not applied — rebase onto
<default>` plus the exact edit (e.g. `down_revision = "<head on default>"`).

## 2. Learn the standards

The script's inventory lists instruction files (with their `##` headings), task-runner recipes,
hooks, the commands each CI job runs, and tool configs. From it, read:

- every listed instruction file and linked doc, by section, using the headings, and only the
  sections relevant to this change's language, layers and kind (tests, migrations, API, …);
- the directory instruction files listed for the changed paths, in full;
- the CI workflows that run on pull requests or pushes, enough to confirm what each gate runs.

Skip any file already in this conversation's context. Claude Code loads a directory's
`CLAUDE.md` on its own once you touch files under it. Memory you hold about this project counts
as standards (e.g. "tests run only in Docker").

Then keep a short working list in mind (not a file):

- **Conventions** the fixes must follow: naming, layering, error handling, test style, comment
  and docstring rules, import rules.
- **Gates**: CI check mapped to a local command, fastest first. Prefer the project's runner
  recipe (just, make, npm/pnpm/yarn script, tox, nox, cargo alias, …) over retyping the CI
  command, since recipes carry the project's config files and flags.
- **Full test suite**: command, prerequisites (services, env files, container memory), and the
  CI's parallelism flag.
- **Generated artifacts** CI checks for freshness, and the command that regenerates each.

Claude hooks listed under **Hooks** fire on their own when you edit; treat their complaints as a
failing gate.

## 3. Review

Review by `${CLAUDE_SKILL_DIR}/../pr-review/review-rules.md`, the same rules `pr-review` and
review-watch use for PRs, so a check added there reaches both. Run `code-review` with the level
(and path) from `$ARGUMENTS`, never `--comment` or `--fix`. Here:

- the target is the prep's `diff:` command, `git diff <base> <before>` (append `-- <path>` when
  a path was given), and its `files:` root is the working tree;
- the `standards` rules are the ones you read in step 2;
- add this to the `code-review` arguments, word for word: "End with your findings as text in your
  final message. Never call `StructuredOutput`: the caller can't see what you put there.";
- with `--plan`, pass the plan's path to every reviewer subagent with the target, so its
  decisions count as settled. After `code-review` returns, run the planned-test check in
  `${CLAUDE_SKILL_DIR}/plan-tests.md`. It lives here, not in the shared rules, so `pr-review`
  and review-watch stay unaffected;
- keep the verified findings for step 4 instead of posting them.

## 4. Apply

- **Settle every finding in this run.** This session fixes what the review finds, so the report
  leaves nothing open. Evidence settles a finding; when evidence can't, the user's answer does.
- **Prove each possible failure.** A **To confirm** that asks whether something breaks is not a
  question for the user: find out.
  - Locally first: write a test in the module's style that shows the failure, or run the code
    path with the project's tools.
  - When it turns on deployed state (env vars, config, data shape, a consumer's behavior, a
    worker or queue setup), check the remote environment read-only (ground rules) and cite what
    you ran.
  - It fails, or the evidence shows it would: it becomes a **Must fix**. Apply the fix and keep
    the test.
  - Running it, the evidence or re-reading the code shows it can't happen: drop it,
    `wrong: <evidence>`.
- **Ask the user right away what only they can answer** (with `--headless`, Headless mode
  decides how). Use `AskUserQuestion`, never the report. Ask the intent and settled-decision
  questions as soon as the review returns, and a second batch for anything the checks leave
  open; batch the questions known at the same time, up to 4 per call. A question is one of:
  - intent only the user knows;
  - a reversal of a settled decision, naming it;
  - a fix that changes a public interface, schema or migration, or reaches files far from the
    diff, offering the proposed fix;
  - a caller the fix would break and can't cover, naming its `path:line`;
  - a failure neither local nor remote checks could settle, naming what you ran and what blocked
    the rest.
  Each question stands on its own: the finding, its `path:line`, the evidence so far, and the
  options, recommended first. Keep working on the other findings while you wait. Then act on the
  answer: apply and verify the fix, or drop it as `user's call: <answer>`.
- Fix every **Must fix** and **Optional** finding.
- **Verify each fix before the next one.** Rerun the test that showed the failure; it must pass
  now. With no test, trace the failure scenario through the fixed code. A fix that doesn't clear
  its finding gets at most two more rounds; still failing: `not applied — <what failed>`.
- A finding stays **To confirm** in the report only when its question got no answer (dismissed,
  or a non-interactive run without `--headless`).
- Before each fix, re-read the surrounding code and follow the conventions list, so the fix reads
  like the rest of the module.
- Before a fix that removes, moves or makes conditional a call, or changes a signature or return
  value, run the `## Callers` check of `${CLAUDE_SKILL_DIR}/../pr-review/review-rules.md` on the
  fix. If a caller would lose the behavior, extend the fix to cover that caller, or ask the user,
  naming the caller's `path:line`.
- For a behavior-changing **Must fix** where the project expects tests, add a regression test in
  the module's existing style; when practical, watch it fail before applying the fix.
- Drop a finding, with a one-line reason, when re-reading shows it's wrong, when it sits in code
  the diff doesn't change (pre-existing: worth a ticket, not a fix here), or when a settled
  decision rules it out.
- A fix that changes a public interface, schema or migration, or reaches files far from the diff,
  needs the user's yes: ask with the proposed fix, and apply it only on yes.
- Run formatters only on in-scope files and files this run touched, never the whole repo, so
  unrelated churn stays out of the user's diff.

## 5. Gates

Run every gate that can run locally (lint, format check, types, import or smoke checks,
architecture or dependency checks), independent ones in parallel in one turn. For hooks: run
pre-commit-framework hooks with `pre-commit run --files <in-scope files>`; for plain git hook
scripts (husky, lefthook, `.git/hooks`), run the commands they call on the in-scope files, since
the scripts themselves check the index, which you don't touch.

- Fails on in-scope code (the diff or this run's fixes): fix and rerun that gate, at most two
  rounds per gate; still failing: report it with the error.
- Fails only outside the scope, judged by the file and line it points at: pre-existing; report,
  don't fix.
- Freshness check on a generated file: regenerate it with the project's command and list it under
  files to commit.
- Needs CI-only resources (secrets, remote services): `not run — CI-only`.

## 6. Tests

Skip with `--no-tests` (`Tests: not run — --no-tests`). Start after the gates, so the run sees
the final code.

- Run the full suite the way the project runs it locally, with its documented services, and the
  CI's parallelism flag when it works locally.
- Long runs: Bash with `run_in_background: true`, then wait for the completion notification. Do
  not poll.
- Read the outcome with one targeted search for the runner's summary line (e.g. pytest's final
  `passed`/`failed` line, jest's `Tests:` line, `go test`'s `ok`/`FAIL` lines), not `tail`: debug
  logging often fills the end of the output.
- The full suite can't run (prerequisite missing, environment won't start): run the touched
  modules' tests the documented way, and say exactly what ran and what blocked the rest.
- In-scope failure: fix it, rerun the failing tests and the fast gates; rerun the full suite only
  when the fix touched code shared beyond those tests. With `--headless`, always rerun it
  (Headless mode).
- Failure outside the scope: rerun that test alone once. Still failing: `pre-existing`; passing:
  `flaky`. Both are inferences; label them so.
- Record passed, failed and skipped counts, and the duration.

## 7. Report

Run the script's `snapshot` command (same `--repo` as before) for the `after` commit;
`git diff <before> <after>` shows only this run's changes:

```
python3 -I ${CLAUDE_SKILL_DIR}/scripts/local_review.py snapshot
```

Write `local-review-<branch>.md` (slashes in the branch name become `-`) to the session
scratchpad (or the system temp directory when there is none) with `Write`:

- Header: repo, branch, scope, base, before, after.
- Findings in the "Output format" of `${CLAUDE_SKILL_DIR}/../pr-review/review-rules.md`
  (groups, continuous numbering, finding blocks, `<file context>` from `git diff <base> <before>`,
  the closing `## Checked and clean` line). A failure scenario shown by a remote check cites the
  command or query. After each `</comment>`, add a status line:
  `Status: applied, verified by <test path | trace>`,
  `Status: applied on the user's answer "<answer>", verified by <test path | trace>`, or
  `Status: not applied — <what failed>`. A **To confirm** block exists only for an unanswered
  question and ends in it.
- `## Planned tests`: with `--plan` only, one line per `## Tests` item,
  `<item> · <path>::<name> · <as planned | missing | weaker | not run | passes on base>`. Each
  verdict but `as planned` is also a finding above.
- `## Asked`: one line per question, `<question> → <answer> → <applied | dropped>`.
- `## Dropped`: one line per dropped finding, `<claim> · path:line · <reason>`, where the reason
  is `wrong: <evidence>`, `pre-existing`, `ruled out by <decision>`, or `user's call: <answer>`.
  Dropped findings get no block in the groups above.
- `## Gates`: each gate, its command, and `pass`, `fail` with the error, `pre-existing`,
  `regenerated`, or `not run — <reason>`.
- `## Tests`: command, counts, duration, and each failure with its status.
- `## Files to commit`: `git diff --name-status <before> <after>`.
- `## Conflicts with the user's CLAUDE.md`: only when there are any.

Print to the terminal only:

```
<n> fixes applied — `git diff <before> <after>` shows only this run's changes
1. <claim> — applied, verified by trace (`path:line`)
2. <claim> — applied, verified by test (`tests/path`)
3. <claim> — applied on the user's answer, verified by trace (`path:line`)
Asked: <n> — <question → answer, one line each>
Unanswered: <only when any — the question>
Dropped: <n> — <reasons, one line>
Gates: <name> pass, <name> pre-existing (<one line>), <name> not run (<why>)
Tests: <passed> passed, <failed> failed, <skipped> skipped in <duration> (<command>)
Report: <absolute path>

Commit message:
<subject line>

- <bullet>
```

The commit message covers everything the user is about to commit (their change plus this run's
fixes). Follow the commit convention the user's or the project's instructions define (their
`CLAUDE.md`, `CONTRIBUTING`, a commitlint config, or the style of recent `git log` subjects);
with none, use Conventional Commits. When the convention includes a ticket key and the branch
name carries one, take it from the branch, uppercased (`abc-123-fix-login` → `ABC-123`); when the
convention needs one and the branch has none, leave a `<TICKET>` placeholder and say so. With no
findings, the first line is `No findings — checked <what>`, and the gates and tests still run.

## Headless mode

`--headless` runs this review in `claude -p`, started by an orchestrator (the hub) as the step
between the developer and the pull request, usually as `--branch --headless --plan <file>`.
A later round of the same job comes as `auto --since <rev> --headless --plan <file>`: the
earlier commits are reviewed, so review only the new ones, at the effort their size gives.
Nobody reads this conversation while it runs: the run's last message is its result, and every
question goes there. Steps 1 to 7 apply, with these changes:

- **Never call AskUserQuestion.** Collect every question step 4 would ask, each as
  one `questions` object (Result). Settle every other finding first. Then, before step 5, end the run with
  `needs_decision`. The hub writes the user's answer under the plan's `## Decisions` and resumes
  this session with it. Act on each answer as step 4 says, then run steps 5 to 7. No
  **To confirm** block reaches the report.
- **Behavior the branch chose on purpose is the user's call.** A fix that reverses behavior the
  branch pins on purpose, where the plan doesn't settle it, is a step 4 question that names both
  behaviors. The branch pins a behavior when a test it adds asserts it or a commit bullet
  states it.
- **Work for the developer.** A finding left `not applied`, or an in-scope gate or test still
  failing after its rounds, goes back to the developer: end with `needs_fix` and list each one
  in `fix_requests`.
- **A prerequisite that won't start.** When something outside the work stops a gate or the full
  suite (the container runtime, a port another stack holds, the network), don't fall back to the
  touched modules' tests: end with `blocked`. The hub resumes this session when it clears.
- **The final tree is what passed.** Nobody reads the diff before the hub pushes, so step 6's
  shortcut doesn't apply: if any file changed after the full suite started, rerun the gates and
  the full suite once on the final tree before the commit. A narrow fix is no reason to skip
  the rerun, and a run of the touched modules doesn't replace it. Run the suite with the
  project's command and no extra flags. If that rerun fails in scope after
  its rounds, end with `needs_fix`.
- **Commit the fixes** when the run ends with `done` or `needs_fix`, after the step 7 snapshot.
  When it ends with `needs_decision` or `blocked`, leave them uncommitted: the hub resumes this
  same session on this tree.
  - Stage only the files `git diff --name-only <before> <after>` lists, by path. Never push,
    amend, rebase, reset or switch branches: the hub pushes.
  - Subject: the prefix of the plan header's `title` (`fix/ABC-123:`, or `fix:` with no ticket)
    and the main fix. Body: one `- ` bullet per applied fix that changes behavior, written for
    the pull request, because the hub builds the PR body from these lines. No bullets for
    fixes that only touch tests, types or style.
  - No commit when the run changed nothing.
- **Result.** Write the report file as step 7 says. The run's last message is the result, not
  the terminal summary. With a JSON schema (`--json-schema`), fill it. Without one, print a
  single JSON object with these fields:

```json
{
  "status": "done | needs_fix | needs_decision | blocked | failed",
  "summary": "<one line under 200 characters: what this run did, or why it stopped>",
  "questions": [{"question": "<what to decide: the finding and its path:line>", "evidence": "<what you found and ran>", "options": [{"label": "<1 to 5 words>", "effect": "<what you will do, and what changes>"}], "recommended": "<an option's label>"}],
  "fix_requests": [{"claim": "<finding>", "location": "<path:line>", "evidence": "<what failed, and the command>", "fix": "<what the developer must change>"}],
  "blocked_on": "<what is down and the command that showed it>",
  "planned_tests": [{"item": "<plan item, short>", "test": "<path>::<name>", "verdict": "as planned | missing | weaker | not run | passes on base", "status": "ok | applied | not applied"}],
  "commits": ["<short sha> <subject>"],
  "gates": [{"name": "<gate>", "result": "pass | fail: <error> | pre-existing | regenerated | not run: <reason>"}],
  "tests": "<passed> passed, <failed> failed, <skipped> skipped in <duration> (<command>), or not run: <reason>",
  "full_suite_on_final_tree": "ran | not run",
  "report": "<absolute path of the report file>"
}
```

- `done`: every finding is applied or dropped, the gates and the full suite pass or are
  pre-existing on the tree that is committed, and the fixes are committed.
  `full_suite_on_final_tree` is `ran` only when the full suite's last run started after the
  last file change. The hub parks a `done` job that says `not run`.
- A question: the hub shows it as a menu and records the picked option's `effect` as the
  decision. `options` holds 2 to 4. `label` names the choice in words, never a letter, and
  `effect` says what you will do and what changes for the code's users. `recommended` is the
  label of the option you would pick. Don't hand the user a task inside a question.
- `needs_fix`: `fix_requests` holds what the developer must change. The fixes that worked are
  committed.
- `needs_decision`: `questions` holds what only the user can answer.
- `blocked`: `blocked_on` names what is down.
- `failed`: the plan or the repo can't be read, or the prep script fails.

Leave a field empty (`[]` or `""`) when it doesn't apply.
