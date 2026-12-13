from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from pathlib import Path

from langgraph.checkpoint.sqlite import SqliteSaver

from . import agents, usage, workflow
from .runtime import PatchloopError, check_index_flags, git

RUN_ID = re.compile(r"[0-9a-f]{32}")


def snapshot(state, directory: Path) -> dict:
    values = state.values
    result = {key: values[key] for key in (
        "run_id", "repo", "base", "branch", "plan", "summary", "results", "feedback",
        "review", "patch", "reviewed_commit", "publication", "cleanup", "applied", "stop_reason", "findings",
    ) if key in values}
    if "agent" in values:
        result["agent"] = values["agent"]["name"]
    settings = values.get("settings", {})
    calls = result["calls"] = usage.recorded_calls(values)
    result["tries"], result["review_rounds"] = workflow.counters(values, calls)
    result["usage"] = usage.summarize(calls, settings)
    result["out_of_scope"] = [row for row in values.get("findings", []) if row["scope"] == "out_of_scope"]
    if "role_agents" in values:
        result["roles"] = {
            role: {"agent": profile["name"], "model": agents.model_for(profile, role)}
            for role, profile in values["role_agents"].items()
        }
        result["settings"] = settings
    if partial := values.get("review_progress"):
        result["review_progress"] = {"completed": partial["index"], "total": len(partial["ends"]),
                                     "findings": partial["findings"]}
    worktree = values.get("worktree")
    if worktree and (Path(worktree) / ".git").exists():
        result["worktree"] = worktree
    result["updated_at"] = state.created_at
    if outcome := values.get("outcome"):
        result["status"] = outcome
        return result
    result["status"] = "interrupted" if state.interrupts else "pending"
    if state.interrupts:
        gate = state.interrupts[0]
        result["gate"] = dict(gate.value)
        if gate.value["kind"] == "approval":
            result["gate"]["approval"] = gate.id
        elif gate.value["kind"] == "retry_check":
            result["status"] = "incomplete"
    if state.next:
        result["next"] = list(state.next)
    error_path = directory / "last-error.txt"
    error = next((str(task.error) for task in state.tasks if task.error), None)
    try:
        error = error_path.read_text()
    except FileNotFoundError:
        pass
    if error:
        result.update(status="error", error=error)
    return result


def history(home: Path, *, repo: Path | None, status: str | None, limit: int | None) -> dict:
    rows = []
    for directory in (home / "runs").glob("*"):
        run_id = directory.name
        database = directory / "state.db"
        if not RUN_ID.fullmatch(run_id) or directory.is_symlink() or database.is_symlink() or not database.is_file():
            continue
        try:
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
                graph = workflow.build(SqliteSaver(connection))
                state = graph.get_state({"configurable": {"thread_id": run_id}})
            if state.values.get("run_id") != run_id:
                raise PatchloopError("Missing run checkpoint.")
            if repo and str(repo) not in (state.values.get("repo"), state.values.get("memory_repo")):
                continue
            result = snapshot(state, directory)
            row = {key: result[key] for key in (
                "run_id", "status", "updated_at", "repo", "branch", "agent", "worktree",
                "error", "next", "cleanup", "reviewed_commit", "usage", "applied", "stop_reason",
                "tries", "review_rounds",
            ) if key in result}
            title = result.get("summary") or state.values.get("plan", {}).get("summary") or state.values["prompt"]
            row["summary"] = " ".join(title.split())[:120]
        except (OSError, sqlite3.Error, PatchloopError, ValueError, KeyError, TypeError) as error:
            if repo:
                continue
            row = {"run_id": run_id, "status": "unreadable", "error": str(error)}
        if not status or status == row["status"]:
            rows.append(row)
    rows.sort(key=lambda row: (row.get("updated_at") or "", row["run_id"]), reverse=True)
    return {"status": "ok", "runs": rows[:limit]}


def cleanup(state: workflow.Run, directory: Path, *, delete_branch: bool) -> dict:
    if state.get("outcome") not in {"done", "aborted"}:
        raise PatchloopError("Only done or aborted runs can be cleaned up. Abort unfinished work first.")
    previous = state.get("cleanup")
    if previous and (not delete_branch or previous["branch_deleted"]):
        return previous
    repo = Path(state["repo"])
    path = directory / "worktree"
    branch = f"patchloop-{directory.name}"
    if (state["run_id"] != directory.name or state["branch"] != branch or Path(state["worktree"]) != path
            or path.resolve() != path or repo.resolve().is_relative_to(path)):
        raise PatchloopError("Unexpected run worktree or branch. Refusing cleanup.")
    expected = state["reviewed_commit"] if state["outcome"] == "done" else state["base"]
    ref = f"refs/heads/{branch}"
    if delete_branch and expected != state["base"]:
        patch = directory / "change.patch"
        if not patch.is_file() or patch.is_symlink() or patch.read_bytes() != state.get("reviewed_patch"):
            raise PatchloopError("Restore the reviewed patch before deleting the branch.")
    if path.exists():
        if previous or not (path / ".git").is_file() or (path / ".git").is_symlink():
            raise PatchloopError("Unexpected worktree at the run path.")
        workflow.checked_worktree(state)
        if git(path, "rev-parse", "HEAD").strip() != expected:
            raise PatchloopError("The worktree HEAD changed. Preserve the new commits before cleanup.")
        if git(path, "status", "--porcelain", "--untracked-files=all", "--ignored", "--ignore-submodules=none"):
            raise PatchloopError("Worktree has changes, untracked or ignored files. Save them before cleanup.")
        check_index_flags(path)
        git(repo, "worktree", "remove", str(path))
    if delete_branch:
        if f"branch {ref}" in git(repo, "worktree", "list", "--porcelain", "-z").split("\0"):
            raise PatchloopError("The branch is checked out in another worktree.")
        if git(repo, "for-each-ref", "--format=%(refname)", ref).strip():
            git(repo, "update-ref", "--no-deref", "-d", ref, expected)
    return {"worktree_removed": True, "branch_deleted": delete_branch}
