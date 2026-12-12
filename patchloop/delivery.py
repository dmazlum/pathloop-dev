"""Fast-forward the original checkout to the exact reviewed commit."""
from __future__ import annotations

from pathlib import Path

from .runtime import PatchloopError, check_index_flags, git


def apply(state: dict, *, dry_run: bool) -> dict:
    if state.get("outcome") != "done" or not state.get("review", {}).get("approved"):
        raise PatchloopError("Only a completed, approved run can be applied.")
    repo = Path(state["repo"])
    base, commit = state["base"], state["reviewed_commit"]
    if git(repo, "rev-parse", "--show-toplevel").strip() != str(repo):
        raise PatchloopError("The original checkout moved.")
    branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    if branch == "HEAD" or state.get("source_branch", branch) != branch:
        raise PatchloopError("Switch back to the original local branch before applying.")
    head = git(repo, "rev-parse", "HEAD").strip()
    if head not in {base, commit}:
        raise PatchloopError("The source HEAD moved. Start a new run from the updated branch.")
    if commit != base:
        identity = git(repo, "show", "-s", "--format=%T %P", commit).strip()
        if identity != f"{state['reviewed_tree']} {base}":
            raise PatchloopError("The commit does not match the reviewed tree and base.")
    result = {"repo": str(repo), "branch": branch, "base": base, "commit": commit,
              "already_applied": head == commit}
    if head != commit:
        if git(repo, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"):
            raise PatchloopError("The source checkout has local changes. Save them before applying.")
        check_index_flags(repo)
        # read-tree permits some ignored-file overwrites even in a dry run.
        additions = git(repo, "diff", "--name-only", "--no-renames", "--diff-filter=A", "-z", base, commit, "--")
        for name in additions.split("\0"):
            if not name:
                continue
            target = repo / name
            if target.exists() or target.is_symlink():
                raise PatchloopError(f"Local path would be overwritten: {name!r}.")
            for parent in target.parents:
                if parent == repo:
                    break
                if parent.is_symlink() or parent.exists() and not parent.is_dir():
                    raise PatchloopError(f"Local path obstructs the patch: {parent}.")
        if not dry_run:
            git(repo, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", commit)
            if git(repo, "rev-parse", "HEAD").strip() != commit:
                raise PatchloopError("The source HEAD no longer matches the reviewed commit.")
    return result
