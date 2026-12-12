from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from . import agents, integrity, memory
from .runtime import PatchloopError, execute, git


class Run(TypedDict, total=False):
    run_id: str
    prompt: str
    repo: str
    worktree: str
    branch: str
    base: str
    agent: dict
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
    reviewed_tree: str
    reviewed_commit: str
    patch: str
    publication: dict
    calls: list[dict]
    outcome: str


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
    result, call = agents.invoke(state["agent"], "plan", prompt, agents.PLAN_SCHEMA, path)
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
        f"Previous check or review feedback: {json.dumps(state.get('feedback', []), ensure_ascii=False)}"
        f"{memory.context(state.get('memory_entries', []))}"
    )
    agent = state["agent"]
    light = agent["light_model"] == "luna" and not state.get("tries")
    result, call = agents.invoke(agent, "develop", prompt, agents.DEVELOP_SCHEMA, _assert_base(state), light=light)
    return {"summary": result["summary"], "tries": state.get("tries", 0) + 1,
            "calls": [*state["calls"], call]}


def _stage(path: Path) -> str:
    git(path, "add", "-A")
    return git(path, "write-tree").strip()


def _rework(state: Run, feedback: list[str], **updates) -> Command:
    if state["tries"] >= 3 or feedback == state.get("feedback"):
        return Command(update={**updates, "feedback": feedback, "outcome": "blocked"}, goto=END)
    return Command(update={**updates, "feedback": feedback}, goto="develop")


def check(state: Run) -> Command:
    path = _assert_base(state)
    tree = _stage(path)
    if issues := integrity.findings(path, state["base"], tree):
        return _rework(state, issues, results=[
            {"name": "test-integrity", "status": "FAIL", "detail": "\n".join(issues)},
        ])
    results = []
    failures = []
    for argv in state["checks"]:
        try:
            result = execute(argv, path)
        except (OSError, subprocess.TimeoutExpired) as error:
            results.append({"command": argv, "status": "INCOMPLETE", "detail": str(error)})
            return Command(update={"results": results, "outcome": "blocked"}, goto=END)
        status = "PASS" if result.returncode == 0 else "FAIL"
        detail = (result.stdout + result.stderr).strip()[-3000:]
        results.append({"command": argv, "status": status, "detail": detail})
        if status == "FAIL":
            failures.append(f"{argv!r} failed with exit {result.returncode}:\n{detail}")
    if _stage(path) != tree:
        failures.append("A check changed files in the candidate patch. Fix the check or its generated files.")
    if failures:
        return _rework(state, failures, results=results)
    if not results:
        results.append({"status": "SKIPPED", "detail": "No checks configured."})
    return Command(update={"results": results, "reviewed_tree": tree}, goto="review")


def review(state: Run) -> Command:
    path = _assert_base(state)
    if _stage(path) != state["reviewed_tree"]:
        raise PatchloopError("The worktree changed after checks. Restore the checked tree before retrying.")
    diff = git(path, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--binary", state["base"], "--")
    if len(diff) > 120_000:
        raise PatchloopError("The diff exceeds the review limit. Split the task into smaller changes.")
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
        f"Diff:\n{diff}"
    )
    result, call = agents.invoke(state["agent"], "review", prompt, agents.REVIEW_SCHEMA, path)
    notes, procedures = result.pop("memory_notes"), result.pop("memory_workflows")
    updates = {"review": result, "calls": [*state["calls"], call]}
    if not result["approved"]:
        return _rework(state, result["findings"] or ["Reviewer rejected the patch."], **updates)
    return Command(update={**updates, "memory_candidates": memory.suggestions(notes, procedures)}, goto="deliver")


def deliver(state: Run) -> dict:
    path = checked_worktree(state)
    tree = state["reviewed_tree"]
    if _stage(path) != tree:
        raise PatchloopError("The worktree changed after review. Restore the reviewed tree before retrying.")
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
    git(path, "diff", "--no-ext-diff", "--no-textconv", "--binary", f"--output={patch}", base, head, "--")
    return {"patch": str(patch), "reviewed_commit": head}


def remember(state: Run) -> dict:
    memory.learn(Path(state.get("memory_repo", state["repo"])), state.get("memory_candidates", []))
    return {"outcome": "done"}


def build(checkpointer):
    graph = StateGraph(Run)
    graph.add_node("setup", setup)
    graph.add_node("plan", plan)
    graph.add_node("approve", approve, destinations=("plan", "develop", END))
    graph.add_node("develop", develop)
    graph.add_node("check", check, destinations=("develop", "review", END))
    graph.add_node("review", review, destinations=("develop", "deliver", END))
    graph.add_node("deliver", deliver)
    graph.add_node("remember", remember)
    graph.add_edge(START, "setup")
    graph.add_edge("setup", "plan")
    graph.add_edge("plan", "approve")
    graph.add_edge("develop", "check")
    graph.add_edge("deliver", "remember")
    graph.add_edge("remember", END)
    return graph.compile(checkpointer=checkpointer)
