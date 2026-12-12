"""Optional human-readable progress. Keep stdout reserved for the CLI result."""
from __future__ import annotations

import json
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from subprocess import TimeoutExpired

_mode = ContextVar("progress", default="off")


@contextmanager
def reporting(live: bool, interactive: bool):
    token = _mode.set("live" if live else "steps" if interactive else "off")
    try:
        yield
    finally:
        _mode.reset(token)


def step(message: str) -> None:
    if _mode.get() != "off":
        print(f"[patchloop] {message}", file=sys.stderr, flush=True)


def _line(channel: str, line: str, protocol: str) -> None:
    if channel == "stdout" and protocol == "codex":
        try:
            event = json.loads(line)
        except ValueError:
            return
        item = event.get("item") if isinstance(event, dict) else None
        if not isinstance(item, dict) or item.get("type") != "agent_message":
            return
        line = str(item.get("text", ""))
    text = "".join(c if c.isprintable() else " " for c in line)
    if text:
        print(f"[{channel}] {text}", file=sys.stderr, flush=True)


def communicate(process, prompt, timeout: int, protocol: str):
    if not protocol or _mode.get() != "live":
        return process.communicate(prompt, timeout=timeout)
    deadline = time.monotonic() + timeout
    offsets = [0, 0]
    # communicate retains all bytes across timeouts. Forward complete lines only once.
    while True:
        try:
            output = process.communicate(prompt, timeout=min(0.25, max(0, deadline - time.monotonic())))
        except TimeoutExpired as error:
            if time.monotonic() >= deadline:
                raise TimeoutExpired(process.args, timeout) from None
            prompt = None
            for index, data in enumerate((error.stdout or b"", error.stderr or b"")):
                end = data.rfind(b"\n", offsets[index]) + 1
                if end > offsets[index]:
                    for line in data[offsets[index]:end].decode(errors="replace").splitlines():
                        _line(("stdout", "stderr")[index], line, protocol)
                    offsets[index] = end
        else:
            for index, data in enumerate(output):
                for line in data.encode()[offsets[index]:].decode(errors="replace").splitlines():
                    _line(("stdout", "stderr")[index], line, protocol)
            return output
