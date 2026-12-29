#!/usr/bin/env python3
"""Sync, validate and publish vendored Claude Code plugins.

Vendors a curated subset of ``anthropics/claude-plugins-official`` into
``.claude/plugins/`` (a local Claude Code marketplace) so that workflows can load
pinned, reviewable plugins via ``plugin_marketplaces: ./.claude/plugins``.

Modes (python 3.12, stdlib only):
  --check    Offline validation of manifest, marketplace.json, plugin.json,
             exclusions, exact file set + SHA-256, UTF-8 without BOM, LF endings.
  --sync     Download upstream (or use --source-dir), refresh vendored files,
             regenerate marketplace.json and manifest, write a JSON report.
  --publish  Commit + push a rolling branch and create/update a PR when the
             working tree changed. Honors DRY_RUN=true.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGINS_DIR = ROOT / ".claude" / "plugins"
MANIFEST_PATH = PLUGINS_DIR / "manifest.json"
MARKETPLACE_PATH = PLUGINS_DIR / ".claude-plugin" / "marketplace.json"
PLUGIN_ROOT = PLUGINS_DIR / "plugins"
DEFAULT_REPORT = Path("/tmp/claude_plugins_sync_report.json")  # noqa: S108
REF_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
BRANCH = "chore/update-claude-plugins"
BOT_NAME = "claude[bot]"
BOT_EMAIL = "41898282+claude[bot]@users.noreply.github.com"
LABELS = ("dependencies", "claude-plugins")
REVIEW_LABEL = "needs-human-review"


class SyncError(Exception):
    """Raised for validation or sync failures."""


# --------------------------------------------------------------------------- helpers
def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SyncError(f"cannot read JSON {path}: {exc}") from exc


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, sort_keys=False) + "\n", encoding="utf-8", newline="\n"
    )


def is_excluded(relpath: str, globs: list[str]) -> bool:
    return any(fnmatch.fnmatch(relpath, g) for g in globs)


def normalize(data: bytes) -> bytes:
    """Normalize text payloads to LF; leave binary-looking data untouched."""
    if b"\x00" in data:
        return data
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    if text.startswith("\ufeff"):
        text = text[1:]
    return text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")


def plugin_files(plugin_dir: Path) -> dict[str, Path]:
    return {
        p.relative_to(plugin_dir).as_posix(): p
        for p in sorted(plugin_dir.rglob("*"))
        if p.is_file()
    }


def load_manifest() -> dict:
    manifest = read_json(MANIFEST_PATH)
    for key in (
        "schema_version",
        "marketplace_name",
        "upstream_repo",
        "upstream_ref",
        "upstream_sha",
        "exclude_globs",
        "plugins",
        "plugin_metadata",
    ):
        if key not in manifest:
            raise SyncError(f"manifest.json missing key: {key}")
    return manifest


# --------------------------------------------------------------------------- check
def run_check() -> list[str]:
    errors: list[str] = []
    try:
        manifest = load_manifest()
    except SyncError as exc:
        return [str(exc)]
    if manifest["schema_version"] != 1:
        errors.append("manifest schema_version must be 1")
    if not SHA_RE.match(str(manifest["upstream_sha"])):
        errors.append("manifest upstream_sha must be a 40-char lowercase hex SHA")
    plugins = manifest["plugins"]
    if len(set(plugins)) != len(plugins):
        errors.append("manifest plugins contains duplicates")
    try:
        marketplace = read_json(MARKETPLACE_PATH)
    except SyncError as exc:
        return [*errors, str(exc)]
    if marketplace.get("name") != manifest["marketplace_name"]:
        errors.append("marketplace.json name does not match manifest marketplace_name")
    if not isinstance(marketplace.get("owner"), dict) or not marketplace["owner"].get("name"):
        errors.append("marketplace.json owner.name is required")
    entries = {p.get("name"): p for p in marketplace.get("plugins", [])}
    if sorted(entries) != sorted(plugins):
        errors.append("marketplace.json plugins do not match manifest plugins")
    for name in plugins:
        if entries.get(name, {}).get("source") != f"./plugins/{name}":
            errors.append(f"marketplace.json source for {name} must be ./plugins/{name}")
        pdir = PLUGIN_ROOT / name
        if not (pdir / ".claude-plugin" / "plugin.json").is_file():
            errors.append(f"{name}: missing .claude-plugin/plugin.json")
            continue
        pj = read_json(pdir / ".claude-plugin" / "plugin.json")
        if pj.get("name") != name:
            errors.append(f"{name}: plugin.json name mismatch")
        meta = manifest["plugin_metadata"].get(name)
        if not meta:
            errors.append(f"{name}: missing plugin_metadata")
            continue
        if meta.get("version") != pj.get("version"):
            errors.append(f"{name}: manifest version != plugin.json version")
        expected = meta.get("files", {})
        actual = plugin_files(pdir)
        for rel in sorted(set(actual) | set(expected)):
            if is_excluded(rel, manifest["exclude_globs"]) and rel in actual:
                errors.append(f"{name}/{rel}: excluded file present")
            elif rel not in expected:
                errors.append(f"{name}/{rel}: not tracked in manifest")
            elif rel not in actual:
                errors.append(f"{name}/{rel}: tracked file missing")
            else:
                data = actual[rel].read_bytes()
                if sha256_bytes(data) != expected[rel]:
                    errors.append(f"{name}/{rel}: checksum mismatch")
                if b"\x00" not in data:
                    if data.startswith(b"\xef\xbb\xbf"):
                        errors.append(f"{name}/{rel}: UTF-8 BOM")
                    if b"\r" in data:
                        errors.append(f"{name}/{rel}: CR line endings")
    extra = [d.name for d in PLUGIN_ROOT.iterdir() if d.is_dir()] if PLUGIN_ROOT.is_dir() else []
    for name in extra:
        if name not in plugins:
            errors.append(f"untracked plugin directory: {name}")
    return errors


# --------------------------------------------------------------------------- sync
class _StripAuthRedirect(urllib.request.HTTPRedirectHandler):
    """Drop the Authorization header when a redirect leaves the original host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if (
            new is not None
            and urllib.parse.urlparse(newurl).netloc != urllib.parse.urlparse(req.full_url).netloc
        ):
            new.headers.pop("Authorization", None)
        return new


def http_get(url: str, token: str | None, accept: str | None = None) -> bytes:
    req = urllib.request.Request(url)  # noqa: S310
    req.add_header("User-Agent", "fractanomics-claude-plugins-sync")
    if accept:
        req.add_header("Accept", accept)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    opener = urllib.request.build_opener(_StripAuthRedirect)
    with opener.open(req, timeout=120) as resp:
        return resp.read()


def resolve_sha(repo: str, ref: str, token: str | None) -> str:
    if SHA_RE.match(ref):
        return ref
    body = http_get(
        f"https://api.github.com/repos/{repo}/commits/{ref}", token, "application/vnd.github.sha"
    )
    sha = body.decode("utf-8").strip()
    if not SHA_RE.match(sha):
        raise SyncError(f"could not resolve {repo}@{ref} to a SHA")
    return sha


def safe_extract(tar_bytes: bytes, dest: Path) -> Path:
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
        members = tf.getmembers()
        for m in members:
            parts = Path(m.name).parts
            if m.issym() or m.islnk():
                continue  # links are never vendored
            if Path(m.name).is_absolute() or ".." in parts:
                raise SyncError(f"unsafe path in archive: {m.name}")
        regular = [m for m in members if m.isfile() or m.isdir()]
        tf.extractall(dest, members=regular, filter="data")
    roots = [p for p in dest.iterdir() if p.is_dir()]
    if len(roots) != 1:
        raise SyncError("unexpected archive layout")
    return roots[0]


def build_marketplace(manifest: dict, owner: dict) -> dict:
    return {
        "$schema": "https://anthropic.com/claude-code/marketplace.schema.json",
        "name": manifest["marketplace_name"],
        "description": "Pinned subset of anthropics/claude-plugins-official vendored for CI.",
        "owner": owner,
        "plugins": [
            {
                "name": n,
                "description": manifest["plugin_metadata"][n].get("description", ""),
                "version": manifest["plugin_metadata"][n]["version"],
                "source": f"./plugins/{n}",
            }
            for n in manifest["plugins"]
        ],
    }


def run_sync(ref: str | None, source_dir: Path | None, report_out: Path) -> dict:
    manifest = load_manifest()
    ref = ref or manifest["upstream_ref"]
    if not REF_RE.match(ref) or ref.startswith("-") or ".." in ref:
        raise SyncError(f"invalid ref: {ref!r}")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    tmp = Path(tempfile.mkdtemp(prefix="claude-plugins-"))
    try:
        if source_dir:
            upstream_root = source_dir
            sha = ref if SHA_RE.match(ref) else manifest["upstream_sha"]
        else:
            sha = resolve_sha(manifest["upstream_repo"], ref, token)
            tar = http_get(
                f"https://api.github.com/repos/{manifest['upstream_repo']}/tarball/{sha}", token
            )
            upstream_root = safe_extract(tar, tmp)
        old_sha = manifest["upstream_sha"]
        old_versions = {n: m.get("version") for n, m in manifest["plugin_metadata"].items()}
        old_files = {n: dict(m.get("files", {})) for n, m in manifest["plugin_metadata"].items()}
        new_meta: dict[str, dict] = {}
        owner = {"name": "Fractanomics"}
        for name in manifest["plugins"]:
            src = upstream_root / "plugins" / name
            pj = src / ".claude-plugin" / "plugin.json"
            if not pj.is_file():
                raise SyncError(f"upstream plugin missing or malformed: {name}")
            dst = PLUGIN_ROOT / name
            if dst.exists():
                shutil.rmtree(dst)
            files: dict[str, str] = {}
            for rel, path in plugin_files(src).items():
                if is_excluded(rel, manifest["exclude_globs"]) or path.is_symlink():
                    continue
                data = normalize(path.read_bytes())
                out = dst / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(data)
                if os.access(path, os.X_OK):
                    out.chmod(0o755)
                files[rel] = sha256_bytes(data)
            meta = json.loads((dst / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
            new_meta[name] = {
                "version": meta.get("version", "0.0.0"),
                "description": meta.get("description", ""),
                "files": dict(sorted(files.items())),
            }
        changed = [n for n in manifest["plugins"] if new_meta[n]["files"] != old_files.get(n)]
        hook_files = sorted(
            f"{n}/{rel}"
            for n in changed
            for rel in set(new_meta[n]["files"]) | set(old_files.get(n, {}))
            if "hooks/" in f"/{rel}"
            and new_meta[n]["files"].get(rel) != old_files.get(n, {}).get(rel)
        )
        # Only move the pin when vendored content actually changes (no noisy no-op PRs).
        if changed:
            manifest["upstream_sha"] = sha
            manifest["synced_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        manifest["plugin_metadata"] = new_meta
        write_json(MANIFEST_PATH, manifest)
        write_json(MARKETPLACE_PATH, build_marketplace(manifest, owner))
        report = {
            "old_sha": old_sha,
            "new_sha": manifest["upstream_sha"],
            "upstream_ref": ref,
            "changed_plugins": changed,
            "versions": {
                n: {"old": old_versions.get(n), "new": new_meta[n]["version"]}
                for n in manifest["plugins"]
            },
            "hooks_changed": bool(hook_files),
            "changed_hook_files": hook_files,
        }
        report_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        return report
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- publish
def run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True, check=check)  # noqa: S603


def summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")


def build_pr_body(report: dict) -> str:
    rows = "\n".join(
        f"| `{n}` | {v['old']} | {v['new']} | {'yes' if n in report['changed_plugins'] else 'no'} |"
        for n, v in report["versions"].items()
    )
    warn = ""
    if report["hooks_changed"]:
        files = "\n".join(f"- `{f}`" for f in report["changed_hook_files"])
        warn = (
            "> [!WARNING]\n> Plugin **hook** files changed. Hooks execute in CI; review them "
            f"manually before merging.\n\n{files}\n\n"
        )
    return (
        "## Change Summary\n\n"
        "Automated weekly refresh of vendored Claude plugins from "
        "`anthropics/claude-plugins-official`.\n\n"
        f"- Upstream SHA: `{report['old_sha'][:12]}` -> `{report['new_sha'][:12]}`\n\n"
        f"{warn}"
        "| Plugin | Old version | New version | Files changed |\n|---|---|---|---|\n"
        f"{rows}\n\n"
        "## Pre-PR Audit & Blast-Radius\n\n"
        "- **Behavioral Delta:** Only files under `.claude/plugins/` and its manifest changed; "
        "application runtime code and CD workflows are untouched.\n"
        "- **Audit Outcome:** Automated `sync_claude_plugins.py --check` passed "
        "(exact file set, SHA-256, LF/UTF-8); PR Review performs the independent review.\n"
        "- **Residual Risks / Assumptions:** Upstream content is trusted by pin; "
        "hook changes are flagged.\n"
        "- **Architecture Impact:** None\n\n"
        "## Verification Checklist\n\n"
        "- [x] `python3 .github/workflows/scripts/sync_claude_plugins.py --check`\n"
    )


def run_publish(report_path: Path) -> int:
    dry = os.environ.get("DRY_RUN", "").lower() == "true"
    report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
    status = run(["git", "status", "--porcelain", "--", ".claude/plugins"]).stdout.strip()
    if not status:
        summary("### Claude plugins sync\n\nNo upstream changes; nothing to publish.")
        print("No changes to publish.")
        return 0
    summary(
        "### Claude plugins sync\n\nChanged plugins: "
        + (", ".join(report.get("changed_plugins", [])) or "metadata")
    )
    if dry:
        summary("\nDRY_RUN=true: no branch pushed, no PR created.")
        print("DRY_RUN=true; skipping publish.")
        return 0
    run(["git", "config", "user.name", BOT_NAME])
    run(["git", "config", "user.email", BOT_EMAIL])
    run(["git", "checkout", "-B", BRANCH])
    run(["git", "add", "--", ".claude/plugins"])
    run(["git", "commit", "-m", "chore(claude-plugins): sync vendored plugins from upstream"])
    remote = run(["git", "ls-remote", "--heads", "origin", BRANCH]).stdout.strip()
    push = ["git", "push", "origin", f"HEAD:{BRANCH}"]
    if remote:
        remote_sha = remote.split()[0]
        fetch_res = run(["git", "fetch", "origin", BRANCH], check=False)
        remote_tree = (
            run(["git", "rev-parse", "FETCH_HEAD^{tree}"], check=False)
            if fetch_res.returncode == 0
            else None
        )
        local_tree = run(["git", "rev-parse", "HEAD^{tree}"]).stdout.strip()
        if (
            remote_tree is not None
            and remote_tree.returncode == 0
            and remote_tree.stdout.strip() == local_tree
        ):
            push = []
        else:
            push.insert(2, f"--force-with-lease=refs/heads/{BRANCH}:{remote_sha}")
    if push:
        run(push)
    body = build_pr_body(report) if report else "Automated Claude plugin refresh."
    labels = list(LABELS) + ([REVIEW_LABEL] if report.get("hooks_changed") else [])
    for label in labels:
        run(["gh", "label", "create", label], check=False)
    existing = run(
        [
            "gh",
            "pr",
            "list",
            "--head",
            BRANCH,
            "--base",
            "main",
            "--state",
            "open",
            "--json",
            "number",
            "--jq",
            ".[0].number // empty",
        ]
    ).stdout.strip()
    if existing:
        run(["gh", "pr", "edit", existing, "--body", body])
        for label in labels:
            run(["gh", "pr", "edit", existing, "--add-label", label], check=False)
        print(f"Updated PR #{existing}")
    else:
        cmd = [
            "gh",
            "pr",
            "create",
            "--base",
            "main",
            "--head",
            BRANCH,
            "--title",
            "chore(claude-plugins): weekly upstream plugin sync",
            "--body",
            body,
        ]
        for label in labels:
            cmd += ["--label", label]
        res = run(cmd, check=False)
        if res.returncode != 0:  # labels may not exist; retry without
            run([c for i, c in enumerate(cmd) if c != "--label" and cmd[i - 1] != "--label"])
        print("Created PR")
    return 0


# --------------------------------------------------------------------------- cli
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--sync", action="store_true")
    mode.add_argument("--publish", action="store_true")
    ap.add_argument("--ref")
    ap.add_argument("--source-dir", type=Path)
    ap.add_argument("--report-out", type=Path, default=DEFAULT_REPORT)
    ap.add_argument("--report-path", type=Path, default=DEFAULT_REPORT)
    args = ap.parse_args(argv)
    try:
        if args.check:
            errors = run_check()
            for e in errors:
                print(f"ERROR: {e}", file=sys.stderr)
            if not errors:
                print("claude plugins OK")
            return 1 if errors else 0
        if args.sync:
            report = run_sync(args.ref, args.source_dir, args.report_out)
            print(json.dumps(report, indent=2))
            return 0
        return run_publish(args.report_path)
    except (SyncError, subprocess.CalledProcessError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
