"""Preflight the selected tools without running a project check or a model turn."""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import agents, config
from .runtime import PatchloopError, execute, git


def diagnose(home: Path, repo: Path, args) -> dict:
    reports = []

    def record(name: str, status: str, detail: str):
        reports.append({"name": name, "status": status, "detail": detail})

    def probe(argv: list[str], cwd: Path) -> bool:
        try:
            return execute(argv, cwd, timeout=10).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    try:
        version = git(repo, "--version").strip()
        base = git(repo, "rev-parse", "--verify", "HEAD^{commit}").strip()
    except PatchloopError as error:
        record("git", "FAIL", str(error))
        return {"status": "error", "diagnostics": reports}
    try:
        author = git(repo, "var", "GIT_AUTHOR_IDENT").strip().rsplit(" ", 2)[0]
        git(repo, "var", "GIT_COMMITTER_IDENT")
    except PatchloopError as error:
        record("git", "FAIL", f"Git identity is missing. {error}")
        return {"status": "error", "diagnostics": reports}
    record("git", "PASS", f"{version}, {author}, {repo} at {base}")
    try:
        settings = config.settings(repo, base, args)
        entries = agents.registry(home)
    except (PatchloopError, OSError) as error:
        record("configuration", "FAIL", str(error))
        return {"status": "error", "diagnostics": reports}
    checks = settings["checks"]
    record("checks", "PASS" if checks else "WARN",
           f"Selected checks ({settings['checks_source']}) = {len(checks)}" if checks else "No checks selected.")
    checked_node = False
    with tempfile.TemporaryDirectory(prefix="patchloop-doctor-") as temporary:
        cwd = Path(temporary)
        for role, options in settings["roles"].items():
            try:
                agent = agents.resolve(**options, entries=entries)
            except PatchloopError as error:
                record(role, "FAIL", str(error))
                continue
            model = agents.model_for(agent, role, light=role == "develop")
            record(role, "PASS", f"{agent['name']} / {model or 'default'}")
            name = agent["name"]
            if any(row["name"] == f"{name} login" for row in reports):
                continue
            if name not in agents.BUILTINS:
                record(f"{name} login", "WARN", "Custom command authentication cannot be checked.")
                continue
            command = ["login", "status"] if name == "codex" else ["auth", "status"]
            ok = probe([*agent["command"], *command], cwd)
            record(f"{name} login", "PASS" if ok else "FAIL", "Signed in." if ok else "Check CLI login and version.")
        for argv in checks:
            tool = argv[0]
            if "/" in tool and not Path(tool).is_absolute():
                exists = bool(git(repo, "ls-tree", base, "--", tool).startswith("100755 "))
            else:
                exists = bool(shutil.which(tool))
            if not exists:
                record(tool, "FAIL", "Missing check executable.")
                continue
            record(tool, "PASS", "Check executable found.")
            if tool in {"python", "python3", sys.executable} and len(argv) > 2 and argv[1] == "-m" and argv[2].isidentifier():
                script = "import importlib.util,sys; sys.exit(importlib.util.find_spec(sys.argv[1]) is None)"
                ok = probe([tool, "-I", "-c", script, argv[2]], cwd)
                record(argv[2], "PASS" if ok else "FAIL", "Module available." if ok else "Missing Python module.")
            if not checked_node and tool in {"npm", "pnpm", "yarn", "bun"} and argv[1:2] == ["run"]:
                checked_node = True
                try:
                    package = config._document(repo, base, "package.json")
                except PatchloopError:
                    # Explicit checks can target a package outside the repository root.
                    package = None
                if package is None or any(package.get(key) for key in (
                    "dependencies", "devDependencies", "peerDependencies", "optionalDependencies", "workspaces"
                )):
                    record("node_modules", "WARN", "Ignored dependencies are unavailable in the isolated check worktree.")
    status = "error" if any(row["status"] == "FAIL" for row in reports) else "ok"
    return {"status": status, "diagnostics": reports, "checks": checks,
            "settings": {key: value for key, value in settings.items() if key != "checks"}}
