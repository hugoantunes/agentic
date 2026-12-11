# Review rules

The review logic shared by `pr-review` (PR reviews, including the review-watch poller) and
`local-review`. Each caller prepares the change with this plugin's
`local-review/scripts/local_review.py` (`pr <url>` or `prepare`), runs the review by these
rules, and decides where the findings go. Add every new check here, never in a caller, so both
pick it up.

## Ticket

Before running `code-review`, look for a ticket key in the branch name, PR title or PR body
(`abc-123-fix-login` → `ABC-123`), or a linked GitHub issue (`Closes #123`). Read the ticket
with a connected tool for its tracker: an issue-tracker MCP tool (Jira, Linear, …), loaded with
ToolSearch when it is deferred, or `gh issue view <n> --repo <owner>/<repo> --json title,body`
for a GitHub issue. When the tool can limit its fields, request only the description and the
acceptance criteria.

List the ticket's requirements: its acceptance criteria, else the behavior its description asks
for. A requirement the change misses or contradicts is a finding, category `spec`, anchored at
the line that falls short and citing the key. If there is no key, no connected tool reads its
tracker, or the ticket can't be read, say so in `## Checked and clean`.

## Run code-review

Invoke the `code-review` skill with the caller's effort level, or with the `effort:` line of the
prep's `## Size` section when the caller gives none. That line is never below medium, and is at
least high when the change touches auth, audit, migration, event, task or worker code. Follow
the skill's methodology for finding and verifying issues, with three overrides:

- **Target:** the change is what the prep output names, not what `code-review` would resolve on
  its own. Pass its `diff:` command, its `diff file:` when there is one, and its `files:` root
  verbatim to every reviewer subagent it starts. Reviewers read the diff file with `Read` and
  the code from the `files:` root with `Read`, `Grep` and `Glob`. Never check out, switch
  branches, or create worktrees or clones in the user's checkouts or anywhere else.
- **Ticket:** pass the requirements from `## Ticket` to every reviewer subagent, with the target.
- **Reporting:** don't call `ReportFindings`; the caller renders and routes the findings.

## Small change

When the `## Size` section says `small change`, off-diff findings are one line each,
`[<label>] <claim> — <path>:<line>`, in the PR review body or the local report, never a full
block. No group is capped: report every finding that survives verification.

## Re-review

When the caller names the commit an earlier review saw, report **To confirm** and **Optional**
findings only on lines changed since that commit: `git -C <repo> diff <earlier commit> <head>`.
The earlier review already covered the rest, and its questions belonged there. A **Must fix** is
reported wherever it is. If the earlier commit can't be read (force-pushed away, not fetched),
review the whole change.

## Merge with the base

`## Merge with <base>` comes from merging the change into the freshly fetched base in memory:
commits the change lacks, textual conflicts, and the Alembic heads after the merge for each
migration directory the change touches. CI tests the branch head, not the merge, so this is the
only place a break that appears on merge shows up. A conflict, or more heads after the merge than
on the base, is a **Must fix** (category `merge`) anchored at the conflicting line or the
migration's `down_revision`, with the exact edit (e.g. `down_revision = "<head on base>"`). When
the section says `not checked`, say why in `## Checked and clean`.

## Numbering

Anything the change numbers or chains beyond the Alembic check (Django migrations, ADR numbers,
enum or error codes, baselines) is checked against the fetched base the prep names, not the
change's fork point: `git -C <repo> grep -n '<number or name>' <base ref>`.

## Standards

Read the instruction files the prep's inventory lists, by section and only the sections relevant
to the change. Flag changed lines that break a rule they state as category `standards`, citing
the rule's `file:line`. Only rules the project states, not taste.

## Locks

When the change adds or widens a lock (`FOR UPDATE`, `FOR NO KEY UPDATE`, advisory locks,
mutexes, a stricter isolation level) or a constraint that makes one of two racing requests lose,
trace and report:

- what runs while the lock is held (file or network I/O, per-row flushes, child copies) and how
  long that can take in the worst case;
- every other path that contends for it, not only the one being fixed: plain `UPDATE`s and other
  lock modes on the same rows, other callers of the same lock, workers;
- what the losing or waiting request gets: the state it reads once it has the lock (under READ
  COMMITTED, the winner's committed result, e.g. a row the winner deleted) and the status code
  that state produces.

A lock held across I/O that blocks unrelated writes, or a loser that gets a misleading status
(404 for a resource that exists), is a finding.

## Callers

When the change removes or moves a side effect (an event or audit publish, a commit, a cache
invalidation, a notification), makes one conditional, or changes a function's parameters,
return value or raised errors:

1. Name the function whose behavior changed, and its class when it is a method.
2. `Grep` the `files:` root for every caller of each name, including task and activity
   registrations.
3. For each caller, check that it still gets what it got before the change.

A caller that loses the behavior is a **Must fix** anchored at the changed line, citing the
caller's `path:line`. List the callers checked in `## Checked and clean`. `local-review` runs
this same check on each fix before it applies the fix.

## Other repos, when the change crosses a boundary

Check the consumers when the diff changes something another repo reads: an HTTP route (path,
method, params, request or response fields, status codes, errors), an event or message (name,
payload fields), a shared table, a shared package's public API, a config key or env var other
services read, or the meaning of a permission or auth result. Skip it for changes that stay
inside the repo: refactors, tests, private helpers, docs.

1. List what changed at the boundary: route paths, field and model names, event names, enum
   values, config keys.
2. Find the consumer repos: the project's instruction files and memory first, then local clones
   (siblings of the repo under review), then `gh search code '<identifier>' --owner <owner>
   --json repository,path` for repos with no clone. No repo is skipped for lacking a clone.
3. **A cloned repo:** update it first with `git -C <repo> fetch origin`, then
   `git -C <repo> remote set-head origin --auto` so `origin/HEAD` is its current default
   branch. Search that ref, never the working tree, which may be stale or on a feature branch:
   `git -C <repo> grep -n '<identifier>' origin/HEAD`. A repo whose fetch fails falls back to
   code search, never to its stale copy.
4. **A repo without a clone:** `gh search code '<identifier>' --repo <owner>/<repo> --json
   path,textMatches`. It searches GitHub's index of the default branch, which can lag recent
   pushes; say so when a finding rests on it.
5. Delegate steps 3 and 4 to an `Explore` agent started with `model: "haiku"`, giving it the
   identifier list and these commands, and bring back only the call sites.
6. Read each call site from the same ref: `git -C <repo> show origin/HEAD:<path>`, or
   `gh api -H 'Accept: application/vnd.github.raw' repos/<owner>/<repo>/contents/<path>` for a
   repo without a clone. Decide whether the change breaks it or changes what it gets: a removed
   or renamed field, a new required input, a changed default, a new enum value the consumer
   switches on, a response that now includes or omits rows.
7. Report a consumer problem like any other finding, anchored at the line in the change that
   causes it, naming the consumer's `repo:path:line`.
8. **A cross-repo Must fix needs the traced consumer.** It is **Must fix** only when you read the
   consumer's call site in step 6 and the comment cites it as `repo:path:line`. A consumer you
   expect but did not find, inferred from names, or could not search goes to **To confirm**,
   asking whether that consumer relies on what changed.
9. Name the repos searched, how (clone at `origin/HEAD` or code search) and for what, in
   `## Checked and clean`, or why the check didn't apply.

## Output format

Group findings under the three headings below, in this order. **Omit a heading entirely when it
has no findings**; never print an empty section. Number findings continuously across groups, so
"the second one" is unambiguous.

- `## Must fix`: verified, and it produces wrong behavior, data loss, or a security hole. Only
  findings you traced or executed yourself belong here. A finding you would not stand behind in
  review belongs elsewhere.
- `## To confirm`: it turns on intent only the reader knows (kind `intent`), or it is a failure
  you tried to verify and could not (kind `possible error`). Every finding here must end in a
  specific question.
- `## Optional`: real but discretionary: simplification, efficiency, coverage, docs. The
  reader's call, and fine to decline. A finding that produces wrong behavior is never
  **Optional**: it is **Must fix** once verified, **To confirm** until then.

**Verify before you settle on To confirm.** If a finding's failure can be shown from code you can
read or run, trace or run it, then label it. Code outside the `files:` root counts too:

- A dependency missing from the local environment: read its source at the version the lockfile
  pins, from its repo with
  `gh api -H 'Accept: application/vnd.github.raw' 'repos/<owner>/<repo>/contents/<path>?ref=<tag>'`.
- Another repo that reads the change: the steps in "Other repos".

A failure in **To confirm** names what you could not read or run, and why.

Each finding is one block:

````
**<n>. <the claim, under 60 characters — no rationale, no consequence clause>**
`<repo-relative path>:<line>` · <category>

<comment>
<The claim in one sentence. What is wrong, not what the code does.>

<The failure scenario: concrete inputs or state, then the wrong output, crash, or missed
regression that results. Say plainly whether you ran it or traced it.>

<The fix: one option stated plainly, or two if the choice is genuinely the reader's.>
</comment>

<file context>
```diff
<the hunk containing that line, from the change's diff, with its @@ header>
```
</file context>
````

Field rules:

- **category**: kebab-case: `correctness`, `merge`, `standards`, `test-coverage`,
  `simplification`, `efficiency`, `security`, …
- **kind**: a **To confirm** block adds its kind after the category
  (`` `app/client.py:18` · correctness · possible error ``), so a reader can tell a failure that
  may happen from a question about intent.
- **line**: the line the finding anchors to, in the file as it exists after the change.
- **file context**: the real hunk from the diff, never hand-typed or reconstructed. Keep it to
  the hunk that contains the line; do not paste the whole diff.
- The group heading carries the confidence, so do not also print `CONFIRMED`/`PLAUSIBLE` on the
  finding. A finding you verified goes in **Must fix** or **Optional**; one you did not goes in
  **To confirm**. If you catch yourself wanting to write "PLAUSIBLE" inside a **Must fix**
  block, it belongs in **To confirm** instead.

Close with a single `## Checked and clean` line listing what you examined and found sound,
comma-separated and compressed. It exists so a short review is not mistaken for a shallow one.
One line, not a paragraph per item. Omit it if you reviewed nothing beyond the findings.

Only report a finding that demands an action, flags a real risk, or poses a decision. No notes
that conclude the code is fine, restate what the change did, or raise and resolve a concern in
the same breath. If a finding cannot end in a request, a question, or a concrete failure mode,
drop it. Where the user's or the project's instruction files add review rules, apply them too.

If nothing survives verification, say so in one line and state what you checked.
