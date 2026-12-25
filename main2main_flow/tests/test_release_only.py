"""Exercise release-only routing with actual git refs and a newer development HEAD."""
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from main2main_flow import cli, flow
from main2main_flow.scripts.utils import commit_ref, run_summary
from main2main_flow.scripts.utils.detect_commits import detect_release
from main2main_flow.scripts.utils.utils import run_git


@pytest.fixture()
def repos(tmp_path, monkeypatch):
    monkeypatch.delenv("VLLM_TARGET_COMMIT", raising=False)
    src, plugin = tmp_path / "src", tmp_path / "plugin"
    src.mkdir()
    meta = plugin / ".github"
    meta.mkdir(parents=True)
    run_git(src, "init")
    run_git(src, "remote", "add", "origin", str(src))
    for tag in ("v1.2.0", "v1.3.0rc2", "v1.3.0rc10", "v1.3.0", "v2.0.0rc0", "v9.0.0-dev"):
        run_git(src, "-c", "user.name=Test", "-c", "user.email=test@example.org",
                "commit", "--allow-empty", "-m", tag)
        run_git(src, "tag", tag)
    base = run_git(src, "rev-parse", "v1.2.0").strip()
    (meta / "vllm-main-verified.commit").write_text(base)
    (meta / "vllm-release-tag.commit").write_text("v1.2.0")
    f = flow.Main2MainFlow(vllm_path=str(src), vllm_ascend_path=str(plugin), release_only=True)
    monkeypatch.setattr(f, "_scan_interface_report", Mock(side_effect=AssertionError))
    ws = tmp_path / "workspace"
    monkeypatch.setattr(flow, "WORKSPACE_DIR", ws)
    monkeypatch.setattr(run_summary, "WORKSPACE_DIR", ws)
    monkeypatch.setattr(flow, "reset_base_snapshots", Mock())
    monkeypatch.setattr(f, "process_steps", Mock())
    monkeypatch.setattr(f, "generate_final_post", Mock())
    monkeypatch.setattr(flow, "persist_lessons", Mock())
    monkeypatch.setattr(f, "_run_baseline_rebase", Mock(side_effect=AssertionError))
    monkeypatch.setattr(f, "push_to_github", Mock(side_effect=AssertionError))
    return f, src, meta, base


@pytest.mark.parametrize("options,expected", [
    ({}, "v1.3.0"), ({"include_rc": True}, "v2.0.0rc0"), ({"target_release": "v1.3.0rc2"}, "v1.3.0rc2"),
])
def test_route(repos, options, expected):
    f, src, meta, base = repos
    f.run(options)
    f.process_steps.assert_called_once()
    assert f.state.target_commit == base == (meta / "vllm-main-verified.commit").read_text()
    assert f.state.release_plan["target_tag"] == expected
    assert f.state.release_plan["release_commit"] == run_git(src, "rev-parse", expected).strip()
    assert (meta / "vllm-release-tag.commit").read_text() == "v1.2.0"


def test_rc_order(repos):
    f, src, _, _ = repos
    run_git(src, "tag", "-d", "v2.0.0rc0", "v1.3.0")
    f.run({"include_rc": True})
    assert f.state.release_tag == "1.3.0rc10"


def test_current(repos, monkeypatch):

    f, _, meta, _ = repos
    (meta / "vllm-release-tag.commit").write_text("v1.3.0")
    before = {p: p.stat().st_mtime_ns for p in meta.iterdir()}
    f.run()
    f.run()
    f.process_steps.assert_not_called()
    status = json.loads((flow.WORKSPACE_DIR / flow.FINAL_STATUS_FILE).read_text())
    assert status["status"] == "no_change"
    assert before == {p: p.stat().st_mtime_ns for p in meta.iterdir()}


@pytest.mark.parametrize("tag", ["v1.1.0", "v9.0.0", "bad"])
def test_invalid(repos, tag):
    f, _, _, _ = repos
    with pytest.raises(ValueError):
        f.run({"target_release": tag})
    f.process_steps.assert_not_called()


def test_offline(repos):
    f, src, _, _ = repos
    run_git(src, "remote", "remove", "origin")
    with pytest.raises(RuntimeError, match="origin"):
        f.run()


def test_conflict(monkeypatch):
    monkeypatch.setattr("sys.argv", ["kickoff", "--release-only", "--target-commit", "a" * 40])
    with pytest.raises(SystemExit, match="2"):
        cli.kickoff()


def test_inventory(tmp_path):
    run_git(tmp_path, "init")
    (tmp_path / "guide.md").write_text("# 2.0.0 and v2.0.0rc2\n")
    (tmp_path / "bin").write_bytes(b"\x002.0.0")
    run_git(tmp_path, "add", ".")
    (tmp_path / "untracked").write_text("2.0.0")
    blob = run_git(tmp_path, "hash-object", "-w", "guide.md").strip()
    run_git(tmp_path, "update-index", "--add", "--cacheinfo", f"120000,{blob},link")
    inventory = {}
    commit_ref._replace_in_tracked_files(tmp_path, "v2.0.0", "v2.1.0", True, inventory=inventory)
    assert [h["byte_column"] for h in inventory["hits"]] == [3, 14]
    assert inventory["skipped"] == [{"path": "link", "mode": "120000"}]
    assert inventory["files"] == 1
    commit_ref._replace_in_tracked_files(tmp_path, "1.0.0", "2.0.0", True, inventory=inventory)
    assert inventory["hits"] == []


def commit_plugin(plugin):
    if not (plugin / ".git").exists():
        run_git(plugin, "init")
    run_git(plugin, "add", ".")
    run_git(plugin, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "plugin")
    return run_git(plugin, "rev-parse", "HEAD").strip()


def read_preview():
    step = flow.WORKSPACE_DIR / "steps/step-1"
    return json.loads((step / flow.RELEASE_INVENTORY_FILE).read_text(encoding="utf8"))


def test_source_retry(repos, monkeypatch):
    f, src, meta, base = repos
    commit_plugin(meta.parent)
    history = run_git(src, "rev-list", "HEAD")
    monkeypatch.setattr(f, "process_steps", flow.Main2MainFlow.process_steps.__get__(f))
    with monkeypatch.context() as m:
        m.setattr(flow, "detect_release", lambda *args: dict(detect_release(*args), release_commit=base))
        with pytest.raises(ValueError, match="changed after detection"):
            f.run()
    record = read_preview()
    assert record["status"] == "failed"
    assert not any(Path(x["path"]).exists() for x in record["sources"].values())
    assert run_git(src, "worktree", "list", "--porcelain").count("worktree ") == 1
    with pytest.raises(RuntimeError, match="marker preview only"):
        f.run()
    record = read_preview()
    assert record["status"] == "preview_only"
    assert run_git(src, "rev-parse", "--is-shallow-repository").strip() == "false"
    assert run_git(src, "rev-list", "HEAD") == history
    assert record["occurrences"] == record["files"] == 1 and record["other_occurrences"] == 0
    assert record["sources"]["main"]["commit"] == base
    assert record["sources"]["old"]["commit"] == record["plan"]["old_commit"]
    assert record["sources"]["new"]["commit"] == record["plan"]["release_commit"]
    assert record["update"]["files_updated"] == [commit_ref.RELEASE_MARKER]
    assert not any(Path(x["path"]).exists() for x in record["sources"].values())
    assert not run_git(meta.parent, "status", "--porcelain")


def test_automatic_build_defaults(repos, monkeypatch):
    f, src, meta, base = repos
    plugin = meta.parent
    (plugin / "Dockerfile.variant").write_bytes(b"ARG VLLM_TAG=v1.2.0\r\n# 1.2.0\r\n")
    (plugin / "Dockerfile").write_text("ARG VLLM_TAG=v1.2.0")
    (plugin / "guide.md").write_text("v1.2.0")
    (plugin / "sample.py").write_text('if vllm_version_is("1.2.0"): pass')
    commit_plugin(plugin)
    monkeypatch.setattr(f, "process_steps", flow.Main2MainFlow.process_steps.__get__(f))
    with pytest.raises(RuntimeError, match="marker preview only"):
        f.run()
    result = read_preview()
    changed = {commit_ref.RELEASE_MARKER, "Dockerfile.variant", "Dockerfile"}
    assert set(result["update"]["files_updated"]) == changed
    assert {h["decision"] for h in result["hits"]} == {
        "update_marker", "update_build_default", "review_only", "compare_sources"}
    diff = Path(f.state.cur_patch_path).read_text()
    assert diff.count("+ARG VLLM_TAG=v1.3.0") == 2 and "+v1.3.0" in diff
    report = (flow.WORKSPACE_DIR / run_summary.RUN_RESULT_FILE).read_text(encoding="utf8")
    assert all(f'"{name}"' in report for name in changed)
    assert not run_git(plugin, "status", "--porcelain")
    (meta / "vllm-main-verified.commit").write_text("d" * 40)
    with pytest.raises(ValueError, match="Tracked plugin changes"):
        f.run()
    assert read_preview()["dirty"]


def test_commit_update_still_replaces_all(tmp_path):
    for name in ("a", "b"):
        (tmp_path / name).write_bytes(b"a"*40 + b"\n" + b"a"*40)
    commit_plugin(tmp_path)
    result = commit_ref.run_update(tmp_path, "a"*40, "b"*40)
    assert result["replacement_count"] == 4
    assert all((tmp_path / name).read_bytes().count(b"b"*40) == 2 for name in ("a", "b"))


@pytest.mark.parametrize("start,end", [("v0.35.0", "v0.36.0"), ("v3.7.0", "v3.8.0")])
def test_default_entry(repos, monkeypatch, start, end):
    f, src, meta, base = repos
    run_git(src, "tag", start, base)
    run_git(src, "tag", end, "HEAD")
    run_git(src, "tag", "-d", "v1.3.0", "v1.2.0")
    run_git(src, "checkout", "--detach", base)
    (meta / "vllm-release-tag.commit").write_text(start)
    f.state.release_only = False
    monkeypatch.setenv("MAIN2MAIN_BASELINE_REBASE_SHA", "invalid")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(src.parent / "job.md"))
    monkeypatch.setattr(cli, "Main2MainFlow", lambda: f)
    monkeypatch.setattr("sys.argv", ["kickoff", "--vllm-path", str(src), "--vllm-ascend-path", str(meta.parent)])
    monkeypatch.setattr(f, "process_steps", flow.Main2MainFlow.process_steps.__get__(f))
    commit_plugin(meta.parent)
    update = Mock(wraps=commit_ref.run_update)
    monkeypatch.setattr(flow, "run_update", update)
    with pytest.raises(RuntimeError, match="not validated"):
        cli.kickoff()
    update.assert_called_once()
    assert update.call_args.args[1:] == (start, end)
    assert f.state.release_plan["target_tag"] == end
    assert f.state.steps[0]["start_commit"] == f.state.steps[0]["end_commit"] == base
    assert f.state.steps[0]["commit_count"] == 0
    assert (meta / "vllm-release-tag.commit").read_text() == start
    assert (meta / "vllm-main-verified.commit").read_text() == base
    status = json.loads((flow.WORKSPACE_DIR / flow.FINAL_STATUS_FILE).read_text())
    assert status["status"] == "failed" and status["steps_completed"] == 0
    for file in (src.parent / "job.md", flow.WORKSPACE_DIR / run_summary.RUN_RESULT_FILE):
        text = file.read_text(encoding="utf8")
        assert start in text and end in text and base in text and "not validated" in text


def test_commit_priority(repos, monkeypatch):
    f, src, meta, base = repos
    f.state.release_only = False
    monkeypatch.setattr(f, "_prepare_runtime", Mock())
    monkeypatch.setattr(flow, "detect_release", Mock(side_effect=AssertionError))
    monkeypatch.setattr(f, "_scan_interface_report", Mock())
    monkeypatch.setattr(flow, "run_plan", Mock(return_value={"steps": [], "total_commits": 1}))
    f.run()
    f._prepare_runtime.assert_called_once()
    f._scan_interface_report.assert_called_once()
    assert not f.state.release_plan
    assert f.state.target_commit == run_git(src, "rev-parse", "HEAD").strip() != base
    (meta / "vllm-main-verified.commit").write_text(f.state.target_commit)
    monkeypatch.setattr(flow, "detect_release", detect_release)
    f.run()
    f._prepare_runtime.assert_called_once()
    f.process_steps.assert_called_once()
    assert f.state.release_plan["target_tag"] == "v1.3.0"


def test_auto_offline_then_retry(repos):
    f, src, meta, base = repos
    f.state.release_only = False
    run_git(src, "checkout", "--detach", base)
    run_git(src, "remote", "remove", "origin")
    with pytest.raises(RuntimeError, match="origin"):
        f.run()
    text = (flow.WORKSPACE_DIR / run_summary.RUN_RESULT_FILE).read_text(encoding="utf8")
    assert "Cannot query" in text and "v1.2.0" in text and base in text
    run_git(src, "remote", "add", "origin", str(src))
    f.run()
    f.process_steps.assert_called_once()

@pytest.mark.parametrize("marker", ["", None])
def test_default_missing_marker(repos, marker):
    f, src, meta, base = repos
    f.state.release_only = False
    run_git(src, "checkout", "--detach", base)
    pin = meta / "vllm-release-tag.commit"
    if marker is None:
        pin.unlink()
    else:
        pin.write_text(marker)
    with pytest.raises(ValueError, match="Missing or empty"):
        f.run()
    f._run_baseline_rebase.assert_not_called()
    f.process_steps.assert_not_called()
    status = json.loads((flow.WORKSPACE_DIR / flow.FINAL_STATUS_FILE).read_text())
    assert status["status"] == "failed" and status["release"]["base_commit"] == base


def test_shared_post_step_routing(repos, monkeypatch):
    f, src, meta, base = repos
    f.state.release_only = False
    run_git(src, "checkout", "--detach", base)
    f.process_steps.side_effect = lambda: setattr(f.state, "current_step", 1)
    monkeypatch.setattr(f, "_final_quality_gate", Mock(return_value=True))
    monkeypatch.setattr(f, "push_to_github", Mock(return_value="mock-review"))
    monkeypatch.setattr(f, "_monitor_pr_ci", Mock())
    f.run()
    f.process_steps.assert_called_once()
    f._final_quality_gate.assert_called_once()
    f.generate_final_post.assert_called_once()
    f.push_to_github.assert_called_once()
    f._monitor_pr_ci.assert_called_once_with("mock-review")


def test_missing_remote_and_legacy_pin(repos, monkeypatch):
    f, src, meta, base = repos
    (meta / "vllm-main-verified.commit").unlink()
    conf = meta.parent / "docs/source/conf.py"
    conf.parent.mkdir(parents=True)
    conf.write_text(f'"main_vllm_commit": "{base}"')
    commit_plugin(meta.parent)
    monkeypatch.setattr(f, "process_steps", flow.Main2MainFlow.process_steps.__get__(f))
    actual_run = flow.subprocess.run

    def fail_fetch(args, **kwargs):
        if args[:2] == ["git", "fetch"]:
            raise flow.subprocess.CalledProcessError(128, ["git", "fetch", "https://private-token@example.invalid"])
        return actual_run(args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(flow.subprocess, "run", fail_fetch)
        with pytest.raises(RuntimeError, match="Cannot prepare"):
            f.run()
    assert read_preview()["status"] == "failed"
    for p in flow.WORKSPACE_DIR.rglob("*"):
        if p.is_file():
            assert b"private-token" not in p.read_bytes()
    with pytest.raises(RuntimeError, match="marker preview only"):
        f.run()
    assert read_preview()["sources"]["main"]["commit"] == base
    assert conf.read_text() == f'"main_vllm_commit": "{base}"'


@pytest.mark.parametrize("options,expected", [
    ({"target_release": "v1.3.0rc2"}, "v1.3.0rc2"), ({"include_rc": True}, "v2.0.0rc0"),
])
def test_programmatic_release_options(repos, options, expected):
    f, _, _, base = repos
    f.state.release_only = False
    f.run(options)
    assert f.state.release_plan["target_tag"] == expected
    assert f.state.target_commit == base


@pytest.mark.parametrize("old,new", [("v0.35.0", "v0.36.0"), ("v0.36.0", "v0.37.0rc10")])
def test_release_scope(tmp_path, old, new):
    marker = tmp_path / commit_ref.RELEASE_MARKER
    marker.parent.mkdir()
    marker.write_bytes(old.encode() + b"\n")
    default = "ARG VLLM_TAG=" + old
    untouched = [
        " " + default, default + " # pinned", default + " ", f'ARG VLLM_TAG="{old}"',
        f"ARG VLLM_TAG='{old}'", default + "rc1", "RUN echo $VLLM_TAG", "# " + default,
    ]
    build = tmp_path / "Dockerfile-new"
    build.write_bytes("\r\n".join([default, *untouched, default]).encode())
    (tmp_path / "docs").mkdir()
    excluded = ["docs/Dockerfile", "dockerfile.debug", "README.md", "README.zh.md", "otherDockerfile"]
    for name in excluded:
        (tmp_path / name).write_bytes(default.encode())
    commit_plugin(tmp_path)
    inventory = {}
    result = commit_ref.run_update(tmp_path, old, new, inventory=inventory)
    assert set(result["files_updated"]) == {commit_ref.RELEASE_MARKER, build.name}
    assert result["replacement_count"] == 3
    assert marker.read_bytes() == new.encode() + b"\n"
    updated = "ARG VLLM_TAG=" + new
    assert build.read_bytes() == "\r\n".join([updated, *untouched, updated]).encode()
    assert all((tmp_path / name).read_bytes() == default.encode() for name in excluded)
    assert [h["line"] for h in inventory["hits"] if h["decision"] == "update_build_default"] == [
        1, len(untouched) + 2]
