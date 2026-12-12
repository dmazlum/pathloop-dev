import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from patchloop import agents, doctor, usage, workflow
from patchloop.cli import main
from patchloop.runtime import PatchloopError, git


@pytest.fixture
def project(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    monkeypatch.setenv("PATCHLOOP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATCHLOOP_AGENT", "local")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Tests")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")
    monkeypatch.chdir(repo)

    def call(*args, code=0):
        exit_code = main(["--json", *args])
        captured = capsys.readouterr()
        result = json.loads(captured.out)
        assert exit_code == code, (result, captured.err)
        call.stderr = captured.err
        return result

    def commit(settings="", **files):
        (repo / "patchloop.toml").write_text(settings)
        for name, text in files.items():
            (repo / name).write_text(text)
        git(repo, "add", ".")
        git(repo, "commit", "--allow-empty", "-m", "Base")

    agent = tmp_path / "agent.py"
    agent.write_text("""import json,sys,os
from pathlib import Path
role=os.environ['PATCHLOOP_ROLE']
prompt=sys.stdin.read()
print('working on '+role, file=sys.stderr, flush=True)
if role=='plan':
    result=dict(summary='Example',steps=['Update'],criteria=['Done'],questions=[])
elif role=='develop':
    Path('out.txt').write_text('completed')
    result=dict(summary='Updated')
else:
    result=dict(approved=True,findings=[])
result['usage']=dict(input_tokens=100,output_tokens=20)
print(json.dumps(result))
""")
    for name in ("local", "planner", "reviewer"):
        call("agent", "add", name, "--", sys.executable, str(agent))
    return repo, commit, call


def test_roles_limits_live_output_and_rates_are_frozen(project):
    repo, commit, call = project
    commit('''max_attempts = 4
agent_timeout = 75
check_timeout = 42
model = "code"
[roles.plan]
agent = "planner"
model = "think"
[roles.review]
agent = "reviewer"
model = "audit"
[pricing.think]
input = 1
output = 2
[pricing.code]
input = 2
output = 3
[pricing.strict]
input = 4
output = 6
''')
    run = call("run", "update", "--review-model", "strict", "--live")
    assert "working on plan" in call.stderr
    assert run["settings"]["max_attempts"] == 4
    assert run["settings"]["check_timeout"] == 42
    assert run["roles"]["review"] == {"agent": "reviewer", "model": "strict"}
    call("agent", "remove", "reviewer")
    commit('agent="missing"')
    done = call("resume", run["run_id"], "--approve", run["gate"]["approval"], "--live")
    assert "working on develop" in call.stderr and "working on review" in call.stderr
    assert [(item["agent"], item["model"]) for item in done["calls"]] == [
        ("planner", "think"), ("local", "code"), ("reviewer", "strict")]
    assert done["usage"]["total_tokens"] == 360
    assert done["usage"]["cost_usd"] == pytest.approx(.00092)
    assert done["usage"]["by_role"]["review"]["cost_usd"] == pytest.approx(.00052)
    assert call("status", run["run_id"])["usage"] == done["usage"]
    assert call("list")["runs"][0]["usage"] == done["usage"]


@pytest.mark.parametrize("flag,initial,higher", [("--max-tokens", "120", "400"), ("--budget-usd", "0.00012", "1")])
def test_budget_stops_before_next_call_and_can_be_raised(project, flag, initial, higher):
    _, commit, call = project
    commit('model="mock"\n[pricing.mock]\ninput=1\noutput=1')
    failed = call("run", "sample", "--yes", flag, initial, code=1)
    assert failed["status"] == "error" and "budget" in failed["error"]
    assert failed["next"] == ["develop"]
    assert len(failed["calls"]) == 1
    assert not (Path(failed["worktree"]) / "out.txt").exists()
    done = call("retry", failed["run_id"], flag, higher)
    assert done["status"] == "done"
    assert [item["role"] for item in done["calls"]] == ["plan", "develop", "review"]
    assert done["usage"]["total_tokens"] == 360


def test_missing_cost_and_provider_usage():
    calls = [{"cost_usd": .012, "usage": {"input_tokens": 1, "cache_read_input_tokens": 20,
                                         "cache_creation_input_tokens": 5, "output_tokens": 2}},
             {"usage": None}]
    totals = usage.summarize(calls, {})
    assert totals["known_cost_usd"] == .012 and totals["cost_usd"] is None
    assert totals["total_tokens"] == 28 and totals["missing_token_calls"] == 1
    with pytest.raises(PatchloopError, match="pricing"):
        usage.check_budget({"settings": {"budget_usd": 1}, "calls": calls})


def test_discovery_and_doctor_use_committed_files(project):
    repo, commit, call = project
    commit("", **{"package.json": json.dumps({"scripts": {"test": "never run", "build": "never run"}}),
                  "pnpm-lock.yaml": "", "pyproject.toml": "[tool.pytest.ini_options]\n[tool.ruff]",
                  "Cargo.toml": "", "go.mod": ""})
    (repo / "patchloop.toml").write_text("checks=[]")
    pending = call("run", "change")
    python = "python" if shutil.which("python") else sys.executable
    assert pending["gate"]["checks"] == [
        ["pnpm", "run", "test"], ["pnpm", "run", "build"],
        [python, "-m", "ruff", "check", "."], [python, "-m", "pytest", "-q"],
        ["cargo", "test"], ["cargo", "build"], ["go", "test", "./..."], ["go", "build", "./..."]]
    assert not call("run", "change", "--no-auto-checks")["gate"]["checks"]
    commit("checks=[]")
    assert not call("run", "change")["gate"]["checks"]
    commit('checks=[["patchloop-nonexistent-check"]]')
    diagnosed = call("doctor", code=1)
    assert any(row["name"] == "patchloop-nonexistent-check" and row["status"] == "FAIL"
               for row in diagnosed["diagnostics"])
    assert len(call("list")["runs"]) == 3


def test_doctor_login_probe_is_deduplicated_and_private(project, monkeypatch):
    _, commit, call = project
    commit("checks=[]")
    seen = []

    def probe(argv, cwd, **kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "SENSITIVE_PROBE_OUTPUT")
    monkeypatch.setattr(doctor, "execute", probe)
    monkeypatch.setitem(agents.BUILTINS, "codex", {"protocol": "codex", "model": None, "command": [sys.executable]})
    result = call("doctor", "--agent", "codex", code=1)
    assert len(seen) == 1 and seen[0][-2:] == ["login", "status"]
    assert "SENSITIVE_PROBE_OUTPUT" not in json.dumps(result)
    assert any(row["name"] == "codex login" and row["status"] == "FAIL" for row in result["diagnostics"])
    assert not call("list")["runs"]


def test_validation_before_worktree(project):
    repo, commit, call = project
    for value in ("max_attempts=0", "max_attempts=true", "review_chunk_bytes=0", "budget_usd=nan",
                  "[roles.wrong]", "[roles.review]\ncommand='something'", "checks=['bad']", "agent_timeout=-2"):
        commit(value)
        assert call("run", "change", code=1)["status"] == "error"
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert not call("list")["runs"]


def test_large_patch_resumes_at_exact_part_and_keeps_every_byte(project, monkeypatch):
    _, commit, call = project
    commit()
    invoke = agents.invoke
    reviewed = []
    failed_once = False

    def large(agent, role, prompt, schema, cwd, **kwargs):
        nonlocal failed_once
        if role == "develop":
            (cwd / "large.txt").write_text("ö" * 130000 + "\n")
        if role == "review":
            if len(reviewed) == 1 and not failed_once:
                failed_once = True
                raise PatchloopError("Reviewer offline")
            reviewed.append(prompt.split("Diff:\n", 1)[1].encode())
        return invoke(agent, role, prompt, schema, cwd, **kwargs)

    monkeypatch.setattr(agents, "invoke", large)
    failed = call("run", "large patch", "--yes", code=1)
    assert failed["review_progress"]["completed"] == 1
    assert failed["next"] == ["review"]
    done = call("retry", failed["run_id"])
    assert done["review"]["parts"] == len(reviewed) > 2
    assert all(0 < len(part) <= 120000 for part in reviewed)
    assert b"".join(reviewed) == Path(done["patch"]).read_bytes()
    assert done["usage"]["calls"] == len(reviewed) + 2


def test_one_rejected_part_blocks_delivery(project, monkeypatch):
    _, commit, call = project
    commit('max_attempts=5\nreview_chunk_bytes=1024')
    invoke = agents.invoke
    count = 0

    def reject(agent, role, prompt, schema, cwd, **kwargs):
        nonlocal count
        if role == "develop":
            (cwd / "large.txt").write_text("line\n" * 500)
        if role == "review":
            count += 1
            if count == 2:
                return {"approved": False, "findings": ["part two"], "memory_notes": [],
                        "memory_workflows": []}, {"role": role}
        return invoke(agent, role, prompt, schema, cwd, **kwargs)

    monkeypatch.setattr(agents, "invoke", reject)
    blocked = call("run", "large patch", "--yes", "--max-attempts", "1", code=1)
    assert blocked["status"] == "blocked" and count > 2
    assert blocked["feedback"] == ["part two"]
    assert "reviewed_commit" not in blocked
    assert call("apply", blocked["run_id"], code=1)["status"] == "error"


def test_apply_preview_fast_forward_and_idempotency(project):
    repo, commit, call = project
    commit()
    done = call("run", "sample", "--yes")
    command = ("apply", done["run_id"])
    assert call(*command, "--dry-run")["status"] == "preview"
    assert git(repo, "rev-parse", "HEAD").strip() == done["base"]
    original = git(repo, "branch", "--show-current").strip()
    git(repo, "switch", "-c", "different")
    assert "branch" in call(*command, code=1)["error"]
    git(repo, "switch", original)
    (repo / "out.txt").write_text("local changes")
    assert "local changes" in call(*command, code=1)["error"]
    with (repo / ".git" / "info" / "exclude").open("a") as stream:
        stream.write("\nout.txt\n")
    assert call(*command, "--dry-run", code=1)["status"] == "error"
    assert call(*command, code=1)["status"] == "error"
    assert (repo / "out.txt").read_text() == "local changes"
    (repo / "out.txt").unlink()
    call("cleanup", done["run_id"])
    assert call(*command)["status"] == "applied"
    assert git(repo, "rev-parse", "HEAD").strip() == done["reviewed_commit"]
    assert (repo / "out.txt").read_text() == "completed"
    assert call(*command)["applied"]["already_applied"]
    assert call("status", done["run_id"])["applied"]["commit"] == done["reviewed_commit"]


def test_apply_refuses_moved_base(project):
    repo, commit, call = project
    commit()
    done = call("run", "sample", "--yes")
    commit()
    current = git(repo, "rev-parse", "HEAD")
    assert "HEAD moved" in call("apply", done["run_id"], code=1)["error"]
    assert git(repo, "rev-parse", "HEAD") == current


def test_live_check_streams_before_exit_without_corrupting_json(project):
    repo, commit, call = project
    marker = repo.parent / "ready"
    script = ("import time,pathlib; print('starting check',flush=True); "
              f"p=pathlib.Path({str(marker)!r}); "
              "next((True for i in range(100) if p.exists() or time.sleep(.05)),None); assert p.exists()")
    commit("checks = " + json.dumps([[sys.executable, "-c", script]]))
    env = {**os.environ, "PYTHONPATH": str(Path(workflow.__file__).parent.parent)}
    with subprocess.Popen([sys.executable, "-m", "patchloop.cli", "--json", "run", "--yes", "--live", "test"],
                          env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        for line in proc.stderr:
            if "[stdout] starting check" in line:
                marker.touch()
                break
        stdout, stderr = proc.communicate(timeout=15)
        assert proc.returncode == 0, (stdout, stderr)
        assert json.loads(stdout)["status"] == "done"
        assert marker.exists()


def test_skill_setup_is_opt_in_shared_and_resettable(project, tmp_path):
    repo, commit, call = project
    commit()
    home = tmp_path / "home"
    setup = ("skill", "setup")
    pending = call(*setup)
    assert not pending["configured"] and pending["preferences"] == {}
    assert "local" in pending["available_agents"]
    assert not (home / "skill-defaults.json").exists()
    assert call(*setup, "--save")["configured"]
    assert call(*setup)["preferences"] == {}
    saved = call(*setup, "--save", "--plan-agent", "planner", "--review-agent", "reviewer",
                 "--develop-model", "custom", "--max-attempts", "4", "--no-auto-checks")
    assert saved == call(*setup)
    assert saved["preferences"] == {
        "plan_agent": "planner", "review_agent": "reviewer", "develop_model": "custom",
        "max_attempts": 4, "auto_checks": False,
    }
    assert not (home / "skill-defaults.json").stat().st_mode & 0o077
    assert not call("list")["runs"]
    assert not git(repo, "status", "--porcelain")
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    report = call("doctor", "--skill")
    assert report["settings"]["max_attempts"] == 4
    assert report["settings"]["checks_source"] == "disabled"
    assert call("doctor")["settings"]["max_attempts"] == 3
    run = call("run", "--skill", "Keep this request")
    assert run["gate"]["kind"] == "approval"
    assert run["roles"]["plan"]["agent"] == "planner"
    assert not call(*setup, "--reset")["configured"]
    assert not call(*setup)["configured"]
    done = call("resume", run["run_id"], "--approve", run["gate"]["approval"])
    assert done["status"] == "done"
    assert [item["agent"] for item in done["calls"]] == ["planner", "local", "reviewer"]
    assert done["calls"][1]["model"] == "custom"
    assert call("run", "--skill", "Next task")["roles"]["plan"]["agent"] == "local"


def test_skill_defaults_respect_project_flags_and_lower_budgets(project):
    _, commit, call = project
    commit('''max_attempts=6
max_tokens=1000
budget_usd=4
checks=[["git", "status"]]
[roles.review]
agent="reviewer"''')
    call("skill", "setup", "--save", "--agent", "planner", "--model", "personal",
         "--no-auto-checks", "--max-attempts", "5", "--max-tokens", "1500", "--budget-usd", "2")
    normal = call("run", "normal task")
    assert normal["roles"]["develop"]["agent"] == "local"
    assert normal["settings"]["budget_usd"] == 4
    pending = call("run", "--skill", "new task")
    assert pending["roles"]["develop"] == {"agent": "planner", "model": "personal"}
    assert pending["roles"]["review"] == {"agent": "reviewer", "model": ""}
    assert pending["settings"]["max_attempts"] == 6
    assert pending["settings"]["max_tokens"] == 1000
    assert pending["settings"]["budget_usd"] == 2
    assert pending["gate"]["checks"] == [["git", "status"]]
    override = call("doctor", "--skill", "--review-agent", "local", "--max-attempts", "9", "--max-tokens", "3000")
    assert override["settings"]["roles"]["review"]["name"] == "local"
    assert override["settings"]["max_attempts"] == 9
    assert override["settings"]["max_tokens"] == 3000
    assert call("skill", "setup")["preferences"]["max_tokens"] == 1500


def test_invalid_skill_preferences_leave_existing_defaults_intact(project, tmp_path):
    _, commit, call = project
    commit()
    saved = call("skill", "setup", "--save", "--max-attempts", "2")
    for flags in (["--save", "--agent", "not-registered"], ["--save", "--max-attempts", "0"],
                  ["--save", "--budget-usd", "nan"], ["--auto-checks"], ["--reset", "--agent", "local"]):
        assert call("skill", "setup", *flags, code=1)["status"] == "error"
        assert call("skill", "setup") == saved
    path = tmp_path / "home" / "skill-defaults.json"
    path.write_text('{"yes": true}')
    assert call("run", "--skill", "example", code=1)["status"] == "error"
    assert not call("list")["runs"]
    assert call("doctor")["status"] == "ok"
    assert not call("skill", "setup", "--reset")["configured"]
