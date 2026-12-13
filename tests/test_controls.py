import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from patchloop import agents, doctor, memory, progress, usage, workflow
from patchloop.cli import _print_status, main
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


def test_module_help():
    result = subprocess.run([sys.executable, "-m", "patchloop", "--help"],
                            check=True, capture_output=True, text=True)
    assert "usage: patchloop" in result.stdout


def test_memory_forget_unknown_id(project):
    _, _, call = project
    result = call("memory", "forget", "unknown-id", code=1)
    assert "Unknown memory entry: unknown-id" in result["error"]


def test_memory_add_rejects_full_manual_store(project):
    repo, _, call = project
    entries = [memory.add(repo, "note", f"Manual note {i}") for i in range(memory.MAX_ENTRIES)]
    result = call("memory", "add", "One more", code=1)
    assert "full of manual entries" in result["error"]
    assert memory.load(repo) == entries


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


@pytest.mark.parametrize("extra, warnings", [
    ({}, 0), ({"devDependencies": {}}, 0), ({"devDependencies": {"eslint": "9"}}, 1),
    ({"dependencies": {"lib": "1"}}, 1), ({"workspaces": ["packages/*"]}, 1),
])
def test_doctor_node_warning_uses_committed_dependencies_once(project, monkeypatch, extra, warnings):
    repo, commit, call = project
    monkeypatch.setattr(doctor.shutil, "which", lambda tool: sys.executable)
    package = {"scripts": {"test": "node --test", "build": "node build.js"}, **extra}
    commit("", **{"package.json": json.dumps(package)})
    (repo / "package.json").write_text("{}" if warnings else '{"devDependencies":{"local":"1"}}')
    reports = call("doctor")["diagnostics"]
    assert sum(row["name"] == "node_modules" for row in reports) == warnings


def test_doctor_reports_git_version_and_author(project):
    repo, commit, call = project
    commit("checks=[]")
    row, = [row for row in call("doctor")["diagnostics"] if row["name"] == "git"]
    assert row["status"] == "PASS"
    assert git(repo, "--version").strip() in row["detail"]
    assert "Tests <test@example.invalid>" in row["detail"]


def test_doctor_reports_missing_identity_once(project, monkeypatch):
    repo, commit, call = project
    commit("checks=[]")
    monkeypatch.delenv("GIT_AUTHOR_NAME")
    monkeypatch.delenv("GIT_AUTHOR_EMAIL")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    git(repo, "config", "user.useConfigOnly", "true")
    result = call("doctor", code=1)
    row, = [row for row in result["diagnostics"] if row["name"] == "git"]
    assert row["status"] == "FAIL"
    assert "identity is missing" in row["detail"]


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
    for value in ("max_attempts=0", "max_attempts=true", "max_review_rounds=0", "max_review_rounds=true",
                  "review_chunk_bytes=0", "budget_usd=nan",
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
    failed = call("run", "large patch", "--yes", "--max-review-rounds", "1", code=1)
    assert failed["review_progress"]["completed"] == 1
    assert failed["review_rounds"] == 1 and "reviewed_commit" not in failed
    assert failed["next"] == ["review"]
    done = call("retry", failed["run_id"])
    assert done["review"]["parts"] == len(reviewed) > 2
    assert all(0 < len(part) <= 120000 for part in reviewed)
    assert b"".join(reviewed) == Path(done["patch"]).read_bytes()
    assert done["review_rounds"] == 1
    assert done["usage"]["calls"] == len(reviewed) + 3  # plan, develop and the failed dispatch
    group = done["usage"]["by_round"]["review:1"]
    assert group["calls"] == len(reviewed) + 1
    assert group["completed_parts"] == len(reviewed)
    assert group["total_tokens"] == len(reviewed) * 120
    assert group["missing_token_calls"] == 1 and group["cost_usd"] is None
    assert [c["part"] for c in done["calls"] if c["role"] == "review"] == [1, 2, *range(2, len(reviewed) + 1)]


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


def test_retry_does_not_replenish_exhausted_development_attempts(project):
    _, commit, call = project
    commit(f'checks = [[{json.dumps(sys.executable)}, "-c", "raise SystemExit(1)"]]')
    blocked = call("run", "fix", "--yes", "--max-attempts", "1", code=1)
    assert blocked["status"] == "blocked"
    assert sum(c["role"] == "develop" for c in blocked["calls"]) == 1
    again = call("retry", blocked["run_id"], code=1)
    assert again["status"] == "blocked"
    assert again["calls"] == blocked["calls"]


def _issue(key, message, severity="high", scope="defect"):
    return {"id": key, "message": message, "severity": severity, "scope": scope}


def _script(monkeypatch, reviews):
    prompts = {"develop": [], "review": []}
    invoke = agents.invoke

    def scripted(agent, role, prompt, schema, cwd, **kwargs):
        if role == "plan":
            return invoke(agent, role, prompt, schema, cwd, **kwargs)
        prompts[role].append(prompt)
        turn = len(prompts[role])
        if role == "develop":
            (cwd / "stable.txt").write_text("unchanged payload\n" * 100)
            (cwd / "edit.txt").write_text(f"version {turn}\n")
            result = {"summary": "Updated"}
        else:
            approved, items = reviews[turn - 1]
            result = {"approved": approved, "findings": items, "memory_notes": [], "memory_workflows": []}
        return agents._validate(result, schema), {"role": role, "usage": {"input_tokens": 100, "output_tokens": 5}}

    monkeypatch.setattr(agents, "invoke", scripted)
    return prompts


def test_three_attempts_survive_retry_resume_and_changed_project_defaults(project, monkeypatch):
    _, commit, call = project
    commit("max_attempts=3\nmax_review_rounds=5")
    prompts = _script(monkeypatch, [(False, [_issue(str(i), f"issue {i}")]) for i in range(3)])
    stopped = call("run", "fix", "--yes", code=1)
    assert stopped["status"] == "blocked" and stopped["tries"] == 3
    assert "attempt limit" in stopped["stop_reason"]
    run_id = stopped["run_id"]
    commit("max_attempts=9")
    restarted = subprocess.run(
        [sys.executable, "-m", "patchloop.cli", "--json", "resume", run_id, "--feedback", "try again"],
        cwd=Path(__file__).resolve().parents[1], text=True, capture_output=True,
    )
    assert restarted.returncode == 1 and json.loads(restarted.stdout)["calls"] == stopped["calls"]
    for command in [("retry", run_id), ("resume", run_id, "--feedback", "try again"), ("retry", run_id)]:
        again = call(*command, code=1)
        assert again["status"] == "blocked" and again["calls"] == stopped["calls"]
        assert again["feedback"] == ["issue 2"]
    assert len(prompts["develop"]) == 3
    assert call("status", run_id, code=1)["tries"] == 3


def test_legacy_counters_include_calls_before_reset():
    calls = [{"role": role} for role in ("plan", "develop", "review", "review", "develop", "develop", "review")]
    assert workflow.counters({"tries": 1}, calls) == (3, 2)


@pytest.mark.parametrize("protocol", ["codex", "claude"])
def test_provider_failure_cannot_approve_valid_looking_output(tmp_path, monkeypatch, protocol):
    output = {"approved": True, "findings": [], "memory_notes": [], "memory_workflows": []}

    def failure(argv, cwd, **kwargs):
        if protocol == "codex":
            Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(output))
            response = {"type": "turn.started"}
        else:
            response = {"is_error": True, "structured_output": output}
        return subprocess.CompletedProcess(argv, 0, json.dumps(response), "")

    monkeypatch.setattr(agents, "execute", failure)
    agent = {**agents.BUILTINS[protocol], "name": protocol, "light_model": "sol"}
    with pytest.raises(PatchloopError, match="review"):
        agents.invoke(agent, "review", "inspect", agents.REVIEW_SCHEMA, tmp_path)


def test_failed_development_dispatches_consume_attempts(project, monkeypatch):
    _, commit, call = project
    commit("max_attempts=3")
    invoke = agents.invoke
    attempted = []

    def fail(agent, role, *args, **kwargs):
        if role == "develop":
            attempted.append(role)
            raise PatchloopError("developer crashed")
        return invoke(agent, role, *args, **kwargs)

    monkeypatch.setattr(agents, "invoke", fail)
    failed = call("run", "fix", "--yes", code=1)
    for count in (2, 3):
        failed = call("retry", failed["run_id"], code=1)
        assert failed["tries"] == count and failed["status"] == "error"
    stopped = call("retry", failed["run_id"], code=1)
    assert stopped["status"] == "blocked" and len(attempted) == stopped["tries"] == 3
    assert stopped["usage"]["missing_cost_calls"] >= 3
    assert "reviewed_commit" not in stopped


def test_independent_review_limit_stops_before_unreviewable_repair(project, monkeypatch):
    _, commit, call = project
    commit("max_review_rounds=1\nmax_attempts=8")
    prompts = _script(monkeypatch, [(False, ["legacy blocker"])])
    stopped = call("run", "fix", "--yes", code=1)
    assert "Review round limit" in stopped["stop_reason"]
    assert stopped["review_rounds"] == stopped["tries"] == 1
    stream = io.StringIO()
    _print_status(stopped, stream=stream)
    assert all(text in stream.getvalue() for text in [
        "review:1  1 calls, 1 completed parts, 105 tokens", "Review round limit", "legacy blocker", "cost unknown",
    ])
    for command in [("retry", stopped["run_id"]), ("resume", stopped["run_id"], "--feedback", "help")]:
        again = call(*command, code=1)
        assert again["feedback"] == ["legacy blocker"] and again["calls"] == stopped["calls"]
    assert len(prompts["develop"]) == len(prompts["review"]) == 1


@pytest.mark.parametrize("first,second", [
    (_issue("money.precision", "Truncates cents"), _issue("money.precision", "Rounding loses the fraction")),
    ("Parser drops empty CSV fields", "Empty CSV fields still dropped by parser"),
])
def test_reworded_blockers_stop_early_despite_advice(project, monkeypatch, first, second):
    _, commit, call = project
    commit()
    tip = _issue("style", "Rename local variable", "low", "out_of_scope")
    prompts = _script(monkeypatch, [(False, [first]), (False, [second, tip])])
    blocked = call("run", "fix", "--yes", code=1)
    assert "No progress" in blocked["stop_reason"]
    assert blocked["tries"] == blocked["review_rounds"] == 2
    assert [row["status"] for row in blocked["findings"]] == ["open", "new"]
    assert blocked["out_of_scope"][0]["id"] == "style"
    assert "Rename local" not in str(blocked["feedback"])
    assert blocked["findings"][0]["id"] in prompts["review"][1]


def test_delta_review_and_new_low_suggestions_do_not_extend_run(project, monkeypatch):
    repo, commit, call = project
    commit(f'checks=[[{json.dumps(sys.executable)}, "-c", "print(chr(90)*3000)"]]')
    first = _issue("first", "Minor cleanup", "low")
    second = _issue("second", "Add CLI feature", "low", "out_of_scope")
    prompts = _script(monkeypatch, [(False, [first, _issue("round", "Invalid rounding")]), (True, [second])])
    done = call("run", "fix", "--yes")
    assert done["status"] == "done" and done["tries"] == done["review_rounds"] == 2
    assert done["out_of_scope"][0]["id"] == "second"
    assert "Minor cleanup" not in prompts["develop"][1]
    full, delta = prompts["review"]
    assert "unchanged payload" in full and "unchanged payload" not in delta
    assert "-version 1" in delta and "+version 2" in delta
    assert "Z" * 100 not in full + delta
    assert done["usage"]["by_round"]["review:2"]["total_tokens"] == 105
    assert "unchanged payload" in Path(done["patch"]).read_text()
    git(repo, "apply", "--cached", done["patch"])
    assert git(repo, "write-tree") == git(repo, "rev-parse", done["reviewed_commit"] + "^{tree}")


def test_new_critical_regression_and_reopened_blocker_override_approval(project, monkeypatch):
    _, commit, call = project
    commit()
    old = _issue("parser", "Parser crashes")
    regression = _issue("writer", "Writer loses data", "critical", "regression")
    prompts = _script(monkeypatch, [(False, [old]), (True, [regression]), (True, [old])])
    blocked = call("run", "fix", "--yes", code=1)
    assert "Writer loses data" in prompts["develop"][2]
    assert "regressions" in prompts["review"][1]
    assert [row["status"] for row in blocked["findings"]] == ["reopened", "resolved"]
    assert blocked["review"]["approved"] is False and "reviewed_commit" not in blocked


@pytest.mark.parametrize("items", [[], [_issue("style", "Small nit", "low")]])
def test_withheld_approval_without_blockers_never_delivers_or_repairs(project, monkeypatch, items):
    _, commit, call = project
    commit()
    prompts = _script(monkeypatch, [(False, items)])
    blocked = call("run", "fix", "--yes", code=1)
    assert blocked["status"] == "blocked" and "reviewed_commit" not in blocked
    assert len(prompts["develop"]) == 1


def test_incomplete_part_preserves_prior_blockers_and_retries_full_delta(project, monkeypatch):
    _, commit, call = project
    commit()
    old = _issue("precision", "Truncates cents")
    prompts = _script(monkeypatch, [(False, [old]), (False, []), (True, [])])
    blocked = call("run", "fix", "--yes", code=1)
    assert blocked["feedback"] == ["Truncates cents"]
    assert not blocked["review"]["approved"]
    done = call("retry", blocked["run_id"])
    assert done["review_rounds"] == 3 and done["tries"] == 2
    assert done["findings"][0]["status"] == "resolved"
    assert prompts["review"][1].split("Diff:\n")[1] == prompts["review"][2].split("Diff:\n")[1]


def test_failed_first_part_retries_same_round_without_approval(project, monkeypatch):
    _, commit, call = project
    commit("max_review_rounds=1")
    invoke = agents.invoke
    responses = iter([_issue("bad", "unknown severity", "urgent"), _issue("ok", "Small nit", "low")])

    def invalid(agent, role, *args, **kwargs):
        if role == "review":
            data = {"approved": True, "findings": [next(responses)], "memory_notes": [], "memory_workflows": []}
            return agents._validate(data, agents.REVIEW_SCHEMA), {"role": role}
        return invoke(agent, role, *args, **kwargs)

    monkeypatch.setattr(agents, "invoke", invalid)
    failed = call("run", "fix", "--yes", code=1)
    assert failed["status"] == "error" and failed["review_rounds"] == 1
    assert "reviewed_commit" not in failed and "severity" in failed["error"]
    done = call("retry", failed["run_id"])
    assert done["status"] == "done" and done["review_rounds"] == 1
    assert done["usage"]["by_round"]["review:1"]["calls"] == 2
    assert done["usage"]["by_round"]["review:1"]["completed_parts"] == 1


def test_multipart_duplicate_and_late_regression_override_approval(project, monkeypatch):
    _, commit, call = project
    commit("max_review_rounds=1\nreview_chunk_bytes=1024")
    invoke = agents.invoke
    parts = []

    def reviewer(agent, role, prompt, schema, cwd, **kwargs):
        if role == "develop":
            (cwd / "large.txt").write_text("line\n" * 500)
        if role == "review":
            parts.append(prompt)
            item = (_issue("parse", "Style", "low") if len(parts) == 1 else
                    _issue("parse", "Parser drops records", "critical", "regression"))
            return {"approved": True, "findings": [item], "memory_notes": [], "memory_workflows": []}, {"role": role}
        return invoke(agent, role, prompt, schema, cwd, **kwargs)

    monkeypatch.setattr(agents, "invoke", reviewer)
    blocked = call("run", "fix", "--yes", code=1)
    assert blocked["review"]["parts"] == len(parts) > 2
    assert blocked["review_rounds"] == blocked["tries"] == 1
    assert blocked["feedback"] == ["Parser drops records"] and len(blocked["findings"]) == 1
    assert not blocked["review"]["approved"] and "reviewed_commit" not in blocked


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


@pytest.mark.parametrize("first", [b"one\n", b"one\ntw"])
def test_live_communicate_forwards_cumulative_output_once(first, capsys):
    output = ("one\ntwo\nthree\n", "")
    chunks = iter([(first, ""), (b"one\ntwo\n", "[stdout] one\n"), (None, "[stdout] two\n")])

    class Process:
        def communicate(self, prompt, timeout):
            assert timeout == 0.25
            chunk, expected = next(chunks)
            assert capsys.readouterr().err == expected
            if chunk is None:
                return output
            raise subprocess.TimeoutExpired(["check"], timeout, output=chunk)

    with progress.reporting(live=True, interactive=False):
        assert progress.communicate(Process(), None, 10, "check") == output
    assert capsys.readouterr().err == "[stdout] three\n"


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
