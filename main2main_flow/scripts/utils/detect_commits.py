#!/usr/bin/env python3
"""Detect base and target vLLM commits for the main2main upgrade pipeline.

Data sources:
  - base_commit:   extracted from vllm-ascend/docs/source/conf.py
                   (the "main_vllm_commit" field in myst_substitutions)
  - compat_tag:    extracted from the same file ("main_vllm_tag")
  - target_commit: HEAD of the local vLLM repository

Side-effects:
  - Creates <workspace>/ and <workspace>/steps/ directories.
  - Writes <workspace>/detect.json.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from main2main_flow.scripts.utils.utils import run_git, ts_print


def _extract_from_conf_py(ascend_path: Path) -> dict[str, str | None]:
    """Parse the pinned vLLM commit and compatibility tag.

    Tries the verified-commit file first (new format), then falls back to
    the hardcoded SHA in conf.py (old format).
    """
    verified_path = ascend_path / ".github" / "vllm-main-verified.commit"
    if verified_path.exists():
        base_commit = verified_path.read_text(encoding="utf-8").strip()
    else:
        conf_path = ascend_path / "docs" / "source" / "conf.py"
        if not conf_path.exists():
            ts_print(f"Error: {conf_path} not found", file=sys.stderr)
            sys.exit(1)
        conf_text = conf_path.read_text(encoding="utf-8")
        commit_match = re.search(r'"main_vllm_commit":\s*"([0-9a-f]{40})"', conf_text)
        if not commit_match:
            ts_print("Error: could not find main_vllm_commit in conf.py", file=sys.stderr)
            sys.exit(1)
        base_commit = commit_match.group(1)

    # Read release tag from .github/vllm-release-tag.commit (same pattern as
    # base_commit above).  Do NOT regex-parse conf.py - the file's docstring
    # contains a placeholder example "main_vllm_tag": "<tag>" that the regex
    # would match instead of the runtime code that reads the actual file.
    release_tag_path = ascend_path / ".github" / "vllm-release-tag.commit"
    if release_tag_path.exists():
        raw_tag = release_tag_path.read_text(encoding="utf-8").strip()
    else:
        raw_tag = None
    # Strip "v" prefix from git tag (e.g. "v0.23.0" → "0.23.0")
    # so it matches what vllm_version_is() expects.
    compat_tag = raw_tag.lstrip("v") if raw_tag else None
    return {
        "base_commit": base_commit,
        "compat_tag": compat_tag,
    }


def _get_repo_head(repo_path: Path) -> str:
    """Return the HEAD commit SHA of a local git repository."""
    if not repo_path.exists():
        ts_print(f"Error: path does not exist: {repo_path}", file=sys.stderr)
        sys.exit(1)

    return run_git(repo_path, "rev-parse", "HEAD").strip()


def detect(
    vllm_path: Path,
    ascend_path: Path,
    target_commit: str | None = None,
) -> dict:
    """Run drift detection and write <workspace>/detect.json.

    Returns (result, has_commit) — result is the detect dict, has_commit is
    True when base_commit != target_commit (i.e. there is an upgrade to do).
    """
    conf = _extract_from_conf_py(ascend_path)
    target = target_commit if target_commit else _get_repo_head(vllm_path)

    result = {
        "base_commit": conf["base_commit"],
        "target_commit": target,
        "compat_tag": conf["compat_tag"],
    }

    return result, conf["base_commit"] != target

_TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:rc(0|[1-9][0-9]*))?")


def _release_key(tag: str):
    match = _TAG.fullmatch(tag)
    if not match:
        raise ValueError(f"Invalid release tag: {tag!r}")
    major, minor, patch, rc = match.groups()
    return int(major), int(minor), int(patch), rc is None, int(rc or 0)


def detect_release(vllm: Path, ascend: Path, requested: str, include_rc: bool) -> dict:
    """Query origin without changing local refs. Prefer peeled annotated tags."""
    conf = _extract_from_conf_py(ascend)
    base = conf["base_commit"] or ""
    if not re.fullmatch("[a-f0-9]{40}", base):
        raise ValueError("Missing or malformed verified development commit")
    old = (ascend / ".github/vllm-release-tag.commit").read_text(encoding="utf8").strip()
    old_key = _release_key(old)
    if requested and _release_key(requested) < old_key:
        raise ValueError("Release downgrade refused")
    try:
        output = subprocess.run(["git", "ls-remote", "--tags", "origin", "v*"], cwd=vllm,
                                timeout=60, check=True, capture_output=True).stdout.decode("utf8", "replace")
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Cannot query upstream release tags from origin") from exc
    refs = {}
    for line in output.splitlines():
        sha, ref = line.split("\t")
        if not re.fullmatch("[a-f0-9]{40}", sha) or not ref.startswith("refs/tags/"):
            raise ValueError("Invalid upstream tag response")
        refs[ref.removeprefix("refs/tags/")] = sha
    if old not in refs or (requested and requested not in refs):
        raise ValueError(f"Upstream tag missing: {old if old not in refs else requested}")
    candidates = [t for t in refs if _TAG.fullmatch(t) and (include_rc or "rc" not in t)]
    target = requested or max([old, *candidates], key=_release_key)
    return dict(base_commit=base, old_tag=old, old_commit=refs.get(old + "^{}", refs[old]),
                target_tag=target, release_commit=refs.get(target + "^{}", refs[target]))
