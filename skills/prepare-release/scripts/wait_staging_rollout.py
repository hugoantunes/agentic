"""Wait until a tag runs on every staging pod of an app. Read-only.

    python3 -I wait_staging_rollout.py <tag> --context <ctx> --namespace <ns> --selector <labels>
        --image <image name> [--gh-repo <owner/name> --publish-workflow <file>]
        [--pin <owner/repo>:<path>] [--argo-app <name> [--argo-namespace argocd]]
        [--migrate-job <name>] [--minutes 30] [--ignore <deployment-prefix> ...]

Polls every 20 s and prints a line only when the state changes. It always reads the app's Running
pods still on another image. With the optional flags, it also reads the image build run for the
tag, the deploy repo's staging pin, the Argo CD app and the migration job. Pods are checked one
by one, because a Deployment's ready count also counts pods on the old image.

`--image` is the image name without registry or tag: `my-api` matches
`registry.example.com/team/my-api:1.4.0-rc.0`.

With `--migrate-job`, done also needs that Job to have succeeded for the tag.

Exit codes: 0 done, 1 timeout, 2 the build run failed, 3 kubectl needs a new login,
4 the tag's migration job failed and, with `--argo-app`, Argo CD has no sync retry left.
"""

import argparse
import base64
import json
import re
import subprocess
import sys
import time

POLL_SECONDS = 20
PIN_GRACE_SECONDS = 300
ARGO_GAVE_UP = ("Failed", "Error")
MAX_PENDING_SHOWN = 5
REAUTH_MARKERS = ("reauth", "auth login", "token has expired", "refresh token", "must be logged in", "Unauthorized")
VERSION_IN_TEXT = re.compile(r"\bv?\d+\.\d+\.\d+(?:-[0-9A-Za-z]+\.\d+)?\b")


class NeedsReauth(Exception):
    pass


def parse_args():
    parser = argparse.ArgumentParser(description="Wait for a tag on every staging pod of an app.")
    parser.add_argument("tag")
    parser.add_argument("--context", required=True)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--selector", required=True, help="label selector of the app's pods")
    parser.add_argument("--image", required=True, help="image name without registry or tag")
    parser.add_argument("--gh-repo", help="owner/name of the repo whose workflow builds the image")
    parser.add_argument("--publish-workflow", help="workflow file that builds the image for a tag")
    parser.add_argument("--pin", help="<owner/repo>:<path> of the file that pins staging's version")
    parser.add_argument("--argo-app", help="Argo CD application name")
    parser.add_argument("--argo-namespace", default="argocd")
    parser.add_argument("--migrate-job", help="name of the migration Job")
    parser.add_argument("--minutes", type=int, default=30)
    parser.add_argument("--ignore", action="append", default=[], help="pod name prefix to skip, repeatable")
    return parser.parse_args()


def run(command):
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        error = result.stderr.strip()
        if command[0] == "kubectl" and any(marker in error for marker in REAUTH_MARKERS):
            raise NeedsReauth(error)
        return None
    return result.stdout


def kubectl_json(args, *command):
    output = run(["kubectl", "--context", args.context, *command, "-o", "json"])
    return json.loads(output) if output else None


def publish_state(args):
    output = run(["gh", "run", "list", "-R", args.gh_repo, "--workflow", args.publish_workflow, "--branch", args.tag, "--limit", "1", "--json", "databaseId,status,conclusion"])
    runs = json.loads(output) if output else []
    if not runs:
        return "not started", None
    latest = runs[0]
    return f"{latest['status']} {latest['conclusion'] or ''}".strip(), latest["databaseId"]


def staging_pin(args):
    pin_repo, _, path = args.pin.partition(":")
    output = run(["gh", "api", f"repos/{pin_repo}/contents/{path}", "--jq", ".content"])
    if not output:
        return "unknown"
    found = VERSION_IN_TEXT.search(base64.b64decode(output).decode())
    return found.group(0) if found else "unknown"


def argo_state(args):
    app = kubectl_json(args, "-n", args.argo_namespace, "get", "application", args.argo_app)
    if not app:
        return "unknown"
    status = app.get("status", {})
    operation = status.get("operationState", {}).get("phase", "-")
    return f"{status.get('sync', {}).get('status', '-')}/{status.get('health', {}).get('status', '-')}/{operation}"


def split_image(image):
    """Return (name, tag) of an image reference, ignoring the registry and any digest."""
    last = image.split("@", 1)[0].rsplit("/", 1)[-1]
    name, _, tag = last.partition(":")
    return name, tag


def migrate_state(args):
    job = kubectl_json(args, "-n", args.namespace, "get", "job", args.migrate_job)
    if not job:
        return "none"
    finished = {condition["type"] for condition in job.get("status", {}).get("conditions", []) if condition["status"] == "True"}
    outcome = "succeeded" if "Complete" in finished else "failed" if "Failed" in finished else "running"
    return f"{split_image(job['spec']['template']['spec']['containers'][0]['image'])[1]} {outcome}"


def migration_failed(tag, migrate, argo):
    """Whether the tag's migration job failed for good; Argo CD reports a final phase only after its last sync retry, and each retry can run the job again."""
    return migrate == f"{tag} failed" and (argo is None or argo.endswith(ARGO_GAVE_UP))


def owned_by_replicaset(pod):
    return any(owner.get("kind") == "ReplicaSet" for owner in pod["metadata"].get("ownerReferences", []))


def app_tag(pod, image_name):
    tags = [split_image(container["image"])[1] for container in pod["spec"]["containers"] if split_image(container["image"])[0] == image_name]
    return tags[0] if tags else None


def pod_state(args):
    pods = kubectl_json(args, "-n", args.namespace, "get", "pods", "-l", args.selector, "--field-selector=status.phase=Running")
    if pods is None:
        return None, []
    relevant = [
        pod
        for pod in pods["items"]
        if owned_by_replicaset(pod) and app_tag(pod, args.image) is not None and not pod["metadata"]["name"].startswith(tuple(args.ignore))
    ]
    pending = []
    for pod in relevant:
        ready = all(status.get("ready") for status in pod["status"].get("containerStatuses", []))
        running_tag = app_tag(pod, args.image)
        if running_tag != args.tag or not ready:
            pending.append(f"{pod['metadata']['name']}={running_tag}{'' if ready else ' (not ready)'}")
    return len(relevant), pending


def describe(total, pending):
    if total is None:
        return "pods=unknown"
    shown = ", ".join(pending[:MAX_PENDING_SHOWN])
    more = f" +{len(pending) - MAX_PENDING_SHOWN} more" if len(pending) > MAX_PENDING_SHOWN else ""
    return f"pods={total - len(pending)}/{total} on tag" + (f" pending: {shown}{more}" if pending else "")


def main():
    args = parse_args()
    watch_publish = bool(args.gh_repo and args.publish_workflow)
    deadline = time.time() + args.minutes * 60
    published_at = None
    hinted = False
    job_hinted = False
    last_line = None
    while time.time() < deadline:
        try:
            publish, run_id = publish_state(args) if watch_publish else (None, None)
            pin = staging_pin(args) if args.pin else None
            total, pending = pod_state(args)
            argo = argo_state(args) if args.argo_app else None
            migrate = migrate_state(args) if args.migrate_job else None
            parts = [
                f"publish={publish}" if watch_publish else "",
                f"pin={pin}" if args.pin else "",
                f"argo={argo}" if args.argo_app else "",
                f"migrate={migrate}" if args.migrate_job else "",
                describe(total, pending),
            ]
        except NeedsReauth as error:
            print(f"kubectl needs a new login for context {args.context}: {error}", flush=True)
            sys.exit(3)
        line = " ".join(part for part in parts if part)
        if line != last_line:
            print(time.strftime("%H:%M:%S"), line, flush=True)
            last_line = line
        if publish == "completed failure":
            print(f"build failed: gh run view {run_id} -R {args.gh_repo} --log-failed", flush=True)
            sys.exit(2)
        if migration_failed(args.tag, migrate, argo):
            print(f"migration failed: kubectl --context {args.context} -n {args.namespace} logs job/{args.migrate_job} --tail=30", flush=True)
            sys.exit(4)
        if publish == "completed success" and published_at is None:
            published_at = time.time()
        if args.pin and published_at and pin != args.tag and not hinted and time.time() - published_at > PIN_GRACE_SECONDS:
            print(f"hint: staging pin still {pin} 5 minutes after the build; check the deploy repo's bump workflow", flush=True)
            hinted = True
        if (pin is None or pin == args.tag) and total and not pending:
            if migrate in (None, f"{args.tag} succeeded"):
                print(f"done: every Running pod of {args.image} on staging runs {args.tag}", flush=True)
                sys.exit(0)
            if migrate == "none" and not job_hinted:
                print(f"hint: the pods run {args.tag}, but job/{args.migrate_job} can't be read; if the cluster deletes finished Jobs, check the migration in the GitOps app or the logs, then rerun without --migrate-job", flush=True)
                job_hinted = True
        time.sleep(POLL_SECONDS)
    print("timed out", flush=True)
    sys.exit(1)


if __name__ == "__main__":
    main()
