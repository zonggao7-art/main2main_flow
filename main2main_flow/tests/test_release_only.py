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
    monkeypatch.setenv("SKIP_AI_ANALYSIS", "true")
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
    # Tag planning invokes the scan. Do not call the external report service.
    monkeypatch.setattr(f, "_scan_interface_report", Mock())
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
    f._scan_interface_report.assert_called_once()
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


@pytest.mark.parametrize("case", ["copy", "missing", "mismatch", "occupied", "unignored"])
def test_release_build_copy(tmp_path, case):
    source, target = tmp_path / "source", tmp_path / "tree"
    package = source / "vllm_ascend"
    (package / "device").mkdir(parents=True)
    (package / "device/device_config.py").touch()
    (source / ".gitignore").write_text("_build_info.py\n*.so\nlib/\nvendors/\n.env\n")
    head = commit_plugin(source)
    run_git(source, "worktree", "add", "--detach", str(target), head)
    for name in ("_build_info.py", "vllm_ascend_C.so", "lib/runtime.so.1",
                 "_cann_ops_custom/vendors/custom_transformer/config.json", ".env", "extra.py"):
        path = package / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original")
    copy = flow.Main2MainFlow._copy_release_build
    dest = target / "vllm_ascend"
    if case == "copy":
        assert copy(source, target, head) == 4
        assert not run_git(target, "status", "--porcelain")
        assert not (dest / ".env").exists() and not (dest / "extra.py").exists()
        (dest / "_build_info.py").write_text("CPU")
        assert (package / "_build_info.py").read_text() == "original"
        return
    if case == "missing":
        (package / "_build_info.py").unlink()
    elif case == "mismatch":
        head = "0" * 40
    elif case == "occupied":
        (dest / "_build_info.py").write_text("existing")
    else:
        (target / ".gitignore").write_text("")
    with pytest.raises(ValueError, match={"missing": "Missing ignored", "mismatch": "commit changed",
                                         "occupied": "Unsafe", "unignored": "outside the release patch"}[case]):
        copy(source, target, head)


@pytest.mark.parametrize("case", ["vendor", "chain", "outside", "excluded", "broken", "cycle",
                                  "directory", "destination", "metadata"])
def test_release_build_links(tmp_path, monkeypatch, case):
    source, target = tmp_path / "source", tmp_path / "tree"
    source.mkdir()
    (source / ".gitignore").write_text("_build_info.py\nvendors/\n.env\n")
    head = commit_plugin(source)
    run_git(source, "worktree", "add", "--detach", str(target), head)
    package = source / "vllm_ascend"
    vendor = package / "_cann_ops_custom/vendors/custom_transformer/op_impl/ai_core/tbe/op_tiling"
    library = vendor / "lib/linux/aarch64/libcust_opmaster_rt2.0.so"
    library.parent.mkdir(parents=True)
    library.write_bytes(b"library")
    alias = vendor / "liboptiling.so"
    output = target / alias.relative_to(source)
    outside = tmp_path / "outside"
    outside.write_bytes(b"private")
    (package / ".env").write_bytes(b"private")
    links = {alias: library.relative_to(vendor)}
    if case == "chain":
        links[vendor / "other.so"] = Path(alias.name)
    elif case == "outside":
        links[alias] = outside
    elif case == "excluded":
        links[alias] = package / ".env"
    elif case == "broken":
        links[alias] = Path("missing.so")
    elif case == "cycle":
        links[alias] = Path("other.so")
        links[vendor / "other.so"] = Path(alias.name)
    elif case == "directory":
        links[alias] = Path("lib")
    elif case == "destination":
        output.parent.mkdir(parents=True)
        links[output] = outside
    elif case == "metadata":
        links[package / "_build_info.py"] = library

    # Windows without Developer Mode denies symlink creation. Keep the real
    # Git indexes and file copies, emulating only the two link operations.
    for path, link in links.items():
        try:
            path.symlink_to(link, target_is_directory=case == "directory")
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
            path.touch()
    if not alias.is_symlink():
        is_link, read_link = Path.is_symlink, Path.readlink
        monkeypatch.setattr(Path, "is_symlink", lambda p: p in links or is_link(p))
        monkeypatch.setattr(Path, "readlink", lambda p: links[p] if p in links else read_link(p))

    copy = flow.Main2MainFlow._copy_release_build
    if case in ("vendor", "chain"):
        assert copy(source, target, head) == len(links) + 1
        for path in links:
            result = target / path.relative_to(source)
            assert result.read_bytes() == b"library" and not result.is_symlink()
        output.write_bytes(b"changed")
        assert library.read_bytes() == b"library"
        assert not run_git(target, "status", "--porcelain")
    else:
        with pytest.raises(ValueError, match="Unsafe plugin build output"):
            copy(source, target, head)
        assert not (target / library.relative_to(source)).exists()
    assert outside.read_bytes() == b"private"


def read_inventory():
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
    record = read_inventory()
    assert record["status"] == "failed"
    assert not any(Path(x["path"]).exists() for x in record["sources"].values())
    assert run_git(src, "worktree", "list", "--porcelain").count("worktree ") == 1
    with pytest.raises(RuntimeError, match="cannot skip AI"):
        f.run()
    record = read_inventory()
    assert record["status"] == "prepared"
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
    with pytest.raises(RuntimeError, match="cannot skip AI"):
        f.run()
    result = read_inventory()
    changed = {commit_ref.RELEASE_MARKER, "Dockerfile.variant", "Dockerfile"}
    assert set(result["update"]["files_updated"]) == changed
    assert {h["decision"] for h in result["hits"]} == {
        "update_marker", "update_build_default", "auto_keep", "review_only", "compare_sources"}
    assert result["update"]["replacement_count"] == 3
    assert not f.state.cur_patch_path
    report = (flow.WORKSPACE_DIR / run_summary.RUN_RESULT_FILE).read_text(encoding="utf8")
    assert all(f'"{name}"' in report for name in changed)
    assert not run_git(plugin, "status", "--porcelain")
    (meta / "vllm-main-verified.commit").write_text("d" * 40)
    with pytest.raises(ValueError, match="Tracked plugin changes"):
        f.run()
    assert read_inventory()["dirty"]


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
    f.generate_final_post.assert_not_called()
    f.push_to_github.assert_not_called()
    f._monitor_pr_ci.assert_not_called()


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
    assert read_inventory()["status"] == "failed"
    for p in flow.WORKSPACE_DIR.rglob("*"):
        if p.is_file():
            assert b"private-token" not in p.read_bytes()
    with pytest.raises(RuntimeError, match="cannot skip AI"):
        f.run()
    assert read_inventory()["sources"]["main"]["commit"] == base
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

@pytest.fixture()
def release_loop(repos, monkeypatch):
    f, src, meta, base = repos
    monkeypatch.delenv("SKIP_AI_ANALYSIS")
    monkeypatch.setattr(f, "process_steps", flow.Main2MainFlow.process_steps.__get__(f))
    monkeypatch.setattr(f, "_run_e2e_test", Mock(side_effect=AssertionError))
    monkeypatch.setattr(flow, "run_check", Mock(return_value={"all_passed": True, "checks": []}))
    (meta.parent / "README.md").write_text("1.2.0")
    (meta.parent / "bridge.py").write_text(
        'def call(f, x):\n    if vllm_version_is("1.2.0"):\n        return f(x)\n'
        '    else:\n        return f(x, scale=1)\n')
    commit_plugin(meta.parent)
    return f, meta.parent, flow.WORKSPACE_DIR / "steps/step-1"


def test_release_rework(release_loop, monkeypatch):
    f, plugin, step = release_loop
    roles = []
    monkeypatch.setenv("MAIN2MAIN_SKIP_IMPORT_PROBE", "1")

    def adapt(inputs, session_id):
        roles.append(inputs["role"])
        for key in ("vllm_path", "old_vllm_path", "release_vllm_path", "ascend_path"):
            assert Path(inputs[key]).is_dir()
        fixed = len(roles) > 1
        if fixed:
            assert "missing scale" in Path(json.loads(inputs["error_logs"])[0]).read_text()
            (Path(inputs["ascend_path"]) / "bridge.py").write_text("def call(f, x):\n    return f(x, scale=1)\n")
        decisions = [{"id": 2, "action": "keep", "evidence": "README requires confirmation"},
                     {"id": 3, "action": "remove" if fixed else "retarget", "evidence": "compare f(x, scale)"}]
        if not fixed:
            path = Path(inputs["ascend_path"]) / "bridge.py"
            path.write_text(path.read_text().replace("1.2.0", "1.3.0"))
        Path(inputs["release_decisions"]).write_text(json.dumps(decisions))
        return flow.AdaptResult(session_id="adapt")

    def review(prompt, **kwargs):
        assert "release_after.json" in prompt and "review_diff.patch" in prompt
        issues = [{"issue": "missing scale"}] if len(roles) == 1 else []
        (step / "review.json").write_text(json.dumps(
            dict(issues=issues, evidence="f(x, scale)", verdict="fail" if issues else "pass")))
        return "done", "review"

    monkeypatch.setattr(flow, "run_opencode_adapter", adapt)
    monkeypatch.setattr(flow, "run_opencode_review", review)
    monkeypatch.setattr(f, "_final_quality_gate", Mock(side_effect=RuntimeError("dual-version tests pending")))
    with pytest.raises(RuntimeError, match="dual-version tests pending"):
        f.run()
    assert roles == ["adapter", "adapter-fix"]
    report = (flow.WORKSPACE_DIR / run_summary.RUN_RESULT_FILE).read_text(encoding="utf8")
    assert "review passed, release tests pending" in report and "bridge.py" in report
    assert "skipped checks: import probe" in report
    assert "pre_ci exhausted" not in report and "fix changed nothing" not in report
    assert "scale=1" in Path(f.state.cur_patch_path).read_text()
    assert not run_git(plugin, "status", "--porcelain")
    assert f.state.vllm_ascend_path == str(plugin)
    assert not any(Path(s["path"]).exists() for s in read_inventory()["sources"].values())
    assert f.generate_final_post.call_args.kwargs["release_error"]
    f.push_to_github.assert_not_called()


@pytest.mark.parametrize("failure", ["pin", "readme", "e2e", "fatal", "review_edit"])
def test_release_blocks(release_loop, monkeypatch, failure):
    f, plugin, step = release_loop
    calls = []

    def adapt(inputs, session_id):
        calls.append(inputs["role"])
        root = Path(inputs["ascend_path"])
        if failure == "pin":
            (root / ".github/vllm-main-verified.commit").write_text("a" * 40)
        if failure == "readme":
            (root / "README.md").write_text("1.3.0")
        if failure == "e2e":
            e2e_file = root / "tests/e2e/test_frozen.py"
            e2e_file.parent.mkdir(parents=True, exist_ok=True)
            e2e_file.write_text("assert True\n")
        rows = [{"id": 2, "action": "keep", "evidence": "README line 1"},
                {"id": 3, "action": "keep", "evidence": "bridge.py line 2"}]
        Path(inputs["release_decisions"]).write_text(json.dumps(rows))
        return flow.AdaptResult(fatal_reason="rejected" if failure == "fatal" else "")

    def review(prompt, **kwargs):
        assert failure == "review_edit"
        (step / "release_decisions.json").write_text("[]")
        (step / "review.json").write_text(json.dumps(
            dict(issues=[], verdict="pass", evidence="checked")))
        return "done", "qa"

    monkeypatch.setattr(flow, "run_opencode_adapter", adapt)
    monkeypatch.setattr(flow, "run_opencode_review", review)
    with pytest.raises(RuntimeError, match="approval|pin changed|adaptation or review failed|changed its inputs"):
        f.run()
    assert len(calls) == (5 if failure in ("pin", "readme", "e2e") else 1)
    assert not run_git(plugin, "status", "--porcelain")
    assert not (step / "plugin").exists()
    assert f.generate_final_post.call_args.kwargs["release_error"]
    f.push_to_github.assert_not_called()


def test_release_critic_proceeds_to_gate_after_one_rework(release_loop, monkeypatch):
    """Matching main2main: static QA gets 1 rework round; after attempt 2,
    dual-version UT/E2E becomes the final arbiter instead of burning 5 rounds."""
    f, plugin, step = release_loop
    calls = []

    def adapt(inputs, session_id):
        calls.append(inputs["role"])
        rows = [{"id": 3, "action": "keep", "evidence": "bridge.py line 2"}]
        Path(inputs["release_decisions"]).write_text(json.dumps(rows))
        return flow.AdaptResult(session_id="adapt")

    def review(prompt, **kwargs):
        (step / "review.json").write_text(json.dumps(
            dict(issues=[{"file": "bridge.py", "line": 2, "issue": "disputed"}],
                 verdict="fail", evidence="checked")))
        return "done", "qa"

    monkeypatch.setattr(flow, "run_opencode_adapter", adapt)
    monkeypatch.setattr(flow, "run_opencode_review", review)
    gate = Mock(side_effect=RuntimeError("reached quality gate"))
    monkeypatch.setattr(f, "_final_quality_gate", gate)
    with pytest.raises(RuntimeError, match="reached quality gate"):
        f.run()
    assert calls == ["adapter", "adapter-fix"]
    gate.assert_called_once()


def test_release_proposals_do_not_block_validation(release_loop, monkeypatch):
    """Advisory 'propose' entries for protected files are recorded in the report
    without blocking dual-version validation."""
    f, plugin, step = release_loop

    def adapt(inputs, session_id):
        rows = [
            {"id": 2, "action": "propose", "plan": "Update README version table manually",
             "evidence": "README.md is protected"},
            {"id": 3, "action": "keep", "evidence": "bridge.py keeps 1.2.0 guard"},
        ]
        Path(inputs["release_decisions"]).write_text(json.dumps(rows))
        return flow.AdaptResult(session_id="adapt")

    def review(prompt, **kwargs):
        (step / "review.json").write_text(json.dumps(
            dict(issues=[], evidence="verified all hits", verdict="pass")))
        return "done", "qa"

    monkeypatch.setattr(flow, "run_opencode_adapter", adapt)
    monkeypatch.setattr(flow, "run_opencode_review", review)
    gate = Mock(side_effect=RuntimeError("reached quality gate"))
    monkeypatch.setattr(f, "_final_quality_gate", gate)
    with pytest.raises(RuntimeError, match="reached quality gate"):
        f.run()
    gate.assert_called_once()
    assert f._release_review.proposals == [2]


def test_release_reverts_forbidden_edit_and_recovers(release_loop, monkeypatch):
    """Under Plan A, a stray edit to a protected file is reverted and retried,
    while plugin source compatibility edits (including comments/logic) are allowed."""
    f, plugin, step = release_loop
    roles = []

    def adapt(inputs, session_id):
        roles.append(inputs["role"])
        root = Path(inputs["ascend_path"])
        if len(roles) == 1:
            # Stray edit to protected README.md on attempt 1.
            (root / "README.md").write_text("1.3.0")
        else:
            # Attempt 2 receives the revert warning and adapts plugin source cleanly.
            warn_text = Path(json.loads(inputs["error_logs"])[0]).read_text(encoding="utf-8")
            assert "README.md (protected_docs)" in warn_text
            assert (root / "README.md").read_text() == "1.2.0"
            (root / "bridge.py").write_text(
                "# Cleaned up obsolete old-release branch\n"
                "def call(f, x):\n    return f(x, scale=2)\n"
            )
            # Only active hit (id=3) is required; auto_keep README (id=2) can be omitted.
            Path(inputs["release_decisions"]).write_text(json.dumps([
                {"id": 3, "action": "adapt", "evidence": "removed 1.2.0 branch and adapted scale"}
            ]))
        return flow.AdaptResult(session_id="adapt")

    def review(prompt, **kwargs):
        (step / "review.json").write_text(json.dumps(
            dict(issues=[], evidence="verified bridge.py compatibility", verdict="pass")))
        return "done", "review"

    monkeypatch.setattr(flow, "run_opencode_adapter", adapt)
    monkeypatch.setattr(flow, "run_opencode_review", review)
    monkeypatch.setattr(f, "_final_quality_gate", Mock(side_effect=RuntimeError("dual-version tests pending")))
    with pytest.raises(RuntimeError, match="dual-version tests pending"):
        f.run()
    assert roles == ["adapter", "adapter-fix"]
    patch_text = Path(f.state.cur_patch_path).read_text(encoding="utf-8")
    assert "scale=2" in patch_text and "README.md" not in patch_text

@pytest.mark.parametrize("case", ["repair", "wrong_version", "inherited", "unauthorized", "all_green", "missing_smoke"])
def test_release_gate(tmp_path, monkeypatch, case):
    """Real git, pytest subprocesses and gate loop. Stand-ins for AI, lint and NPU."""
    import sys
    from main2main_flow.scripts.utils import final_quality_gate as gate, ut_check

    src, plugin = tmp_path / "src", tmp_path / "client"
    workspace = tmp_path / "work"
    for root in (src / "vllm", plugin / "vllm_ascend", plugin / "tests/ut", plugin / ".github"):
        root.mkdir(parents=True)
    for tag in ("1.2.0", "1.3.0", "dev"):
        version = "9.9.9" if tag == "1.3.0" and case == "wrong_version" else tag
        args = "x" if tag == "1.2.0" else "x, factor"
        version_code = f'__version__ = "{version}"'
        if case == "all_green" and tag == "dev":
            # Like vLLM, this checkout needs generated, ignored version metadata.
            (src / ".gitignore").write_text("vllm/_version.py\n")
            (src / "vllm/_version.py").write_text('__version__ = "1.4.0.dev1"\n')
            version_code = "from ._version import __version__"
        (src / "vllm/__init__.py").write_text(f'{version_code}\ndef process({args}): return x\n')
        base = commit_plugin(src)
        if tag != "dev":
            run_git(src, "tag", "v" + tag)
    run_git(src, "remote", "add", "origin", str(src))
    (plugin / ".github/vllm-main-verified.commit").write_text(base)
    (plugin / ".github/vllm-release-tag.commit").write_text("v1.2.0")
    prefix = """from vllm import process, __version__

def vllm_version_is(tag):
    return __version__ == tag

def invoke():
"""
    body = """    if vllm_version_is("1.2.0"):
        return process(8)
    else:
        return process(8, factor=2)
"""
    (plugin / "vllm_ascend/__init__.py").write_text(prefix + body)
    (plugin / "vllm_ascend/utils.py").write_text("from . import vllm_version_is")
    (plugin / "tests/test_extra.py").write_text("def test_extra(): pass")
    test = "from vllm_ascend import invoke\ndef test_call(): assert invoke() == 8\ndef test_ok(): pass\n"
    if case == "inherited":
        test = test.replace("== 8", "== 9")
    (plugin / "tests/ut/test_use.py").write_text(test)
    commit_plugin(plugin)
    monkeypatch.setattr(flow, "WORKSPACE_DIR", workspace)
    monkeypatch.setattr(run_summary, "WORKSPACE_DIR", workspace)
    monkeypatch.setattr(flow, "reset_base_snapshots", Mock())
    monkeypatch.delenv("SKIP_AI_ANALYSIS", raising=False)
    monkeypatch.setenv("MAIN2MAIN_STYLE_GATE", "0")
    monkeypatch.setenv("MAIN2MAIN_GATE_CONFIRM_FULL", "0")
    monkeypatch.setenv("MAIN2MAIN_UT_SHARDS", "1")
    monkeypatch.setenv("VLLM_VERSION", "stale")
    monkeypatch.delenv("SKIP_E2E_TEST", raising=False)
    f = flow.Main2MainFlow(vllm_path=str(src), vllm_ascend_path=str(plugin))
    monkeypatch.setenv("PUSH_TO_GITHUB", "false")
    for name in ("_retain_gate_failure", "_run_baseline_rebase"):
        monkeypatch.setattr(f, name, Mock(side_effect=AssertionError))
    monkeypatch.setattr(flow, "run_check", Mock(return_value={"all_passed": True, "checks": []}))
    monkeypatch.setattr(gate, "_warm_mypy_venv", Mock())
    for name in ("_check_format", "_check_mypy", "_check_vllm_imports", "gate_security_shapes"):
        monkeypatch.setattr(gate, name, Mock(return_value={"violations": []}))
    monkeypatch.setattr(ut_check, "_ensure_ut_venv", lambda spec: (Path(sys.executable).parent.parent, sys.executable))
    hardware = case in ("all_green", "missing_smoke")
    monkeypatch.setattr(flow, "detect_free_npu_chips", lambda: ([0], 1) if hardware else ([], 0))
    monkeypatch.setenv("MAIN2MAIN_EXTENDED_TEST_CASES", "tests/test_extra.py")
    monkeypatch.setenv("MAIN2MAIN_RELEASE_TEST_CASES", "tests/test_extra.py")
    monkeypatch.setattr(flow, "_resolve_test_cases", lambda: ["tests/ut/test_use.py"])
    calls = []

    def mock_devices(**kwargs):
        calls.append(kwargs["test_cases"])
        return dict(can_commit=True, ci_result="passed", suite_results={
            name: {"ci_result": "passed"} for name in kwargs["test_cases"]
            if not (case == "missing_smoke" and len(calls) == 2)})

    monkeypatch.setattr(flow, "run_tests", mock_devices)
    roles = []

    def adapt(inputs, session_id):
        roles.append(inputs["role"])
        root = Path(inputs["ascend_path"])
        repair = len(roles) > 1
        if repair:
            assert "test_call" in Path(json.loads(inputs["error_logs"])[0]).read_text()
            if case == "unauthorized":
                e2e_file = root / "tests/e2e/test_frozen.py"
                e2e_file.parent.mkdir(parents=True, exist_ok=True)
                e2e_file.write_text("def test_frozen(): pass")
        remove = repair or case == "inherited" or hardware
        (root / "vllm_ascend/__init__.py").write_text(prefix + (
            "    return process(8, factor=2)\n" if remove else body.replace("1.2.0", "1.3.0")))
        Path(inputs["release_decisions"]).write_text(json.dumps([
            dict(id=2, action="remove" if remove else "retarget", evidence="process(x, factor)")]))
        return flow.AdaptResult()

    def review(prompt, **kwargs):
        (kwargs["log_path"].parent / "review.json").write_text(json.dumps(
            dict(verdict="pass", issues=[], evidence="inspected both calls")))
        return "done", "review"

    monkeypatch.setattr(flow, "run_opencode_adapter", adapt)
    monkeypatch.setattr(flow, "run_opencode_review", review)
    if case == "all_green":
        f.run()
        assert set(calls[0]) == {"tests/ut/test_use.py", "tests/test_extra.py"}
        assert calls[1:] == [["tests/test_extra.py"]]
        status = json.loads((workspace / flow.FINAL_STATUS_FILE).read_text())
        assert status["status"] == "validated" and status["remote_ci"] == "not verified"
        assert status["old_commit"] == status["new_commit"] == status["reached_commit"] == base
    else:
        with pytest.raises(RuntimeError, match="not validated|Manual approval"):
            f.run()
        if case == "missing_smoke":
            assert len(calls) == 2
        else:
            assert not calls
    result = json.loads((workspace / flow.RELEASE_VALIDATION_FILE).read_text("utf8"))
    rounds = result["rounds"]
    if hardware:
        assert result["main_probe"]["version"] == ("1.4.0.dev1" if case == "all_green" else "dev")
        assert result["release_probe"]["version"] == "1.3.0"
    if case == "repair":
        assert roles == ["adapter", "adapter-fix"]
        assert [r["reduced"] for r in rounds] == [False, True, False]
        assert [r["all_passed"] for r in rounds] == [False, True, True]
        assert rounds[1]["scope"]["ut_nodes"] == ["tests/ut/test_use.py::test_call"]
        assert result["hardware"] == "no free NPU" and result["status"] == "blocked"
    elif case == "inherited":
        assert rounds[0]["classification"] == "pre-existing" and roles == ["adapter"]
    elif case == "wrong_version":
        assert rounds[0]["classification"] == "environment or tool" and roles == ["adapter"]
    elif case == "unauthorized":
        assert len(roles) >= 2 and result["status"] in ("incomplete", "blocked")
    assert not run_git(plugin, "status", "--porcelain")
    assert not (workspace / "steps/step-1/plugin").exists()
    preview = (workspace / flow.FINAL_SUMMARY_FILE).read_text("utf8")
    assert base in preview and "v1.2.0 → v1.3.0" in preview
    patch = workspace / flow.FINAL_TARGET_PATCH_FILE
    if case == "all_green":
        assert "Before: 2 hits" in preview and "After: 0 hits" in preview
        assert "remove process(x, factor)" in preview and "release 1.3.0: passed=2" in preview
        run_git(plugin, "apply", str(patch))
        assert (plugin / ".github/vllm-main-verified.commit").read_text() == base
        assert (plugin / ".github/vllm-release-tag.commit").read_text() == "v1.3.0"
        commit_plugin(plugin)
        workspace.rename(tmp_path / "completed")
        f.run()
        assert json.loads((workspace / flow.FINAL_STATUS_FILE).read_text())["status"] == "no_change"
        assert not patch.exists() and roles == ["adapter"] and not run_git(plugin, "status", "--porcelain")
    else:
        assert "BLOCKED" in preview and not patch.exists()


def test_release_main_requires_the_clean_pin(repos):
    f, src, _, base = repos
    head = run_git(src, "rev-parse", "HEAD").strip()
    assert not f._pinned_main_available(src, base)
    assert f._pinned_main_available(src, head)
    (src / "vllm").mkdir()
    (src / "vllm/shadow.py").write_text("unexpected = True")
    assert not f._pinned_main_available(src, head)


@pytest.mark.parametrize("other", ["none", "static", "release"])
def test_release_mixed_failures(tmp_path, monkeypatch, other):
    """One broken interpreter must not hide another lane's real failure."""
    f = flow.Main2MainFlow()
    f.state.release_validation = {"rounds": []}
    f._release_review = Mock(record=dict(plugin_path=str(tmp_path), plugin_commit="base",
                                        sources={"old": {"path": "old"}},
                                        plan={"old_tag": "v1.2.0", "old_commit": "old"}))
    monkeypatch.setattr(f, "_working_tree_diff_sha", Mock(return_value="tree"))
    monkeypatch.setattr(f, "_record_gate_failure", Mock())
    for name in ("_prepare_release_worktree", "_copy_release_build", "_cleanup_release_worktree"):
        monkeypatch.setattr(f, name, Mock())
    node = "tests/ut/test_api.py::test_call"
    failures = {node: "TypeError"} if other == "release" else {}
    lanes = [dict(lane="main", problem="tool: missing imports", failures={}),
             dict(lane="release", failures=failures)]
    prior = dict(harness_error=True, lanes=[lanes[0], dict(lane="release", failures={})])
    monkeypatch.setattr(flow, "check_ut", Mock(return_value=prior))
    checks = [dict(name="ut", passed=False, harness_error=True, lanes=lanes,
                   violations=["[main] tool", "[1.3.0] FAILED " + node])]
    if other == "static":
        checks.append(dict(name="vllm-imports", passed=False))
    path = tmp_path / "quality_gate.json"
    path.write_text(json.dumps(dict(release_upgrade=True, reduced=False, checks=checks,
                                    failed_checks=[c["name"] for c in checks], all_passed=False,
                                    failed_ut_nodes=list(failures), harness_only=other != "static")))
    assert f._record_release_round(tmp_path, None, False) == (other != "none")
    scope = flow.failed_scope_from(path)
    if other == "release":
        assert scope["ut_nodes"] == [node] and scope["ut_release"]
    elif other == "static":
        assert scope["checks"] == ["vllm-imports"]
    else:
        assert scope == {}
    assert not json.loads(path.read_text())["all_passed"]


def test_tag_ut_serial_xdist_and_version_metadata(tmp_path, monkeypatch):
    """Real workers on both checkouts, including the formerly excluded release UT."""
    import sys
    from main2main_flow.scripts.utils import ut_check

    plugin, main, target = (tmp_path / name for name in ("plugin", "main", "target"))
    for tree in (main, target):
        (tree / "vllm").mkdir(parents=True)
        (tree / "examples").mkdir()
        (tree / "examples/__init__.py").write_text("raise AssertionError('upstream examples leaked')")
    (main / "vllm/__init__.py").write_text('__version__ = "1.4.0.dev1"')
    (target / "vllm/__init__.py").write_text("from .version import __version__")
    (target / "vllm/version.py").write_text("from ._version import __version__, __version_tuple__")
    sha = commit_plugin(target)
    for folder in ("vllm_ascend", "examples", "tests/ut"):
        (plugin / folder).mkdir(parents=True)
    (plugin / "vllm_ascend/__init__.py").touch()
    (plugin / "examples/local.py").touch()
    (plugin / "tests/ut/test_lane.py").write_text("""
import os, subprocess, sys
from pathlib import Path
import pytest
import vllm

@pytest.mark.parametrize("i", range(24))
def test_vllm_version_is(i, worker_id):
    lane = os.environ["MAIN2MAIN_UT_LANE"]
    assert vllm.__version__ == ("1.3.0" if lane == "release" else "1.4.0.dev1")
    assert "VLLM_VERSION" not in os.environ
    assert Path(os.environ["VLLM_RPC_BASE_PATH"]).name == worker_id
    if i == 0:
        assert not os.getenv("PYTHONSAFEPATH")
        subprocess.run([sys.executable, "-c", "import examples.local"], check=True)
""")
    monkeypatch.setattr(ut_check, "_ensure_ut_venv", lambda _: (tmp_path, sys.executable))
    monkeypatch.setenv("VLLM_VERSION", "bad")
    monkeypatch.setenv("PYTHONSAFEPATH", "1")
    monkeypatch.setenv("MAIN2MAIN_UT_SHARDS", "4")
    monkeypatch.setenv("MAIN2MAIN_UT_LANES_PARALLEL", "1")
    monkeypatch.setenv("MAIN2MAIN_UT_PORT_CLEANUP", "0")
    log = tmp_path / "ut.log"
    result = ut_check.check_ut(plugin, main, target, "1.3.0", log_path=log, release_upgrade=True,
                               verified_commit=sha, lanes_parallel=True)
    assert not result["violations"], log.read_text(encoding="utf8")[-1800:]
    assert not result["lanes_parallel"] and not result["harness_error"]
    assert [(x["lane"], x["workers"], x["passed"], x["collected"]) for x in result["lanes"]] == [
        ("main", 8, 24, 24), ("release", 8, 24, 24)]
    assert not (target / "vllm/_version.py").exists()


def test_tag_ut_missing_worker_evidence_blocks():
    from main2main_flow.scripts.utils.ut_check import _validate_lane

    lane = _validate_lane(dict(imports=dict(version="1.3.0", workers=7, plugin_file="a", vllm_file="b"),
                               vllm_version="1.3.0", shard=0, exit=0, targets=["test.py"]))
    assert lane["problem"] == "tool: incomplete xdist worker evidence"


def test_tag_imports_use_real_statements_and_active_checkout(tmp_path, monkeypatch):
    from main2main_flow.scripts.utils import pre_ci_check as pc

    main, tag = tmp_path / "main", tmp_path / "tag"
    for root in (main, tag):
        pkg = root / "vllm/pkg"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("X = 1")
        (pkg / "sub.py").touch()
    (main / "vllm/current.py").write_text("new = 1")
    (tag / "vllm/old.py").write_text("old = 1")
    src = tmp_path / "vllm_ascend/a.py"
    src.parent.mkdir()
    src.write_text('''"""
from vllm.missing_documentation import example
"""
from vllm.pkg import sub as loader, X as renamed  # noqa: E402
if TYPE_CHECKING or not vllm_version_is("1.3.0"):
    from vllm.current import new
else:
    from vllm.old import old
if vllm_version_is("1.3.0"):
    from vllm.old import old
''')
    monkeypatch.setattr(pc, "_get_added_lines", lambda repo: [
        {"file": "vllm_ascend/a.py", "line_no": str(i)} for i in range(1, 20)])

    def check():
        return pc._check_tag_imports(tmp_path, main, tag, "1.3.0")["violations"]

    assert not check()
    src.write_text(src.read_text() + "from vllm.pkg import (\n    typo as X,\n)\nfrom vllm.old import old\n")
    problems = check()
    assert len(problems) == 3
    assert sum("symbol 'typo'" in x for x in problems) == 2
    assert any("main vllm.old: module not found" in x for x in problems)
    (tag / "vllm/old.py").unlink()
    assert any("release vllm.old: module not found" in x for x in check())
    src.write_text("if :\n from vllm.foo import x")
    assert check()


def test_tag_mypy_separates_targets_and_keeps_failures(tmp_path, monkeypatch):
    from main2main_flow.scripts.utils import pre_ci_check as pc

    for target in ("vllm_ascend", "examples", "tests"):
        (tmp_path / target).mkdir()
    run = pc._check_mypy
    calls = []

    def one(repo, path, release, **opts):
        assert opts["tag_lint"] and opts["fresh_cache"]
        assert opts["release_tag"] == "1.3.0" and release == "tag"
        calls.append(opts["targets"])
        return dict(detail="ok", violations=["wrong type"] if opts["targets"] == ("tests",) else [])

    monkeypatch.setattr(pc, "_check_mypy", one)
    result = run(tmp_path, "main", "tag", release_tag="1.3.0", tag_lint=True)
    assert calls == [("vllm_ascend",), ("examples",), ("tests",)]
    assert result["violations"] == ["wrong type"]
    monkeypatch.setattr(pc.shutil, "which", lambda _: "mypy")
    monkeypatch.setattr(pc, "_lint_numpy_spec", lambda: "==1.26.4")
    monkeypatch.setattr(pc, "_ensure_mypy_venv", lambda *a, **kw: (None, ""))
    failed = run(tmp_path, "main", "tag", targets=("tests",), tag_lint=True)
    assert failed["harness_error"] and "msgspec==0.22.0" in failed["violations"][0]


def test_tag_pythonpath_does_not_expose_upstream_tools(tmp_path):
    import os
    import subprocess
    import sys
    from contextlib import ExitStack
    from main2main_flow.scripts.utils.utils import tag_test_pythonpath

    plugin = tmp_path / "ascend"
    (plugin / "tools").mkdir(parents=True)
    (plugin / "tools/send_mm_request.py").write_text("origin = 'ascend'")
    for name in ("main", "tag"):
        root = tmp_path / name
        (root / "tools").mkdir(parents=True)
        (root / "tools/__init__.py").touch()
        (root / "vllm").mkdir()
        (root / "vllm/__init__.py").write_text(f"origin = {name!r}")
    with ExitStack() as stack:
        path = str(tmp_path / "main")
        for name in ("main", "tag"):
            path = tag_test_pythonpath(stack, plugin, tmp_path / name, path)
            code = "import vllm, tools.send_mm_request as mm; print(vllm.origin, mm.origin)"
            result = subprocess.check_output([sys.executable, "-B", "-S", "-c", code],
                                             cwd=tmp_path, env={**os.environ, "PYTHONPATH": path}, text=True)
            assert result.strip() == name + " ascend"
        view = Path(path.split(os.pathsep)[1])
    assert not view.exists() and (tmp_path / "tag/vllm/__init__.py").is_file()
