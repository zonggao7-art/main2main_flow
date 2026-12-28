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


def _forbidden_edit_reason(plugin: Path, name: str) -> str:
    """Return a non-empty reason if *name* is outside the allowed release edit scope.

    Allowed (Plan A — aligned with main2main):
      - Plugin source files (e.g. vllm_ascend/**) and non-E2E tests (e.g. tests/ut/**)
        so the adapter can remove obsolete version guards, clean up comments, format,
        and apply necessary compatibility fixes verified by QA + dual-version gates.
    Forbidden (hard boundaries):
      - .github/ (except markers already updated by the system)
      - tests/e2e/ (E2E test cases are frozen, matching main2main)
      - docs/, release_notes/, README*, CHANGELOG*, *.md, *.rst
      - symlinks or missing non-regular files
    """
    path = plugin / name
    parts = Path(name).parts
    if path.is_symlink():
        return "symlink"
    if not path.is_file():
        return "non_regular_file"
    if parts and parts[0] == ".github":
        return "protected_ci_or_pin"
    if len(parts) >= 2 and parts[0] == "tests" and parts[1] == "e2e":
        return "protected_e2e_test"
    if set(parts) & {"docs", "release_notes"}:
        return "protected_docs"
    if path.name.startswith(("README", "CHANGELOG")) or path.suffix.lower() in (".md", ".rst"):
        return "protected_docs"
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

        # 3. Remove untracked files created inside the plugin checkout.
        untracked = [p for p in run_git(self.plugin, "ls-files", "--others", "--exclude-standard").splitlines() if p]
        for name in untracked:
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
            reason = _forbidden_edit_reason(self.plugin, name)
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
        if run_git(self.plugin, "ls-files", "--others", "--exclude-standard") or run_git(
                self.plugin, "diff", "--cached", "--name-only"):
            raise RuntimeError("Untracked or staged edits require manual approval")
        paths = run_git_bytes(self.plugin, "diff", "--name-only", "--no-renames", "-z", "HEAD")
        self.changed = set(paths.decode().split(chr(0))) - {"", *self.markers}
        for name in sorted(self.changed):
            reason = _forbidden_edit_reason(self.plugin, name)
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
        self.check_scope()
        if not self.decisions.is_file():
            raise ValueError("Write a fresh release decisions array for every active hit")
        rows = json.loads(self.decisions.read_text("utf8"))
        pending = dict(self.hits)
        auto_keep_hits = {
            i: h for i, h in enumerate(self.record["hits"], 1)
            if h["decision"] == "auto_keep"
        }
        seen: set[int] = set()
        actions = {}
        proposals = []
        if not isinstance(rows, list):
            raise ValueError("Expected release decisions array")
        for row in rows:
            if not isinstance(row, dict) or type(row.get("id")) is not int:
                raise ValueError("Each decision needs an integer id")
            key = row["id"]
            if key in seen:
                raise ValueError(f"Invalid, repeated or unsupported decision {key}")
            seen.add(key)
            hit = pending.pop(key, None) or auto_keep_hits.get(key)
            if not hit or not isinstance(row.get("evidence"), str) or not row["evidence"].strip():
                raise ValueError(f"Invalid, repeated or unsupported decision {key}")
            action = row.get("action")
            actions[key] = action
            if action == "propose":
                if not isinstance(row.get("plan"), str) or not row["plan"].strip():
                    raise ValueError(f"Missing proposed change for {key}")
                proposals.append(key)
            elif action in ("keep", "retarget", "remove", "adapt"):
                continue
            else:
                raise ValueError(f"Invalid action for {key}: expected keep, retarget, remove, adapt, or propose")
        if pending:
            raise ValueError(f"Missing release decisions: {list(pending)[:30]}")

        after = self.scan_remaining()
        after["needs_approval"] = proposals

        # Verify that hits marked retarget/remove/adapt actually removed the old
        # version literal on those lines, while keeping compatibility with
        # broader code/comment edits under Plan A.
        remaining_by_file: dict[str, int] = {}
        for h in after["hits"]:
            remaining_by_file[h["path"]] = remaining_by_file.get(h["path"], 0) + 1

        plan = self.record["plan"]
        old_lit, new_lit = plan["old_tag"][1:], plan["target_tag"][1:]
        new_contains_old = old_lit in new_lit
        expected_by_file: dict[str, int] = {}
        for key, before in enumerate(self.record["hits"], 1):
            act = actions.get(key, before["decision"])
            if act in ("keep", "propose", "auto_keep"):
                expected_by_file[before["path"]] = expected_by_file.get(before["path"], 0) + 1
            elif act in ("retarget", "adapt", "update_marker", "update_build_default") and new_contains_old:
                expected_by_file[before["path"]] = expected_by_file.get(before["path"], 0) + 1

        for fname, exp_count in expected_by_file.items():
            rem_count = remaining_by_file.get(fname, 0)
            if rem_count > exp_count and not new_contains_old:
                raise ValueError(
                    f"Second scan still finds {rem_count} occurrence(s) of {old_lit} in {fname} "
                    f"(expected at most {exp_count} from declared decisions)"
                )
        for fname, rem_count in remaining_by_file.items():
            exp_count = expected_by_file.get(fname, 0)
            if rem_count > exp_count and not new_contains_old:
                raise ValueError(
                    f"Second scan still finds {rem_count} undeclared occurrence(s) of {old_lit} in {fname}"
                )

        self.after.write_text(json.dumps(after, indent=2, ensure_ascii=False), encoding="utf8")
        self.snapshot = self._review_inputs()
        self.proposals = proposals

    def _review_inputs(self):
        return (run_git_bytes(self.plugin, "diff", "HEAD"), self.decisions.read_bytes(), self.after.read_bytes())

    def verify_review(self):
        self.check_scope()
        if self.snapshot != self._review_inputs():
            raise RuntimeError("Read-only review changed its inputs")
        if self.proposals:
            raise RuntimeError(f"Manual approval required for release decisions: {self.proposals}")
