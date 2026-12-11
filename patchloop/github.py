from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from .runtime import PatchloopError, execute, git

_GITHUB_REMOTE = re.compile(
    r"(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)"
    r"([\w.-]+)/([\w.-]+)/?", re.ASCII | re.IGNORECASE,
)


def _slug(url: str) -> str:
    match = _GITHUB_REMOTE.fullmatch(url)
    if not match:
        raise PatchloopError("Select a GitHub.com remote using HTTPS or SSH.")
    owner, name = match.groups()
    name = name.removesuffix(".git")
    if owner in {".", ".."} or name in {"", ".", ".."}:
        raise PatchloopError("Invalid GitHub repository name.")
    return f"{owner}/{name}"


def _remote_url(repo: Path, remote: str, *, push: bool = False) -> str:
    flags = ["--push", "--all"] if push else ["--all"]
    urls = git(repo, "remote", "get-url", *flags, "--", remote).splitlines()
    if len(urls) != 1:
        raise PatchloopError("Select a remote with exactly one fetch URL and one push URL.")
    return urls[0]


def _ref(repo: Path, url: str, name: str) -> str | None:
    output = git(repo, "ls-remote", "--refs", "--", url, name)
    refs = dict(line.split("\t", 1)[::-1] for line in output.splitlines() if "\t" in line)
    return refs.get(name)


def _gh(path: Path, *args: str, body: str | None = None) -> str:
    env = {**os.environ, "GH_PROMPT_DISABLED": "1"}
    result = execute(["gh", *args], path, prompt=body, env=env, timeout=120)
    if result.returncode:
        raise PatchloopError(result.stderr.strip() or "GitHub CLI failed.")
    return result.stdout.strip()


def preview(state: dict, path: Path, remote: str, base: str) -> dict:
    head = state["reviewed_commit"]
    if head == state["base"]:
        raise PatchloopError("This run has no patch to publish.")
    if git(path, "rev-parse", "HEAD").strip() != head:
        raise PatchloopError("The worktree no longer points at the reviewed commit.")
    if not remote or remote.startswith("-"):
        raise PatchloopError("Invalid Git remote name.")
    base_ref = f"refs/heads/{base}"
    git(path, "check-ref-format", base_ref)
    if base == state["branch"]:
        raise PatchloopError("The target branch must differ from the patch branch.")
    fetch_url, push_url = _remote_url(path, remote), _remote_url(path, remote, push=True)
    slug = _slug(fetch_url)
    if _slug(push_url).casefold() != slug.casefold():
        raise PatchloopError("The selected remote fetches and pushes to different GitHub repositories.")
    tip = _ref(path, fetch_url, base_ref)
    if not tip:
        raise PatchloopError(f"The remote base branch does not exist: {base}")
    if tip != state["base"]:
        git(path, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", "--", fetch_url, base_ref)
        if git(path, "merge-base", tip, head).strip() != state["base"]:
            raise PatchloopError("The PR diff differs from the reviewed patch. Run Patchloop from an updated base.")
    summary = (state.get("summary") or state["plan"]["summary"]).strip()
    title = (" ".join(summary.split()) or "Patchloop change")[:120]
    checks = "\n".join(f"- {entry['status']}" for entry in state.get("results", [])) or "- SKIPPED"
    draft = {
        "repository": slug, "remote": remote, "base": base, "base_commit": tip,
        "branch": state["branch"], "commit": head, "title": title,
        "body": f"## Summary\n\n{summary}\n\n## Checks\n\n{checks}\n",
    }
    encoded = json.dumps(draft, sort_keys=True).encode()
    return {**draft, "approval": hashlib.sha256(encoded).hexdigest()[:24]}


def publish(path: Path, draft: dict) -> str:
    slug, branch, base = draft["repository"], draft["branch"], draft["base"]
    url = _remote_url(path, draft["remote"], push=True)
    if _slug(url).casefold() != slug.casefold():
        raise PatchloopError("The remote changed after the preview.")
    if git(path, "rev-parse", "HEAD").strip() != draft["commit"]:
        raise PatchloopError("The worktree HEAD changed after the preview.")
    if _ref(path, url, f"refs/heads/{base}") != draft["base_commit"]:
        raise PatchloopError("The base branch moved after the preview.")
    found = _gh(
        path, "pr", "list", "--repo", f"github.com/{slug}", "--head", branch, "--base", base,
        "--state", "open", "--json", "url,headRefOid,isCrossRepository",
    )
    try:
        existing = [pr for pr in json.loads(found) if not pr["isCrossRepository"]]
    except (ValueError, KeyError, TypeError) as error:
        raise PatchloopError("GitHub returned an invalid PR list.") from error
    if existing:
        if len(existing) != 1 or existing[0]["headRefOid"] != draft["commit"]:
            raise PatchloopError("An open PR uses this branch with a different commit.")
        return existing[0]["url"]
    ref = f"refs/heads/{branch}"
    remote_head = _ref(path, url, ref)
    if remote_head not in {None, draft["commit"]}:
        raise PatchloopError("The remote patch branch points at a different commit.")
    if remote_head is None:
        git(path, "push", "--no-follow-tags", "--recurse-submodules=no", "--", url, f"{draft['commit']}:{ref}")
    if _ref(path, url, ref) != draft["commit"] or _ref(path, url, f"refs/heads/{base}") != draft["base_commit"]:
        raise PatchloopError("A remote branch changed before PR creation. Generate a new preview.")
    return _gh(
        path, "pr", "create", "--repo", f"github.com/{slug}", "--draft", "--head", branch, "--base", base,
        "--title", draft["title"], "--body-file", "-", body=draft["body"],
    )
