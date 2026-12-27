"""Validate release evidence and allowed edits. Never rewrite plugin code."""

import ast
import io
import json
import tokenize
from collections import defaultdict
from pathlib import Path

from .commit_ref import _replace_in_tracked_files
from .utils import (
    RELEASE_AFTER_FILE, RELEASE_DECISIONS_FILE, RELEASE_INVENTORY_FILE, run_git, run_git_bytes,
)


def _comments(source):
    return [token.string for token in tokenize.tokenize(io.BytesIO(source).readline)
            if token.type == tokenize.COMMENT]


class _VersionEdits(ast.NodeTransformer):
    """Compute only the authorised AST delta for decisions at original byte offsets."""

    def __init__(self, old, new, edits):
        self.old, self.new, self.edits = old, new, edits

    def _position(self, node):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "vllm_version_is"
                and len(node.args) == 1 and not node.keywords and isinstance(node.args[0], ast.Constant)):
            arg = node.args[0]
            if arg.value == self.old:
                # AST columns start at zero on the quote. Inventory columns start at one on the digit.
                return arg.lineno, arg.col_offset + 2
        return None

    def visit_Call(self, node):
        pos = self._position(node)
        if self.edits.get(pos) == "retarget":
            del self.edits[pos]
            node.args[0].value = self.new
        return self.generic_visit(node)

    def visit_If(self, node):
        test = node.test
        negative = isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)
        pos = self._position(test.operand if negative else test)
        if self.edits.get(pos) == "remove":
            del self.edits[pos]
            branch = node.body if negative else node.orelse
            if isinstance(node, ast.IfExp):
                return self.visit(branch)
            return self.visit(ast.Module(body=branch, type_ignores=[])).body
        return self.generic_visit(node)

    visit_IfExp = visit_If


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
        self.hits = {i: h for i, h in enumerate(record["hits"], 1) if not h["decision"].startswith("update_")}

    def begin_attempt(self):
        self.snapshot = None
        self.check_scope()
        self.decisions.unlink(missing_ok=True)
        self.after.unlink(missing_ok=True)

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
        candidates = {h["path"] for h in self.hits.values() if h["decision"] == "compare_sources"}
        for name in self.changed:
            path = self.plugin / name
            if (name not in candidates or path.is_symlink() or not path.is_file()
                    or set(Path(name).parts) & {"tests", "test", "docs", ".github"}
                    or path.name.startswith("test_") or path.name.endswith("_test.py")):
                raise RuntimeError(f"Manual approval required: {name}")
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
            raise ValueError("Write a fresh release decisions array for every non-marker hit")
        rows = json.loads(self.decisions.read_text("utf8"))
        pending = dict(self.hits)
        edits = defaultdict(dict)
        actions = {}
        proposals = []
        if not isinstance(rows, list):
            raise ValueError("Expected release decisions array")
        for row in rows:
            if not isinstance(row, dict) or type(row.get("id")) is not int:
                raise ValueError("Each decision needs an integer id")
            key = row["id"]
            hit = pending.pop(key, None)
            if not hit or not isinstance(row.get("evidence"), str) or not row["evidence"].strip():
                raise ValueError(f"Invalid, repeated or unsupported decision {key}")
            name = hit["path"]
            action = row.get("action")
            actions[key] = action
            if action in ("keep", "propose"):
                if action == "propose":
                    if not isinstance(row.get("plan"), str) or not row["plan"].strip():
                        raise ValueError(f"Missing proposed change for {key}")
                    proposals.append(key)
            elif action in ("retarget", "remove") and hit["decision"] == "compare_sources":
                edits[name][hit["line"], hit["byte_column"]] = action
            else:
                raise ValueError(f"Invalid action for {key}. Only propose changes outside version guards")
        if pending:
            raise ValueError(f"Missing release decisions: {list(pending)[:30]}")
        plan = self.record["plan"]
        old, new = plan["old_tag"], plan["target_tag"]
        after = self.scan_remaining()
        after["needs_approval"] = proposals
        self.after.write_text(json.dumps(after, indent=2, ensure_ascii=False), encoding="utf8")
        if self.changed != set(edits):
            raise ValueError("Code changes do not match the declared version edits")
        for name, positions in edits.items():
            source = run_git_bytes(self.plugin, "show", f"HEAD:{name}")
            expected = _VersionEdits(old[1:], new[1:], positions).visit(ast.parse(source))
            result = (self.plugin / name).read_bytes()
            actual = ast.parse(result)
            if positions or ast.dump(expected) != ast.dump(actual) or _comments(source) != _comments(result):
                raise RuntimeError(f"Manual approval required for non-version changes: {name}")
        # The scanner counts literal substrings. Account for the new tag containing
        # the old one without losing pre-existing mentions of the new tag.
        expected_hits = []
        for key, before in enumerate(self.record["hits"], 1):
            action = actions.get(key, before["decision"])
            if action in ("keep", "propose"):
                expected_hits.append((key, before, old[1:]))
            elif action != "remove" and old[1:] in new[1:]:
                expected_hits.append((key, before, new[1:]))
        if len(after["hits"]) != len(expected_hits):
            raise ValueError("Second scan disagrees with declared release decisions")
        for hit, (key, before, literal) in zip(after["hits"], expected_hits):
            start = hit["byte_column"] - 1 - literal.index(old[1:])
            if hit["path"] != before["path"] or not hit["text"].encode()[start:].startswith(literal.encode()):
                raise ValueError(f"Second scan cannot match release decision {key}")
            hit["original_id"] = key
            hit["action"] = actions.get(key, before["decision"])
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
