"""What a review found, in forms that can be passed on (issues #396, #397).

``terravision visualise --security`` and ``--state`` put findings and
differences on the interactive page. The reviewer's next step is to hand
them to the team that owns the code, so the same results are also:

- a file beside the page, ``<outfile>.findings.json``
  (docs/schemas/terravision-findings-1.0.schema.json);
- the MCP tool's result, cut to a size an assistant can read;
- Markdown (a ticket or an email) and CSV (a spreadsheet), saved from the
  page's own lists.
"""

import csv
import io
import json
import re
from importlib.metadata import PackageNotFoundError, version
from typing import Any, Dict, List, Optional

from modules.security_scan import worst_first

FORMAT_VERSION = "1.0"

# The most findings, and changed values, an MCP result repeats in full
RESULT_LIMIT = 50

# What tells a reader which resource this is; the page shows every value
_IDENTIFYING = (
    "id",
    "arn",
    "name",
    "region",
    "location",
    "project",
    "vpc_id",
    "subnet_id",
)

_KINDS = {
    "only_in_state": "Deployed, not in the code",
    "changed": "Deployed value differs from the code",
    "only_in_code": "In the code, not deployed",
}


def _made_by() -> str:
    try:
        return f"TerraVision {version('terravision')}"
    except PackageNotFoundError:
        return "TerraVision"


def collect(
    tfdata: Dict[str, Any], drawn_on: Optional[Dict[str, List[str]]] = None
) -> Optional[Dict[str, Any]]:
    """Everything the review found, or None when no review was asked for.

    ``drawn_on`` maps an address to the drawn nodes that show it. A part that
    was not asked for is left out, so "not scanned" and "nothing found" differ.
    """
    security = tfdata.get("security_findings")
    drift = tfdata.get("state_drift")
    if security is None and drift is None:
        return None
    review: Dict[str, Any] = {
        "format_version": FORMAT_VERSION,
        "generated_by": _made_by(),
    }
    if security is not None:
        review["source"] = security.get("scanner", "")
        review["findings"] = _finding_list(
            security.get("by_address") or {}, drawn_on or {}
        )
    if drift is not None:
        review["differences"] = {
            "changed": drift.get("changed") or [],
            "only_in_code": drift.get("only_in_code") or [],
            "only_in_state": [
                _state_only(address, values)
                for address, values in (drift.get("only_in_state_values") or {}).items()
            ],
        }
    return review


def _finding_list(
    by_address: Dict[str, List[Dict[str, Any]]], drawn_on: Dict[str, List[str]]
) -> List[Dict[str, Any]]:
    found = [
        {"address": address, "drawn_on": drawn_on.get(address, []), **finding}
        for address, findings in by_address.items()
        for finding in findings
    ]
    return sorted(found, key=lambda f: (worst_first(f)[0], f["address"], f["id"]))


def _state_only(address: str, values: Dict[str, Any]) -> Dict[str, Any]:
    """A deployed resource the code does not have, and what identifies it."""
    kind, _, name = re.sub(
        r"^(module\.[^.\[]+(\[[^\]]+\])?\.)+", "", address
    ).partition(".")
    return {
        "address": address,
        "type": kind,
        "name": name,
        "deployed": {
            key: values[key]
            for key in _IDENTIFYING
            if isinstance(values.get(key), str) and values[key]
        },
    }


def as_json(review: Dict[str, Any]) -> str:
    return json.dumps(review, indent=2, ensure_ascii=False, default=str) + "\n"


def for_assistant(review: Dict[str, Any]) -> Dict[str, Any]:
    """The review cut to a size an MCP result can carry, worst first."""
    result: Dict[str, Any] = {}
    if "findings" in review:
        found = review["findings"]
        result["findings"] = found[:RESULT_LIMIT]
        result["findings_total"] = len(found)
    if "differences" in review:
        differences = dict(review["differences"])
        differences["changed_total"] = len(differences["changed"])
        differences["changed"] = differences["changed"][:RESULT_LIMIT]
        result["differences"] = differences
    return result


def exports(review: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, str]]:
    """The Markdown and CSV each of the page's lists is saved as."""
    lists = {}
    if review and "findings" in review:
        rows = [
            [f["severity"], f["address"], f["id"], f["title"], f["link"]]
            for f in review["findings"]
        ]
        lists["security"] = {
            "md": _findings_markdown(review),
            "csv": _csv(["Severity", "Resource", "ID", "Finding", "Link"], rows),
        }
    if review and "differences" in review:
        lists["differences"] = {
            "md": _differences_markdown(review),
            "csv": _csv(
                ["Kind", "Resource", "Attribute", "In the code", "Deployed"],
                _difference_rows(review["differences"]),
            ),
        }
    return lists


def _difference_rows(differences: Dict[str, Any]) -> List[List[Any]]:
    gone = [
        [_KINDS["only_in_state"], item["address"], "", "", _facts(item)]
        for item in differences["only_in_state"]
    ]
    changed = [
        [_KINDS["changed"], d["address"], d["attribute"], d["plan"], d["deployed"]]
        for d in differences["changed"]
    ]
    missing = [
        [_KINDS["only_in_code"], address, "", "", ""]
        for address in differences["only_in_code"]
    ]
    return gone + changed + missing


def _facts(item: Dict[str, Any]) -> str:
    return ", ".join(f"{key}: {value}" for key, value in item["deployed"].items())


def _csv(header: List[str], rows: List[List[Any]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(header)
    writer.writerows([[_csv_cell(value) for value in row] for row in rows])
    return out.getvalue()


def _csv_cell(value: Any) -> str:
    """A cell a spreadsheet shows as text: never run as a formula."""
    text = "" if value is None else str(value)
    return f"'{text}" if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


def _plain(value: Any) -> str:
    """A scanner's or resource's text on one line of Markdown."""
    return re.sub(r"([\\`*_\[\]<>|])", r"\\\1", " ".join(str(value).split()))


def _code(value: Any) -> str:
    text = " ".join(str(value).split()).replace("`", "'")
    return f"`{text}`" if text else "(not set)"


def _findings_markdown(review: Dict[str, Any]) -> str:
    found = review["findings"]
    lines = [
        "# Security findings",
        "",
        f"{len(found)} from {review['source']}, worst first. "
        f"Made by {review['generated_by']}.",
        "",
    ]
    for finding in found:
        link = finding["link"]
        name = _plain(finding["id"])
        source = f"[{name}]({link})" if link.startswith("https://") else name
        lines.append(
            f"- [ ] **{_plain(finding['severity'])}** {_code(finding['address'])}: "
            f"{_plain(finding['title'])} ({source})"
        )
    return "\n".join(lines) + "\n"


def _differences_markdown(review: Dict[str, Any]) -> str:
    differences = review["differences"]
    lines = [
        "# Differences between the code and what is deployed",
        "",
        f"As of the state file's last apply or refresh. Made by {review['generated_by']}.",
    ]
    sections = {
        "only_in_state": [
            f"{_code(item['address'])}" + (f": {_plain(facts)}" if facts else "")
            for item in differences["only_in_state"]
            for facts in [_facts(item)]
        ],
        "changed": [
            f"{_code(d['address'])} {_code(d['attribute'])}: "
            f"{_code(d['plan'])} in the code, {_code(d['deployed'])} deployed"
            for d in differences["changed"]
        ],
        "only_in_code": [_code(address) for address in differences["only_in_code"]],
    }
    for kind, items in sections.items():
        lines += ["", f"## {_KINDS[kind]} ({len(items)})", ""]
        lines += [f"- [ ] {item}" for item in items] or ["None."]
    return "\n".join(lines) + "\n"
