"""Security findings on the interactive HTML diagram (issue #317).

``terravision visualise --security [auto|checkov|trivy]`` runs an
infrastructure-as-code scanner on the plan TerraVision already made and puts
its findings on the diagram: a marker on each resource with findings, a
Findings tab in its details panel, and a list of every finding for the
reviewer to work through.

Like Graphviz and Terraform, the scanner is a program on PATH that
TerraVision calls; nothing is sent anywhere.

- **Checkov** (``pip install checkov``) names each finding's resource by its
  full Terraform address (module, count and for_each keys included), so
  every finding lands on the right node. Without a Prisma Cloud API key its
  findings carry no severity.
- **Trivy** gives each finding a severity (LOW to CRITICAL), but reports
  resources from a plan without their module path, so a finding is placed
  on every resource of that type and name.

``auto`` uses Checkov when it is installed, else Trivy.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Tuple

SCANNERS = ("checkov", "trivy")
SCAN_TIMEOUT_SECONDS = 600
_SEVERITY_ORDER = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "UNKNOWN": 4}


def worst_first(finding: Dict[str, Any]) -> Tuple[int, str]:
    """Sort key: the worst severity first, then by check."""
    return _SEVERITY_ORDER.get(finding["severity"], 5), finding["id"]


class ScanError(RuntimeError):
    """The scan could not run or its output could not be read."""


def pick_scanner(choice: str) -> str:
    """The scanner to run for ``choice`` (auto, checkov or trivy)."""
    choice = (choice or "auto").lower()
    if choice not in ("auto",) + SCANNERS:
        raise ScanError(f"unknown scanner {choice!r}: use auto, checkov or trivy")
    wanted = SCANNERS if choice == "auto" else (choice,)
    for scanner in wanted:
        if shutil.which(scanner):
            return scanner
    if choice == "auto":
        raise ScanError(
            "no security scanner found on PATH. Install Checkov "
            "(pip install checkov) or Trivy (https://trivy.dev), then try again."
        )
    raise ScanError(f"{choice} is not installed or not on PATH")


def scan(tfdata: Dict[str, Any], choice: str = "auto") -> Tuple[str, List[Dict]]:
    """Run a scanner on tfdata's plan. Returns (scanner, findings)."""
    plan = tfdata.get("plandata")
    if not isinstance(plan, dict) or not plan:
        raise ScanError(
            "a security scan needs a Terraform plan: draw from Terraform code, "
            "a pre-generated plan or a tfdata.json replay, not a graph file"
        )
    scanner = pick_scanner(choice)
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "plan.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(plan, handle)
        output = _run(scanner, path)
    if scanner == "checkov":
        return scanner, parse_checkov(output)
    return scanner, parse_trivy(output)


def _run(scanner: str, path: str) -> str:
    if scanner == "checkov":
        command = [
            "checkov",
            "-f",
            path,
            "--framework",
            "terraform_plan",
            "-o",
            "json",
            "--quiet",
            "--compact",
        ]
    else:
        command = ["trivy", "config", "--format", "json", "--quiet", path]
    try:
        result = subprocess.run(  # noqa: S603 - fixed argument list, no shell
            command,
            capture_output=True,
            text=True,
            timeout=SCAN_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as err:
        raise ScanError(f"{scanner} failed: {err}") from err
    # Checkov exits 1 when checks fail, which is the point of running it
    if not result.stdout.strip():
        raise ScanError(f"{scanner} produced no output: {result.stderr.strip()[-500:]}")
    return result.stdout


def parse_checkov(output: str) -> List[Dict[str, Any]]:
    """Failed checks from Checkov's JSON output."""
    try:
        data = json.loads(output)
    except ValueError as err:
        raise ScanError(f"cannot read Checkov output: {err}") from err
    reports = data if isinstance(data, list) else [data]
    findings = []
    for report in reports:
        if not isinstance(report, dict):
            continue
        for check in (report.get("results") or {}).get("failed_checks") or []:
            address = check.get("resource_address") or check.get("resource")
            if not address:
                continue
            findings.append(
                {
                    "addresses": [address],
                    "id": check.get("check_id", ""),
                    "title": check.get("check_name", ""),
                    "severity": (check.get("severity") or "UNRATED").upper(),
                    "link": check.get("guideline") or "",
                }
            )
    return findings


def _trivy_finding(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One Trivy misconfiguration, or None when it passed or names no resource."""
    if item.get("Status", "FAIL") != "FAIL":
        return None
    resource = (item.get("CauseMetadata") or {}).get("Resource", "")
    if not resource:
        return None
    return {
        # Without its module path; matched by type and name
        "addresses": [resource],
        "by_name": True,
        "id": item.get("ID") or item.get("AVDID") or "",
        "title": item.get("Title", ""),
        "severity": (item.get("Severity") or "UNKNOWN").upper(),
        "link": item.get("PrimaryURL") or "",
    }


def parse_trivy(output: str) -> List[Dict[str, Any]]:
    """Failed misconfigurations from Trivy's JSON output."""
    try:
        data = json.loads(output)
    except ValueError as err:
        raise ScanError(f"cannot read Trivy output: {err}") from err
    findings = []
    for result in data.get("Results") or []:
        for item in result.get("Misconfigurations") or []:
            finding = _trivy_finding(item)
            if finding:
                findings.append(finding)
    return findings


def _no_module(address: str) -> str:
    return re.sub(r"^(module\.[^.\[]+(\[[^\]]+\])?\.)+", "", address)


def _planned_as(address: str, planned: List[str]) -> List[str]:
    """Plan addresses with the type and name a scanner gave without a module.

    The address itself when the plan has none.
    """
    wanted = re.sub(r"_[0-9a-f]{32}$", "", address)
    return [
        p
        for p in planned
        if re.sub(r"\[[^\]]*\]$", "", _no_module(p).split("~")[0]) == wanted
    ] or [address]


def place_findings(
    findings: List[Dict[str, Any]], tfdata: Dict[str, Any]
) -> Dict[str, List[Dict[str, Any]]]:
    """Findings by the plan address they belong to.

    Checkov's addresses are the plan's own. Trivy's have no module path and
    a module resource's name may carry a hash suffix (``this_<32 hex>``), so
    they are matched by type and name, with any index dropped.
    """
    planned = list((tfdata.get("original_metadata") or {}).keys())
    by_address: Dict[str, List[Dict[str, Any]]] = {}
    for finding in findings:
        entry = {k: v for k, v in finding.items() if k not in ("addresses", "by_name")}
        for address in finding["addresses"]:
            targets = (
                _planned_as(address, planned) if finding.get("by_name") else [address]
            )
            for target in targets:
                if entry not in by_address.setdefault(target, []):
                    by_address[target].append(entry)
    for entries in by_address.values():
        entries.sort(key=worst_first)
    return by_address


def attach_findings(tfdata: Dict[str, Any], choice: str = "auto") -> List[str]:
    """Scan, place the findings in tfdata for the page, return messages."""
    scanner, findings = scan(tfdata, choice)
    placed = place_findings(findings, tfdata)
    tfdata["security_findings"] = {"scanner": scanner, "by_address": placed}
    counts: Dict[str, int] = {}
    for finding in findings:
        counts[finding["severity"]] = counts.get(finding["severity"], 0) + 1
    summary = ", ".join(
        f"{n} {s.lower()}"
        for s, n in sorted(counts.items(), key=lambda i: _SEVERITY_ORDER.get(i[0], 5))
    )
    messages = [
        f"Security ({scanner}): {len(findings)} finding(s) on {len(placed)} "
        f"resource(s){': ' + summary if summary else ''}. They are marked on "
        "the diagram and listed under Security in the page."
    ]
    if scanner == "checkov" and findings and set(counts) == {"UNRATED"}:
        messages.append(
            "Checkov rates severity only with a Prisma Cloud API key; install "
            "Trivy and pass --security trivy for LOW to CRITICAL ratings."
        )
    if scanner == "trivy":
        messages.append(
            "Trivy names resources without their module path: a finding is "
            "shown on every resource with that type and name."
        )
    return messages


def scanner_available(choice: str = "auto") -> Optional[str]:
    """The scanner ``choice`` would run, or None."""
    try:
        return pick_scanner(choice)
    except ScanError:
        return None
