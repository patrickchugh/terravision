"""Hide secrets in values read from a Terraform state or plan.

Every value Terraform marks sensitive is replaced with "(sensitive)", and so
is any attribute whose name says it holds a secret (password, token, private
key...), at any depth: inside maps and lists, inside JSON written as text
(``container_definitions``), and in ``{"name": "DB_PASSWORD", "value": ...}``
pairs.
"""

import json
import re
from typing import Any

REDACTED = "(sensitive)"

# Attribute names that hold secrets whether or not the provider marks them
SECRET_NAMES = re.compile(
    r"(password|passwd|secret|token|private_key|api_key|access_key|credential"
    r"|connection_string|auth_key|master_key|client_secret|sas)",
    re.IGNORECASE,
)


def _holds_secret(value: Any, mask: Any, key: str) -> bool:
    """Whether all of *value* must be hidden.

    True when Terraform marks it sensitive, when its attribute is named like
    a secret and it is set, and when it is the text of a private key.
    """
    if mask is True:
        return True
    if key and SECRET_NAMES.search(key) and value not in (None, ""):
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


def _pair_name(value: dict) -> str:
    """What a name and value pair, such as an environment variable, is called."""
    fields = {str(k).lower(): v for k, v in value.items()}
    name = fields.get("name") or fields.get("key")
    return name if "value" in fields and isinstance(name, str) else ""


def _redact_map(value: dict, mask: Any, key: str) -> dict:
    sub = mask if isinstance(mask, dict) else {}
    pair = _pair_name(value)
    hidden = {
        k: redact(v, sub.get(k, False), pair if str(k).lower() == "value" else k)
        for k, v in value.items()
    }
    if value.keys() == {"value", "type"}:
        # Raw state keeps an attribute of any type beside its type, and
        # leaves that step out of the paths
        hidden["value"] = redact(hidden["value"], sub, key)
    return hidden


def json_text(value: str) -> Any:
    """The object or list a text holds as JSON, or None."""
    text = value.strip()
    if text[:1] + text[-1:] not in ("{}", "[]"):
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def redact(value: Any, mask: Any, key: str = "") -> Any:
    """``value`` with every sensitive part replaced by REDACTED."""
    if _holds_secret(value, mask, key):
        return REDACTED
    if isinstance(value, dict):
        return _redact_map(value, mask, key)
    if isinstance(value, list):
        return [redact(v, _item_mask(mask, i), key) for i, v in enumerate(value)]
    if isinstance(value, str):
        inner = json_text(value)
        hidden = redact(inner, False)
        # Text with no secret in it stays exactly as it was written
        return value if hidden == inner else json.dumps(hidden)
    return value
