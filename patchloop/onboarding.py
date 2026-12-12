"""First-use preferences shared by the Codex and Claude Code skills."""
from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

from . import agents, config
from .runtime import PatchloopError, exclusive

FILENAME = "skill-defaults.json"
# Persist only workflow preferences. Never store briefs, approvals or executable arguments.
OPTIONS = {
    *config.LIMITS, "agent", "model", "light_model", "auto_checks", "max_tokens", "budget_usd",
    *(f"{role}_{key}" for role in config.ROLES for key in ("agent", "model")),
}


def load(home: Path) -> dict | None:
    try:
        values = json.loads((home / FILENAME).read_text())
    except FileNotFoundError:
        return None
    except ValueError as error:
        raise PatchloopError(f"Invalid skill defaults. Run 'patchloop skill setup --reset': {error}") from error
    if not isinstance(values, dict) or values.keys() - OPTIONS:
        raise PatchloopError("Invalid skill defaults. Run 'patchloop skill setup --reset'.")
    return {key: config.validate_option(key, value) for key, value in values.items()}


def setup(home: Path, args) -> dict:
    preferences = {key: config.validate_option(key, value) for key, value in vars(args).items()
                   if key in OPTIONS and value is not None}
    if preferences and not args.save:
        raise PatchloopError("Use skill setup --save to store preferences.")
    profiles = {**agents.registry(home), **agents.BUILTINS}
    available = sorted(name for name, profile in profiles.items() if shutil.which(profile["command"][0]))
    if args.save or args.reset:
        path = home / FILENAME
        with exclusive(home / "skill-setup.lock"):
            if args.reset:
                path.unlink(missing_ok=True)
            else:
                for key, value in preferences.items():
                    if key.endswith("agent") and value not in available:
                        raise PatchloopError(f"Agent {value!r} is not registered or its executable is missing.")
                with tempfile.NamedTemporaryFile(mode="w", dir=home, delete=False) as stream:
                    temporary = Path(stream.name)
                    try:
                        json.dump(preferences, stream, indent=2, sort_keys=True)
                        stream.close()
                        temporary.replace(path)
                    finally:
                        temporary.unlink(missing_ok=True)
    saved = load(home)
    return {"status": "ok", "configured": saved is not None, "preferences": saved or {},
            "available_agents": available}
