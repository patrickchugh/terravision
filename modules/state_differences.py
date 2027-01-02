"""What differs between the code and the deployed resources (issue #397).

The plan says what the code asks for, the state what was last deployed.
Attributes the plan leaves open (known after apply, unset), fields only the
provider fills in, and hidden secrets are never reported as a difference.
"""

import json
import re
from typing import Any, Dict, Iterator, List, Tuple

from modules.redaction import REDACTED, json_text, redact

# Longer or multi-line values (startup scripts, templates) are described, not
# quoted: they would bury the list, and may hold secrets nothing marks
LONGEST_VALUE = 300

_LOGIN_IN_URL = re.compile(r"(://)[^/\s:@]+:[^/\s@]+@")

_Difference = Tuple[str, Any, Any]


def planned_values(tfdata: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Resource address -> the values the plan states, secrets hidden."""
    values = {}
    for resource in (tfdata.get("plandata") or {}).get("resource_changes") or []:
        change = resource.get("change") or {}
        after = change.get("after")
        if resource.get("mode", "managed") == "managed" and isinstance(after, dict):
            hidden = redact(after, change.get("after_sensitive") or {})
            values[resource.get("address", "")] = _stated(
                hidden, change.get("after_unknown") or {}
            )
    return values


def _stated(value: Any, unknown: Any) -> Any:
    """``value`` with the parts only known after apply set to None.

    The plan marks them in ``after_unknown``, beside the values. TerraVision
    fills them in as True, which must not be read as a setting that is on.
    """
    if unknown is True:
        return None
    if isinstance(value, dict) and isinstance(unknown, dict):
        return {k: _stated(v, unknown.get(k, False)) for k, v in value.items()}
    if isinstance(value, list) and isinstance(unknown, list):
        marks = unknown + [False] * (len(value) - len(unknown))
        return [_stated(v, mark) for v, mark in zip(value, marks)]
    return value


def differences(
    planned: Any, deployed: Any, path: str = ""
) -> Iterator[Tuple[str, Any, Any]]:
    """(attribute path, planned value, deployed value) for all that differ."""
    planned, deployed = _decoded(planned), _decoded(deployed)
    if planned in (None, "", [], {}) or REDACTED in (planned, deployed):
        return
    if isinstance(planned, dict) and isinstance(deployed, dict):
        for key in sorted(planned):
            inner = f"{path}.{key}" if path else str(key)
            yield from differences(planned[key], deployed.get(key), inner)
    elif isinstance(planned, list) and isinstance(deployed, list):
        yield from _list_differences(planned, deployed, path)
    elif _as_text(planned) != _as_text(deployed):
        yield path, planned, deployed


def _list_differences(
    planned: List[Any], deployed: List[Any], path: str
) -> Iterator[_Difference]:
    """Differences between two lists; the same items in another order are none."""
    if len(planned) != len(deployed):
        yield path, planned, deployed
        return
    left = list(deployed)
    unmatched = []
    for item in planned:
        same = next((d for d in left if not any(differences(item, d))), None)
        if same is None:
            unmatched.append(item)
        else:
            left.remove(same)
    # One changed item can be compared with the one it became; more cannot be
    # paired up, so the whole list is the difference
    if len(unmatched) == 1:
        place = f"{path}[{planned.index(unmatched[0])}]"
        yield from differences(unmatched[0], left[0], place)
    elif unmatched:
        yield path, planned, deployed


def _decoded(value: Any) -> Any:
    """JSON written as text (policies, container definitions) as its value."""
    inner = json_text(value) if isinstance(value, str) else None
    return value if inner is None else inner


def _as_text(value: Any) -> str:
    """A value as Terraform would write it: the state keeps some as text."""
    return str(value).lower() if isinstance(value, bool) else str(value)


def shown(value: Any) -> Any:
    """A value as a list or an assistant may show it: short, and no logins."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = value if isinstance(value, str) else json.dumps(value)
    if len(text) > LONGEST_VALUE or "\n" in text:
        return f"({len(text)} characters, see the resource's details)"
    return _LOGIN_IN_URL.sub(rf"\1{REDACTED}@", text)
