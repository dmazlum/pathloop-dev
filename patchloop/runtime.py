from __future__ import annotations

import fcntl
import os
import signal
import subprocess
from contextlib import contextmanager
from pathlib import Path

from . import progress


class PatchloopError(RuntimeError):
    pass


def execute(
    argv: list[str], cwd: Path, *, prompt: str | None = None,
    timeout: int = 900, env: dict[str, str] | None = None, stream: str = "",
) -> subprocess.CompletedProcess[str]:
    with subprocess.Popen(
        argv, cwd=cwd, stdin=subprocess.PIPE if prompt is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
        env=env, start_new_session=True,
    ) as process:
        try:
            stdout, stderr = progress.communicate(process, prompt, timeout, stream)
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


@contextmanager
def exclusive(path: Path, *, wait: bool = False):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise PatchloopError(f"Already in use: {path.stem}") from None
        yield


def git(cwd: Path, *args: str, data: str | None = None, index: Path | None = None) -> str:
    result = execute(
        ["git", "-c", "core.hooksPath=/dev/null", *args], cwd, prompt=data, timeout=120,
        env={**os.environ, "GIT_INDEX_FILE": str(index)} if index else None,
    )
    if result.returncode:
        raise PatchloopError(result.stderr.strip() or f"Git failed: {args[0]}")
    return result.stdout


def check_index_flags(path: Path) -> None:
    # Git status can hide local edits to assume-unchanged or skip-worktree entries.
    entries = git(path, "ls-files", "-v", "-z").split("\0")
    if any(item.startswith("S ") or item[:1].islower() for item in entries):
        raise PatchloopError("Clear assume-unchanged and skip-worktree flags before changing this worktree.")
