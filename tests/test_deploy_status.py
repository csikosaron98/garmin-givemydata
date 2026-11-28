"""garmin_deploy_status: what the auto-deployer did, read straight from files on disk."""

import json

from garmin_mcp import server as S


def repo(tmp_path, head="ref: refs/heads/fitbodai-fixes", commit="abcdef1234567890"):
    (tmp_path / ".git" / "refs" / "heads").mkdir(parents=True)
    (tmp_path / ".git" / "HEAD").write_text(head + "\n")
    (tmp_path / ".git" / "refs" / "heads" / "fitbodai-fixes").write_text(commit + "\n")
    return tmp_path


def test_not_installed_yet(tmp_path):
    out = S._deploy_status(repo(tmp_path))
    assert out["running_commit"] == "abcdef123456" and out["running_branch"] == "fitbodai-fixes"
    assert out["deploy"] is None


def test_reports_state_and_hides_test_log_when_fine(tmp_path):
    r = repo(tmp_path)
    (r / S.DEPLOY_STATUS_FILE).write_text(json.dumps({"state": "deployed", "deployed_commit": "abcdef123456"}))
    (r / S.DEPLOY_TEST_LOG).write_text("old noise")
    out = S._deploy_status(r)
    assert out["deploy"]["state"] == "deployed" and "last_test_tail" not in out


def test_failed_tests_come_with_the_log_tail(tmp_path):
    r = repo(tmp_path)
    (r / S.DEPLOY_STATUS_FILE).write_text(json.dumps({"state": "tests_failed"}))
    (r / S.DEPLOY_TEST_LOG).write_text("x" * 5000 + "FAILED tests/test_x.py")
    out = S._deploy_status(r)
    assert out["last_test_tail"].endswith("FAILED tests/test_x.py") and len(out["last_test_tail"]) == 2000


def test_packed_refs_and_detached_head(tmp_path):
    r = repo(tmp_path)
    (r / ".git" / "refs" / "heads" / "fitbodai-fixes").unlink()
    (r / ".git" / "packed-refs").write_text("# pack-refs\n1111222233334444 refs/heads/fitbodai-fixes\n")
    assert S._deploy_status(r)["running_commit"] == "111122223333"
    (r / ".git" / "HEAD").write_text("99998888777766665555\n")
    assert S._deploy_status(r)["running_commit"] == "999988887777"


def test_tool_returns_json():
    assert "running_commit" in json.loads(S.garmin_deploy_status())


def test_linked_worktree(tmp_path):
    main = repo(tmp_path / "main", head="ref: refs/heads/fitbodai-fixes", commit="aaaabbbbccccdddd")
    wtdir = main / ".git" / "worktrees" / "w1"
    wtdir.mkdir(parents=True)
    (wtdir / "HEAD").write_text("1234567890abcdef1234\n")
    (wtdir / "commondir").write_text("../..\n")
    wt = tmp_path / "w1"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {wtdir}\n")
    assert S._deploy_status(wt)["running_commit"] == "1234567890ab"
    (wtdir / "HEAD").write_text("ref: refs/heads/fitbodai-fixes\n")
    assert S._deploy_status(wt)["running_commit"] == "aaaabbbbcccc"
