import json
import subprocess
import sys
from pathlib import Path

import pytest

from patchloop import agents, workflow
from patchloop.cli import main
from patchloop.runtime import git


@pytest.fixture
def project(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "project"
    repo.mkdir()
    git(repo, "init")
    monkeypatch.setenv("PATCHLOOP_HOME", str(tmp_path / "state"))
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Tests")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")

    def call(*args, expected=0):
        code = main(["--json", *args])
        result = json.loads(capsys.readouterr().out)
        assert code == expected, result
        return result

    def start(*checks, expected=0):
        (repo / "patchloop.toml").write_text("checks = " + json.dumps(checks))
        git(repo, "add", "patchloop.toml")
        git(repo, "commit", "-m", "Base")
        return call("run", "Update", "--repo", str(repo), "--agent", "mock", "--yes", expected=expected)

    def invoke(agent, role, prompt, schema, cwd, **kwargs):
        if role == "plan":
            result = {"summary": "Update", "steps": ["Update"], "criteria": [], "questions": []}
        elif role == "develop":
            assert not (cwd / "generated.log").exists()
            (cwd / "result.txt").write_text("updated\n")
            result = {"summary": "Updated"}
        else:
            result = {"approved": True, "findings": [], "memory_notes": [], "memory_workflows": []}
        return result, {"role": role}

    monkeypatch.setattr(agents, "invoke", invoke)
    call("agent", "add", "mock", "--", sys.executable)
    return repo, start, call


@pytest.mark.parametrize("leftover", ["empty", "stray", "file", "symlink"])
def test_setup_recovers_interrupted_worktree_add(project, tmp_path, leftover):
    repo, _, _ = project
    git(repo, "commit", "--allow-empty", "-m", "Base")
    base = git(repo, "rev-parse", "HEAD").strip()
    directory = tmp_path / "state" / "runs" / "example"
    directory.mkdir(parents=True)
    checkpoint = directory / "state.db"
    checkpoint.write_text("saved")
    path = directory / "worktree"
    if leftover == "file":
        path.write_text("interrupted")
    elif leftover == "symlink":
        path.symlink_to(directory)
    else:
        path.mkdir()
        if leftover == "stray":
            (path / "stray").write_text("interrupted")

    state = workflow.Run(run_id="example", repo=str(repo), worktree=str(path),
                         branch="patchloop-example", base=base)
    workflow.setup(state)
    assert checkpoint.read_text() == "saved"
    assert (path / ".git").is_file()
    assert git(path, "branch", "--show-current").strip() == state["branch"]
    assert git(path, "rev-parse", "HEAD").strip() == base
    assert not git(path, "status", "--porcelain")

    (path / "edit").write_text("keep")
    workflow.setup(state)
    assert (path / "edit").read_text() == "keep"


def test_verified_patch_includes_gitlinks_and_binary_changes(project, monkeypatch):
    repo, start, _ = project
    git(repo, "commit", "--allow-empty", "-m", "v1")
    first = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "commit", "--allow-empty", "-m", "v2")
    second = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{first},vendor")
    git(repo, "config", "diff.ignoreSubmodules", "all")
    git(repo, "config", "diff.noprefix", "true")
    invoke = agents.invoke
    reviewed = []

    def change_vendor(agent, role, prompt, schema, cwd, **kwargs):
        if role == "develop":
            git(cwd, "update-index", "--cacheinfo", f"160000,{second},vendor")
            (cwd / "binary").write_bytes(b"\x00\xff\x01")
        if role == "review":
            reviewed.append(prompt.split("Diff:\n", 1)[1])
            git(cwd, "config", "diff.context", "1")
        return invoke(agent, role, prompt, schema, cwd, **kwargs)

    monkeypatch.setattr(agents, "invoke", change_vendor)
    run = start()
    patch = Path(run["patch"])
    assert reviewed == [patch.read_bytes().decode()]
    assert "a/vendor b/vendor" in reviewed[0]
    assert f"+Subproject commit {second}" in reviewed[0]
    assert "GIT binary patch" in reviewed[0]
    git(repo, "apply", "--cached", str(patch))
    assert git(repo, "write-tree") == git(repo, "rev-parse", run["reviewed_commit"] + "^{tree}")


def test_check_output_cannot_become_part_of_a_retry(project):
    repo, start, _ = project
    check = "from pathlib import Path; Path('generated.log').write_text('output')"
    run = start([sys.executable, "-c", check], expected=1)
    assert run["status"] == "blocked"
    assert [call["role"] for call in run["calls"]] == ["plan", "develop", "develop"]
    assert "changed files" in run["feedback"][0]
    assert not (Path(run["worktree"]) / "generated.log").exists()
    assert "reviewed_commit" not in run
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 2


def test_retry_incomplete_check_without_repeating_development(project, tmp_path, monkeypatch):
    repo, start, call = project
    tool = tmp_path / "missing-tool"
    run = start([str(tool)], expected=1)
    assert run["status"] == "incomplete"
    assert run["results"][0]["status"] == "INCOMPLETE"
    run_id = run["run_id"]
    assert call("status", run_id, expected=1)["status"] == "incomplete"
    tool.write_text("#!/bin/sh\ntest -f result.txt\n")
    tool.chmod(0o755)
    with monkeypatch.context() as context:
        def timeout(argv, cwd, **options):
            raise subprocess.TimeoutExpired(argv, 1)

        context.setattr(workflow, "execute", timeout)
        again = call("retry", run_id, expected=1)
        assert again["status"] == "incomplete"
        assert "timed out" in again["results"][0]["detail"]
    done = call("retry", run_id)
    assert done["status"] == "done"
    assert done["results"][0]["status"] == "PASS"
    assert [entry["role"] for entry in done["calls"]] == ["plan", "develop", "review"]
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 2


def test_incomplete_check_can_be_aborted(project, tmp_path):
    _, start, call = project
    run = start([str(tmp_path / "missing")], expected=1)
    assert call("abort", run["run_id"])["status"] == "aborted"
    assert call("retry", run["run_id"], expected=1)["status"] == "error"


def test_blocked_retry_rechecks_manual_fix_without_replanning(project):
    _, start, call = project
    check = "from pathlib import Path; assert Path('result.txt').read_text().strip() == 'fixed'"
    blocked = start([sys.executable, "-c", check], expected=1)
    assert blocked["status"] == "blocked"
    run_id = blocked["run_id"]
    assert "blocked" in call("resume", run_id, "--approve", "stale", expected=1)["error"]
    assert "blocked" in call("resume", run_id, "--feedback", "  ", expected=1)["error"]
    (Path(blocked["worktree"]) / "result.txt").write_text("fixed\n")
    done = call("retry", run_id)
    assert done["status"] == "done"
    assert done["worktree"] == blocked["worktree"]
    assert done["calls"][:-1] == blocked["calls"]
    assert done["calls"][-1]["role"] == "review"
    assert done["results"][0]["status"] == "PASS"
    assert "fixed" in Path(done["patch"]).read_text()


def test_blocked_feedback_starts_bounded_repairs_and_retains_context(project, monkeypatch):
    _, start, call = project
    invoke = agents.invoke
    prompts = []

    def reject(agent, role, prompt, schema, cwd, **kwargs):
        if role == "develop":
            prompts.append(prompt)
            if "use decimals" in prompt:
                (cwd / "precision.txt").write_text("decimal")
        if role == "review" and not any("use decimals" in text for text in prompts):
            return {"approved": False, "findings": ["rounding"], "memory_notes": [],
                    "memory_workflows": []}, {"role": role}
        return invoke(agent, role, prompt, schema, cwd, **kwargs)

    monkeypatch.setattr(agents, "invoke", reject)
    blocked = start(expected=1)
    run_id = blocked["run_id"]
    assert blocked["status"] == "blocked"
    again = call("retry", run_id, expected=1)
    assert again["status"] == "blocked"
    assert len(prompts) == 2
    assert again["calls"] == blocked["calls"]
    done = call("resume", run_id, "--feedback", "use decimals")
    assert done["status"] == "done"
    assert done["tries"] == len(prompts) == 3
    assert done["calls"][:len(again["calls"])] == again["calls"]
    assert [entry["role"] for entry in done["calls"][-2:]] == ["develop", "review"]
    assert "use decimals" in prompts[-1] and "rounding" in prompts[-1]
    assert done["plan"] == blocked["plan"]
    assert done["worktree"] == blocked["worktree"]


def test_persistent_failure_history_and_retry(project, monkeypatch):
    repo, start, call = project
    assert call("list")["runs"] == []

    def fail(*args, **kwargs):
        raise workflow.PatchloopError("Agent failed.\nTry again.")

    with monkeypatch.context() as context:
        context.setattr(agents, "invoke", fail)
        failed = start(expected=1)
    run_id = failed["run_id"]
    saved = call("status", run_id, expected=1)
    assert saved["error"] == failed["error"] == "Agent failed.\nTry again."
    assert saved["next"] == ["plan"]
    rows = call("list", "--repo", str(repo), "--status", "error")["runs"]
    assert len(rows) == 1 and rows[0]["error"] == saved["error"]
    assert rows[0]["run_id"] == run_id
    assert call("retry", run_id)["status"] == "done"
    assert "error" not in call("status", run_id)
    assert not call("list", "--status", "error")["runs"]
    pending = call("run", "Other change", "--repo", str(repo), "--agent", "mock")
    assert pending["status"] == "interrupted"
    assert call("list", "--limit", "1")["runs"][0]["run_id"] == pending["run_id"]
    assert len(call("list", "--repo", saved["worktree"])["runs"]) == 2
    assert call("list", "--limit", "0", expected=1)["status"] == "error"
    broken = Path(saved["worktree"]).parent.parent / ("a" * 32)
    broken.mkdir()
    (broken / "state.db").write_bytes(b"malformed database")
    assert [row["status"] for row in call("list")["runs"]] == ["interrupted", "done", "unreadable"]


def test_cleanup_preserves_run_patch_and_branch_until_requested(project):
    repo, start, call = project
    run = start()
    run_id = run["run_id"]
    branch = run["branch"]
    patch = Path(run["patch"]).read_bytes()
    assert call("cleanup", run_id)["cleanup"] == {"worktree_removed": True, "branch_deleted": False}
    assert not Path(run["worktree"]).exists()
    assert git(repo, "rev-parse", branch).strip() == run["reviewed_commit"]
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert "worktree" not in call("status", run_id)
    assert call("list")["runs"][0]["status"] == "done"
    assert "cleaned" in call("publish", run_id, "--base", "main", expected=1)["error"]
    result = call("cleanup", run_id, "--delete-branch")
    assert result["cleanup"]["branch_deleted"]
    assert call("cleanup", run_id, "--delete-branch") == result
    assert not git(repo, "branch", "--list", branch)
    assert Path(run["patch"]).read_bytes() == patch
    assert call("status", run_id)["cleanup"] == result["cleanup"]


def test_cleanup_rejects_unfinished_and_dirty_aborted_worktrees(project):
    repo, start, call = project
    blocked = start([sys.executable, "-c", "raise SystemExit(1)"], expected=1)
    run_id = blocked["run_id"]
    assert "aborted" in call("cleanup", run_id, expected=1)["error"]
    assert call("abort", run_id)["status"] == "aborted"
    assert "changes" in call("cleanup", run_id, "--delete-branch", expected=1)["error"]
    assert (Path(blocked["worktree"]) / "result.txt").exists()
    pending = call("run", "Other change", "--repo", str(repo), "--agent", "mock")
    assert "aborted" in call("cleanup", pending["run_id"], expected=1)["error"]
    call("abort", pending["run_id"])
    assert call("cleanup", pending["run_id"], "--delete-branch")["status"] == "cleaned"
    assert not git(repo, "branch", "--list", pending["branch"])


def test_cleanup_preserves_ignored_files_and_new_commits(project):
    repo, start, call = project
    run = start()
    tree = Path(run["worktree"])
    command = ("cleanup", run["run_id"], "--delete-branch")
    (repo / ".git" / "info" / "exclude").write_text("local.data\n")
    ignored = tree / "local.data"
    ignored.write_text("local work")
    assert "ignored" in call(*command, expected=1)["error"]
    assert ignored.read_text() == "local work"
    ignored.unlink()
    git(tree, "update-index", "--assume-unchanged", "result.txt")
    assert "assume-unchanged" in call(*command, expected=1)["error"]
    git(tree, "update-index", "--no-assume-unchanged", "result.txt")
    git(tree, "commit", "--allow-empty", "-m", "New commit")
    assert "HEAD changed" in call(*command, expected=1)["error"]
    assert tree.exists()
    assert git(repo, "log", "-1", "--format=%s", run["branch"]).strip() == "New commit"


def test_cleanup_branch_guards(project):
    repo, start, call = project
    run = start()
    command = ("cleanup", run["run_id"], "--delete-branch")
    patch = Path(run["patch"])
    original = patch.read_bytes()
    patch.write_text("modified patch")
    assert "patch" in call(*command, expected=1)["error"]
    assert Path(run["worktree"]).is_dir()
    patch.write_bytes(original)
    call("cleanup", run["run_id"])
    other = repo.parent / "other"
    git(repo, "worktree", "add", str(other), run["branch"])
    assert "another worktree" in call(*command, expected=1)["error"]
    git(other, "commit", "--allow-empty", "-m", "New work")
    changed = git(other, "rev-parse", "HEAD")
    git(repo, "worktree", "remove", str(other))
    assert call(*command, expected=1)["status"] == "error"
    assert git(repo, "rev-parse", run["branch"]) == changed
