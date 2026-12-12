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
        def timeout(argv, cwd):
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
