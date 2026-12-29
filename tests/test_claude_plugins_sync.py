"""Tests for the vendored Claude plugin sync tool and the workflows that consume it."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / ".github" / "workflows" / "scripts" / "sync_claude_plugins.py"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
MARKETPLACE = "fractanomics-official-plugins"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sync_claude_plugins", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["sync_claude_plugins"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    mod = _load()
    plugins_dir = tmp_path / ".claude" / "plugins"
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "PLUGINS_DIR", plugins_dir)
    monkeypatch.setattr(mod, "MANIFEST_PATH", plugins_dir / "manifest.json")
    monkeypatch.setattr(
        mod, "MARKETPLACE_PATH", plugins_dir / ".claude-plugin" / "marketplace.json"
    )
    monkeypatch.setattr(mod, "PLUGIN_ROOT", plugins_dir / "plugins")
    plugins_dir.mkdir(parents=True)
    manifest = {
        "schema_version": 1,
        "marketplace_name": MARKETPLACE,
        "upstream_repo": "anthropics/claude-plugins-official",
        "upstream_ref": "main",
        "upstream_sha": "0" * 40,
        "exclude_globs": ["tests/**", "**/tests/**", "*.png", "**/*.png"],
        "plugins": ["alpha"],
        "plugin_metadata": {},
    }
    (plugins_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return mod


def _upstream(root: Path, version: str = "1.0.0", hook: str = "echo 1\n") -> Path:
    plugin = root / "plugins" / "alpha"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "alpha", "version": version, "description": "d"}), encoding="utf-8"
    )
    (plugin / "README.md").write_text("hello\r\nworld\r\n", encoding="utf-8")
    (plugin / "hooks").mkdir()
    (plugin / "hooks" / "run.sh").write_text(hook, encoding="utf-8")
    (plugin / "tests").mkdir()
    (plugin / "tests" / "t.py").write_text("x=1\n", encoding="utf-8")
    (plugin / "img.png").write_bytes(b"\x89PNG\x00")
    return root


def test_sync_then_check_passes_and_applies_exclusions(tool: ModuleType, tmp_path: Path) -> None:
    src = _upstream(tmp_path / "up")
    report = tool.run_sync("a" * 40, src, tmp_path / "report.json")
    assert tool.run_check() == []
    dest = tmp_path / ".claude" / "plugins" / "plugins" / "alpha"
    assert not (dest / "tests").exists()
    assert not (dest / "img.png").exists()
    assert b"\r" not in (dest / "README.md").read_bytes()
    assert report["hooks_changed"] is True
    assert "alpha/hooks/run.sh" in report["changed_hook_files"]
    marketplace = json.loads(tool.MARKETPLACE_PATH.read_text(encoding="utf-8"))
    assert marketplace["name"] == MARKETPLACE
    assert marketplace["plugins"][0]["source"] == "./plugins/alpha"


def test_second_sync_without_changes_is_a_noop(tool: ModuleType, tmp_path: Path) -> None:
    src = _upstream(tmp_path / "up")
    tool.run_sync("a" * 40, src, tmp_path / "r1.json")
    before = tool.MANIFEST_PATH.read_text(encoding="utf-8")
    report = tool.run_sync("a" * 40, src, tmp_path / "r2.json")
    assert report["changed_plugins"] == []
    assert report["hooks_changed"] is False
    assert tool.MANIFEST_PATH.read_text(encoding="utf-8") == before


def test_non_hook_change_does_not_flag_hooks(tool: ModuleType, tmp_path: Path) -> None:
    src = _upstream(tmp_path / "up")
    tool.run_sync("a" * 40, src, tmp_path / "r1.json")
    (src / "plugins" / "alpha" / "README.md").write_text("changed\n", encoding="utf-8")
    report = tool.run_sync("b" * 40, src, tmp_path / "r2.json")
    assert report["changed_plugins"] == ["alpha"]
    assert report["hooks_changed"] is False


def test_check_detects_tampering_and_untracked_files(tool: ModuleType, tmp_path: Path) -> None:
    tool.run_sync("a" * 40, _upstream(tmp_path / "up"), tmp_path / "r.json")
    dest = tmp_path / ".claude" / "plugins" / "plugins" / "alpha"
    (dest / "README.md").write_text("tampered\n", encoding="utf-8")
    (dest / "extra.txt").write_text("x\n", encoding="utf-8")
    errors = "\n".join(tool.run_check())
    assert "README.md: checksum mismatch" in errors
    assert "extra.txt: not tracked" in errors


@pytest.mark.parametrize("ref", ["--upload-pack=x", "a b", "main;rm"])
def test_sync_rejects_invalid_refs(tool: ModuleType, tmp_path: Path, ref: str) -> None:
    with pytest.raises(tool.SyncError):
        tool.run_sync(ref, _upstream(tmp_path / "up"), tmp_path / "r.json")


def test_publish_is_noop_when_clean_or_dry_run(
    tool: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    class Done:
        returncode = 0

        def __init__(self, stdout: str) -> None:
            self.stdout = stdout

    def fake_run(cmd: list[str], check: bool = True) -> Done:
        calls.append(cmd)
        return Done(" M .claude/plugins/manifest.json" if cmd[:2] == ["git", "status"] else "")

    monkeypatch.setattr(tool, "run", fake_run)
    monkeypatch.setenv("DRY_RUN", "true")
    assert tool.run_publish(tmp_path / "missing.json") == 0
    assert not any(c[:2] == ["git", "push"] for c in calls)

    calls.clear()
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setattr(tool, "run", lambda cmd, check=True: Done(""))
    assert tool.run_publish(tmp_path / "missing.json") == 0


def test_publish_creates_pr_with_hook_warning(
    tool: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    class Done:
        returncode = 0

        def __init__(self, stdout: str = "") -> None:
            self.stdout = stdout

    def fake_run(cmd: list[str], check: bool = True) -> Done:
        calls.append(cmd)
        return Done(" M x" if cmd[:2] == ["git", "status"] else "")

    report = {
        "old_sha": "a" * 40,
        "new_sha": "b" * 40,
        "changed_plugins": ["alpha"],
        "versions": {"alpha": {"old": "1", "new": "2"}},
        "hooks_changed": True,
        "changed_hook_files": ["alpha/hooks/run.sh"],
    }
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    monkeypatch.setattr(tool, "run", fake_run)
    monkeypatch.setenv("DRY_RUN", "false")
    assert tool.run_publish(path) == 0
    create = next(c for c in calls if c[:3] == ["gh", "pr", "create"])
    assert "needs-human-review" in create
    assert "Architecture Impact:** None" in create[create.index("--body") + 1]
    assert ["git", "push", "origin", "HEAD:chore/update-claude-plugins"] in calls


def test_committed_vendored_plugins_are_valid() -> None:
    mod = _load()
    assert mod.run_check() == []


def _workflow(name: str) -> str:
    return (WORKFLOWS / f"{name}.yml").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("name", "plugins"),
    [
        ("claude", ["code-review", "pr-review-toolkit", "security-guidance", "feature-dev"]),
        ("pr-review", ["code-review", "pr-review-toolkit", "security-guidance"]),
        ("security-review", ["security-guidance"]),
    ],
)
def test_claude_workflows_load_vendored_marketplace(name: str, plugins: list[str]) -> None:
    text = _workflow(name)
    assert "plugin_marketplaces: ./.claude/plugins" in text
    for plugin in plugins:
        assert f"{plugin}@{MARKETPLACE}" in text
    manifest = json.loads((REPO_ROOT / ".claude/plugins/manifest.json").read_text(encoding="utf-8"))
    for plugin in re.findall(rf"(\S+)@{MARKETPLACE}", text):
        assert plugin in manifest["plugins"]


def test_pr_review_keeps_auto_merge_and_security_guard_env() -> None:
    text = _workflow("pr-review")
    assert "gh pr merge" in text and "--squash" in text and "--match-head-commit" in text
    assert "[skip pr-review]" in text
    assert 'ENABLE_STOP_REVIEW: "0"' in _workflow("security-review")


def test_update_workflow_contract() -> None:
    text = _workflow("update-claude-plugins")
    assert 'cron: "0 5 * * 0"' in text
    assert "actions/checkout@v7" in text and "actions/setup-python@v7" in text
    assert "--sync" in text and "--check" in text and "--publish" in text
    for block in re.findall(r"run: \|\n((?:\s{10,}.*\n)+)", text):
        assert "${{" not in block


def test_sync_rejects_parent_traversal_refs(tool: ModuleType, tmp_path: Path) -> None:
    with pytest.raises(tool.SyncError):
        tool.run_sync("a/../b", _upstream(tmp_path / "up"), tmp_path / "r.json")


def test_pin_does_not_move_without_plugin_changes(tool: ModuleType, tmp_path: Path) -> None:
    src = _upstream(tmp_path / "up")
    tool.run_sync("a" * 40, src, tmp_path / "r1.json")
    before = tool.MANIFEST_PATH.read_text(encoding="utf-8")
    report = tool.run_sync("c" * 40, src, tmp_path / "r2.json")
    assert report["changed_plugins"] == []
    assert tool.MANIFEST_PATH.read_text(encoding="utf-8") == before


def test_pr_review_gates_hook_changes_and_human_label() -> None:
    text = _workflow("pr-review")
    assert "needs-human-review" in text
    assert "pr-review-hooks-gate" in text
    assert "^\\.claude/plugins/(.*/)?hooks(/|$)" in text
    assert "PR_FILES=$(gh api --paginate" in text
    assert '<<< "$PR_FILES"' in text
    assert text.index("pr-review-hooks-gate") < text.index('"[skip pr-review]"')


@pytest.mark.parametrize("name", ["claude", "pr-review", "security-review"])
def test_llm_hooks_disabled_in_ci(name: str) -> None:
    text = _workflow(name)
    for guard in (
        'ENABLE_CODE_SECURITY_REVIEW: "0"',
        'ENABLE_STOP_REVIEW: "0"',
        'ENABLE_COMMIT_REVIEW: "0"',
    ):
        assert guard in text


def test_update_workflow_checkout_uses_pat() -> None:
    text = _workflow("update-claude-plugins")
    assert "token: ${{ secrets.ORCHESTRATION_PAT || secrets.GITHUB_TOKEN }}" in text


def test_publish_updates_existing_remote_branch_with_explicit_lease(
    tool: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    remote_sha = "f" * 40

    class Done:
        def __init__(self, stdout: str = "", returncode: int = 0) -> None:
            self.stdout = stdout
            self.returncode = returncode

    def fake_run(cmd: list[str], check: bool = True) -> Done:
        calls.append(cmd)
        if cmd[:2] == ["git", "status"]:
            return Done(" M .claude/plugins/manifest.json")
        if cmd[:2] == ["git", "ls-remote"]:
            return Done(f"{remote_sha}\trefs/heads/chore/update-claude-plugins\n")
        if cmd[:3] == ["git", "rev-parse", "FETCH_HEAD^{tree}"]:
            return Done("111111\n")
        if cmd[:3] == ["git", "rev-parse", "HEAD^{tree}"]:
            return Done("222222\n")
        return Done("")

    monkeypatch.setattr(tool, "run", fake_run)
    monkeypatch.setenv("DRY_RUN", "false")
    assert tool.run_publish(tmp_path / "missing.json") == 0
    assert ["git", "fetch", "origin", "chore/update-claude-plugins"] in calls
    assert [
        "git",
        "push",
        f"--force-with-lease=refs/heads/chore/update-claude-plugins:{remote_sha}",
        "origin",
        "HEAD:chore/update-claude-plugins",
    ] in calls
