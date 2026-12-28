"""Deterministic publisher for scheduled Claude Opus security review workflows.

Reads ``security_review_output.json`` (copied out of the workspace before git staging),
normalizes findings into the four required severity buckets (Critical, High, Medium, Low),
always writes ``$GITHUB_STEP_SUMMARY``, and either:

- exits cleanly without touching Git/GitHub when ``dry_run`` is enabled or no findings exist,
- pushes/updates the rolling remediation branch and opens/updates a PR
  (Ready for review by default; Draft optional via ``OPEN_AS_DRAFT=true``)
  when code fixes were made, or
- creates/updates a single deduplicated tracking issue when findings require manual action.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

SEVERITIES: tuple[str, ...] = ("critical", "high", "medium", "low")

SEVERITY_META: dict[str, tuple[str, str, str, str]] = {
    "critical": ("Critical", "🔴", "severity:critical", "B60205"),
    "high": ("High", "🟠", "severity:high", "D93F0B"),
    "medium": ("Medium", "🟡", "severity:medium", "FBCA04"),
    "low": ("Low", "🔵", "severity:low", "0E8A16"),
}

BASE_LABELS: dict[str, tuple[str, str]] = {
    "security": ("B60205", "Security vulnerability or hardening change"),
    "automated-security-audit": (
        "5319E7",
        "Created or updated by scheduled Claude Opus security audit",
    ),
}

UNFIXED_ISSUE_MARKER = "<!-- automated-security-audit-unfixed -->"
DEFAULT_BRANCH_NAME = "security/automated-audit"
DEFAULT_BASE_BRANCH = "main"
BOT_NAME = "claude[bot]"
BOT_EMAIL = "41898282+claude[bot]@users.noreply.github.com"

VALID_STATUSES = {"fixed", "manual_action_required", "wont_fix"}


def normalize_severity(raw: object) -> tuple[str, bool]:
    """Normalize a finding severity string into ``critical|high|medium|low``.

    Returns ``(normalized_severity, defaulted)``. Unknown values fall back to ``medium``
    with ``defaulted=True`` so findings are never silently dropped.
    """
    value = str(raw or "").strip().lower()
    if value in SEVERITIES:
        return value, False
    return "medium", True


def escape_md_cell(value: object) -> str:
    """Escape a value for safe single-line rendering inside a Markdown table cell."""
    text = str(value if value is not None else "").strip()
    if not text:
        return "—"
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>").replace("|", "\\|")


def _as_bool(raw: object) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in {"1", "true", "yes"}


def normalize_report(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize raw Claude report JSON and deterministically recompute severity counts."""
    raw_findings = data.get("findings")
    findings: list[dict[str, Any]] = []
    if isinstance(raw_findings, list):
        for idx, item in enumerate(raw_findings, start=1):
            if not isinstance(item, dict):
                continue
            severity, severity_defaulted = normalize_severity(item.get("severity"))
            raw_status = str(item.get("status") or "manual_action_required").strip().lower()
            status = raw_status if raw_status in VALID_STATUSES else "manual_action_required"
            findings.append(
                {
                    "id": str(item.get("id") or f"SEC-{idx:03d}").strip(),
                    "severity": severity,
                    "severity_defaulted": severity_defaulted,
                    "title": str(item.get("title") or "Untitled security finding").strip(),
                    "category": str(item.get("category") or "Security").strip(),
                    "location": str(item.get("location") or "Repository").strip(),
                    "description": str(item.get("description") or "").strip(),
                    "status": status,
                    "remediation": str(item.get("remediation") or "").strip(),
                }
            )

    counts: dict[str, int] = {sev: 0 for sev in SEVERITIES}
    fixed_by_sev: dict[str, int] = {sev: 0 for sev in SEVERITIES}
    manual_by_sev: dict[str, int] = {sev: 0 for sev in SEVERITIES}
    for finding in findings:
        sev = finding["severity"]
        counts[sev] += 1
        if finding["status"] == "fixed":
            fixed_by_sev[sev] += 1
        elif finding["status"] == "manual_action_required":
            manual_by_sev[sev] += 1

    total = sum(counts.values())
    fixed_total = sum(fixed_by_sev.values())
    manual_total = sum(manual_by_sev.values())

    raw_verification = data.get("verification")
    verification: list[dict[str, str]] = []
    if isinstance(raw_verification, list):
        for entry in raw_verification:
            if isinstance(entry, dict):
                command = str(entry.get("command") or "").strip()
                result = str(entry.get("result") or "unknown").strip()
                notes = str(entry.get("notes") or "").strip()
                if command:
                    verification.append({"command": command, "result": result, "notes": notes})
            elif isinstance(entry, str) and entry.strip():
                verification.append({"command": entry.strip(), "result": "recorded", "notes": ""})

    summary = str(data.get("summary") or "").strip()
    if not summary:
        if total == 0:
            summary = "Automated security review completed with no confirmed vulnerabilities."
        else:
            summary = (
                f"Automated security review identified {total} finding(s) "
                f"({fixed_total} fixed, {manual_total} requiring manual follow-up)."
            )

    vulnerabilities_found = _as_bool(data.get("vulnerabilities_found")) or total > 0
    fixes_applied = _as_bool(data.get("fixes_applied")) or fixed_total > 0
    pr_title = str(
        data.get("pr_title") or "fix(security): address automated audit findings"
    ).strip()
    pr_body_markdown = str(data.get("pr_body_markdown") or "").strip()
    architecture_impact = str(data.get("architecture_impact") or "None").strip() or "None"
    residual_risks = str(data.get("residual_risks") or "").strip()
    if not residual_risks:
        if manual_total > 0:
            residual_risks = (
                f"{manual_total} finding(s) require manual follow-up before full closure."
            )
        else:
            residual_risks = "None"

    return {
        "vulnerabilities_found": vulnerabilities_found,
        "fixes_applied": fixes_applied,
        "summary": summary,
        "pr_title": pr_title,
        "pr_body_markdown": pr_body_markdown,
        "architecture_impact": architecture_impact,
        "residual_risks": residual_risks,
        "findings": findings,
        "counts": {
            **counts,
            "total": total,
            "fixed": fixed_total,
            "manual_action_required": manual_total,
        },
        "fixed_by_severity": fixed_by_sev,
        "manual_by_severity": manual_by_sev,
        "verification": verification,
    }


def render_severity_markdown(report: dict[str, Any]) -> str:
    """Render summary counts and all four explicit Critical/High/Medium/Low sections."""
    counts: dict[str, int] = report["counts"]
    fixed_by_sev: dict[str, int] = report["fixed_by_severity"]
    manual_by_sev: dict[str, int] = report["manual_by_severity"]
    findings: list[dict[str, Any]] = report["findings"]

    lines: list[str] = [
        "| Severity | Count | Fixed | Manual Follow-up |",
        "| :--- | ---: | ---: | ---: |",
    ]
    for sev in SEVERITIES:
        label, emoji, _, _ = SEVERITY_META[sev]
        lines.append(
            f"| {emoji} **{label}** | {counts[sev]} | {fixed_by_sev[sev]} | {manual_by_sev[sev]} |"
        )
    lines.append(
        f"| **Total** | **{counts['total']}** | **{counts['fixed']}** "
        f"| **{counts['manual_action_required']}** |"
    )

    for sev in SEVERITIES:
        label, emoji, _, _ = SEVERITY_META[sev]
        group = [item for item in findings if item["severity"] == sev]
        lines.append("")
        lines.append(f"### {emoji} {label}")
        if not group:
            lines.append("*None found.*")
            continue
        lines.append("| ID | Title | Category / CWE | Location | Status | Remediation |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
        for item in group:
            remediation_text = item["remediation"] or item["description"]
            if item.get("severity_defaulted"):
                remediation_text = f"{remediation_text} (severity defaulted to medium)".strip()
            lines.append(
                "| {id} | {title} | {category} | {location} | `{status}` | {remediation} |".format(
                    id=escape_md_cell(item["id"]),
                    title=escape_md_cell(item["title"]),
                    category=escape_md_cell(item["category"]),
                    location=escape_md_cell(item["location"]),
                    status=escape_md_cell(item["status"]),
                    remediation=escape_md_cell(remediation_text),
                )
            )

    return "\n".join(lines)


def _render_verification_checklist(report: dict[str, Any], repo_kind: str) -> str:
    verification: list[dict[str, str]] = report["verification"]
    lines: list[str] = []
    if verification:
        for item in verification:
            result_norm = item["result"].strip().lower()
            checked = "x" if result_norm in {"pass", "passed", "ok", "success", "0"} else " "
            note_suffix = f" — {item['notes']}" if item["notes"] else ""
            lines.append(f"- [{checked}] `{item['command']}` (`{item['result']}`){note_suffix}")
    else:
        if repo_kind == "front":
            lines.extend(
                [
                    "- [ ] `npm run lint`",
                    "- [ ] `npm run typecheck`",
                    "- [ ] `npm test`",
                    "- [ ] `npm run build`",
                ]
            )
        else:
            lines.extend(
                [
                    "- [ ] `ruff check .` and `ruff format --check .`",
                    "- [ ] `mypy app`",
                    "- [ ] `pytest -v`",
                ]
            )
    return "\n".join(lines)


def render_pr_body(
    report: dict[str, Any],
    *,
    open_as_draft: bool = False,
    repo_kind: str = "back",
) -> str:
    """Render a PR body aligned with ``.github/pull_request_template.md``."""
    parts: list[str] = [
        "## Change Summary",
        report["summary"],
        "",
        "- **Triggered by:** Scheduled Security Review workflow "
        "(Claude Opus latest, Medium effort)",
        "- **Rolling Branch:** `security/automated-audit`",
    ]
    if open_as_draft:
        parts.extend(
            [
                "",
                "> **Draft PR Review Gate:** Opened as a Draft so `CI` and `PR Preview` run "
                "immediately without triggering automatic `PR Review` squash-merge. "
                "Review the severity breakdown and diff, then mark **Ready for review** "
                "to hand off to `PR Review`.",
            ]
        )
    if report["pr_body_markdown"]:
        parts.extend(["", report["pr_body_markdown"]])

    counts = report["counts"]
    behavioral_delta = (
        f"Applied automated security remediation covering {counts['fixed']} fixed finding(s) "
        f"out of {counts['total']} total ({counts['manual_action_required']} manual follow-up). "
        "No unrelated runtime behavior was intentionally changed."
    )

    parts.extend(
        [
            "",
            "## Vulnerability Classification (Critical / High / Medium / Low)",
            render_severity_markdown(report),
            "",
            "## Pre-PR Audit & Blast-Radius",
            f"- **Behavioral Delta:** {behavioral_delta}",
            "- **Audit Outcome:** Automated scheduled Claude Opus (Medium) security review "
            f"(Critical: {counts['critical']}, High: {counts['high']}, "
            f"Medium: {counts['medium']}, Low: {counts['low']}).",
            f"- **Residual Risks / Assumptions:** {report['residual_risks']}",
            f"- **Architecture Impact:** {report['architecture_impact']}",
            "",
            "## Verification Checklist",
            _render_verification_checklist(report, repo_kind),
            "",
        ]
    )
    return "\n".join(parts)


def render_unfixed_issue_body(report: dict[str, Any]) -> str:
    """Render the deduplicated tracking issue body for unfixable findings."""
    lines = [
        UNFIXED_ISSUE_MARKER,
        "## Automated Security Audit — Manual Follow-up Required",
        "",
        report["summary"],
        "",
        "No safe automated code changes were pushed to a remediation PR. "
        "Review the classified findings below and address them manually.",
        "",
        "## Vulnerability Classification (Critical / High / Medium / Low)",
        render_severity_markdown(report),
        "",
    ]
    return "\n".join(lines)


def render_step_summary(
    report: dict[str, Any],
    *,
    action_taken: str,
    pr_url: str | None = None,
    issue_url: str | None = None,
    dry_run: bool = False,
) -> str:
    """Render the workflow run summary for ``$GITHUB_STEP_SUMMARY``."""
    lines = [
        "## Scheduled Security Review (Claude Opus Medium)",
        "",
        f"- **Mode:** `{'dry-run' if dry_run else 'live'}`",
        f"- **Action Taken:** {action_taken}",
    ]
    if pr_url:
        lines.append(f"- **Remediation PR:** {pr_url}")
    if issue_url:
        lines.append(f"- **Tracking Issue:** {issue_url}")
    lines.extend(
        [
            "",
            report["summary"],
            "",
            render_severity_markdown(report),
            "",
        ]
    )
    return "\n".join(lines)


def compute_target_labels(report: dict[str, Any]) -> list[str]:
    """Compute the full set of labels to apply for a report."""
    labels = ["security", "automated-security-audit"]
    for sev in SEVERITIES:
        if report["counts"][sev] > 0:
            labels.append(SEVERITY_META[sev][2])
    return labels


def _run(
    args: list[str],
    *,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, check=check, text=True, capture_output=True)


def _ensure_labels(repo: str, label_names: list[str]) -> None:
    color_desc: dict[str, tuple[str, str]] = {
        **BASE_LABELS,
        **{
            meta[2]: (meta[3], f"Automated security finding severity: {meta[0]}")
            for meta in SEVERITY_META.values()
        },
    }
    for name in label_names:
        color, desc = color_desc.get(name, ("FBCA04", f"Automated security label {name}"))
        _run(
            [
                "gh",
                "label",
                "create",
                name,
                "-R",
                repo,
                "--color",
                color,
                "--description",
                desc,
                "--force",
            ],
            check=False,
        )


def _sync_labels(
    repo: str,
    kind: str,
    number: int,
    target_labels: list[str],
    existing_labels: list[str],
) -> None:
    _ensure_labels(repo, target_labels)
    target_set = set(target_labels)
    all_severity_labels = {meta[2] for meta in SEVERITY_META.values()}
    stale = [lbl for lbl in existing_labels if lbl in all_severity_labels and lbl not in target_set]
    cmd = ["gh", kind, "edit", str(number), "-R", repo]
    for lbl in target_labels:
        cmd.extend(["--add-label", lbl])
    for lbl in stale:
        cmd.extend(["--remove-label", lbl])
    _run(cmd, check=False)


def _write_step_summary(content: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write(content)
        if not content.endswith("\n"):
            fh.write("\n")


def _find_open_pr(repo: str, branch_name: str) -> dict[str, Any] | None:
    res = _run(
        [
            "gh",
            "pr",
            "list",
            "-R",
            repo,
            "--head",
            branch_name,
            "--state",
            "open",
            "--json",
            "number,url,labels",
        ],
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return None
    items = json.loads(res.stdout)
    if isinstance(items, list) and items:
        return items[0] if isinstance(items[0], dict) else None
    return None


def _find_open_unfixed_issue(repo: str) -> dict[str, Any] | None:
    res = _run(
        [
            "gh",
            "issue",
            "list",
            "-R",
            repo,
            "--state",
            "open",
            "--label",
            "automated-security-audit",
            "--limit",
            "200",
            "--json",
            "number,url,body,labels",
        ],
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return None
    items = json.loads(res.stdout)
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and UNFIXED_ISSUE_MARKER in str(item.get("body") or ""):
                return item
    return None


def _extract_label_names(obj: dict[str, Any]) -> list[str]:
    raw_labels = obj.get("labels")
    if not isinstance(raw_labels, list):
        return []
    names: list[str] = []
    for item in raw_labels:
        if isinstance(item, dict) and item.get("name"):
            names.append(str(item["name"]))
    return names


def main() -> int:
    report_path = Path(os.environ.get("REPORT_PATH", "/tmp/security_review_output.json"))
    repo = os.environ.get("REPO", "").strip()
    branch_name = os.environ.get("BRANCH_NAME", DEFAULT_BRANCH_NAME).strip() or DEFAULT_BRANCH_NAME
    base_branch = os.environ.get("BASE_BRANCH", DEFAULT_BASE_BRANCH).strip() or DEFAULT_BASE_BRANCH
    base_sha = os.environ.get("BASE_SHA", "").strip()
    dry_run = _as_bool(os.environ.get("DRY_RUN", "false"))
    open_as_draft = _as_bool(os.environ.get("OPEN_AS_DRAFT", "false"))
    repo_kind = os.environ.get("REPO_KIND", "back").strip().lower()

    raw_data = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(raw_data, dict):
        raise ValueError("security_review_output.json root must be a JSON object")
    report = normalize_report(raw_data)

    action_taken = "No vulnerabilities found; no PR created."
    pr_url: str | None = None
    issue_url: str | None = None

    try:
        status_res = _run(["git", "status", "--porcelain"])
        has_uncommitted = bool(status_res.stdout.strip())
        head_sha = _run(["git", "rev-parse", "HEAD"]).stdout.strip()
        head_changed = bool(base_sha) and head_sha != base_sha
        has_code_changes = has_uncommitted or head_changed

        if dry_run:
            action_taken = "Dry run completed — no branch push, PR, or issue was created/updated."
            return 0

        if has_code_changes and (report["vulnerabilities_found"] or report["fixes_applied"]):
            _run(["git", "config", "user.name", BOT_NAME])
            _run(["git", "config", "user.email", BOT_EMAIL])
            _run(["git", "checkout", "-B", branch_name])
            if has_uncommitted:
                _run(["git", "add", "-A"])
                _run(
                    [
                        "git",
                        "commit",
                        "-m",
                        "fix(security): apply scheduled Claude Opus security fixes",
                    ]
                )

            target_labels = compute_target_labels(report)
            _ensure_labels(repo, target_labels)

            fetch_res = _run(["git", "fetch", "origin", branch_name], check=False)
            remote_exists = fetch_res.returncode == 0
            local_tree = _run(["git", "rev-parse", "HEAD^{tree}"]).stdout.strip()
            same_tree = False
            if remote_exists:
                remote_tree_res = _run(
                    ["git", "rev-parse", "--verify", f"origin/{branch_name}^{{tree}}"],
                    check=False,
                )
                if remote_tree_res.returncode == 0:
                    same_tree = remote_tree_res.stdout.strip() == local_tree

            existing_pr = _find_open_pr(repo, branch_name)
            pr_body = render_pr_body(report, open_as_draft=open_as_draft, repo_kind=repo_kind)

            if existing_pr and same_tree:
                pr_number = int(existing_pr["number"])
                pr_url = str(existing_pr.get("url") or "")
                _run(
                    [
                        "gh",
                        "pr",
                        "edit",
                        str(pr_number),
                        "-R",
                        repo,
                        "--title",
                        report["pr_title"],
                        "--body",
                        pr_body,
                    ]
                )
                _sync_labels(
                    repo, "pr", pr_number, target_labels, _extract_label_names(existing_pr)
                )
                action_taken = (
                    f"Updated open PR #{pr_number} metadata/labels in-place "
                    "(skipped push because tree is unchanged)."
                )
            else:
                if remote_exists:
                    _run(
                        [
                            "git",
                            "push",
                            "--force-with-lease",
                            "origin",
                            f"HEAD:refs/heads/{branch_name}",
                        ]
                    )
                else:
                    _run(["git", "push", "-u", "origin", f"HEAD:refs/heads/{branch_name}"])

                if existing_pr:
                    pr_number = int(existing_pr["number"])
                    pr_url = str(existing_pr.get("url") or "")
                    _run(
                        [
                            "gh",
                            "pr",
                            "edit",
                            str(pr_number),
                            "-R",
                            repo,
                            "--title",
                            report["pr_title"],
                            "--body",
                            pr_body,
                        ]
                    )
                    _sync_labels(
                        repo, "pr", pr_number, target_labels, _extract_label_names(existing_pr)
                    )
                    action_taken = (
                        f"Pushed updated security fixes to `{branch_name}` "
                        f"and updated PR #{pr_number}."
                    )
                else:
                    create_cmd = [
                        "gh",
                        "pr",
                        "create",
                        "-R",
                        repo,
                        "--base",
                        base_branch,
                        "--head",
                        branch_name,
                        "--title",
                        report["pr_title"],
                        "--body",
                        pr_body,
                    ]
                    if open_as_draft:
                        create_cmd.append("--draft")
                    for lbl in target_labels:
                        create_cmd.extend(["--label", lbl])
                    create_res = _run(create_cmd)
                    pr_url = create_res.stdout.strip() or None
                    mode_label = "Draft PR" if open_as_draft else "PR"
                    action_taken = (
                        f"Pushed security fixes to `{branch_name}` and opened {mode_label}."
                    )
            return 0

        if report["vulnerabilities_found"]:
            target_labels = compute_target_labels(report)
            _ensure_labels(repo, target_labels)
            issue_body = render_unfixed_issue_body(report)
            existing_issue = _find_open_unfixed_issue(repo)
            if existing_issue:
                issue_number = int(existing_issue["number"])
                issue_url = str(existing_issue.get("url") or "")
                _run(
                    [
                        "gh",
                        "issue",
                        "edit",
                        str(issue_number),
                        "-R",
                        repo,
                        "--body",
                        issue_body,
                    ]
                )
                _sync_labels(
                    repo,
                    "issue",
                    issue_number,
                    target_labels,
                    _extract_label_names(existing_issue),
                )
                action_taken = (
                    f"Updated tracking issue #{issue_number} for manual-action-only findings."
                )
            else:
                create_cmd = [
                    "gh",
                    "issue",
                    "create",
                    "-R",
                    repo,
                    "--title",
                    "security: scheduled audit found unfixed vulnerabilities",
                    "--body",
                    issue_body,
                ]
                for lbl in target_labels:
                    create_cmd.extend(["--label", lbl])
                create_res = _run(create_cmd)
                issue_url = create_res.stdout.strip() or None
                action_taken = "Created tracking issue for manual-action-only findings."
            print(
                "::warning::Scheduled security audit found vulnerabilities requiring "
                "manual follow-up with no automated code diff.",
                file=sys.stderr,
            )
            return 0

        action_taken = "No vulnerabilities found; no PR created."
        return 0
    finally:
        _write_step_summary(
            render_step_summary(
                report,
                action_taken=action_taken,
                pr_url=pr_url,
                issue_url=issue_url,
                dry_run=dry_run,
            )
        )


if __name__ == "__main__":
    raise SystemExit(main())
