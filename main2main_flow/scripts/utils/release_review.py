"""Validate release evidence and allowed edits. Never rewrite plugin code."""

import json
import shutil
from pathlib import Path

from .commit_ref import _replace_in_tracked_files
from .utils import (
    RELEASE_AFTER_FILE, RELEASE_DECISIONS_FILE, RELEASE_INVENTORY_FILE, run_git, run_git_bytes,
)

# Decisions handled deterministically without requiring per-hit AI JSON entries.
_AUTO_DECISIONS = ("update_marker", "update_build_default", "auto_keep")


def _forbidden_edit_reason(plugin: Path, name: str, *, allowed_e2e: set[str] | None = None) -> str:
    """Return a non-empty reason if *name* is outside the allowed release edit scope.

    Allowed (aligned with main2main and PR #26556):
      - Plugin source files (vllm_ascend/**), including deleting obsolete patch files
      - Non-E2E unit tests (tests/ut/**, tests/unit/**), including new test files
      - E2E test files that already contain old-release version hits (allowed_e2e)
    Forbidden (hard boundaries):
      - .github/ (except markers already updated by the system)
      - Other tests/e2e/ files without old-release hits
      - docs/, release_notes/, README*, CHANGELOG*, *.md, *.rst
      - symlinks
    """
    path = plugin / name
    parts = Path(name).parts
    if path.is_symlink():
        return "symlink"
    if parts and parts[0] == ".github":
        return "protected_ci_or_pin"
    if len(parts) >= 2 and parts[0] == "tests" and parts[1] == "e2e":
        if not allowed_e2e or name not in allowed_e2e:
            return "protected_e2e_test"
    if set(parts) & {"docs", "release_notes"}:
        return "protected_docs"
    if path.name.startswith(("README", "CHANGELOG")) or path.suffix.lower() in (".md", ".rst"):
        return "protected_docs"
    if not path.exists():
        # Allow deleting obsolete files under vllm_ascend/ or tests/ut/ (e.g. obsolete patches).
        if not parts or parts[0] not in ("vllm_ascend", "tests"):
            return "non_regular_file"
    elif not path.is_file():
        return "non_regular_file"
    return ""


class ReleaseReview:
    def __init__(self, step_dir, record, pin_file, original, config):
        self.record = record
        self.plugin = step_dir / "plugin"
        self.inventory = step_dir / RELEASE_INVENTORY_FILE
        self.decisions = step_dir / RELEASE_DECISIONS_FILE
        self.after = step_dir / RELEASE_AFTER_FILE
        self.inputs = dict(release_inventory=str(self.inventory), release_decisions=str(self.decisions),
                           release_after=str(self.after), old_vllm_path=str(step_dir / "old"))
        self.options = dict(release_dir=str(step_dir.resolve()), model_config=config)
        self.markers = record["update"]["files_updated"]
        self.fixed = {self.plugin / p: (self.plugin / p).read_bytes() for p in self.markers}
        self.fixed[pin_file] = original
        self.hits = {
            i: h for i, h in enumerate(record["hits"], 1)
            if h["decision"] not in _AUTO_DECISIONS
        }
        self.allowed_e2e = {
            h["path"] for h in record["hits"]
            if h["path"].startswith("tests/e2e/")
        }
        self.changed: set[str] = set()
        self.snapshot = None
        self.proposals: list[int] = []

    def begin_attempt(self):
        self.snapshot = None
        self.check_scope()
        self.decisions.unlink(missing_ok=True)
        self.after.unlink(missing_ok=True)

    def revert_forbidden_edits(self) -> list[str]:
        """Revert any edits to forbidden files or untracked/staged changes.

        Mirrors main2main's ``_revert_e2e_test_edits``: instead of crashing the
        entire run on a single stray edit, restore forbidden paths so the
        adapter receives concrete feedback in ``error_logs`` and can self-correct.
        """
        reverted: list[str] = []

        # 1. Restore protected pins and system-updated markers byte-for-byte.
        for path, expected in self.fixed.items():
            if path.is_symlink() or not path.is_file() or path.read_bytes() != expected:
                if path.is_symlink():
                    path.unlink()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(expected)
                try:
                    rel = path.relative_to(self.plugin).as_posix()
                except ValueError:
                    rel = path.name
                reverted.append(f"{rel} (protected_pin)")

        # 2. Unstage any staged changes (adapter must never stage/commit).
        staged = run_git(self.plugin, "diff", "--cached", "--name-only").splitlines()
        if staged:
            run_git(self.plugin, "reset", "HEAD", "--")
            for name in staged:
                if name:
                    reverted.append(f"{name} (staged_edit)")

        # 3. Remove untracked files only when they fall outside allowed source/UT dirs.
        untracked = [p for p in run_git(self.plugin, "ls-files", "--others", "--exclude-standard").splitlines() if p]
        for name in untracked:
            parts = Path(name).parts
            allowed_new = bool(parts and (parts[0] == "vllm_ascend" or (
                len(parts) >= 2 and parts[0] == "tests" and parts[1] in ("ut", "unit")
            ))) and not _forbidden_edit_reason(self.plugin, name, allowed_e2e=self.allowed_e2e)
            if not allowed_new:
                full = self.plugin / name
                if full.is_dir() and not full.is_symlink():
                    shutil.rmtree(full)
                elif full.exists() or full.is_symlink():
                    full.unlink()
                reverted.append(f"{name} (untracked_file)")

        # 4. Revert tracked edits that violate hard protection boundaries.
        paths = run_git_bytes(self.plugin, "diff", "--name-only", "--no-renames", "-z", "HEAD")
        changed = set(paths.decode().split("\0")) - {"", *self.markers}
        for name in sorted(changed):
            reason = _forbidden_edit_reason(self.plugin, name, allowed_e2e=self.allowed_e2e)
            if reason:
                run_git(self.plugin, "checkout", "HEAD", "--", name)
                reverted.append(f"{name} ({reason})")

        # 5. Restore file mode changes (e.g. chmod +x).
        summary = run_git(self.plugin, "diff", "--summary", "HEAD")
        for line in summary.splitlines():
            if line.strip().startswith("mode change "):
                # Format: " mode change 100644 => 100755 path/to/file"
                parts = line.strip().split(" ", 4)
                if len(parts) == 5:
                    fname = parts[4]
                    if fname not in self.markers:
                        run_git(self.plugin, "checkout", "HEAD", "--", fname)
                        reverted.append(f"{fname} (file_mode_change)")

        return reverted

    def check_scope(self):
        for path, expected in self.fixed.items():
            if path.is_symlink() or not path.is_file() or path.read_bytes() != expected:
                raise RuntimeError(f"Protected release or development pin changed: {path.name}")
        if json.loads(self.inventory.read_text("utf8")) != self.record:
            raise RuntimeError("Release inventory changed")
        for name, source in self.record["sources"].items():
            repo = source["path"]
            if run_git(repo, "rev-parse", "HEAD").strip() != source["commit"] or (
                    name != "plugin" and run_git(repo, "status", "--porcelain")):
                raise RuntimeError(f"Release source changed: {name}")
        if run_git(self.plugin, "diff", "--cached", "--name-only"):
            raise RuntimeError("Staged edits require manual approval")
        for name in run_git(self.plugin, "ls-files", "--others", "--exclude-standard").splitlines():
            if not name:
                continue
            parts = Path(name).parts
            allowed_new = bool(parts and (parts[0] == "vllm_ascend" or (
                len(parts) >= 2 and parts[0] == "tests" and parts[1] in ("ut", "unit")
            ))) and not _forbidden_edit_reason(self.plugin, name, allowed_e2e=self.allowed_e2e)
            if not allowed_new:
                raise RuntimeError(f"Untracked edit requires manual approval: {name}")
        paths = run_git_bytes(self.plugin, "diff", "--name-only", "--no-renames", "-z", "HEAD")
        self.changed = set(paths.decode().split(chr(0))) - {"", *self.markers}
        for name in sorted(self.changed):
            reason = _forbidden_edit_reason(self.plugin, name, allowed_e2e=self.allowed_e2e)
            if reason:
                raise RuntimeError(f"Manual approval required ({reason}): {name}")
        if run_git(self.plugin, "diff", "--summary", "HEAD"):
            raise RuntimeError("Manual approval required for file mode changes")

    def scan_remaining(self):
        plan = self.record["plan"]
        after = {}
        _replace_in_tracked_files(self.plugin, plan["old_tag"], plan["target_tag"], dry_run=True, inventory=after)
        return after

    def reconcile(self):
        """Record any valid AI decisions and refresh the post-edit scan snapshot.

        Hard scope boundaries are enforced by ``check_scope()``. Missing or
        partial ``release_decisions.json`` entries are recorded best-effort
        rather than blocking validation — matching main2main's rule that
        pre_ci, QA, and dual-version UT/E2E/smoke are the real arbiters.
        """
        self.check_scope()
        valid_ids = set(range(1, len(self.record["hits"]) + 1))
        normalized: list[dict] = []
        proposals: list[int] = []
        seen: set[int] = set()
        if self.decisions.is_file():
            try:
                rows = json.loads(self.decisions.read_text("utf8"))
            except (OSError, json.JSONDecodeError):
                rows = []
            if isinstance(rows, list):
                for row in rows:
                    if not isinstance(row, dict) or type(row.get("id")) is not int:
                        continue
                    key = row["id"]
                    if key not in valid_ids or key in seen:
                        continue
                    action = row.get("action")
                    if action not in ("keep", "retarget", "remove", "adapt", "propose"):
                        continue
                    seen.add(key)
                    normalized.append(row)
                    if action == "propose":
                        proposals.append(key)
        self.decisions.write_text(json.dumps(normalized, indent=2, ensure_ascii=False), encoding="utf8")

        after = self.scan_remaining()
        after["needs_approval"] = proposals
        self.after.write_text(json.dumps(after, indent=2, ensure_ascii=False), encoding="utf8")
        self.snapshot = self._review_inputs()
        self.proposals = proposals

    def _review_inputs(self):
        return (run_git_bytes(self.plugin, "diff", "HEAD"), self.decisions.read_bytes(), self.after.read_bytes())

    def refresh_snapshot(self):
        """Re-scan remaining hits and refresh snapshot after valid gate/format edits."""
        self.check_scope()
        after = self.scan_remaining()
        after["needs_approval"] = list(self.proposals)
        self.after.write_text(json.dumps(after, indent=2, ensure_ascii=False), encoding="utf8")
        self.snapshot = self._review_inputs()

    def verify_review(self):
        self.check_scope()
        if self.snapshot != self._review_inputs():
            raise RuntimeError("Read-only review changed its inputs")
