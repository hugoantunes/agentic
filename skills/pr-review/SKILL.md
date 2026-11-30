---
name: pr-review
description: Review the current diff, a PR, a branch or a path, write the findings to a markdown file in a fixed Must fix / To confirm / Optional format, and post every finding as a labelled inline comment in one GitHub review with a short summary. Works on PRs from any repo gh can read, without checking anything out. Checks consumers in other repos when the change crosses a service boundary, and the merge with the base (conflicts, duplicated Alembic heads). Shares its review rules with local-review. Never approves.
argument-hint: "[target] [low|medium|high|xhigh|max] [--handoff] [--inline] [--no-comment] [--approve]"
disable-model-invocation: true
allowed-tools: Skill, Read, Write, Grep, Glob, Read(~/.cache/local-review/**), Bash(git diff *), Bash(git log *), Bash(git show *), Bash(git blame *), Bash(git status *), Bash(git rev-parse *), Bash(git grep *), Bash(gh pr diff *), Bash(gh pr view *), Bash(gh issue view *), Bash(gh api *), Bash(gh search code *), Bash(jq *), Bash(python3 -I ${CLAUDE_SKILL_DIR}/../local-review/scripts/local_review.py *)
---

# PR review

Review code and report every finding in the format of `${CLAUDE_SKILL_DIR}/review-rules.md`.

## How to run the review

1. **Prepare a PR.** When the target is a PR (a URL, or a number resolved with
   `gh pr view <n> --json url`), run:

   ```
   python3 -I ${CLAUDE_SKILL_DIR}/../local-review/scripts/local_review.py pr <PR url>
   ```

   It works for any repo `gh` can read: it uses a local clone of the repo (the working
   directory's repo or a sibling of it) or keeps a bare cache clone under
   `$XDG_CACHE_HOME/local-review` (default `~/.cache/local-review`), fetches the PR's base
   branch (`baseRefName`, never a guess) and head without checking anything out, writes the diff
   to a file, exports the head's files, and prints the size, the merge check and the project
   inventory. `<owner>` and `<repo>` below always come from the PR URL. If the script fails, the
   review fails: report the error and stop. Other targets (the current diff, a branch, a path)
   skip this step; `code-review` resolves them as usual and the rules that need the prep output
   don't apply.
2. **Review by `${CLAUDE_SKILL_DIR}/review-rules.md`.** It says how to run `code-review`, which
   checks every review gets (size, ticket, merge, numbering, standards, locks, callers, other
   repos) and the output format. With no effort level in `$ARGUMENTS`, use the `effort:` line in
   the prep's `## Size`.

## Where the output goes

Write the full report to a markdown file in the session scratchpad directory (or the system temp
directory when there is none), named `review-<target>.md`: the PR number when there is one
(`review-2220.md`), otherwise the branch name (`review-add-tags-tests.md`). Create it with
`Write`, in the rules file's format.

Then print to the terminal only:

- one line per finding, `<n>. <the claim>`, grouped under its heading;
- one line naming where each finding was posted (`inline`, `off-diff`, or
  `skipped (already posted)`) and the review URL, when posting ran;
- the absolute path to the file.

Do not also print the full blocks; the file is the deliverable and the terminal is its index.
When `$ARGUMENTS` contains `--inline`, skip the file and print the full report instead.

## Posting findings to the PR

When the review target is a GitHub PR, post every finding (**Must fix**, **To confirm** and
**Optional**) in **one** GitHub review: each finding as a labelled inline comment, and the review
body as a short summary. One review means one notification and one place to read it. Skip
posting entirely when `$ARGUMENTS` contains `--no-comment`.

Resolve the PR first:

- `$ARGUMENTS` names a PR (number or URL): that is the PR.
- Otherwise: `gh pr view --json number,headRefOid,url`. No PR for the current branch: skip
  posting, say so in one line, and still write the file.

The PR you comment on must be the one whose diff produced the findings. If the target was a path
or a local branch with no PR, there is nothing to post to.

### List what is already posted

A finding from an earlier run can live in an inline comment, a review body, or a top-level PR
comment, so list all three, with `<owner>/<repo>` spelled out from the PR URL:

```bash
gh api repos/<owner>/<repo>/pulls/<pr>/comments --paginate
gh api repos/<owner>/<repo>/pulls/<pr>/reviews --paginate
gh api repos/<owner>/<repo>/issues/<pr>/comments --paginate
```

Skip any finding whose claim text (ignoring its label and `<n>.` number, which shift between
runs) already appears in any of those bodies. A re-review of the same PR adds only what is new,
and never restates a finding already posted. If nothing new survives, post no review.

### Account for every earlier Must fix

On a re-review, the user's earlier **Must fix** findings are the `[Must fix]` claims in those
comments and review bodies whose author is the user (`gh api user --jq .login`). Re-check each
one at the new head, from the `files:` tree, whether or not this run's reviewers found it again:

- **Still wrong**: it stands. Don't repost it, but count it as a **Must fix** in the verdict.
- **Gone**: it is withdrawn, with one reason: `fixed in <short sha>`, `code removed`, or
  `wrong: <why, in a few words>` when re-verification shows it never was a bug.

Withdrawn findings go in the report file under `## Withdrawn`, in the review body under the same
heading when this run posts a review (one line each: `[Must fix] <claim> — <reason>`), and, with
`--approve`, in the line after the verdict.

### Split inline from off-diff

GitHub rejects the **whole** review if one inline comment points at a line outside the diff, so
sort the findings before posting:

- **inline**: the line is an added or context line in a hunk of the prep's `diff file:` (the
  hunk used for its `<file context>`), or of `gh pr diff` when there was no prep.
- **off-diff**: anything else. It goes in the review body instead (see below).

### Build the payload

Write every body to its own file in the scratchpad and build the JSON with `jq`, because the
bodies carry backticks, quotes and newlines and must never be inlined in the shell.

Each inline comment body is the finding's block **without** the `<file context>` section, since
GitHub already renders the surrounding diff. Prefix the claim line with the finding's group,
because the PR comment loses the heading:

````
**[Must fix] 1. <the claim>**
`<repo-relative path>:<line>` · <category>

<comment>
…
</comment>
````

The label is exactly `[Must fix]`, `[To confirm]` or `[Optional]`. Turn each inline finding into
a comment object:

```bash
jq -n --rawfile body <comment body file> \
      --arg path '<repo-relative path>' \
      --argjson line <line> \
      '{path: $path, line: $line, side: "RIGHT", body: $body}' \
  > <scratchpad>/comment-<n>.json
```

The review body is a very short summary of the fixes for the findings posted in this run: a count
line, then one bullet per finding with its label, its fix in a few words, and its `path:line`.
Nothing else: no rationale, no file context, no restated failure scenarios. When there are
off-diff findings, add an `## Off the diff` section after the bullets with their labelled blocks
in full (still without `<file context>`), since they have no line to sit on; for a small change,
one line each instead (see the rules file). `## Withdrawn` comes last.

````
3 findings — 1 must fix, 1 to confirm, 1 optional

- [Must fix] Guard `None` before `.strip()` — `app/forms.py:42`
- [To confirm] Is the 30s timeout intended? — `app/client.py:18`
- [Optional] Reuse `slugify` from `utils` — `app/models.py:77`
````

### Post the review

```bash
jq -s --rawfile body <summary file> \
      --arg sha '<the head: sha from the prep, or headRefOid>' \
      '{body: $body, commit_id: $sha, event: "COMMENT", comments: .}' \
      <scratchpad>/comment-1.json <scratchpad>/comment-3.json \
  | gh api repos/<owner>/<repo>/pulls/<pr>/reviews --input -
```

Name each comment file written in this run explicitly, never a glob, which would pick up files
left by an earlier run in the same session. With no inline findings, use `jq -n` with
`comments: []` instead. Spell out `<owner>/<repo>` from the PR URL; never rely on `gh` resolving
`{owner}/{repo}` from the working directory, which may not be the PR's repo. Use `--input`, not
`-f body=...`: `-f` sends every value as a raw string (so `@file` would post the literal path),
and `-F` coerces types it recognises. The JSON payload sidesteps both.

The response's `html_url` is the review URL for the terminal index.

- **422 anyway**: the line check missed one. Move every finding into `## Off the diff`, post once
  more with `comments: []`, and say in the terminal that the inline comments fell back to the
  review body. Retry at most once.
- **The file is written either way.** If posting fails, keep the file, report the error verbatim,
  and do not retry silently.

### Approval stays with the user (`--approve`)

Never post `event: "APPROVE"`: every review is `"COMMENT"`, and the user approves by hand. With
`--approve`, decide whether the PR is **ready for the user to approve** and print the verdict as
the first terminal line. It is ready when this run has no **Must fix** finding, no earlier
**Must fix** still stands, and the PR is not held (below). With nothing surviving verification,
post no GitHub review; the verdict goes only to the terminal. `--no-comment` still skips the
GitHub review.

**Held when someone else asked for a fix.** Before deciding, list the review threads and the
latest review per reviewer:

```bash
gh api graphql -f query='{ repository(owner: "<owner>", name: "<repo>") { pullRequest(number: <pr>) { reviewThreads(first: 100) { nodes { isResolved isOutdated path line comments(first: 1) { nodes { author { login } body url } } } } latestReviews(first: 50) { nodes { author { login } state url } } } } }'
```

The PR is held when any of these is true for an author other than the user (humans and bots):

- an unresolved, non-outdated thread whose first comment demands a change: labelled `Required`,
  `Must fix`, `Blocking`, `P0`/`P1`, or plainly asking for a fix before merge. `Nit`,
  `Consider`, `Optional`, `FYI` and open questions do not hold it;
- their latest review is `CHANGES_REQUESTED`;
- a review body or top-level PR comment demands a change and no later commit or reply addresses
  it.

| Outcome                                   | Verdict line                                                                 |
|-------------------------------------------|------------------------------------------------------------------------------|
| Ready, no finding                         | `Ready to approve: <PR url> — no findings.`                                  |
| Ready, only **To confirm** / **Optional** | `Ready to approve: <PR url> — I left <n> comments: <review url>.`            |
| A **Must fix** found or still standing    | `Not ready: <PR url> — <n> must fix: <review url>.`                          |
| Held for others' required changes         | `Not ready: <PR url> — open required changes from <login>: <comment links>.` |

When a run is both held and has a **Must fix**, use the held row and add the must-fix count.
With no review posted in this run, link the earlier review that holds a standing **Must fix**.
When earlier **Must fix** findings were withdrawn, the second terminal line is
`Withdrawn: <claim> — <reason>; <claim> — <reason>.`

## Nothing survives

If nothing survives verification and no earlier **Must fix** stands, say so in one line and state
what you checked, in the terminal and in the file both. Do not pad the output with a block per
file reviewed. Post nothing to the PR in that case.

## Handoff mode

When `$ARGUMENTS` contains `--handoff`, prefix each block with:

```
Check if this issue is valid — if so, understand the root cause and fix it.
```

That line is for pasting a block back to an agent that has not seen the finding. Omit it by
default: in a normal review the reader is reading your conclusion, and instructing them to
validate it turns a decision back into an open question. It is never added to a PR comment.
