"""Release publication boundaries. No GitHub or git transport is executed."""
import json
import subprocess
from unittest.mock import Mock

import pytest

from main2main_flow import flow
from main2main_flow.scripts.utils import push_to_github as publish


@pytest.fixture
def release(tmp_path, monkeypatch):
    monkeypatch.setattr(flow, "WORKSPACE_DIR", tmp_path)
    monkeypatch.setenv("PUSH_TO_GITHUB", "true")
    monkeypatch.setenv("GITHUB_REPO", "daily/plugin")
    monkeypatch.setenv("PR_REPO", "target/plugin")
    monkeypatch.setenv("HEAD_FORK", "fork/plugin")
    monkeypatch.setenv("PR_LABELS", "Main2Main,custom")
    monkeypatch.delenv("PR_BRANCH_NAME", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    (tmp_path / flow.FINAL_TARGET_PATCH_FILE).write_bytes(b"diff")
    (tmp_path / flow.FINAL_SUMMARY_FILE).write_text("preview")
    monkeypatch.setattr(flow, "render_release_preview", Mock(return_value="preview"))
    f = flow.Main2MainFlow(vllm_ascend_path=str(tmp_path))
    f.state.original_ascend_ref = "base"
    f.state.release_plan = dict(old_tag="v1", target_tag="v2")
    f.state.release_validation = dict(status="passed")
    f._release_review = Mock(snapshot=(b"diff",))
    return f


def test_release_requires_explicit_target_only_when_publishing(release, monkeypatch):
    send = Mock(return_value="url")
    monkeypatch.setattr(flow, "push_and_create_pr", send)
    monkeypatch.delenv("PR_REPO")
    with pytest.raises(ValueError, match="PR_REPO"):
        release.push_to_github()
    monkeypatch.setenv("PUSH_TO_GITHUB", "false")
    assert release.push_to_github() == "SKIP_PUSH"
    send.assert_not_called()
    monkeypatch.setenv("PUSH_TO_GITHUB", "true")
    monkeypatch.setenv("PR_REPO", "target/plugin")
    assert release.push_to_github() == "url"
    kw = send.call_args.kwargs
    assert kw["github_repo"] == "target/plugin"
    assert kw["update_baseline"] is False and kw["reviewed_patch"] == b"diff"
    assert kw["labels"] == ["custom"]


@pytest.mark.parametrize("key,value", [
    ("PR_BRANCH_NAME", "main"), ("PR_BRANCH_NAME", "main2main_baseline"),
    ("PR_BRANCH_NAME", "other-work"), ("HEAD_FORK", ""),
    ("HEAD_FORK", "target/plugin"), ("PR_REPO", "invalid"),
])
def test_bad_destination_stops_before_git(release, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    monkeypatch.setattr(publish, "run_git", Mock(side_effect=AssertionError))
    with pytest.raises(ValueError, match="PR_BRANCH_NAME|HEAD_FORK"):
        release.push_to_github()


@pytest.mark.parametrize("daily,error", [
    (False, None), (False, "label failed"), (False, "comment failed"), (True, None),
])
def test_only_daily_push_updates_daily_refs(tmp_path, monkeypatch, release, daily, error):
    # Call the helper with its default update_baseline=True to exercise the backstop.
    def git(repo, *args):
        if args[0] == "rev-parse":
            return "base"
        return ""

    daily_calls = {}
    for name in ("_git_push", "_update_baseline_after_push", "_close_old_main2main_prs",
                 "_delete_old_main2main_branches"):
        daily_calls[name] = Mock()
        monkeypatch.setattr(publish, name, daily_calls[name])
    monkeypatch.setattr(publish, "run_git", git)
    monkeypatch.setattr(publish, "run_git_bytes", Mock(return_value=b"diff"))
    monkeypatch.setattr(publish.ci_config_guard, "committed_violations", Mock(return_value=[]))
    transport = Mock()
    monkeypatch.setattr(publish, "_push_via_proxy", transport)
    monkeypatch.setattr(publish, "_print_diff_diagnostics", Mock())
    monkeypatch.setattr(publish, "_detect_default_branch", Mock(return_value="main"))
    monkeypatch.setattr(publish, "_resolve_upstream_base", Mock(return_value=""))
    monkeypatch.setattr(publish, "_wait_for_fork_ref", Mock())
    monkeypatch.setattr(publish.time, "sleep", Mock())
    url = "https://github.com/target/plugin/pull/12"
    monkeypatch.setattr(publish.subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 0, url)))
    review = Mock(return_value=error)
    monkeypatch.setattr(publish, "_label_and_request_review", review)
    monkeypatch.setattr(publish, "Path", lambda name: tmp_path / name.rsplit("/", 1)[-1])
    kwargs = dict(ascend_path=tmp_path, github_repo="target/plugin", head_fork="fork/plugin",
                  base_ref="base", reviewed_patch=b"diff", labels=["Main2Main", "custom"],
                  summary_path=tmp_path / flow.FINAL_SUMMARY_FILE, patch_path=tmp_path / flow.FINAL_TARGET_PATCH_FILE)
    if daily:
        kwargs.update(reviewed_patch=None, labels=None)
    if error:
        with pytest.raises(subprocess.CalledProcessError):
            publish.push_and_create_pr(**kwargs)
    else:
        assert publish.push_and_create_pr(**kwargs) == url
    assert all(call.call_count == int(daily) for call in daily_calls.values())
    if daily:
        transport.assert_not_called()
        assert daily_calls["_update_baseline_after_push"].call_args.kwargs["update_baseline"] is True
        review.assert_called_once_with("target/plugin", "12", ["main2main"])
        return
    review.assert_called_once_with("target/plugin", "12", ["custom"])
    transport.assert_called_once()
    repo, fork, refspec, lease = transport.call_args.args
    assert (repo, fork) == (tmp_path, "fork/plugin")
    assert refspec.startswith("HEAD:refs/heads/update/main2main-release-")
    assert lease == "--force-with-lease=" + refspec.removeprefix("HEAD:") + ":"
    assert not transport.call_args.kwargs


def test_submission_error_does_not_erase_validation(release, tmp_path, monkeypatch):
    monkeypatch.setattr(flow, "emit_run_summary", Mock())
    for name in ("initialize", "analyze_commit_and_plan_step", "process_steps", "generate_final_post"):
        monkeypatch.setattr(release, name, Mock())
    monkeypatch.setattr(release, "_final_quality_gate", Mock(return_value=True))
    url = "https://github.com/target/plugin/pull/12"
    error = subprocess.CalledProcessError(1, "review", output=url)
    monkeypatch.setattr(release, "push_to_github", Mock(side_effect=error))
    with pytest.raises(subprocess.CalledProcessError):
        release.run()
    validation = json.loads((tmp_path / flow.RELEASE_VALIDATION_FILE).read_text())
    assert validation["status"] == "passed" and validation["submission"] == url
    assert "review" in validation["submission_error"] and validation["failure"]["detail"]
    assert json.loads((tmp_path / flow.FINAL_STATUS_FILE).read_text())["status"] == "failed"
