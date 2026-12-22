# Plan format for the agent hub

A plan handed over with `/handoff` is the spec for the developer, the documenter and the reviewer.
They run headless and can't ask the planner anything. Each behavior the plan leaves open comes
back to the user as a question, so settle it here.

## Sections

`/handoff` stops when `## Tests`, `## Decisions` or `## Out of scope` is missing. The hub queues
a plan only after its plan check: `/scope` runs it, and `/handoff` runs it when it is missing
(see `plan-check.md`).

- `## Context`: the problem, and the code that causes it as `path:line`.
- `## Decisions`: a numbered list. Each item is one settled choice and its reason. Write each
  choice so it reads one way only: name the input and the result, such as "`\"\"` clears the
  part; `null` clears it too". The agents never reopen an item.
- `## Out of scope`: what this change must not touch. Write `None.` when there is nothing.
- `## Implementation`: one subsection per file or step, with the change to make. Line numbers
  are hints, because code moves. For each new function, class or dependency, name the existing
  code it reuses as `path:line`, or write that none exists.
- `## Tests`: a numbered list, one behavior per item. Each item gives:
  - the test file, and the test name when it matters;
  - what the test asserts, with exact values (status code, message, arguments);
  - its kind: new, changed, deleted, or unchanged on purpose.
- `## Verification`: the commands that prove the change. Mark each manual or post-merge step.

## Rules

- Every behavior the change sets is in `## Decisions` or `## Tests`. That includes the edge
  cases: empty values, `null`, legacy data, and what stays as it is today.
- Check each planned change against the existing tests of that code. If a planned change
  contradicts an existing test, the plan says which one changes.
- Plan the smallest complete change. For each piece of new code, take the first option that
  fully works:
  1. If nobody asked for it, leave it out and list it under `## Out of scope`.
  2. If the codebase has a helper or pattern for it, use that.
  3. If the standard library does it, use that.
  4. If an installed dependency does it, use that. Never add a dependency for a few lines.
  5. Otherwise, plan the minimum code that works.
- Don't plan an abstraction, wrapper, option or config nobody asked for.
- Leave out branch, commit, push and pull request steps: the hub does those.
- Leave out the YAML header: `/handoff` writes it.
