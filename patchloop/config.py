"""Resolve committed project settings once, before starting the run."""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sys
import tomllib
from pathlib import Path

from . import agents
from .runtime import PatchloopError, git

ROLES = ("plan", "develop", "review")
LIMITS = {
    "max_attempts": (3, 1, 100),
    "max_review_rounds": (3, 1, 100),
    "review_chunk_bytes": (120_000, 1024, 120_000),
    "check_timeout": (900, 1, 86400),
    "agent_timeout": (900, 1, 86400),
}


def options(parser: argparse.ArgumentParser, *, setup: bool = False) -> None:
    if not setup:
        parser.add_argument("--repo", type=Path, default=Path.cwd())
        parser.add_argument("--skill", action="store_true", help="Use personal defaults saved by the skill.")
    parser.add_argument("--agent", help="Override the agent for all roles.")
    parser.add_argument("--model", help="Override the model for all roles.")
    for role in ROLES:
        parser.add_argument(f"--{role}-agent")
        parser.add_argument(f"--{role}-model")
    parser.add_argument("--light-model", choices=["sol", "luna"], help="First Codex development turn.")
    parser.add_argument("--auto-checks", action=argparse.BooleanOptionalAction,
                        help="Discover checks when no explicit list is configured.")
    for key, (default, low, high) in LIMITS.items():
        parser.add_argument("--" + key.replace("_", "-"), type=int, help=f"{low} to {high}, default {default}.")
    parser.add_argument("--max-tokens", type=int, help="Stop before another call when token usage reaches this limit.")
    parser.add_argument("--budget-usd", type=float, help="Stop before another call when spend reaches this limit.")


def _document(repo: Path, base: str, name: str) -> dict:
    try:
        text = git(repo, "show", f"{base}:{name}")
        data = json.loads(text) if name.endswith(".json") else tomllib.loads(text)
        if isinstance(data, dict):
            return data
    except ValueError as error:
        raise PatchloopError(f"Invalid {name}: {error}") from error
    raise PatchloopError(f"Invalid {name}: expected an object.")


def discover(repo: Path, base: str, files: set[str]) -> list[list[str]]:
    checks = []
    if "package.json" in files:
        scripts = _document(repo, base, "package.json").get("scripts", {})
        manager = next((tool for lock, tool in (
            ("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("bun.lock", "bun"), ("bun.lockb", "bun"),
        ) if lock in files), "npm")
        if isinstance(scripts, dict):
            for name in ("lint", "test", "build"):
                script = scripts.get(name)
                if isinstance(script, str) and script.strip() and "no test specified" not in script:
                    checks.append([manager, "run", name])
    project = _document(repo, base, "pyproject.toml") if "pyproject.toml" in files else {}
    tools = project.get("tool", {})
    interpreter = "python" if shutil.which("python") else sys.executable
    if files & {"ruff.toml", ".ruff.toml"} or isinstance(tools, dict) and "ruff" in tools:
        checks.append([interpreter, "-m", "ruff", "check", "."])
    python_tests = files & {"pytest.ini", "pytest.toml", "conftest.py"} or isinstance(tools, dict) and "pytest" in tools
    if not python_tests and "tests" in files:
        python_tests = any(name.endswith(".py") for name in
                           git(repo, "ls-tree", "-r", "-z", "--name-only", base, "--", "tests").split("\0"))
    if python_tests or any(name.startswith("test_") and name.endswith(".py") for name in files):
        checks.append([interpreter, "-m", "pytest", "-q"])
    if "Cargo.toml" in files:
        checks.extend([["cargo", "test"], ["cargo", "build"]])
    if "go.mod" in files:
        checks.extend([["go", "test", "./..."], ["go", "build", "./..."]])
    return checks


def _name(value, key: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise PatchloopError(f"{key} must be a nonempty string.")
    return value


def number(value, key: str):
    if type(value) not in (int, float) or not 0 <= value < math.inf:
        raise PatchloopError(f"Invalid {key}. Expected a finite nonnegative number.")
    return value


def validate_option(key: str, value):
    if key in LIMITS:
        _, low, high = LIMITS[key]
        if type(value) is not int or not low <= value <= high:
            raise PatchloopError(f"{key} must be an integer between {low} and {high}.")
    elif key in ("max_tokens", "budget_usd"):
        if number(value, key) <= 0 or key == "max_tokens" and type(value) is not int:
            raise PatchloopError(f"Invalid {key}. Use a positive limit and whole tokens.")
    elif key == "auto_checks":
        if type(value) is not bool:
            raise PatchloopError("auto_checks must be a boolean.")
    elif key == "light_model":
        if value not in ("luna", "sol"):
            raise PatchloopError("light_model must be sol or luna.")
    else:
        _name(value, key)
    return value


def settings(repo: Path, base: str, args) -> dict:
    files = set(git(repo, "ls-tree", "--name-only", "-z", base).split("\0"))
    data = _document(repo, base, "patchloop.toml") if "patchloop.toml" in files else {}
    allowed = {*LIMITS, "agent", "model", "roles", "light_model", "auto_checks", "checks",
               "pricing", "max_tokens", "budget_usd"}
    if unknown := data.keys() - allowed:
        raise PatchloopError(f"Unknown patchloop.toml settings: {', '.join(sorted(unknown))}")
    personal = getattr(args, "skill_defaults", {})
    result = {}
    for key, (default, _, _) in LIMITS.items():
        value = getattr(args, key)
        if value is None:
            value = data.get(key, personal.get(key, default))
        result[key] = validate_option(key, value)
    for key in ("max_tokens", "budget_usd"):
        value = getattr(args, key)
        if value is None:
            limits = [validate_option(key, source[key]) for source in (personal, data) if key in source]
            value = min(limits, default=None)
        if value is not None:
            result[key] = validate_option(key, value)
    pricing = data.get("pricing", {})
    if not isinstance(pricing, dict):
        raise PatchloopError("pricing must be a table of per-model USD rates.")
    for model, rates in pricing.items():
        if not isinstance(rates, dict) or set(rates) != {"input", "output"}:
            raise PatchloopError(f"pricing.{model} requires input and output USD per million tokens.")
        for rate in rates.values():
            number(rate, f"pricing.{model}")
    result["pricing"] = pricing
    auto = data.get("auto_checks", personal.get("auto_checks", True)) if args.auto_checks is None else args.auto_checks
    validate_option("auto_checks", auto)
    if "checks" in data:
        checks = data["checks"]
        if not isinstance(checks, list) or any(
            not isinstance(cmd, list) or not cmd or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in cmd)
            for cmd in checks
        ):
            raise PatchloopError("patchloop.toml checks must be a list of nonempty argument lists.")
        result.update(checks=checks, checks_source="configured")
    else:
        result.update(checks=discover(repo, base, files) if auto else [], checks_source="detected" if auto else "disabled")
    roles = data.get("roles", {})
    if not isinstance(roles, dict) or roles.keys() - set(ROLES):
        raise PatchloopError("roles must contain only plan, develop and review tables.")
    light = args.light_model or data.get("light_model", personal.get("light_model", "sol"))
    validate_option("light_model", light)
    result["roles"] = {}
    for role in ROLES:
        profile = roles.get(role, {})
        if not isinstance(profile, dict) or profile.keys() - {"agent", "model"}:
            raise PatchloopError(f"roles.{role} must contain only agent and model.")
        fallback = personal.get(role + "_agent", personal.get("agent", os.environ.get("PATCHLOOP_AGENT", "codex")))
        default = data.get("agent", fallback)
        name = getattr(args, role + "_agent") or args.agent or profile.get("agent", default)
        # A model chosen for one provider may not exist on another.
        saved_model = personal.get(role + "_model", personal.get("model")) if name == fallback else None
        model = getattr(args, role + "_model") or args.model or profile.get("model", data.get("model", saved_model))
        result["roles"][role] = {
            "name": _name(name, role + " agent"),
            "model": _name(model, role + " model") if model is not None else None,
            "light_model": light,
        }
    return result


def resolve(settings: dict, entries: dict) -> dict:
    return {role: agents.resolve(**options, entries=entries) for role, options in settings["roles"].items()}
