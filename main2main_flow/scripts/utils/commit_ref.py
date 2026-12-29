#!/usr/bin/env python3
"""Replace a pinned vLLM commit reference across tracked vllm-ascend files.

The main2main pipeline updates the vLLM commit reference at every verified
step. This script makes that update deterministic and avoids broad shell
commands such as `grep | xargs sed`.

Usage:
    python3 commit_ref.py \\
      --ascend-path <path> \\
      --old-commit <40-char-sha> \\
      --new-commit <40-char-sha>

Output (stdout):
    JSON with files_updated and replacement_count.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from main2main_flow.scripts.utils.utils import run_git, ts_print

COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40}$")


def _validate_commit(label: str, value: str) -> str:
    if not COMMIT_RE.fullmatch(value):
        ts_print(f"Error: {label} must be a 40-character git SHA", file=sys.stderr)
        sys.exit(1)
    return value.lower()


RELEASE_MARKER = ".github/vllm-release-tag.commit"


def _tracked_files(repo: Path, skipped: list | None = None) -> list[Path]:
    # A gitlink names a separate repository. A symlink may point outside the plugin,
    # even when Windows has checked it out as a regular file.
    files = []
    for entry in run_git(repo, "ls-files", "--stage", "-z").split("\0"):
        if not entry:
            continue
        info, name = entry.split("\t", 1)
        mode, _, stage = info.split()
        if stage != "0":
            raise ValueError(f"Unmerged file: {name}")
        path = repo / name
        if mode in ("160000", "120000") or path.is_symlink():
            if skipped is not None:
                skipped.append({"path": name, "mode": mode})
            continue
        files.append(path)
    return files


def _replace_in_tracked_files(
    repo: Path,
    old_commit: str,
    new_commit: str,
    dry_run: bool,
    *,
    inventory: dict | None = None,
) -> list[dict[str, int | str]]:
    release = inventory is not None
    old_bytes = (old_commit.removeprefix("v") if release else old_commit).encode("ascii")
    new_bytes = new_commit.encode("ascii")
    if not old_bytes:
        raise ValueError("Empty search term")
    updated = []
    writes = {}
    if release:
        inventory.update(hits=[], skipped=[], search="git ls-files --stage -z + literal bytes, exclude NUL")
    for path in _tracked_files(repo, inventory["skipped"] if release else None):
        if not path.is_file():
            if release and not dry_run:
                raise ValueError(f"Missing tracked file: {path}")
            continue
        data = path.read_bytes()
        if b"\0" in data:
            continue
        count = data.count(old_bytes)
        if count == 0:
            continue
        if not release:
            if not dry_run:
                path.write_bytes(data.replace(old_bytes, new_bytes))
            updated.append({"path": str(path.relative_to(repo)), "replacements": count})
            continue

        name = path.relative_to(repo).as_posix()
        marker = name == RELEASE_MARKER
        build_file = path.parent == repo and path.name.startswith("Dockerfile")
        old_tag = old_commit.encode("ascii")
        if marker and not dry_run and data.strip() != old_tag:
            raise ValueError("Release marker changed after detection")
        replacements = 0
        lines = data.split(b"\n")
        parts = Path(name).parts
        static_doc = (
            bool(set(parts) & {"docs", "release_notes", "examples"})
            or name.startswith(".github/")
            or path.name.startswith(("README", "CHANGELOG"))
            or path.suffix.lower() in (".md", ".rst", ".txt")
        )
        for number, line in enumerate(lines, 1):
            if old_bytes not in line:
                continue
            default = build_file and line.removesuffix(b"\r") == b"ARG VLLM_TAG=" + old_tag
            if marker or default:
                lines[number - 1] = line.replace(old_tag, new_bytes, 1)
                replacements += 1
                decision = "update_marker" if marker else "update_build_default"
            elif static_doc:
                decision = "auto_keep"
            elif build_file or name.startswith("tests/") or not name.endswith(".py"):
                decision = "review_only"
            else:
                decision = "compare_sources" if b"vllm_version_is" in line else "review_only"
            for match in re.finditer(re.escape(old_bytes), line):
                inventory["hits"].append(dict(path=name, line=number, byte_column=match.start() + 1,
                                              text=line.decode("utf8", "replace").rstrip(), decision=decision))
        if replacements:
            writes[name] = (data, b"\n".join(lines), replacements)
    if release:
        hits = inventory["hits"]
        inventory.update(occurrences=len(hits), files=len({h["path"] for h in hits}),
                         other_occurrences=sum(h["path"] != RELEASE_MARKER for h in hits))
        if not dry_run:
            if RELEASE_MARKER not in writes:
                raise ValueError("Missing tracked release marker")
            for name, (before, after, replacements) in writes.items():
                path = repo / name
                if path.is_symlink() or path.read_bytes() != before:
                    raise ValueError(f"File changed during scan: {name}")
                path.write_bytes(after)
                updated.append({"path": name, "replacements": replacements})
    return updated


def run_update(ascend_path: Path, old_commit: str, new_commit: str, *,
               inventory: dict | None = None) -> dict:
    """Update a development pin everywhere, or only the release marker and exact top-level Dockerfile* defaults."""
    if inventory is None:
        old_commit = old_commit.lower()
        new_commit = new_commit.lower()
    updated = _replace_in_tracked_files(ascend_path, old_commit, new_commit, dry_run=False,
                                        inventory=inventory)
    if not updated:
        raise ValueError(
            f"old commit {old_commit} not found in any tracked file in {ascend_path}"
        )
    return {
        "old_commit": old_commit,
        "new_commit": new_commit,
        "files_updated": [item["path"] for item in updated],
        "replacement_count": sum(int(item["replacements"]) for item in updated),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Replace old vLLM commit references in tracked vllm-ascend files.",
    )
    parser.add_argument("--ascend-path", type=Path, required=True,
                        help="Path to the vllm-ascend repository")
    parser.add_argument("--old-commit", required=True,
                        help="Existing 40-character vLLM commit SHA")
    parser.add_argument("--new-commit", required=True,
                        help="Replacement 40-character vLLM commit SHA")
    parser.add_argument("--dry-run", action="store_true",
                        help="Report matching files without modifying them")
    args = parser.parse_args()

    repo = args.ascend_path
    if not (repo / ".git").exists():
        ts_print(f"Error: {repo} is not a git repository", file=sys.stderr)
        sys.exit(1)

    old_commit = _validate_commit("old-commit", args.old_commit)
    new_commit = _validate_commit("new-commit", args.new_commit)
    if old_commit == new_commit:
        ts_print("Error: old-commit and new-commit are identical", file=sys.stderr)
        sys.exit(1)

    updated = _replace_in_tracked_files(repo, old_commit, new_commit, args.dry_run)
    if not updated:
        ts_print(f"Error: old commit not found in tracked files: {old_commit}", file=sys.stderr)
        sys.exit(1)

    result = {
        "old_commit": old_commit,
        "new_commit": new_commit,
        "dry_run": args.dry_run,
        "files_updated": [item["path"] for item in updated],
        "replacement_count": sum(int(item["replacements"]) for item in updated),
        "replacements": updated,
    }
    ts_print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
