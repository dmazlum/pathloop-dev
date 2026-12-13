from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from . import agents, findings, integrity, memory, progress, usage
from .runtime import PatchloopError, execute, git


class Run(TypedDict, total=False):
    run_id: str
    prompt: str
    repo: str
    source_branch: str
    worktree: str
    branch: str
    base: str
    agent: dict
    role_agents: dict
    settings: dict
    memory_repo: str
    memory_entries: list[memory.Entry]
    memory_candidates: list[memory.Entry]
    checks: list[list[str]]
    yes: bool
    answers: list[str]
    plan_feedback: list[str]
    plan: dict
    tries: int
    feedback: list[str]
    summary: str
    results: list[dict]
    review: dict
    review_rounds: int
    last_review_tree: str
    findings: list[dict]
    stop_reason: str | None
    review_progress: dict
    reviewed_tree: str
    reviewed_patch: bytes
    retry_tree: str | None
    reviewed_commit: str
    patch: str
    publication: dict
    calls: list[dict]
    outcome: str | None
    repair_feedback: str
    cleanup: dict
    applied: dict


def counters(state: Run, calls: list[dict]) -> tuple[int, int]:
    attempts = max(state.get("tries", 0), sum(call["role"] == "develop" for call in calls))
    # Older checkpoints did not label parts. Consecutive reviewer calls are
    # one round unless explicit round metadata is available.
    rounds = state.get("review_rounds", 0)
    if "review_rounds" not in state:
        rounds = sum(call["role"] == "review" and not call.get("round") and
                     (not i or calls[i - 1]["role"] != "review") for i, call in enumerate(calls))
    for call in calls:
        if call["role"] == "review":
            rounds = max(rounds, call.get("round", 0))
    return attempts, rounds


def _limit(state: Run, *, developing: bool) -> str | None:
    attempts, rounds = counters(state, usage.recorded_calls(state))
    settings = state.get("settings", {})
    if rounds >= settings.get("max_review_rounds", 3):
        return "Review round limit reached."
    if developing and attempts >= settings.get("max_attempts", 3):
        return "Development attempt limit reached."
    return None


def _blocked(reason: str, **updates) -> Command:
    return Command(update={**updates, "stop_reason": reason, "outcome": "blocked"}, goto=END)


def _invoke(state: Run, role: str, prompt: str, schema: dict, path: Path, *,
            number: int, part: int | None = None, light: bool = False):
    agent = state.get("role_agents", {}).get(role, state["agent"])
    model = agents.model_for(agent, role, light=light) or "default"
    progress.step(f"{role} · {agent['name']} · {model}")
    timeout = state.get("settings", {}).get("agent_timeout", 900)
    metadata = {"role": role, "round": number, "model": model, "agent": agent["name"]}
    if part is not None:
        metadata["part"] = part
    calls = usage.reserve(state, metadata)
    result, call = agents.invoke({**agent, "timeout": timeout}, role, prompt, schema, path, light=light)
    return result, [*calls, {**metadata, **call}]


def checked_worktree(state: Run) -> Path:
    path = Path(state["worktree"])
    branch = git(path, "symbolic-ref", "--quiet", "HEAD").strip()
    source = git(Path(state["repo"]), "rev-parse", "--path-format=absolute", "--git-common-dir")
    destination = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if branch != f"refs/heads/{state['branch']}" or source != destination:
        raise PatchloopError("The worktree repository or branch changed.")
    return path


def _assert_base(state: Run) -> Path:
    path = checked_worktree(state)
    if git(path, "rev-parse", "HEAD").strip() != state["base"]:
        raise PatchloopError("The worktree HEAD changed before delivery.")
    return path


def setup(state: Run) -> dict:
    progress.step(f"Preparing worktree for {state['run_id']}")
    path = Path(state["worktree"])
    # An interrupted worktree add can leave a partial checkout behind.
    if (path.exists() or path.is_symlink()) and not (path / ".git").exists():
        if path.name != "worktree" or path.parent.resolve() != path.parent.absolute():
            raise PatchloopError("Unexpected run worktree path. Refusing cleanup.")
        if path.is_symlink() or not path.is_dir():
            path.unlink()
        else:
            shutil.rmtree(path)
    if not path.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        git(Path(state["repo"]), "worktree", "add", "-b", state["branch"], str(path), state["base"])
    _assert_base(state)
    return {}


def plan(state: Run) -> dict:
    path = _assert_base(state)
    if git(path, "status", "--porcelain"):
        raise PatchloopError("Planning requires a clean worktree.")
    prompt = (
        "Plan the user's change in this Git worktree. Read project instructions and relevant code. "
        "Do not edit, install dependencies, or run project commands. List testable acceptance criteria. "
        "Ask questions only if a product decision prevents safe implementation.\n"
        f"Task:\n{state['prompt']}\n"
        f"User answers: {json.dumps(state.get('answers', []), ensure_ascii=False)}\n"
        f"Prior plan: {json.dumps(state.get('plan'), ensure_ascii=False)}\n"
        f"Plan revision requests: {json.dumps(state.get('plan_feedback', []), ensure_ascii=False)}\n"
        f"Configured checks: {json.dumps(state['checks'])}"
        f"{memory.context(state.get('memory_entries', []))}"
    )
    number = 1 + sum(call["role"] == "plan" for call in usage.recorded_calls(state))
    result, calls = _invoke(state, "plan", prompt, agents.PLAN_SCHEMA, path, number=number)
    if git(_assert_base(state), "status", "--porcelain"):
        raise PatchloopError("The planning agent modified the worktree.")
    return {"plan": result, "calls": calls}


def approve(state: Run) -> Command:
    current = state["plan"]
    if current["questions"]:
        response = interrupt({"kind": "questions", "questions": current["questions"]})
        if response.get("abort"):
            return Command(update={"outcome": "aborted"}, goto=END)
        return Command(update={"answers": [*state.get("answers", []), response["answer"]]}, goto="plan")
    if not state["yes"]:
        response = interrupt({"kind": "approval", "plan": current, "checks": state["checks"]})
        if response.get("abort"):
            return Command(update={"outcome": "aborted"}, goto=END)
        if feedback := response.get("feedback"):
            return Command(update={"plan_feedback": [*state.get("plan_feedback", []), feedback]}, goto="plan")
    return Command(goto="develop")


def develop(state: Run) -> Command:
    if reason := _limit(state, developing=True):
        return _blocked(reason)
    attempts, _ = counters(state, usage.recorded_calls(state))
    blockers = findings.blockers(state.get("findings", []))
    feedback = [f"[{key}] {message[:500]}" for key, message in blockers.items()]
    feedback += [text[-1000:] for text in state.get("feedback", [])[:8] if text not in blockers.values()]
    prompt = (
        f"Implement the approved change. Work only in the current worktree. "
        "Do not commit, change branches, push, or publish. Leave changes in the worktree. "
        "Follow relevant repo conventions.\n"
        f"Task:\n{state['prompt']}\n"
        f"Plan: {json.dumps(state['plan'], ensure_ascii=False)}\n"
        f"User guidance for this repair: {state.get('repair_feedback', '')}\n"
        f"Previous check or review feedback: {json.dumps(feedback, ensure_ascii=False)}"
        f"{memory.context(state.get('memory_entries', []))}"
    )
    agent = state.get("role_agents", {}).get("develop", state["agent"])
    progress.step(f"Development attempt {attempts + 1} of {state.get('settings', {}).get('max_attempts', 3)}")
    light = agent["light_model"] == "luna" and not attempts
    result, calls = _invoke(state, "develop", prompt, agents.DEVELOP_SCHEMA, _assert_base(state),
                            number=attempts + 1, light=light)
    return Command(update={"summary": result["summary"], "tries": attempts + 1, "calls": calls}, goto="check")


def _stage(path: Path) -> str:
    git(path, "add", "-A")
    return git(path, "write-tree").strip()


def _rework(state: Run, feedback: list[str], **updates) -> Command:
    if reason := _limit({**state, **updates}, developing=True):
        return _blocked(reason, feedback=feedback, **updates)
    if "review" not in updates and feedback == state.get("feedback"):
        return _blocked("Checks repeated the same failure.", feedback=feedback, **updates)
    return Command(update={**updates, "feedback": feedback}, goto="develop")


@contextmanager
def _check_worktree(path: Path, base: str, tree: str):
    # Use the staged snapshot, without ignored files or leftovers from earlier attempts.
    with tempfile.TemporaryDirectory(prefix="patchloop-check-") as directory:
        checkout = Path(directory).resolve() / "worktree"
        git(path, "worktree", "add", "--detach", "--no-checkout", str(checkout), base)
        try:
            git(checkout, "read-tree", "--reset", "-u", tree)
            yield checkout
        finally:
            git(path, "worktree", "remove", "--force", str(checkout))


def retry_check(state: Run) -> Command:
    interrupt({"kind": "retry_check"})
    if _stage(_assert_base(state)) != state["retry_tree"]:
        raise PatchloopError("The worktree changed. Restore the candidate before retrying checks.")
    return Command(update={"retry_tree": None}, goto="check")


def check(state: Run) -> Command:
    progress.step("Checking staged files and test integrity")
    path = _assert_base(state)
    tree = _stage(path)
    if issues := integrity.findings(path, state["base"], tree):
        return _rework(state, issues, results=[
            {"name": "test-integrity", "status": "FAIL", "detail": "\n".join(issues)},
        ])
    if not state["checks"]:
        results = [{"status": "SKIPPED", "detail": "No checks configured."}]
        return Command(update={"results": results, "reviewed_tree": tree}, goto="review")
    with _check_worktree(path, state["base"], tree) as checkout:
        return _run_checks(state, checkout, tree)


def _run_checks(state: Run, path: Path, tree: str) -> Command:
    results = []
    failures = []
    for argv in state["checks"]:
        progress.step(f"Check {argv!r}")
        try:
            result = execute(argv, path, timeout=state.get("settings", {}).get("check_timeout", 900), stream="check")
        except (OSError, subprocess.TimeoutExpired) as error:
            results.append({"command": argv, "status": "INCOMPLETE", "detail": str(error)})
            return Command(update={"results": results, "retry_tree": tree}, goto="retry_check")
        status = "PASS" if result.returncode == 0 else "FAIL"
        progress.step(status)
        detail = (result.stdout + result.stderr).strip()[-3000:]
        results.append({"command": argv, "status": status, "detail": detail})
        if status == "FAIL":
            failures.append(f"{argv!r} failed with exit {result.returncode}:\n{detail}")
    if _stage(path) != tree:
        failures.append("A check changed files in the candidate patch. Fix the check or its generated files.")
    if failures:
        return _rework(state, failures, results=results)
    return Command(update={"results": results, "reviewed_tree": tree}, goto="review")


def _verified_patch(path: Path, base: str, tree: str) -> bytes:
    # Verify the exact bytes in an independent index before asking for review.
    with tempfile.TemporaryDirectory(prefix="patchloop-diff-") as directory:
        patch = Path(directory) / "change.patch"
        index = Path(directory) / "index"
        git(path, "diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-color",
            "--ignore-submodules=none", "--submodule=short", "--src-prefix=a/", "--dst-prefix=b/",
            f"--output={patch}", base, tree, "--")
        size = patch.stat().st_size
        git(path, "read-tree", base, index=index)
        if size:
            git(path, "apply", "--cached", "--whitespace=nowarn", str(patch), index=index)
        if git(path, "write-tree", index=index).strip() != tree:
            raise PatchloopError("The generated patch does not reproduce the checked tree.")
        return patch.read_bytes()


def _boundaries(patch: bytes, limit: int) -> list[int]:
    """Keep whole files together where possible, then prefer hunks and complete lines."""
    ends = []
    start = 0
    while len(patch) - start > limit:
        end = start + limit
        for marker in (b"\ndiff --git ", b"\n@@ ", b"\n"):
            split = patch.rfind(marker, start, end + 1)
            if split >= start:
                end = split + 1
                break
        else:
            while end > start and patch[end] & 0xc0 == 0x80:
                end -= 1
            if end == start:
                end += limit
        ends.append(end)
        start = end
    return [*ends, len(patch)]


def _review_prompt(state: Run, patch: bytes, ends: list[int], index: int) -> str:
    previous = state.get("last_review_tree")
    start = ends[index - 1] if index else 0
    diff = patch[start:ends[index]].decode("utf-8", errors="backslashreplace")
    context = ""
    if len(ends) > 1:
        progress.step(f"Review part {index + 1}/{len(ends)}")
        context = (f"Part {index + 1} of {len(ends)}, bytes {start} to {ends[index]} of {len(patch)}. "
                   "Review this portion, including interactions with other files in the worktree. "
                   "The patch may continue across parts.\n")
        if start and not diff.startswith("diff --git "):
            header = patch.rfind(b"\ndiff --git ", 0, start)
            context += "Continuing " + patch[header + 1:header + 1025].split(b"\n", 1)[0].decode(errors="replace") + "\n"
    focus = (
        "Review the full candidate against the approved plan. Approve an empty diff only if criteria are met."
        if not previous else
        "This diff contains only changes since the last completed review. Verify prior blockers in the "
        "current worktree and inspect all changes for regressions, including new critical defects. "
        "Report every unresolved blocker again using its original ID. Omit resolved issues. "
        "Put unrelated suggestions in out_of_scope. Avoid widening the task."
    )
    checks = [{"command": " ".join(row.get("command", []))[:160], "status": row["status"]}
              for row in state["results"]]
    return (
        f"{focus}\nDo not edit or execute project commands. Use stable IDs based on file, symbol and root "
        "cause, independent of wording and line numbers. Include location and evidence in the message. "
        "Only concrete high or critical defects and regressions block. Approve if only medium or low "
        "suggestions remain. Reject an incomplete review.\n"
        "If approved, suggest up to three durable repository facts in memory_notes or verified procedures "
        "in memory_workflows as English sentences under 180 characters. Exclude secrets, logs and run "
        "details. Otherwise use empty arrays.\n"
        f"Plan: {json.dumps(state['plan'], ensure_ascii=False)}\n"
        f"Checks: {json.dumps(checks, ensure_ascii=False)}\n"
        f"Prior issues: {json.dumps(findings.context(state.get('findings', [])), ensure_ascii=False)}\n"
        f"{memory.context(state.get('memory_entries', [])) if not previous else ''}"
        f"{context}Diff:\n{diff}"
    )


def review(state: Run) -> Command:
    path = _assert_base(state)
    if _stage(path) != state["reviewed_tree"]:
        raise PatchloopError("The worktree changed after checks. Restore the checked tree before retrying.")
    pending = state.get("review_progress", {})
    # Only completed part checkpoints advance this cursor. Retrying a failed
    # dispatch stays on the same checked tree, round and part.
    _, rounds = counters(state, state.get("calls", []))
    number = rounds if pending else rounds + 1
    if number > state.get("settings", {}).get("max_review_rounds", 3):
        return _blocked("Review round limit reached.")
    previous = state.get("last_review_tree")
    if pending:
        patch = pending["diff"] if "diff" in pending else state["reviewed_patch"]
        ends = pending["ends"]
    else:
        if previous == state["reviewed_tree"]:
            return _blocked("No change since the rejected review.", feedback=state["review"]["findings"])
        patch = _verified_patch(path, previous or state["base"], state["reviewed_tree"])
        ends = _boundaries(patch, state.get("settings", {}).get("review_chunk_bytes", 120_000))
    progress.step(f"Review round {number}")
    index = pending.get("index", 0)
    prompt = _review_prompt(state, patch, ends, index)
    result, calls = _invoke(state, "review", prompt, agents.REVIEW_SCHEMA, path,
                            number=number, part=index + 1)
    notes, procedures = result.pop("memory_notes"), result.pop("memory_workflows")
    notes = [*pending.get("notes", []), *notes][:3]
    procedures = [*pending.get("procedures", []), *procedures][:3]
    items = [*pending.get("findings", []), *result["findings"]]
    approved = pending.get("approved", True) and result["approved"]
    # A veto with no blocking defect cannot be repaired automatically. In
    # particular, don't use that part as the baseline for a future delta.
    complete = pending.get("complete", True) and (result["approved"] or any(
        isinstance(item, str) or item["severity"] in findings.BLOCKING for item in result["findings"]
    ))
    updates = {"calls": calls, "review_rounds": number}
    if index + 1 < len(ends):
        updates["review_progress"] = {
            "index": index + 1, "ends": ends, "diff": patch, "notes": notes, "procedures": procedures,
            "approved": approved, "complete": complete, "findings": items,
        }
        return Command(update=updates, goto="review")
    prior = state.get("findings", [])
    rows = findings.reconcile(prior, items, number, complete=complete)
    open_issues = findings.blockers(rows)
    feedback = list(open_issues.values())
    updates.update(review_progress={}, findings=rows,
                   review={"approved": approved and not open_issues, "findings": feedback,
                           "round": number, "parts": len(ends)})
    if not complete or (not approved and not open_issues):
        return _blocked("Reviewer withheld approval without actionable blockers.", feedback=feedback, **updates)
    updates["last_review_tree"] = state["reviewed_tree"]
    if open_issues:
        before = findings.blockers(prior)
        if before and before.keys() <= open_issues.keys():
            return _blocked("No progress on previous blockers.", feedback=feedback, **updates)
        return _rework(state, feedback, **updates)
    # Delivery always receives a verified base-to-final patch, never just the repair delta.
    full = _verified_patch(path, state["base"], state["reviewed_tree"]) if previous else patch
    return Command(update={
        **updates, "feedback": [], "reviewed_patch": full, "memory_candidates": memory.suggestions(notes, procedures),
    }, goto="deliver")


def deliver(state: Run) -> dict:
    progress.step("Verifying and committing the reviewed worktree")
    path = checked_worktree(state)
    tree = state["reviewed_tree"]
    if _stage(path) != tree:
        raise PatchloopError("The worktree changed after review. Restore the reviewed tree before retrying.")
    if not state.get("review", {}).get("approved") or state.get("review_progress"):
        raise PatchloopError("Delivery requires a complete approved review.")
    if "reviewed_patch" not in state:
        raise PatchloopError("This older run lacks a verified patch. Start a new run for review.")
    base = state["base"]
    head = git(path, "rev-parse", "HEAD").strip()
    if head != base:
        revision = git(path, "show", "-s", "--format=%T %P%n%B", head).strip()
        expected = f"{tree} {base}\nPatchloop run {state['run_id']}"
        if revision != expected:
            raise PatchloopError("The worktree HEAD changed after review.")
    elif git(path, "rev-parse", f"{base}^{{tree}}").strip() != tree:
        head = git(path, "commit-tree", tree, "-p", base, "-m", f"Patchloop run {state['run_id']}").strip()
        git(path, "update-ref", f"refs/heads/{state['branch']}", head, base)
    patch = path.parent / "change.patch"
    patch.write_bytes(state["reviewed_patch"])
    return {"patch": str(patch), "reviewed_commit": head}


def remember(state: Run) -> dict:
    memory.learn(Path(state.get("memory_repo", state["repo"])), state.get("memory_candidates", []))
    return {"outcome": "done"}


def recover(state: Run, guidance: str) -> Run:
    """Recheck manual fixes or use guidance within the original run limits."""
    _assert_base(state)
    if reason := _limit(state, developing=bool(guidance)):
        return {"stop_reason": reason}
    return {
        "outcome": None, "stop_reason": None, "repair_feedback": guidance,
        "feedback": state.get("feedback", []) if guidance else [],
        "results": [],
    }


def _entry(state: Run) -> str:
    # Only a blocked run can receive new input after a plan has been approved.
    if state.get("outcome") == "blocked":
        return END
    if "repair_feedback" in state:
        return "develop" if state["repair_feedback"] else "check"
    return "setup"


def build(checkpointer):
    graph = StateGraph(Run)
    graph.add_node("setup", setup)
    graph.add_node("plan", plan)
    graph.add_node("approve", approve, destinations=("plan", "develop", END))
    graph.add_node("develop", develop, destinations=("check", END))
    graph.add_node("check", check, destinations=("develop", "review", "retry_check", END))
    graph.add_node("retry_check", retry_check, destinations=("check",))
    graph.add_node("review", review, destinations=("develop", "deliver", "review", END))
    graph.add_node("deliver", deliver)
    graph.add_node("remember", remember)
    graph.add_conditional_edges(START, _entry, ["setup", "develop", "check", END])
    graph.add_edge("setup", "plan")
    graph.add_edge("plan", "approve")
    graph.add_edge("deliver", "remember")
    graph.add_edge("remember", END)
    return graph.compile(checkpointer=checkpointer)
