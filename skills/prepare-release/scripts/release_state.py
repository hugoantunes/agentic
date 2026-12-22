"""Print the state of a repo's next release. Read-only, apart from `git fetch`.

    python3 -I release_state.py [--repo <path>] [--branch <name>] [--version X.Y.Z]
                                [--rc-label rc] [--pin <env>=<owner/repo>:<path> ...]
                                [--risky-path <path> ...]

Prints the latest prod tag, the next version and the rc tag to cut, the remote default branch and
its CI runs, the version each environment pins in a deploy repo, the tickets in the release
grouped from commit subjects, the commits added since the latest rc, the risky paths touched, and
open approved PRs that are not merged yet.

A prod tag is a plain semver tag, `1.4.0` or `v1.4.0`. A pre-release tag adds `-<label>.<n>`.
"""

import argparse
import base64
import json
import re
import subprocess
from collections import defaultdict
from pathlib import Path

RELEASE_TAG = re.compile(r"^(v?)(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z]+)\.(\d+))?$")
VERSION_IN_TEXT = re.compile(r"\bv?\d+\.\d+\.\d+(?:-[0-9A-Za-z]+\.\d+)?\b")
TICKET_KEY = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")
PR_NUMBER = re.compile(r"\(#(\d+)\)")
DEFAULT_RISKY_PATHS = (
    "migrations",
    "alembic",
    "db/migrate",
    "Dockerfile",
    "docker",
    "deploy",
    "devops",
    "helm",
    "charts",
    "k8s",
    ".github",
    "pyproject.toml",
    "uv.lock",
    "poetry.lock",
    "requirements.txt",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "go.mod",
    "go.sum",
    "Gemfile.lock",
    "Cargo.lock",
)
FIELD = "\x1f"


def parse_args():
    parser = argparse.ArgumentParser(description="Show the state of the next release.")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="local checkout, default: current folder")
    parser.add_argument("--branch", help="default branch, default: the remote HEAD")
    parser.add_argument("--version", help="override the next version, e.g. 1.4.1 for a hotfix")
    parser.add_argument("--rc-label", default="rc", help="pre-release label that deploys to staging")
    parser.add_argument("--pin", action="append", default=[], help="<env>=<owner/repo>:<path> of a file that pins the env's version")
    parser.add_argument("--risky-path", action="append", default=[], help="extra path to list when changed")
    return parser.parse_args()


def git(repo, *args):
    result = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def gh(repo, *args):
    """Run gh and return stdout, or None with the error printed, so one failing lookup never hides the rest."""
    result = subprocess.run(["gh", *args], cwd=repo, capture_output=True, text=True)
    if result.returncode != 0:
        error = result.stderr.strip().splitlines()
        print(f"  unavailable: gh {' '.join(args[:3])}: {error[0] if error else 'no output'}")
        return None
    return result.stdout.strip()


def default_branch(repo, override):
    if override:
        return override
    result = subprocess.run(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], cwd=repo, capture_output=True, text=True)
    return result.stdout.strip().removeprefix("origin/") if result.returncode == 0 else "main"


def parse_tag(name):
    match = RELEASE_TAG.match(name)
    if not match:
        return None
    prefix, major, minor, patch, label, number = match.groups()
    return prefix, (int(major), int(minor), int(patch)), label, int(number) if number else None


def release_tags(repo):
    tags = []
    for name in git(repo, "tag", "--list").splitlines():
        parsed = parse_tag(name)
        if parsed:
            tags.append((name, *parsed))
    return tags


def version_text(prefix, version):
    return prefix + ".".join(str(part) for part in version)


def next_version(latest_prod, override):
    if override:
        return tuple(int(part) for part in override.lstrip("v").split("."))
    major, minor, _ = latest_prod
    return major, minor + 1, 0


def print_tags(repo, tags, branch, head_sha, override, rc_label):
    prod = sorted((version, name, prefix) for name, prefix, version, label, _ in tags if label is None)
    if not prod:
        raise SystemExit("no prod tag found: expected a plain semver tag such as 1.0.0 or v1.0.0")
    latest_prod_version, latest_prod, prefix = prod[-1]
    target = next_version(latest_prod_version, override)
    pre_releases = sorted((number, label, name) for name, _, version, label, number in tags if version == target and label)
    rcs = [(number, name) for number, label, name in pre_releases if label == rc_label]

    print(f"latest prod tag: {latest_prod}")
    print(f"next version: {version_text(prefix, target)}")
    print(f"existing pre-release tags for it: {', '.join(name for _, _, name in pre_releases) or 'none'}")
    print(f"origin/{branch}: {head_sha}")

    is_ancestor = subprocess.run(["git", "merge-base", "--is-ancestor", latest_prod, f"origin/{branch}"], cwd=repo).returncode == 0
    if not is_ancestor:
        print(f"WARNING: {latest_prod} is not an ancestor of origin/{branch}")

    latest_rc = rcs[-1][1] if rcs else None
    if latest_rc and git(repo, "rev-parse", f"{latest_rc}^{{commit}}") == head_sha:
        print(f"rc to cut: none, {latest_rc} is already on origin/{branch}")
    else:
        next_number = rcs[-1][0] + 1 if rcs else 0
        print(f"rc to cut: {version_text(prefix, target)}-{rc_label}.{next_number}")
    return latest_prod, latest_rc


def print_ci(repo, branch, head_sha):
    print(f"\n## CI on origin/{branch}")
    output = gh(repo, "run", "list", "--commit", head_sha, "--json", "databaseId,workflowName,status,conclusion")
    if output is None:
        return
    runs = json.loads(output)
    if not runs:
        print("  no runs found for this commit")
    for run in runs:
        print(f"  {run['workflowName']}: {run['status']} {run['conclusion'] or ''} (run {run['databaseId']})")


def print_pins(repo, pins):
    if not pins:
        return
    print("\n## what each environment pins")
    for pin in pins:
        environment, _, location = pin.partition("=")
        pin_repo, _, path = location.partition(":")
        output = gh(repo, "api", f"repos/{pin_repo}/contents/{path}", "--jq", ".content")
        if output is not None:
            found = VERSION_IN_TEXT.search(base64.b64decode(output).decode())
            print(f"  {environment}: {found.group(0) if found else 'no version found in ' + path}")


def commits(repo, revision_range):
    log = git(repo, "log", "--no-merges", f"--format=%h{FIELD}%an{FIELD}%s", revision_range)
    return [line.split(FIELD) for line in log.splitlines() if line]


def print_tickets(repo, branch, latest_prod):
    print(f"\n## tickets in {latest_prod}..origin/{branch}")
    by_ticket = defaultdict(list)
    for sha, author, subject in commits(repo, f"{latest_prod}..origin/{branch}"):
        keys = TICKET_KEY.findall(subject) or ["(no ticket)"]
        for key in dict.fromkeys(keys):
            by_ticket[key].append((sha, author, subject))
    for key, entries in sorted(by_ticket.items(), key=lambda item: item[0] == "(no ticket)"):
        print(f"- {key}")
        for sha, author, subject in entries:
            pr = PR_NUMBER.search(subject)
            print(f"    {sha} {subject} [{author}{f', PR #{pr.group(1)}' if pr else ''}]")


def print_since_rc(repo, branch, latest_rc):
    if not latest_rc:
        return
    print(f"\n## commits added since {latest_rc}")
    entries = commits(repo, f"{latest_rc}..origin/{branch}")
    if not entries:
        print("  none")
    for sha, _, subject in entries:
        print(f"  {sha} {subject}")


def print_risky_paths(repo, branch, latest_prod, extra_paths):
    print("\n## risky paths changed (name-status)")
    changed = git(repo, "diff", "--name-status", latest_prod, f"origin/{branch}", "--", *DEFAULT_RISKY_PATHS, *extra_paths)
    print("\n".join(f"  {line}" for line in changed.splitlines()) or "  none")


def print_open_approved_prs(repo, branch):
    print(f"\n## open approved PRs into {branch} (not in this release)")
    output = gh(repo, "pr", "list", "--state", "open", "--base", branch, "--json", "number,title,reviewDecision,isDraft,author")
    if output is None:
        return
    approved = [pr for pr in json.loads(output) if pr["reviewDecision"] == "APPROVED" and not pr["isDraft"]]
    if not approved:
        print("  none")
    for pr in approved:
        print(f"  #{pr['number']} {pr['title']} [{pr['author']['login']}]")


def main():
    args = parse_args()
    repo = args.repo.resolve()
    git(repo, "fetch", "origin", "--tags", "--prune", "--quiet")
    branch = default_branch(repo, args.branch)
    head_sha = git(repo, "rev-parse", f"origin/{branch}")
    print("## release state")
    latest_prod, latest_rc = print_tags(repo, release_tags(repo), branch, head_sha, args.version, args.rc_label)
    print_ci(repo, branch, head_sha)
    print_pins(repo, args.pin)
    print_tickets(repo, branch, latest_prod)
    print_since_rc(repo, branch, latest_rc)
    print_risky_paths(repo, branch, latest_prod, args.risky_path)
    print_open_approved_prs(repo, branch)


if __name__ == "__main__":
    main()
