import json
import subprocess
import sys
from pathlib import Path

from patchloop import agents, github, memory
from patchloop.cli import main
from patchloop.runtime import git


def _exercise_github_publication(repo, run, tmp_path, monkeypatch, call):
    remote = tmp_path / "remote.git"
    remote.mkdir()
    git(remote, "init", "--bare")
    git(repo, "push", str(remote), f"{run['base']}:refs/heads/main")
    url = "https://github.com/example/patchloop-dev.git"
    git(repo, "remote", "add", "origin", url)
    changes = []
    pull_request = "https://github.com/example/patchloop-dev/pull/1"

    def local_git(path, *args):
        if args[0] == "push":
            changes.append("push")
        return git(path, *(str(remote) if arg == url else arg for arg in args))

    def fake_gh(path, *args, body=None):
        if args[:2] == ("pr", "list"):
            return json.dumps([{
                "url": pull_request, "headRefOid": run["reviewed_commit"], "isCrossRepository": False,
            }] if "draft" in changes else [])
        assert "--draft" in args and "Changed example" in body
        changes.append("draft")
        return pull_request

    monkeypatch.setattr(github, "git", local_git)
    monkeypatch.setattr(github, "_gh", fake_gh)
    command = ("publish", run["run_id"], "--base", "main")
    preview = call(*command)
    assert preview["status"] == "preview"
    assert changes == []
    call(*command, "--approve", "stale-code", expected=1)
    assert changes == []
    approval = preview["draft"]["approval"]
    assert call(*command, "--approve", approval)["publication"]["url"] == pull_request
    assert call(*command, "--approve", approval)["publication"]["url"] == pull_request
    assert changes == ["push", "draft"]
    assert call("status", run["run_id"])["publication"]["url"] == pull_request
    worktree = Path(run["worktree"])
    git(worktree, "commit", "--allow-empty", "-m", "Drift after review")
    assert "reviewed commit" in call(*command, expected=1)["error"]


def test_registered_agent_runs_in_a_separate_worktree(tmp_path, monkeypatch, capsys):
    home = tmp_path / "state"
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("PATCHLOOP_HOME", str(home))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Patchloop Tests")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Patchloop Tests")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.invalid")
    project = repo / "example.txt"
    project.write_text("before\n")
    (repo / "patchloop.toml").write_text(
        f"checks = [[{json.dumps(sys.executable)}, '-c', "
        "\"from pathlib import Path; assert Path('example.txt').read_text().strip() == 'after'\"]]\n"
    )
    for args in [("init",), ("add", "."), ("commit", "-m", "Initial")]:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    project.write_text("unsaved user work\n")
    mock = tmp_path / "agent.py"
    mock.write_text(
        """import json, os, sys
from pathlib import Path
role = os.environ["PATCHLOOP_ROLE"]
prompt = sys.argv[1]
if role == "plan":
    assert "Change example" in prompt
    assert "Keep the example output stable." in prompt
    if "Change example again" in prompt:
        assert "Verify example output with its configured test." in prompt
    result = {"summary": "Change example", "steps": ["Edit example"], "criteria": ["Updated"], "questions": []}
elif role == "develop":
    value = "after" if "failed with exit" in prompt or "Review rejected" in prompt else "first attempt"
    Path("example.txt").write_text(value + "\\n")
    result = {"summary": "Changed example"}
else:
    assert "+after" in prompt
    result = {"approved": True, "findings": [],
              "memory_notes": ["Keep the example fixture in example.txt."],
              "memory_workflows": ["Verify example output with its configured test."]}
    if os.environ.get("PATCHLOOP_TEST_REJECT"):
        result = {"approved": False, "findings": ["Review rejected the patch."],
                  "memory_notes": ["This proposed note must be discarded."]}
print(json.dumps(result))
"""
    )

    def call(*args, expected=0):
        code = main(["--json", *args])
        result = json.loads(capsys.readouterr().out)
        assert code == expected, result
        return result

    registration = ("agent", "add", "grok", "--model", "example-model", "--", sys.executable, str(mock), "{prompt}")
    call(*registration)
    assert "grok" in call("agent", "list")["agents"]
    reminder = call("memory", "--repo", str(repo), "add", "--kind", "reminder", "Keep the example output stable.")
    reminder_id = reminder["memory"][0]["id"]
    pending = call("run", "Change example", "--repo", str(repo), "--agent", "grok")
    assert pending["gate"]["kind"] == "approval"
    run_id = pending["run_id"]
    call("agent", "remove", "grok")
    result = call("resume", run_id, "--approve")
    assert result["status"] == "done"
    assert result["results"][0]["status"] == "PASS"
    assert [call["role"] for call in result["calls"]] == ["plan", "develop", "develop", "review"]
    assert [call["model"] for call in result["calls"]] == ["example-model"] * 4
    assert project.read_text() == "unsaved user work\n"
    assert (Path(result["worktree"]) / "example.txt").read_text() == "after\n"
    assert "+after" in Path(result["patch"]).read_text()
    assert call("status", run_id)["reviewed_commit"] == result["reviewed_commit"]
    entries = call("memory", "--repo", result["worktree"], "list")["memory"]
    assert {entry["kind"] for entry in entries} == {"note", "workflow", "reminder"}
    assert memory.repository_root(Path(result["worktree"])) == repo
    assert (repo / ".patchloop" / "memory" / "notes.json").is_file()
    status = subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True)
    assert status == " M example.txt\n"
    call(*registration)
    repeated = call("run", "Change example again", "--repo", str(repo), "--agent", "grok", "--yes")
    assert repeated["status"] == "done"
    assert len(call("memory", "--repo", str(repo), "list")["memory"]) == 3
    monkeypatch.setenv("PATCHLOOP_TEST_REJECT", "1")
    blocked = call("run", "Change example again", "--repo", str(repo), "--agent", "grok", "--yes", expected=1)
    assert blocked["status"] == "blocked"
    assert len(call("memory", "--repo", str(repo), "list")["memory"]) == 3
    call("memory", "--repo", str(repo), "forget", reminder_id)
    assert all(entry["id"] != reminder_id for entry in memory.load(repo))
    _exercise_github_publication(repo, result, tmp_path, monkeypatch, call)


def test_codex_roles_use_selected_models():
    config = {**agents.BUILTINS["codex"], "light_model": "luna"}
    assert agents.model_for(config, "plan") == "gpt-6.2-astra"
    assert agents.model_for(config, "review") == "gpt-6.2-astra"
    assert agents.model_for(config, "develop", light=True) == "gpt-6-luna"
    assert agents.model_for(config, "develop") == "gpt-6.2-sol"


def test_codex_adapter_uses_schema_and_read_only_review(tmp_path, monkeypatch):
    usage = {"input_tokens": 42, "output_tokens": 8}

    def fake_execute(argv, cwd, *, prompt, env):
        assert cwd == tmp_path
        assert prompt == "Review the change"
        assert argv[argv.index("--sandbox") + 1] == "read-only"
        assert argv[argv.index("--model") + 1] == "gpt-6.2-astra"
        schema = Path(argv[argv.index("--output-schema") + 1])
        assert json.loads(schema.read_text()) == agents.REVIEW_SCHEMA
        output = Path(argv[argv.index("--output-last-message") + 1])
        output.write_text('{"approved": true, "findings": [], "memory_notes": [], "memory_workflows": []}')
        assert env["PATCHLOOP_ROLE"] == "review"
        events = json.dumps({"type": "turn.completed", "usage": usage})
        return subprocess.CompletedProcess(argv, 0, events, "")

    monkeypatch.setattr(agents, "execute", fake_execute)
    config = {**agents.BUILTINS["codex"], "name": "codex", "light_model": "sol"}
    result, metadata = agents.invoke(config, "review", "Review the change", agents.REVIEW_SCHEMA, tmp_path)
    assert result["approved"]
    assert metadata["usage"] == usage


def test_memory_bounds_keep_manual_entries_and_limit_model_context(tmp_path):
    manual = memory.add(tmp_path, "reminder", "Keep the billing fixture offline.")
    for index in range(memory.MAX_ENTRIES + 5):
        notes = [f"Verify test case {index} before updating the billing fixture."]
        memory.learn(tmp_path, memory.suggestions(notes, []))
    entries = memory.load(tmp_path)
    assert len(entries) == memory.MAX_ENTRIES
    assert manual in entries
    assert not any(entry["text"].startswith("Verify test case 0 ") for entry in entries)
    assert len(memory.select(entries, "Update the billing fixture")) == memory.MAX_CONTEXT_ENTRIES
    duplicate = memory.add(tmp_path, "reminder", "KEEP the billing fixture offline")
    assert duplicate == manual
    assert memory.suggestions(["x" * (memory.MAX_NOTE_LENGTH + 1)], []) == []
    assert memory.load(tmp_path / "other-repo") == []
