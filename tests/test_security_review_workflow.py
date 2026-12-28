"""Unit and workflow contract tests for the scheduled Claude security review pipeline."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "security-review.yml"
PROMPT_PATH = REPO_ROOT / ".github" / "workflows" / "prompts" / "security-review.md"
PUBLISHER_PATH = REPO_ROOT / ".github" / "workflows" / "scripts" / "security_review_publish.py"


def _load_publisher() -> ModuleType:
    spec = importlib.util.spec_from_file_location("security_review_publish", PUBLISHER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["security_review_publish"] = module
    spec.loader.exec_module(module)
    return module


def _completed(
    args: list[str], returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=args, returncode=returncode, stdout=stdout, stderr=stderr
    )


def test_normalize_severity_handles_valid_and_unknown_values() -> None:
    pub = _load_publisher()
    assert pub.normalize_severity("critical") == ("critical", False)
    assert pub.normalize_severity(" HIGH ") == ("high", False)
    assert pub.normalize_severity("Medium") == ("medium", False)
    assert pub.normalize_severity("low") == ("low", False)
    assert pub.normalize_severity("severe") == ("medium", True)
    assert pub.normalize_severity(None) == ("medium", True)


def test_render_severity_markdown_always_outputs_four_buckets_and_escapes_cells() -> None:
    pub = _load_publisher()
    report = pub.normalize_report(
        {
            "vulnerabilities_found": True,
            "fixes_applied": True,
            "summary": "Fixed one high-severity issue.",
            "findings": [
                {
                    "id": "SEC-001",
                    "severity": "high",
                    "title": "Pipe | and\nnewline",
                    "category": "CWE-22",
                    "location": "app/storage/local.py:12",
                    "status": "fixed",
                    "remediation": "Validated path containment\nand added test.",
                }
            ],
        }
    )

    md = pub.render_severity_markdown(report)
    assert "### 🔴 Critical" in md
    assert "### 🟠 High" in md
    assert "### 🟡 Medium" in md
    assert "### 🔵 Low" in md
    assert md.index("### 🔴 Critical") < md.index("### 🟠 High")
    assert md.index("### 🟠 High") < md.index("### 🟡 Medium")
    assert md.index("### 🟡 Medium") < md.index("### 🔵 Low")
    assert "*None found.*" in md
    assert r"Pipe \| and<br>newline" in md
    assert "Validated path containment<br>and added test." in md


def test_render_pr_body_matches_template_sections_and_draft_note() -> None:
    pub = _load_publisher()
    report = pub.normalize_report(
        {
            "vulnerabilities_found": True,
            "fixes_applied": True,
            "summary": "Remediated two findings.",
            "architecture_impact": "None",
            "findings": [
                {
                    "id": "SEC-001",
                    "severity": "critical",
                    "title": "Critical issue",
                    "status": "fixed",
                },
                {
                    "id": "SEC-002",
                    "severity": "low",
                    "title": "Low issue",
                    "status": "manual_action_required",
                },
            ],
            "verification": [
                {"command": "ruff check .", "result": "pass", "notes": ""},
                {"command": "pytest -v", "result": "pass", "notes": "120 passed"},
            ],
        }
    )

    body = pub.render_pr_body(report, repo_kind="back")
    assert "## Change Summary" in body
    assert "Draft PR Review Gate" not in body
    assert "Medium effort" in body
    assert "Claude Opus (Medium)" in body
    assert "## Vulnerability Classification (Critical / High / Medium / Low)" in body
    assert "## Pre-PR Audit & Blast-Radius" in body
    assert "- **Architecture Impact:** None" in body
    assert "## Verification Checklist" in body
    assert "- [x] `ruff check .` (`pass`)" in body
    assert "- [x] `pytest -v` (`pass`) — 120 passed" in body

    draft_body = pub.render_pr_body(report, open_as_draft=True, repo_kind="back")
    assert "Draft PR Review Gate" in draft_body


def test_compute_target_labels_includes_only_present_severities() -> None:
    pub = _load_publisher()
    report = pub.normalize_report(
        {
            "findings": [
                {"id": "SEC-1", "severity": "high", "status": "fixed"},
                {"id": "SEC-2", "severity": "low", "status": "fixed"},
            ]
        }
    )
    assert pub.compute_target_labels(report) == [
        "security",
        "automated-security-audit",
        "severity:high",
        "severity:low",
    ]


def test_main_zero_vulnerabilities_writes_summary_without_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pub = _load_publisher()
    report_path = tmp_path / "report.json"
    summary_path = tmp_path / "summary.md"
    report_path.write_text(
        json.dumps({"vulnerabilities_found": False, "fixes_applied": False, "findings": []}),
        encoding="utf-8",
    )

    calls: list[list[str]] = []

    def fake_run(
        args: list[str], check: bool = True, text: bool = True, capture_output: bool = True
    ) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[:3] == ["git", "status", "--porcelain"]:
            return _completed(args, stdout="")
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _completed(args, stdout="abc123\n")
        raise AssertionError(f"Unexpected command: {args}")

    monkeypatch.setenv("REPORT_PATH", str(report_path))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
    monkeypatch.setenv("REPO", "AntaresAndBharani/fractanomics-back")
    monkeypatch.setenv("BASE_SHA", "abc123")
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setattr(pub.subprocess, "run", fake_run)

    assert pub.main() == 0
    assert summary_path.exists()
    assert "No vulnerabilities found; no PR created." in summary_path.read_text(encoding="utf-8")
    assert all(cmd[0] != "gh" for cmd in calls)


def test_main_dry_run_never_pushes_or_creates_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pub = _load_publisher()
    report_path = tmp_path / "report.json"
    summary_path = tmp_path / "summary.md"
    report_path.write_text(
        json.dumps(
            {
                "vulnerabilities_found": True,
                "fixes_applied": True,
                "findings": [{"id": "SEC-1", "severity": "high", "status": "fixed"}],
            }
        ),
        encoding="utf-8",
    )

    calls: list[list[str]] = []

    def fake_run(
        args: list[str], check: bool = True, text: bool = True, capture_output: bool = True
    ) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[:3] == ["git", "status", "--porcelain"]:
            return _completed(args, stdout=" M app/main.py\n")
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _completed(args, stdout="abc123\n")
        raise AssertionError(f"Unexpected command: {args}")

    monkeypatch.setenv("REPORT_PATH", str(report_path))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
    monkeypatch.setenv("REPO", "AntaresAndBharani/fractanomics-back")
    monkeypatch.setenv("BASE_SHA", "abc123")
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setattr(pub.subprocess, "run", fake_run)

    assert pub.main() == 0
    assert "Dry run completed" in summary_path.read_text(encoding="utf-8")
    assert all(cmd[0] != "gh" and "push" not in cmd for cmd in calls)


@pytest.mark.parametrize(
    "open_as_draft_env,expect_draft", [(None, False), ("false", False), ("true", True)]
)
def test_main_fixable_findings_opens_pr_with_labels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    open_as_draft_env: str | None,
    expect_draft: bool,
) -> None:
    pub = _load_publisher()
    report_path = tmp_path / "report.json"
    summary_path = tmp_path / "summary.md"
    report_path.write_text(
        json.dumps(
            {
                "vulnerabilities_found": True,
                "fixes_applied": True,
                "pr_title": "fix(security): harden storage path checks",
                "findings": [{"id": "SEC-1", "severity": "high", "status": "fixed"}],
            }
        ),
        encoding="utf-8",
    )

    calls: list[list[str]] = []

    def fake_run(
        args: list[str], check: bool = True, text: bool = True, capture_output: bool = True
    ) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[:3] == ["git", "status", "--porcelain"]:
            return _completed(args, stdout=" M app/storage/local.py\n")
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _completed(args, stdout="abc123\n")
        if args[:3] == ["git", "rev-parse", "HEAD^{tree}"]:
            return _completed(args, stdout="tree1\n")
        if args[:2] == ["git", "fetch"]:
            return _completed(args, returncode=128)
        if args[:3] == ["gh", "pr", "list"]:
            return _completed(args, stdout="[]")
        if args[:3] == ["gh", "pr", "create"]:
            return _completed(
                args, stdout="https://github.com/AntaresAndBharani/fractanomics-back/pull/99\n"
            )
        return _completed(args)

    monkeypatch.setenv("REPORT_PATH", str(report_path))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
    monkeypatch.setenv("REPO", "AntaresAndBharani/fractanomics-back")
    monkeypatch.setenv("BASE_SHA", "abc123")
    monkeypatch.setenv("DRY_RUN", "false")
    if open_as_draft_env is None:
        monkeypatch.delenv("OPEN_AS_DRAFT", raising=False)
    else:
        monkeypatch.setenv("OPEN_AS_DRAFT", open_as_draft_env)
    monkeypatch.setattr(pub.subprocess, "run", fake_run)

    assert pub.main() == 0
    pr_creates = [cmd for cmd in calls if cmd[:3] == ["gh", "pr", "create"]]
    assert len(pr_creates) == 1
    cmd = pr_creates[0]
    assert ("--draft" in cmd) is expect_draft
    body = cmd[cmd.index("--body") + 1]
    assert ("Draft PR Review Gate" in body) is expect_draft
    assert "security/automated-audit" in cmd
    assert "severity:high" in cmd
    assert "security" in cmd
    assert "automated-security-audit" in cmd
    assert "https://github.com/AntaresAndBharani/fractanomics-back/pull/99" in (
        summary_path.read_text(encoding="utf-8")
    )


def test_main_rolling_pr_skips_push_when_tree_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pub = _load_publisher()
    report_path = tmp_path / "report.json"
    summary_path = tmp_path / "summary.md"
    report_path.write_text(
        json.dumps(
            {
                "vulnerabilities_found": True,
                "fixes_applied": True,
                "findings": [{"id": "SEC-1", "severity": "medium", "status": "fixed"}],
            }
        ),
        encoding="utf-8",
    )

    calls: list[list[str]] = []

    def fake_run(
        args: list[str], check: bool = True, text: bool = True, capture_output: bool = True
    ) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[:3] == ["git", "status", "--porcelain"]:
            return _completed(args, stdout=" M app/main.py\n")
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _completed(args, stdout="abc123\n")
        if args[:3] == ["git", "rev-parse", "HEAD^{tree}"]:
            return _completed(args, stdout="same-tree-sha\n")
        if args[:2] == ["git", "fetch"]:
            return _completed(args, returncode=0)
        if args[:3] == ["git", "rev-parse", "--verify"]:
            return _completed(args, stdout="same-tree-sha\n")
        if args[:3] == ["gh", "pr", "list"]:
            payload: list[dict[str, Any]] = [
                {
                    "number": 42,
                    "url": "https://github.com/AntaresAndBharani/fractanomics-back/pull/42",
                    "labels": [{"name": "severity:high"}, {"name": "security"}],
                }
            ]
            return _completed(args, stdout=json.dumps(payload))
        return _completed(args)

    monkeypatch.setenv("REPORT_PATH", str(report_path))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
    monkeypatch.setenv("REPO", "AntaresAndBharani/fractanomics-back")
    monkeypatch.setenv("BASE_SHA", "abc123")
    monkeypatch.setattr(pub.subprocess, "run", fake_run)

    assert pub.main() == 0
    assert all(cmd[:2] != ["git", "push"] for cmd in calls)
    edit_cmds = [cmd for cmd in calls if cmd[:3] == ["gh", "pr", "edit"]]
    assert len(edit_cmds) == 2
    assert "--remove-label" in edit_cmds[1]
    assert "severity:high" in edit_cmds[1]
    assert "severity:medium" in edit_cmds[1]


def test_main_unfixable_findings_creates_tracking_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pub = _load_publisher()
    report_path = tmp_path / "report.json"
    summary_path = tmp_path / "summary.md"
    report_path.write_text(
        json.dumps(
            {
                "vulnerabilities_found": True,
                "fixes_applied": False,
                "findings": [
                    {
                        "id": "SEC-1",
                        "severity": "critical",
                        "status": "manual_action_required",
                        "remediation": "Rotate key manually.",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    calls: list[list[str]] = []

    def fake_run(
        args: list[str], check: bool = True, text: bool = True, capture_output: bool = True
    ) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[:3] == ["git", "status", "--porcelain"]:
            return _completed(args, stdout="")
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _completed(args, stdout="abc123\n")
        if args[:3] == ["gh", "issue", "list"]:
            return _completed(args, stdout="[]")
        if args[:3] == ["gh", "issue", "create"]:
            return _completed(
                args, stdout="https://github.com/AntaresAndBharani/fractanomics-back/issues/77\n"
            )
        return _completed(args)

    monkeypatch.setenv("REPORT_PATH", str(report_path))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
    monkeypatch.setenv("REPO", "AntaresAndBharani/fractanomics-back")
    monkeypatch.setenv("BASE_SHA", "abc123")
    monkeypatch.setattr(pub.subprocess, "run", fake_run)

    assert pub.main() == 0
    issue_creates = [cmd for cmd in calls if cmd[:3] == ["gh", "issue", "create"]]
    assert len(issue_creates) == 1
    assert pub.UNFIXED_ISSUE_MARKER in issue_creates[0][issue_creates[0].index("--body") + 1]
    assert "severity:critical" in issue_creates[0]


def test_security_review_workflow_contract() -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert PROMPT_PATH.exists()
    assert PUBLISHER_PATH.exists()
    assert 'cron: "0 6 * * 1,3,5"' in text
    assert "actions/checkout@v7" in text
    assert "actions/setup-python@v7" in text
    assert "anthropics/claude-code-action@v1" in text
    assert "CLAUDE_CODE_OAUTH_TOKEN" in text
    assert "--model opus --effort medium" in text
    assert "--max-turns 120" in text
    assert '--disallowedTools "Agent,Task"' in text
    assert "format('{0}', inputs.open_as_draft) || 'false'" in text
    assert "format('{0}', inputs.dry_run) || 'false'" in text
    assert "rm -f security_review_output.json" in text

    # Ensure workflow inputs are never interpolated directly inside run: blocks.
    in_run_block = False
    run_indent = 0
    for line in text.splitlines():
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if stripped.startswith("run:"):
            in_run_block = stripped.endswith("|") or stripped.endswith(">")
            run_indent = indent
            assert "${{ inputs." not in stripped
            continue
        if in_run_block:
            if stripped and indent <= run_indent:
                in_run_block = False
            else:
                assert "${{ inputs." not in line
