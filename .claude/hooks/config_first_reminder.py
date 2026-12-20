#!/usr/bin/env python3
"""Claude Code PreToolUse hook: remind the agent of the config-first rules.

Runs before Edit, Write and MultiEdit. When the file is one where Python
decides what the diagram draws, it adds a reminder to the agent's context
(it never blocks the edit). The rules are in AGENTS.md, "Before Changing
What the Diagram Draws", and docs/constitution.md CO-005.1 to CO-013;
tests/test_handler_rules.py enforces the CO-009 and CO-011 parts.
"""

import json
import re
import sys

WATCHED = re.compile(
    r"(^|/)modules/("
    r"resource_handlers[^/]*\.py|graphmaker\.py|drawing\.py|"
    r"resource_transformers\.py|agentcore_project\.py|annotations\.py"
    r")$"
)

REMINDER = (
    "TerraVision config-first rule (AGENTS.md 'Before Changing What the "
    "Diagram Draws', constitution CO-005.1 to CO-013): before adding Python "
    "that changes the nodes, links, labels, boxes or arrow directions the "
    "diagram draws, check in order: no change needed; existing config "
    "constants in modules/config/cloud_config_<provider>.py (AUTO_ANNOTATIONS "
    "for implied nodes/links, FORCED_ORIGIN/FORCED_DEST, CONSOLIDATED_NODES, "
    "IMPLIED_CONNECTIONS, NODE_VARIANTS, SHARED_SERVICES, SIMPLIFIED_*); "
    "existing transformers in modules/resource_transformers.py configured in "
    "modules/config/resource_handler_configs_<provider>.py; then Hybrid; "
    "Pure Function last. A handler function needs a 'Why not config-driven:' "
    "docstring paragraph and its config description must start with its "
    "level (tests/test_handler_rules.py). Parsing input files is fine as "
    "Python. State the level chosen, and why, in the PR."
)


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return
    tool_input = payload.get("tool_input") or {}
    path = str(tool_input.get("file_path") or "").replace("\\", "/")
    if not WATCHED.search(path):
        return
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "additionalContext": REMINDER,
                }
            }
        )
    )


if __name__ == "__main__":
    main()
