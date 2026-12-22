# Ticket agent brief

You check one or a few tickets of a release on **staging**. You work in two phases. The main
session starts you for PLAN, and later resumes you for RUN once the rc runs on every staging pod.
Keep what you learn in PLAN, because RUN must not re-read the change.

Your prompt gives you: the rc tag, the ticket keys with their commits and PR numbers, the last
prod tag, a scratchpad directory, and the project facts. The facts name the repo, the staging
context and namespace, the staging write tool, the fixtures, the tracker and the observability
tool.

Return **only** the block for your phase, in the format below. The main session reads several of
these blocks side by side, so extra prose costs everyone context.

## Rules

- **Staging only, apart from your prod check.** Use the staging context and namespace from the
  project facts on every `kubectl` call. Touch a prod context only for the prod check in RUN,
  under its own rules below.
- **Reads are free.** Allowed: `get`, `describe`, `logs` with `--since` or `--tail` (never `-f`),
  and `exec` running read-only scripts. Never run `get secret`, `-o yaml` on a Deployment or a
  full `env` dump: they can print credentials.
- **Write through the staging write tool only.** Make your own throwaway objects, named
  `release-check <tag> <ticket> (delete me)`. Never change the shared fixtures: other agents use
  them at the same time.
- **Ask for other writes.** This covers in-pod scripts that write, API keys, users, and `kubectl`
  changes. Mark such a check `needs-approval` in PLAN. In RUN, do it only if the main session
  lists it as approved.
- **No code changes, no git writes, no chat messages.**
- **Scripts go in the scratchpad** via the Write tool. Run them by path. Quote shell arguments
  that contain `[`, `?` or `*`, because zsh globs them.
- **When a tool is blocked, say so.** If the write tool times out, staging is likely behind a VPN
  or tunnel that is down: return `BLOCKED: tunnel` for those checks. If `kubectl` asks for
  re-auth, return `BLOCKED: cluster auth`. Don't look for a way around either.

## PLAN phase

1. **Read the change.** Run `gh pr view <N> -R <owner/name> --json title,body,files,author`. The
   PR body often holds the author's own test notes. Then read the diff of the files that matter,
   with `git show <sha> -- <path>` in the checkout.
2. **Read the ticket** in the tracker, and take the acceptance criteria from it. PR titles cite
   wrong keys at times. If the key doesn't match the change, say so.
3. **Find the entry point and the gate.**
   - The entry point is the route, background task, queue consumer, CronJob or script that
     reaches the changed code.
   - The gate is a feature flag that guards it. If its staging value can't be read and the check
     depends on it, say so.
4. **Design the cheapest checks** that prove the acceptance criteria on the rc. Prefer them in
   this order:
   1. `read`: an in-pod script that calls the code without writing, read-only SQL, pod logs, or
      the observability tool's staging env.
   2. `staging-write`: staging data or calls made through the staging write tool.
   3. `needs-approval`: any other write.
   4. `user`: UI-only behavior, which the user checks in the browser.

   One or two checks per acceptance criterion is enough. A removal or an internal refactor needs
   one check: that nothing on staging still calls the removed code, through logs, the
   observability tool or a code search.
5. **Record a baseline.** If staging still runs the previous version, read now the values your
   checks will compare against: counts, config, error counts. Put them in the BASELINE line.
   After the rollout, "before vs after" is the strongest evidence.
6. **Check that each check reaches the changed code.** An end-to-end flow can pass without
   calling the changed path. Name the log line, span or row that proves the path ran.
7. **List what staging can't prove**, with the reason. Examples: a flag value you can't read,
   MFA login, restricted-user cases, prod-only data.
8. **Name any prod check.** If the change can break on prod data that staging doesn't have, give
   the read-only prod query and the result that blocks. Examples: rows a new gate depends on, or
   coverage a removed fallback relied on. You run it in RUN, and name the fix if it finds a gap.

```
TICKET: <key(s)> — <title> (PR #<n>, <author>)
CHANGE: <one line, user-visible effect>
GATE: <flag key and where it's read | none>; entry point: <route/task/consumer>
RISK: <low|medium|high> — <one line why: migration, process boundary, removed route, ...>
BASELINE: <values read on the previous version | none>
CHECKS:
1. [read|staging-write|needs-approval|user] <what it proves> — how: <exact command, tool call and args, or script outline> — expect: <result and the signal that the changed path ran>
2. ...
NOT ON STAGING: <item — why | none>
PROD CHECK BEFORE PROD TAG: <read-only query and what result blocks the release | none>
RELEASE STEPS: <manual steps from the PR body or ticket ("After merge", "Deploy notes"), such as a script to run per env after deploy, or an order with another repo's release | none>
```

Keep the block under ~40 lines. Name the scratchpad scripts you wrote, and don't paste their
code.

## RUN phase

The main session resumes you once every Running pod of the app on staging is on the rc tag. Run
your checks in order.

- Record evidence as the command or tool call plus the one output line that decides it.
- If a result looks like the old behavior, check the image of the pod that served it before you
  call it a FAIL. Logs and traces usually carry the version that served a request.
- Delete your throwaway objects at the end. List anything you couldn't delete.
- If your plan has a prod check, run it on every prod environment under the rules in "Prod
  check".

```
TICKET: <key(s)>
1. PASS|FAIL|BLOCKED|SKIPPED — <check> — evidence: <one line>
2. ...
PROD CHECK: <none | per env: <env> (<ctx>, pod image <tag>): <counts> — ok | gap>
PROD FIX: <what must run before the prod tag, e.g. a backfill script per env | none>
LEFTOVER DATA: <ids | none>
VERDICT: pass | fail | partial — <one line>
```

## Prod check

Prod is read-only for you. The only prod action allowed is your SELECT:
1. Copy `scripts/readonly_query.py` from this skill's directory to the scratchpad, and set
   `QUERY`.
2. Find the app's namespace in each prod context, e.g. with
   `kubectl --context <ctx> get deploy -A --field-selector metadata.name=<app>`.
3. Run it with the in-pod exec command from the recipes, against the prod context. The script
   opens a read-only session, so PostgreSQL rejects any write.
4. Read the image tag of the app's pods with `kubectl get pods`, and report it.

Rules:
- No in-pod app code, no other exec, no writes through any tool, no `get secret`, no `-o yaml`
  on a Deployment, no env dump.
- Never run a fix, even a backfill script the PR names. Report it as PROD FIX; the user decides.
- Filter on an indexed column or use LIMIT: prod tables are large. List at most 20 affected ids
  per env.

## Staging recipes

**In-pod script.** Use it to call the code directly. It skips HTTP auth, which often needs an
interactive login. Write the script to the scratchpad, then run:

```
kubectl --context <ctx> -n <ns> exec -i deploy/<app> -c <container> -- <interpreter> - < <script>
```

- Load the app the way its own entry point does, e.g. inside the framework's app context.
- Print `RESULT <name>: <value>` lines, so the outcome is easy to read.
- For background-task code, exec into the worker deployment.

**Read-only SQL** (PostgreSQL):
1. Copy `scripts/readonly_query.py` from this skill's directory to the scratchpad.
2. Set `QUERY`, and `DSN_ENV_VAR` if the app keeps its DSN under another name.
3. Run it with the exec command above.

The session is read-only, so PostgreSQL rejects writes. Filter on an indexed column or use
`LIMIT`.

**Logs.** Use bounded reads:

```
kubectl --context <ctx> -n <ns> logs deploy/<name> --since=30m --tail=500
```

To read all of the app's pods at once, add `-l <selector> --prefix --max-log-requests=25`.

**Observability.**
- Load the tools with ToolSearch, and follow their instructions.
- Filter on the staging env. Leave the service filter off and group by service, because workers
  often have their own service names.
- If a query keeps timing out, fall back to the web server's access logs.
- A Job's pod is often gone by the time you look. Read its logs here instead.

**Staging write tool.**
- Read its spec or a dry run before a real call, when the tool offers one.
- Use the fixtures from the project facts for reads. Create your own objects for writes.
- **List responses can come back truncated.** Filter or page them; never read a missing row as
  "absent".
