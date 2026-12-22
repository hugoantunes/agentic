---
name: prepare-release
description: Prepare a release up to a staging go/no-go. Picks the next version and release-candidate (rc) tag, lists the tickets since the last prod release, and plans per-ticket staging checks with subagents. Tags and pushes the rc after the user's OK, waits until every staging pod runs it, runs the checks, and reports go/no-go. The prod release stays with the user. Use when the user says it's time to release, wants to prepare or cut a release, an rc or a staging tag, asks what goes into the next release or how to test it on staging, or says "we will release today".
argument-hint: "[version override, e.g. 1.4.1 for a hotfix; default: next minor]"
allowed-tools: Bash(python3 -I ${CLAUDE_SKILL_DIR}/scripts/release_state.py *), Bash(python3 -I ${CLAUDE_SKILL_DIR}/scripts/wait_staging_rollout.py *)
---

# Prepare a release

This skill ends with one release candidate (rc) running on staging, every ticket in it checked,
and a go/no-go verdict. The prod tag and the prod deploy stay with the user.

Version override: `$ARGUMENTS`. If it's empty, the next version is the last prod tag plus one
minor (1.3.0 → 1.4.0).

## Learn the project first

Collect these project facts from the project's and the user's `CLAUDE.md`, memory you hold about
the project, and the repo itself (README, CI workflows, deploy config). Ask once, in one message,
only for what's missing. Save the answers as project memory, so the next release starts with them.

- **Repo:** its code-host name (`owner/name`), the local checkout and the default branch.
- **Release model:** the tag for each environment, e.g. `X.Y.Z` deploys to prod and `X.Y.Z-rc.N`
  to staging. Learn it from the tags and from the CI workflow that a tag push starts.
- **Deploy chain to staging:** what a tag push starts, step by step. For example: an image build
  workflow, a version bump in a deploy repo, a GitOps controller sync (Argo CD, Flux), then a
  migration job. Note the deploy repo's file that pins each environment's version.
- **Staging access:** the kube context and namespace, the label selector of the app's pods, the
  image name, and any VPN or tunnel it needs. If staging isn't Kubernetes, the platform's CLI.
- **Staging data:** the tool for staging writes (an API client, an MCP server, a CLI), and the
  shared test fixtures (accounts, ids) that checks can read.
- **Tracker and observability:** where tickets live, and the observability tool with its staging
  env name.
- **Critical flow:** the end-to-end flow the user runs by hand before a release, if any.
- **Consumers:** the other repos and services that call this one.

Put these facts, as one block, in every agent prompt below.

## Ground rules

- **The main session holds conclusions only.** A release run reads many diffs, logs and query
  results. Ticket work goes to subagents, and the main session reads their fixed-format blocks.
  Don't re-read what a subagent already read.
- **Tag only the remote default branch, and only when its CI is green.** Never tag a feature
  branch. Staging checks run on the default branch's rc, after the PRs are merged.
- **Push a tag only after the user's explicit go in this run**, such as "push it". First show the
  tag, the full SHA and the command. A pushed tag deploys to staging, and the team sees it.
- **Push one tag per push.** Two tags in one push start two deploy chains at once. If both bump
  the same deploy repo, the second bump is rejected.
- **Staging writes go through the project's write tool.** Any other write needs the user's OK
  first: in-pod scripts that write, API keys, users, `kubectl` changes, or a manual deploy
  trigger. On prod, only read: the observability tool, the deploy repo's pins, and the prod
  checks from the plans, as SELECTs through `readonly_query.py`.
- **Never post to a chat channel.**
- **Pass the context and the namespace on every `kubectl` call.** The current context is often
  another cluster.
- **Quote shell arguments** that contain `[`, `?` or `*`, such as custom-columns, jsonpath and
  URLs with query strings. zsh globs them.
- **Keep answers to the user short.** Lead with the verdict.

## Step 1: release state

Run:

```
python3 -I ${CLAUDE_SKILL_DIR}/scripts/release_state.py --repo <checkout> [--version <override>] [--pin <env>=<owner/deploy-repo>:<path> ...]
```

Add one `--pin` per environment whose version a deploy repo pins. The script fetches tags and
prints:
- the last prod tag, the next version, its existing rc tags and the rc tag to cut;
- the remote default branch and its CI runs;
- the version each environment pins;
- the tickets, grouped from commit subjects;
- the commits added since the latest rc;
- the risky paths changed: migrations, dependencies, CI and deploy files;
- open approved PRs that are not merged.

Don't re-run the git commands it covers.

Decide from its output:
- **CI is still running:** run `gh run watch <id> -R <owner/name> --exit-status` in the
  background, and go on with Step 2 meanwhile.
- **CI failed:** stop and report the failed run.
- **"rc to cut: none":** a teammate or an earlier session already cut the rc on the default
  branch. Plan the checks, then go to Step 4 without tagging. If that rc's build is still running,
  the rollout wait in Step 4 covers it.
- **Open approved PRs exist:** list them in the Step 3 plan, so the user can decide whether to
  wait for one.

## Step 2: plan the checks (parallel subagents)

**Check access** in the same turn as the spawns:
- One read-only `kubectl` call on staging, such as listing the app's pods. If it fails with a
  re-auth error, ask the user to run the cluster's login command as `! <command>`.
- One read call through the staging write tool. If it times out, ask the user to start the VPN
  or the tunnel.

**Group the commits into units.**
- **Ticket units:** one per ticket that changes runtime behavior. Commits with no ticket that
  share a theme form one unit.
- **Risk agent:** internal-only commits (CI, dependencies, logging, dead-code removal).
- **Cap:** Claude Code runs at most 5 subagents at once and refuses a sixth. So use at most 4
  ticket agents plus the risk agent. If there are more units, merge the units that share an area.

**Spawn all agents in one message**, all `general-purpose`, so they run in parallel:
- **One ticket agent per unit:**
  > You are the ticket agent for `<keys>` in release `<rc tag>`. Read
  > `${CLAUDE_SKILL_DIR}/references/ticket-agent.md` and do its PLAN phase. Commits:
  > `<sha subject (#PR)>` lines. Last prod tag: `<tag>`. Scratchpad: `<scratchpad>`. Project
  > facts: `<block>`. Return only the PLAN block.
- **One risk agent:**
  > You are the risk agent for release `<rc tag>`. Read
  > `${CLAUDE_SKILL_DIR}/references/risk-agent.md` and do its checks. Last prod tag: `<tag>`.
  > Default branch SHA: `<sha>`. Assigned commits: `<lines>`. Project facts: `<block>`. Return
  > only its output block.

**Keep a map of agent id → unit.** Step 5 resumes the same ticket agents with SendMessage, so
they don't re-read the change. Load SendMessage with ToolSearch.

## Step 3: show the plan, ask to push

Use this format:

```
**<repo> <rc tag> on <short sha> — <GO to tag | HOLD: reason>**
CI <green|running|failed>. Staging runs <pin>, prod <pin per prod env>.

| Ticket | Change | Risk | Checks (who) |
|---|---|---|---|
| ABC-123 | <one line> | low | 2 read, 1 staging-write |

Risks: <risk agent's blockers and top rows, or "no blockers">
Ride-along deploy-repo commits: <list | none>
Open approved PRs not in this release: <list | none>
Needs your OK: <needs-approval checks, one line each | none>
Prod checks (run in Step 5): <read-only prod queries from the plans, with the result that blocks | none>
Release steps: <manual steps per env and order constraints with other repos, from the plans | none>
Yours after rollout: <user checks; the critical flow>
```

- **HOLD** (a blocker, or red CI): don't offer the push.
- **Otherwise, end with one question in its own paragraph.** Name each action, e.g. "Push tag
  `1.4.0-rc.0` on `<full sha>` to origin, and run the 2 needs-approval checks listed above?"
- **If the rc already exists**, there is nothing to push. Ask only about the needs-approval
  checks. Without any, go straight on to Step 4.

## Step 4: tag, push, wait for the rollout

1. **Only after the explicit go:** in the checkout, run `git tag -a <rc tag> <full sha> -m <rc tag>`.
2. Run `git push origin <rc tag>`, pushing this one tag only.
3. **Start the wait** with `run_in_background`:

   ```
   python3 -I ${CLAUDE_SKILL_DIR}/scripts/wait_staging_rollout.py <rc tag> --context <ctx> --namespace <ns> --selector <label selector> --image <image name> [--gh-repo <owner/name> --publish-workflow <file>] [--pin <owner/deploy-repo>:<path>] [--argo-app <name>] [--migrate-job <name>]
   ```

   - It exits when every Running pod of the app runs the tag, and the staging pin is the tag if
     you gave `--pin`. With `--migrate-job`, that Job must also have succeeded for the tag. It
     checks pods one by one, because a Deployment's ready count also counts old pods. A check that
     hits an old pod tests the previous rc and can leave orphan data.
   - Claude Code notifies you when it exits, so don't poll.
   - If a deployment that the deploy chain doesn't manage stays on an old image, rerun the wait
     with `--ignore <name prefix>`.
4. **Handle the exit code.**
   - **0:** go to Step 5.
   - **2 (build failed):** read `gh run view <id> --log-failed` through a subagent, and report the
     cause.
   - **3:** ask the user to run the cluster's login command, then rerun the wait.
   - **4 (migration failed):** don't rerun the wait. Read the log with the printed command, and
     report the cause as a no-go.
   - **The "can't be read" hint for the migration Job:** the cluster can delete a finished Job. Read
     the migration's result in the GitOps app or the logs. If it succeeded, stop the wait and rerun
     it without `--migrate-job`. If you find no result, report that as a no-go.
   - **1 (timeout) with every pod on the tag:** the migration didn't finish. Read the Job's log and
     the GitOps app's sync state, and report the cause.
   - **1 (timeout) with the pin on an older version, or the "staging pin" hint:** the deploy-repo
     bump didn't land. List the bump workflow's last runs.
     - If it failed on a rejected push, a rerun fails the same way, because it reuses the stale
       SHA. Ask the user, then start **one** fresh bump through the workflow's own trigger.
       Several parallel triggers only race again.
     - If the failure was transient and the deploy repo's HEAD still equals the run's SHA: ask,
       then rerun it.
   - **The pin matches but the GitOps app shows an old revision after ~3 minutes:** ask, then
     refresh the app. For Argo CD, annotate it with `argocd.argoproj.io/refresh=normal`.
5. **If the release has migrations:** read the migration job's log with `--tail=30`.
6. **The GitOps app after the rollout.** Drift that was there before the rc doesn't count against
   the release. A `Degraded` health often means a failed CronJob run. The health agent in Step 5
   finds it.

## Step 5: run the checks

The 5-subagent limit applies here too: at most 4 resumed ticket agents run together with the
health agent. Start the rest as slots free up.

In one message:
1. **SendMessage each ticket agent:**
   > `<rc tag>` runs on every staging pod since `<HH:MM UTC>`. Do your RUN phase now, including
   > your prod check if your plan has one. Approved needs-approval checks: `<list | none>`.
   > Return only the RUN block.

   Prod checks run here, before the go/no-go, because the prod tag can follow the report within
   minutes. A prod check that runs after the prod deploy finds a gap only once customers see it.
2. **Spawn a `general-purpose` health agent:**
   > Read-only. Staging `<app>` `<rc tag>` started rolling out at `<HH:MM UTC>`, and every pod
   > ran it by `<HH:MM UTC>`. Project facts: `<block>`. Load the observability tools with
   > ToolSearch and follow their instructions. Compare staging ERROR logs, grouped by service and
   > with no service filter, from the end of the rollout to now against the same length of time
   > before it started. List error messages that are new or up more than 2x. List error-tracking
   > issues first seen in this version. Check pod restarts with `kubectl get pods` and the
   > selector. Check Job runs that failed since the rollout started, with `kubectl get jobs
   > --sort-by=.metadata.creationTimestamp`. For each failed run, read its pod log with
   > `--tail=50`. If the pod is gone, read its logs in the observability tool. Say whether the
   > same CronJob also failed before the rollout. Return at most 10 lines: new errors with
   > counts, new issues, restarts and failed jobs. Write "none" where there is nothing.
3. **Tell the user** to run the critical flow on staging now, plus any `user` checks from the
   plan.
4. **Check any staging end-to-end suite** in CI. If it can't reach staging (e.g. staging needs a
   VPN that CI runners lack), report it as "not a signal".

**If the default branch moves during the session** and the user wants the new commits:
1. Rerun Step 1.
2. Plan only the new units.
3. Cut `rc.N+1` after a new explicit go.
4. Rerun the wait.
5. Resume only the affected agents and the health agent.

## Step 6: report

```
**<repo> <rc tag> on staging: GO | NO-GO | GO with caveats**
<one line: why>

| Ticket | Result | Evidence or reason |
|---|---|---|
| ABC-123 | pass | <one line> |

Health: <new errors | none>; migration job <ok | n/a>; restarts <n>.
Not checked: <items, with why>
Yours: <critical flow result if the user gave it; user checks>
Leftover staging data: <ids | none>
Prod checks: <per check and env: ok, or the gap and the fix that must run before the prod tag | none>
Release steps: <manual steps per env and order constraints, from the plans | none>
Prod (yours): `git tag -a <X.Y.Z> <rc sha> -m <X.Y.Z>`, then `git push origin <X.Y.Z>` alone. Then the prod deploy steps from the project facts.
```

**Set the verdict:**
- **NO-GO:** any FAIL, or new staging errors tied to a ticket.
- **GO after <fix>:** a prod check found a gap that a fix closes, such as a backfill. The prod
  tag waits until the fix has run. Writing the fix to prod is the user's call: ask first.
- **GO with caveats:** checks were BLOCKED or SKIPPED, or an item stays not checked.
- **GO:** everything passed.

The prod tag goes on the rc commit that was tested. That isn't necessarily the default branch's
HEAD, which may have moved since.

Save what you learned about the project as project memory: fixture corrections, tool traps, and
which checks didn't reach the changed code.
