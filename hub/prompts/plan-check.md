# Plan check: how to run it

`/plan-job` and `/handoff` follow these steps. A separate agent, `plan-checker`, reads the plan and
the code with no context from the planner and returns each behavior the plan leaves open. Its
checklist is in `~/.claude/agents/plan-checker.md`. The hub queues a plan only when its check is
recorded and the plan has not changed since.

Below, `H` is `/usr/bin/python3 -I ~/.claude/hub/hub.py`.

1. **Start the checker.** Call the Agent tool with `subagent_type` `plan-checker`. Its prompt is
   two lines and nothing else: `Plan: <absolute plan path>` and `Repo: <absolute repo path>`.
   Don't add a summary of the plan or of the code: it must read both without your view of them.
   If the Agent tool has no `plan-checker` type, stop and tell me that
   `~/.claude/agents/plan-checker.md` is missing or was added after this session started.
2. **Confirm each open item.** Open the `path:line` of the item's evidence. If the code
   contradicts the item, drop it and tell me which item and why, in one line.
3. **Ask me the items that hold.** Use AskUserQuestion, up to 4 items per call. The question is
   the item's question, so it reads on its own. The header is `Plan check`. The options are the
   item's options, unchanged, the recommended one first with ` (Recommended)`. Other takes my
   own words.
4. **Write each answer into the plan.** A choice goes under `## Decisions` as a new numbered item
   with its reason. A missing or changed test goes under `## Tests`, in the format of
   `~/.claude/hub/prompts/plan-format.md`.
5. **Check again only when the tests or the implementation changed.** If step 4 changed
   `## Tests` or `## Implementation`, start the checker once more, the same way, and repeat steps
   2 to 4. Never start it a third time: list the items still open and ask me whether to record
   the check as it is.
6. **Record the check.** Run `H stamp --plan <plan path>` and print its output. The record holds
   the plan's text as it is now. If the plan changes after this, run the check again.
7. **If I dismiss a menu,** stop without recording the check, and list the items still open.

When the checker lists something under "Not checked", print that line before step 3.
