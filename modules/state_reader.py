"""Read a Terraform state file for the interactive HTML diagram (issue #316).

A plan shows many attributes as "known after apply". A state file holds what
was actually deployed: ARNs, IDs, endpoints, IP addresses. ``terravision
visualise --state <file>`` reads one and shows those values in each
resource's details panel, beside the plan's.

Accepted formats:

- ``terraform show -json`` (or ``terraform show -json <statefile>``): the
  ``values.root_module`` tree;
- a raw state file, format version 4, as ``terraform state pull`` prints it
  or as found in ``terraform.tfstate``.

TerraVision never fetches remote state itself, so it still needs no access to
a backend or cloud account: the user pulls the state with their own access.

State holds secrets in plain text. Every value Terraform marks sensitive is
replaced with "(sensitive)", and so is any attribute whose name says it holds
a secret (password, token, private key...), before anything reaches the page.
"""

import json
import re
from itertools import takewhile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

REDACTED = "(sensitive)"

# Attribute names that hold secrets whether or not the provider marks them
_SECRET_NAMES = re.compile(
    r"(password|passwd|secret|token|private_key|api_key|access_key|credential"
    r"|connection_string|auth_key|master_key|client_secret|sas)",
    re.IGNORECASE,
)


class StateError(ValueError):
    """The file is not a Terraform state TerraVision can read."""


def load_state(path: str) -> Dict[str, Dict[str, Any]]:
    """Resource address -> its deployed attributes, secrets redacted."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise StateError(f"cannot read state file {path}: {err}") from err
    if not isinstance(data, dict):
        raise StateError(f"{path} is not a Terraform state file")
    if isinstance(data.get("values"), dict) and "root_module" in data["values"]:
        return dict(_from_show_json(data["values"]["root_module"]))
    if data.get("version") == 4 and isinstance(data.get("resources"), list):
        return dict(_from_raw_state(data["resources"]))
    if "resource_changes" in data or "planned_values" in data:
        raise StateError(
            f"{path} is a plan, not a state: pass the output of "
            "`terraform show -json` without a plan file, or `terraform state pull`"
        )
    raise StateError(f"{path} is not a Terraform state file TerraVision can read")


def _from_show_json(module: Dict[str, Any]) -> Iterable[Tuple[str, Dict[str, Any]]]:
    for resource in module.get("resources") or []:
        if resource.get("mode") != "managed" or "address" not in resource:
            continue
        values = resource.get("values") or {}
        yield resource["address"], _redact(
            values, resource.get("sensitive_values") or {}
        )
    for child in module.get("child_modules") or []:
        yield from _from_show_json(child)


def _from_raw_state(resources: List[Dict[str, Any]]) -> Iterable[Tuple[str, Dict]]:
    for resource in resources:
        if resource.get("mode") != "managed":
            continue
        base = f"{resource['type']}.{resource['name']}"
        if resource.get("module"):
            base = f"{resource['module']}.{base}"
        for instance in resource.get("instances") or []:
            key = instance.get("index_key")
            if isinstance(key, int):
                address = f"{base}[{key}]"
            elif isinstance(key, str):
                address = f'{base}["{key}"]'
            else:
                address = base
            values = instance.get("attributes") or {}
            yield address, _redact(
                values, _paths_to_mask(instance.get("sensitive_attributes") or [])
            )


def _step_name(step: Any) -> Optional[str]:
    """The attribute, map key or list index a path step names, as text.

    Raw state writes an attribute as {"value": "tags"} and a key or index as
    {"value": {"value": 0, "type": "number"}}.
    """
    name = step.get("value") if isinstance(step, dict) else None
    if isinstance(name, dict):
        name = name.get("value")
    return None if name is None or isinstance(name, (dict, list)) else str(name)


def _paths_to_mask(paths: List[Any]) -> Dict[str, Any]:
    """Raw state's list of sensitive paths, as a show-json style mask.

    A path with a step that names nothing hides everything from there on.
    """
    mask: Dict[str, Any] = {}
    for path in paths:
        steps = path if isinstance(path, list) else [path]
        names = list(takewhile(lambda n: n is not None, map(_step_name, steps)))
        if not names:
            continue
        node = mask
        for name in names[:-1]:
            node = node.setdefault(name, {})
            if node is True:
                break  # all of it is hidden already
        else:
            node[names[-1]] = True
    return mask


def _holds_secret(value: Any, mask: Any, key: str) -> bool:
    """Whether all of *value* must be hidden.

    True when Terraform marks it sensitive, when its attribute is named like
    a secret and it is set, and when it is the text of a private key.
    """
    if mask is True:
        return True
    if key and _SECRET_NAMES.search(key) and value not in (None, ""):
        return True
    return isinstance(value, str) and "PRIVATE KEY-----" in value


def _item_mask(mask: Any, index: int) -> Any:
    """The part of a list's mask for one item.

    A show-json mask is a list beside the values, which may be shorter; one
    made from raw state's paths is keyed by the index as text.
    """
    if isinstance(mask, list):
        return mask[index] if index < len(mask) else False
    return mask.get(str(index), False) if isinstance(mask, dict) else False


def _redact(value: Any, mask: Any, key: str = "") -> Any:
    """``value`` with every sensitive part replaced by REDACTED."""
    if _holds_secret(value, mask, key):
        return REDACTED
    if isinstance(value, dict):
        sub = mask if isinstance(mask, dict) else {}
        hidden = {k: _redact(v, sub.get(k, False), k) for k, v in value.items()}
        if value.keys() == {"value", "type"}:
            # Raw state keeps an attribute of any type beside its type, and
            # leaves that step out of the paths
            hidden["value"] = _redact(hidden["value"], sub, key)
        return hidden
    if isinstance(value, list):
        return [_redact(v, _item_mask(mask, i), key) for i, v in enumerate(value)]
    return value


def match_to_diagram(
    state: Dict[str, Dict[str, Any]], tfdata: Dict[str, Any]
) -> Tuple[Dict[str, Dict[str, Any]], List[str], List[str]]:
    """Split the state into what the diagram knows and drift.

    Returns (deployed values by address, addresses only in state, addresses
    only in the code). Data sources are not compared.
    """
    metadata = tfdata.get("original_metadata") or {}
    # TerraVision names a counted copy aws_subnet.a[0]~1; the state calls it
    # aws_subnet.a[0]. Plan address -> the address the state uses for it.
    planned = {
        k: _COPY_SUFFIX.sub("", k)
        for k in metadata
        if not k.startswith("data.") and ".data." not in k
    }
    state_names = set(planned.values())
    deployed = {k: state[a] for k, a in planned.items() if a in state}
    only_state = sorted(a for a in state if a not in state_names)
    only_code = sorted(
        {
            a
            for k, a in planned.items()
            if a not in state
            and _ADDRESS.match(a)
            and not (metadata.get(k) or {}).get("_agentcore_json")
        }
    )
    return deployed, only_state, only_code


_COPY_SUFFIX = re.compile(r"~\d+$")

# A Terraform resource address, not one of TerraVision's own nodes (zones,
# groups, tv_ pseudo-nodes)
_ADDRESS = re.compile(
    r"^(module\.[^.\[]+(\[[^\]]+\])?\.)*(?!tv_|aws_az\.|aws_group\.)"
    r"[a-z0-9]+_[a-z0-9_]+\.[^.~]+$"
)


def attach_state(tfdata: Dict[str, Any], path: str) -> List[str]:
    """Add a state file's deployed values to ``tfdata`` for the HTML page.

    Returns the messages to show: how much matched, the drift, and a
    reminder that the page now holds deployed values.
    """
    deployed, only_state, only_code = match_to_diagram(load_state(path), tfdata)
    tfdata["deployed_state"] = deployed
    tfdata["state_drift"] = {"only_in_state": only_state, "only_in_code": only_code}
    messages = [
        f"State: deployed values for {len(deployed)} resource(s) added to the "
        "details panel, marked deployed. Values Terraform marks sensitive, and "
        "attributes named like secrets, are replaced with (sensitive), but the "
        "page holds deployed values (ARNs, IDs, endpoints): share it with care."
    ]
    if only_state:
        messages.append(
            f"In the state but not in the code ({len(only_state)}): "
            + ", ".join(only_state[:10])
            + (" ..." if len(only_state) > 10 else "")
        )
    if only_code:
        messages.append(
            f"In the code but not deployed ({len(only_code)}): "
            + ", ".join(only_code[:10])
            + (" ..." if len(only_code) > 10 else "")
        )
    return messages
