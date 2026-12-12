from __future__ import annotations

import tempfile
from importlib.resources import files
from pathlib import Path

from .runtime import PatchloopError

CLIENT_DIRECTORIES = {"codex": ".agents", "claude": ".claude"}


def install(root: Path, agent: str, *, replace: bool = False) -> list[dict[str, str]]:
    clients = CLIENT_DIRECTORIES if agent == "both" else (agent,)
    content = files("patchloop").joinpath("skills", "patchloop", "SKILL.md").read_bytes()
    targets = {}
    for client in clients:
        path = root / CLIENT_DIRECTORIES[client] / "skills" / "patchloop" / "SKILL.md"
        exists = path.exists() or path.is_symlink()
        if exists and path.is_file() and path.read_bytes() == content:
            targets[client] = (path, "unchanged")
        elif exists:
            if not replace or not (path.is_file() or path.is_symlink()):
                raise PatchloopError(f"Skill already exists at {path}. Use --replace to update a different skill file.")
            targets[client] = (path, "updated")
        else:
            targets[client] = (path, "installed")

    installed = []
    for client, (path, status) in targets.items():
        if status != "unchanged":
            path.parent.mkdir(parents=True, exist_ok=True)
            if status == "installed":
                with path.open("xb") as stream:
                    stream.write(content)
            else:
                with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                    temporary = Path(stream.name)
                    try:
                        stream.write(content)
                        stream.close()
                        temporary.replace(path)
                    finally:
                        temporary.unlink(missing_ok=True)
        installed.append({"agent": client, "path": str(path), "status": status})
    return installed
