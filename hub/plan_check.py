"""PreToolUse hook for ExitPlanMode: refuse a plan that lacks the sections `/handoff` requires.

Reads the hook payload on stdin. The plan comes from `tool_input.plan`, or from the file at
`tool_input.planFilePath` when the text is absent. A plan missing `## Tests`, `## Decisions` or
`## Out of scope` is denied with a reason that tells the planner what to add.
"""
from __future__ import annotations

import json
import pathlib
import re
import sys

REQUIRED_SECTIONS = ("## Tests", "## Decisions", "## Out of scope")
PLAN_FORMAT = "~/.claude/hub/prompts/plan-format.md"


def plan_text(tool_input: dict) -> str | None:
    """Return the plan from the hook input, reading its file when the text is absent."""
    if tool_input.get("plan"):
        return tool_input["plan"]
    plan_file = pathlib.Path(tool_input.get("planFilePath") or "")
    if plan_file.is_file():
        return plan_file.read_text()
    return None


def missing_sections(plan: str) -> list[str]:
    """Return the required section headings the plan does not have as their own lines."""
    return [section for section in REQUIRED_SECTIONS if not re.search(rf"^{section}\b", plan, re.M)]


def denial(missing: list[str]) -> dict:
    """Build the PreToolUse output that refuses the plan and names what to add."""
    reason = (
        f"The plan lacks these sections: {', '.join(f'`{section}`' for section in missing)}. "
        f"Read {PLAN_FORMAT}, add each one to the plan file as its own section, "
        "then call ExitPlanMode again."
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def main() -> None:
    payload = json.load(sys.stdin)
    plan = plan_text(payload.get("tool_input") or {})
    if plan is None:
        print(json.dumps({"systemMessage": "plan-check: the hook input held no plan, so it was not checked"}))
        return
    missing = missing_sections(plan)
    if missing:
        print(json.dumps(denial(missing)))


if __name__ == "__main__":
    main()
