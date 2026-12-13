from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .runtime import PatchloopError, execute

BUILTINS = {
    "codex": {"command": ["codex"], "protocol": "codex", "model": None},
    "claude": {"command": ["claude"], "protocol": "claude", "model": "sonnet"},
}
PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "steps": {"type": "array", "items": {"type": "string"}},
        "criteria": {"type": "array", "items": {"type": "string"}},
        "questions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "steps", "criteria", "questions"],
    "additionalProperties": False,
}
DEVELOP_SCHEMA = {
    "type": "object",
    "properties": {"summary": {"type": "string"}},
    "required": ["summary"],
    "additionalProperties": False,
}
FINDING_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "severity": {"type": "string", "enum": ["critical", "high", "medium", "low"]},
        "scope": {"type": "string", "enum": ["defect", "regression", "out_of_scope"]},
        "message": {"type": "string"},
    },
    "required": ["id", "severity", "scope", "message"],
    "additionalProperties": False,
}
REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "approved": {"type": "boolean"},
        "findings": {"type": "array", "items": FINDING_SCHEMA},
        "memory_notes": {"type": "array", "items": {"type": "string"}},
        "memory_workflows": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["approved", "findings", "memory_notes", "memory_workflows"],
    "additionalProperties": False,
}


def registry(home: Path) -> dict[str, Any]:
    path = home / "agents.json"
    if not path.exists():
        return {}
    try:
        entries = json.loads(path.read_text())
    except (ValueError, OSError) as error:
        raise PatchloopError(f"Cannot read agent registry: {error}") from error
    if not isinstance(entries, dict):
        raise PatchloopError("The agent registry must be a JSON object.")
    for name, entry in entries.items():
        if not isinstance(entry, dict) or entry.get("protocol") not in {"custom", "codex", "claude"}:
            raise PatchloopError(f"Invalid agent profile: {name}")
        command = entry.get("command")
        if not isinstance(command, list) or not command or any(
            not isinstance(arg, str) or "\0" in arg for arg in command
        ) or not command[0]:
            raise PatchloopError(f"Invalid agent command: {name}")
        if entry.get("model") is not None and not isinstance(entry["model"], str):
            raise PatchloopError(f"Invalid agent model: {name}")
    return entries


def save_registry(home: Path, entries: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=home, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(entries, stream, indent=2)
            stream.close()
            temporary.replace(home / "agents.json")
        finally:
            temporary.unlink(missing_ok=True)


def resolve(name: str, entries: dict, model: str | None, light_model: str) -> dict:
    definition = BUILTINS.get(name, entries.get(name))
    if definition is None:
        raise PatchloopError(f"Unknown agent {name!r}. Use 'patchloop agent list'.")
    executable, *args = definition["command"]
    executable_path = shutil.which(executable)
    if executable_path is None:
        raise PatchloopError(f"CLI for {name!r} was not found: {executable}")
    return {
        **definition, "name": name, "command": [str(Path(executable_path).absolute()), *args],
        "model": model or definition.get("model"), "light_model": light_model,
    }


def model_for(agent: dict, role: str, *, light: bool = False) -> str:
    if agent["model"]:
        return agent["model"]
    if agent["protocol"] == "codex":
        if role in {"plan", "review"}:
            return "gpt-6.2-astra"
        if light and agent["light_model"] == "luna":
            return "gpt-6-luna"
        return "gpt-6.2-sol"
    return ""


def _validate(data: Any, schema: dict) -> dict:
    types = {"string": str, "boolean": bool, "array": list}
    if not isinstance(data, dict) or data.keys() != schema["properties"].keys():
        raise PatchloopError("Agent output does not match the required JSON fields.")
    for field, rule in schema["properties"].items():
        value = data[field]
        if type(value) is not types[rule["type"]]:
            raise PatchloopError(f"Wrong JSON type for agent output field {field!r}.")
        if "enum" in rule and value not in rule["enum"]:
            raise PatchloopError(f"Unknown value for {field!r}.")
        if schema is FINDING_SCHEMA and not value.strip():
            raise PatchloopError(f"Empty finding field {field!r}.")
        if isinstance(value, list):
            for item in value:
                if field == "findings" and isinstance(item, dict):
                    _validate(item, FINDING_SCHEMA)
                elif not isinstance(item, str) or (field == "findings" and not item.strip()):
                    raise PatchloopError(f"Invalid item in agent output field {field!r}.")
    return data


def invoke(
    agent: dict, role: str, prompt: str, schema: dict, cwd: Path, *, light: bool = False,
) -> tuple[dict, dict]:
    model = model_for(agent, role, light=light)
    write = role == "develop"
    protocol = agent["protocol"]
    argv = list(agent["command"])
    send_on_stdin = True
    usage = None
    cost = None
    with tempfile.TemporaryDirectory(prefix="patchloop-agent-") as directory:
        internal = Path(directory)
        if protocol == "codex":
            schema_path = internal / "schema.json"
            schema_path.write_text(json.dumps(schema))
            output_path = internal / "result.json"
            argv.extend([
                "--ask-for-approval", "never", "exec", "--json", "--ephemeral",
                "--ignore-user-config", "--ignore-rules", "--output-schema", str(schema_path),
                "--output-last-message", str(output_path), "--model", model,
                "--sandbox", "workspace-write" if write else "read-only", "-",
            ])
        elif protocol == "claude":
            argv.extend([
                "-p", "--model", model, "--output-format", "json", "--json-schema",
                json.dumps(schema), "--strict-mcp-config", "--setting-sources", "", "--safe-mode",
                "--tools", "Read,Grep,Glob,Edit,Write" if write else "Read,Grep,Glob",
            ])
            if write:
                argv.extend(["--permission-mode", "acceptEdits"])
        else:
            prompt += f"\n\nReturn exactly one JSON object matching this schema:\n{json.dumps(schema)}"
            placeholders = {"{prompt}": prompt, "{role}": role, "{model}": model}
            send_on_stdin = "{prompt}" not in argv
            argv = [placeholders.get(arg, arg) for arg in argv]
        env = os.environ.copy()
        env.update(PATCHLOOP_ROLE=role, PATCHLOOP_MODEL=model, PATCHLOOP_MODE="write" if write else "read")
        result = execute(argv, cwd, prompt=prompt if send_on_stdin else None, env=env,
                         stream=protocol, timeout=agent.get("timeout", 900))
        if result.returncode:
            detail = result.stderr.strip()[-1000:]
            raise PatchloopError(f"{agent['name']} {role} exited {result.returncode}. {detail}".strip())
        try:
            if protocol == "codex":
                data = json.loads(output_path.read_text())
                completed = False
                for line in result.stdout.splitlines():
                    event = json.loads(line)
                    if event.get("type") == "turn.completed":
                        completed = True
                        usage = event.get("usage")
                    if event.get("type") == "turn.failed":
                        raise PatchloopError(f"{agent['name']} failed the {role} turn.")
                if not completed:
                    raise PatchloopError(f"{agent['name']} did not complete the {role} turn.")
            elif protocol == "claude":
                response = json.loads(result.stdout)
                if response.get("is_error") or response.get("subtype", "success") != "success":
                    raise PatchloopError(f"{agent['name']} failed the {role} turn.")
                data = response.get("structured_output")
                usage = response.get("usage")
                cost = response.get("total_cost_usd")
            else:
                data = json.loads(result.stdout)
                if isinstance(data, dict):
                    usage = data.pop("usage", None)
                    cost = data.pop("cost_usd", None)
                if role == "review" and isinstance(data, dict):
                    data = {"memory_notes": [], "memory_workflows": [], **data}
        except (OSError, ValueError, AttributeError) as error:
            raise PatchloopError(f"{agent['name']} did not return valid JSON for {role}.") from error
    call = {"agent": agent["name"], "role": role, "model": model, "usage": usage}
    if cost is not None:
        call["cost_usd"] = cost
    return _validate(data, schema), call
