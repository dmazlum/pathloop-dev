from __future__ import annotations

import json
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from . import agents, integrity, memory, progress, usage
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


def _invoke(state: Run, role: str, prompt: str, schema: dict, path: Path, *, light: bool = False):
    usage.check_budget(state)
    agent = state.get("role_agents", {}).get(role, state["agent"])
    model = agents.model_for(agent, role, light=light) or "default"
    progress.step(f"{role} · {agent['name']} · {model}")
    timeout = state.get("settings", {}).get("agent_timeout", 900)
    return agents.invoke({**agent, "timeout": timeout}, role, prompt, schema, path, light=light)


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
    result, call = _invoke(state, "plan", prompt, agents.PLAN_SCHEMA, path)
    if git(_assert_base(state), "status", "--porcelain"):
        raise PatchloopError("The planning agent modified the worktree.")
    return {"plan": result, "calls": [*state.get("calls", []), call]}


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


def develop(state: Run) -> dict:
    prompt = (
        f"Implement the approved change. Work only in the current worktree. "
        "Do not commit, change branches, push, or publish. Leave changes in the worktree. "
        "Follow relevant repo conventions.\n"
        f"Task:\n{state['prompt']}\n"
        f"Plan: {json.dumps(state['plan'], ensure_ascii=False)}\n"
        f"User guidance for this repair: {state.get('repair_feedback', '')}\n"
        f"Previous check or review feedback: {json.dumps(state.get('feedback', []), ensure_ascii=False)}"
        f"{memory.context(state.get('memory_entries', []))}"
    )
    agent = state.get("role_agents", {}).get("develop", state["agent"])
    progress.step(f"Development attempt {state.get('tries', 0) + 1} of {state.get('settings', {}).get('max_attempts', 3)}")
    light = agent["light_model"] == "luna" and not any(call["role"] == "develop" for call in state["calls"])
    result, call = _invoke(state, "develop", prompt, agents.DEVELOP_SCHEMA, _assert_base(state), light=light)
    return {"summary": result["summary"], "tries": state.get("tries", 0) + 1,
            "calls": [*state["calls"], call]}


def _stage(path: Path) -> str:
    git(path, "add", "-A")
    return git(path, "write-tree").strip()


def _rework(state: Run, feedback: list[str], **updates) -> Command:
    if state["tries"] >= state.get("settings", {}).get("max_attempts", 3) or feedback == state.get("feedback"):
        return Command(update={**updates, "feedback": feedback, "outcome": "blocked"}, goto=END)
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


def review(state: Run) -> Command:
    path = _assert_base(state)
    if _stage(path) != state["reviewed_tree"]:
        raise PatchloopError("The worktree changed after checks. Restore the checked tree before retrying.")
    pending = state.get("review_progress", {})
    if pending:
        patch = state["reviewed_patch"]
        ends = pending["ends"]
    else:
        patch = _verified_patch(path, state["base"], state["reviewed_tree"])
        ends = _boundaries(patch, state.get("settings", {}).get("review_chunk_bytes", 120_000))
    index = pending.get("index", 0)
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
    prompt = (
        "Independently review this diff against the approved plan. Report actionable defects. "
        "Do not edit or execute project commands. Approve an empty diff only if the criteria are already met.\n"
        "If approved, suggest durable repository facts in memory_notes and verified recurring procedures "
        "in memory_workflows. Return at most three suggestions total, each a standalone English sentence "
        "of at most 180 characters. Use evidence from this repository or the successful checks. "
        "Skip generic advice, duplicates, secrets, personal data, raw logs, and details specific to this run. "
        "Use empty arrays when there is nothing worth recording. Use earlier feedback only to identify "
        "durable lessons from corrected problems.\n"
        f"Plan: {json.dumps(state['plan'], ensure_ascii=False)}\n"
        f"Checks: {json.dumps(state['results'], ensure_ascii=False)}\n"
        f"Earlier feedback: {json.dumps([text[:500] for text in state.get('feedback', [])[:3]], ensure_ascii=False)}\n"
        f"{memory.context(state.get('memory_entries', []))}"
        f"{context}Diff:\n{diff}"
    )
    result, call = _invoke(state, "review", prompt, agents.REVIEW_SCHEMA, path)
    notes, procedures = result.pop("memory_notes"), result.pop("memory_workflows")
    notes = [*pending.get("notes", []), *notes][:3]
    procedures = [*pending.get("procedures", []), *procedures][:3]
    findings = [*pending.get("findings", []), *result["findings"]]
    approved = pending.get("approved", True) and result["approved"]
    updates = {"calls": [*state["calls"], call]}
    if index + 1 < len(ends):
        if not pending:
            updates["reviewed_patch"] = patch
        updates["review_progress"] = {
            "index": index + 1, "ends": ends, "notes": notes, "procedures": procedures,
            "approved": approved, "findings": findings,
        }
        return Command(update=updates, goto="review")
    updates.update(review_progress={}, review={"approved": approved, "findings": findings, "parts": len(ends)})
    if not approved:
        return _rework(state, findings or ["Reviewer rejected the patch."], **updates)
    return Command(update={
        **updates, "reviewed_patch": patch, "memory_candidates": memory.suggestions(notes, procedures),
    }, goto="deliver")


def deliver(state: Run) -> dict:
    progress.step("Verifying and committing the reviewed worktree")
    path = checked_worktree(state)
    tree = state["reviewed_tree"]
    if _stage(path) != tree:
        raise PatchloopError("The worktree changed after review. Restore the reviewed tree before retrying.")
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
    """Start a fresh repair cycle without replacing the plan, worktree or call log."""
    _assert_base(state)
    return {
        "outcome": None, "tries": 0, "repair_feedback": guidance,
        "feedback": state.get("feedback", []) if guidance else [],
        "results": [], "review": {},
    }


def _entry(state: Run) -> str:
    # Only a blocked run can receive new input after a plan has been approved.
    if "repair_feedback" in state:
        return "develop" if state["repair_feedback"] else "check"
    return "setup"


def build(checkpointer):
    graph = StateGraph(Run)
    graph.add_node("setup", setup)
    graph.add_node("plan", plan)
    graph.add_node("approve", approve, destinations=("plan", "develop", END))
    graph.add_node("develop", develop)
    graph.add_node("check", check, destinations=("develop", "review", "retry_check", END))
    graph.add_node("retry_check", retry_check, destinations=("check",))
    graph.add_node("review", review, destinations=("develop", "deliver", "review", END))
    graph.add_node("deliver", deliver)
    graph.add_node("remember", remember)
    graph.add_conditional_edges(START, _entry, ["setup", "develop", "check"])
    graph.add_edge("setup", "plan")
    graph.add_edge("plan", "approve")
    graph.add_edge("develop", "check")
    graph.add_edge("deliver", "remember")
    graph.add_edge("remember", END)
    return graph.compile(checkpointer=checkpointer)
