from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from . import agents, config as project_config, delivery, doctor, github, memory, onboarding, progress, runs, skill, workflow
from .runtime import PatchloopError, exclusive, git

AGENT_NAME = re.compile(r"[a-z][a-z0-9_-]{0,39}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="patchloop", description="Coordinate coding agents from planning to review.")
    parser.add_argument("--json", action="store_true", help="Print one JSON result.")
    subs = parser.add_subparsers(dest="command", required=True)
    run = subs.add_parser("run", help="Start a development run.")
    run.add_argument("prompt", nargs="?")
    run.add_argument("--prompt-file", metavar="PATH", help="Read the prompt from PATH or - for stdin.")
    project_config.options(run)
    project_config.options(subs.add_parser("doctor", help="Check Git, agent authentication and check tools."))
    apply = subs.add_parser("apply", help="Fast-forward the original checkout to a reviewed commit.")
    apply.add_argument("run_id")
    apply.add_argument("--dry-run", action="store_true", help="Check eligibility without moving the source branch.")
    run.add_argument("--live", action="store_true", help="Stream steps and tool output to stderr.")
    run.add_argument("--yes", action="store_true", help="Approve the development plan and listed checks.")
    history = subs.add_parser("list", help="List saved runs, newest checkpoint first.")
    history.add_argument("--repo", type=Path, help="Filter by Git repository.")
    history.add_argument("--status", choices=[
        "pending", "interrupted", "incomplete", "error", "blocked", "done", "aborted", "unreadable",
    ])
    history.add_argument("--limit", type=int, help="Maximum number of runs to show.")
    cleanup = subs.add_parser("cleanup", help="Remove a clean worktree from a done or aborted run.")
    cleanup.add_argument("run_id")
    cleanup.add_argument("--delete-branch", action="store_true", help="Also delete the unchanged local run branch.")
    for name in ("status", "resume", "retry", "abort"):
        command = subs.add_parser(name)
        command.add_argument("run_id")
        if name in {"resume", "retry"}:
            command.add_argument("--live", action="store_true", help="Stream steps and tool output to stderr.")
        if name == "retry":
            command.add_argument("--max-tokens", type=int, help="Raise the run's token limit.")
            command.add_argument("--budget-usd", type=float, help="Raise the run's USD limit.")
        if name == "resume":
            response = command.add_mutually_exclusive_group(required=True)
            response.add_argument("--approve", metavar="CODE", help="Approve the displayed plan revision.")
            response.add_argument("--answer")
            response.add_argument("--feedback", help="Revise a plan or guide another repair of a blocked run.")
    publish = subs.add_parser("publish", help="Preview or approve a GitHub draft pull request.")
    publish.add_argument("run_id")
    publish.add_argument("--remote", default="origin")
    publish.add_argument("--base", required=True, help="GitHub target branch.")
    publish.add_argument("--approve", metavar="CODE", help="Approve the exact preview identified by CODE.")
    agent = subs.add_parser("agent", help="Register and list agent CLI commands.")
    operations = agent.add_subparsers(dest="operation", required=True)
    add = operations.add_parser("add", help="Register a trusted CLI. Use -- before its command.")
    add.add_argument("name")
    add.add_argument("--protocol", choices=["custom", "codex", "claude"], default="custom")
    add.add_argument("--model")
    operations.add_parser("list")
    operations.add_parser("remove").add_argument("name")
    storage = subs.add_parser("memory", help="Manage compact notes for the current repository.")
    storage.add_argument("--repo", type=Path, default=Path.cwd())
    memory_commands = storage.add_subparsers(dest="operation", required=True)
    remember = memory_commands.add_parser("add", help="Record a short English entry.")
    remember.add_argument("text")
    remember.add_argument("--kind", choices=memory.KINDS, default="note")
    memory_commands.add_parser("list")
    memory_commands.add_parser("forget").add_argument("id")
    skills = subs.add_parser("skill", help="Install the Patchloop skill or set personal defaults.")
    skill_commands = skills.add_subparsers(dest="operation", required=True)
    setup = skill_commands.add_parser("setup", help="Inspect or change personal defaults for new skill runs.")
    action = setup.add_mutually_exclusive_group()
    action.add_argument("--save", action="store_true", help="Replace all saved preferences and finish setup.")
    action.add_argument("--reset", action="store_true", help="Ask again on the next new task.")
    project_config.options(setup, setup=True)
    install = skill_commands.add_parser("install", help="Install the bundled skill.")
    install.add_argument("--agent", choices=[*skill.CLIENT_DIRECTORIES, "both"], default="both")
    install.add_argument("--scope", choices=["user", "project"], default="user")
    install.add_argument("--replace", action="store_true", help="Update an existing skill file with different contents.")
    return parser


def _agent_command(home: Path, args, command: list[str]) -> dict:
    if args.operation == "list":
        definitions = {**agents.registry(home), **agents.BUILTINS}
        return {"status": "ok", "agents": definitions}
    if not AGENT_NAME.fullmatch(args.name) or args.name in agents.BUILTINS:
        raise PatchloopError("Choose a custom agent name using lowercase letters, numbers, dashes or underscores.")
    with exclusive(home / "agents.lock"):
        entries = agents.registry(home)
        if args.operation == "add":
            if not command or not command[0]:
                raise PatchloopError("Supply the CLI command after --.")
            model = args.model
            if args.protocol == "claude" and not model:
                model = "sonnet"
            entries[args.name] = {"command": command, "protocol": args.protocol, "model": model}
        elif args.name in entries:
            del entries[args.name]
        else:
            raise PatchloopError(f"Unknown custom agent: {args.name}")
        agents.save_registry(home, entries)
    return {"status": "ok", "agent": args.name, "operation": args.operation}


def _repo_root(path: Path) -> Path:
    return Path(git(path.resolve(), "rev-parse", "--show-toplevel").strip())


def _memory_command(args) -> dict:
    root = memory.repository_root(_repo_root(args.repo))
    if args.operation == "list":
        return {"status": "ok", "memory": list(reversed(memory.load(root)))}
    if args.operation == "add":
        entry = memory.add(root, args.kind, args.text)
        return {"status": "ok", "memory": [entry]}
    if not memory.forget(root, args.id):
        raise PatchloopError(f"Unknown memory entry: {args.id}")
    return {"status": "ok", "forgotten": args.id}


def _initialize(home: Path, args) -> workflow.Run:
    if args.prompt is not None and args.prompt_file:
        raise PatchloopError("Provide the prompt as text or through --prompt-file.")
    prompt = args.prompt
    if args.prompt_file:
        prompt = sys.stdin.read() if args.prompt_file == "-" else Path(args.prompt_file).read_text()
    if not prompt or not prompt.strip():
        raise PatchloopError("Supply a nonempty development prompt.")
    repo = _repo_root(args.repo)
    base = git(repo, "rev-parse", "--verify", "HEAD^{commit}").strip()
    run_id = uuid4().hex
    settings = project_config.settings(repo, base, args)
    profiles = project_config.resolve(settings, agents.registry(home))
    source_branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    memory_repo = memory.repository_root(repo)
    return {
        "run_id": run_id, "prompt": prompt, "repo": str(repo), "base": base,
        "worktree": str(home / "runs" / run_id / "worktree"),
        "branch": f"patchloop-{run_id}", "yes": args.yes, "checks": settings.pop("checks"),
        "agent": profiles["develop"], "role_agents": profiles, "settings": settings,
        "source_branch": source_branch,
        "memory_repo": str(memory_repo),
        "memory_entries": memory.select(memory.load(memory_repo, initialize=True), prompt),
    }


def _response(args, state):
    if args.command == "retry" and (args.max_tokens is not None or args.budget_usd is not None):
        if state.values.get("outcome") or state.interrupts or not state.next:
            raise PatchloopError("Budget increases require a failed step.")
        settings = dict(state.values.get("settings", {}))
        for key in ("max_tokens", "budget_usd"):
            value = getattr(args, key)
            if value is not None:
                if project_config.number(value, key) <= settings.get(key, 0):
                    raise PatchloopError(f"Provide a higher {key} limit.")
                settings[key] = value
        return Command(update={"settings": settings})
    if state.values.get("outcome") == "blocked":
        guidance = (getattr(args, "feedback", None) or "").strip()
        if args.command != "retry" and not guidance:
            raise PatchloopError("Use retry or resume --feedback for a blocked run.")
        return workflow.recover(state.values, guidance)
    if state.values.get("outcome"):
        raise PatchloopError("This run is already finished.")
    if args.command == "retry":
        if state.interrupts and state.interrupts[0].value["kind"] == "retry_check":
            return Command(resume={"retry": True})
        if not state.next or state.interrupts:
            raise PatchloopError("This run has no failed step to retry.")
        return None
    if not state.interrupts:
        raise PatchloopError("This run is not awaiting a response.")
    kind = state.interrupts[0].value["kind"]
    if kind == "approval" and args.approve:
        if args.approve != state.interrupts[0].id:
            raise PatchloopError("Plan approval code does not match. Check status for the current plan.")
        return Command(resume={"approve": True})
    if kind == "approval" and args.feedback and args.feedback.strip():
        return Command(resume={"feedback": args.feedback.strip()})
    if kind == "questions" and args.answer and args.answer.strip():
        return Command(resume={"answer": args.answer})
    raise PatchloopError("Use --approve CODE or --feedback for plans, --answer for questions, or retry for incomplete checks.")


def _print_status(result: dict, *, stream=sys.stdout) -> None:
    if "configured" in result:
        print("Skill setup complete." if result["configured"] else "Skill setup pending.", file=stream)
        print("Available agents  " + (", ".join(result["available_agents"]) or "none"), file=stream)
        for key, value in result["preferences"].items():
            print(f"  {key}  {value}", file=stream)
        return
    if "diagnostics" in result:
        for row in result["diagnostics"]:
            print(f"{row['status']:4}  {row['name']}  {row['detail']}", file=stream)
        for command in result.get("checks", []):
            print(f"  Check  {command!r}", file=stream)
        return
    if "runs" in result:
        for row in result["runs"]:
            title = row.get("summary") or row.get("error", "")
            print(f"{row['run_id']}  {row['status']}  {row.get('updated_at', '-')}  "
                  f"{row.get('repo', '-')}  {title}", file=stream)
        if not result["runs"]:
            print("No matching runs.", file=stream)
        return
    if "skills" in result:
        for entry in result["skills"]:
            print(f"{entry['agent']}  {entry['status']}  {entry['path']}", file=stream)
        return
    if "draft" in result:
        draft = result["draft"]
        print(f"Draft PR for {draft['repository']}  {draft['branch']} → {draft['base']}", file=stream)
        print(f"\n{draft['title']}\n\n{draft['body']}", file=stream)
        print(f"Approval code  {draft['approval']}", file=stream)
        return
    if "memory" in result:
        for entry in result["memory"]:
            print(f"{entry['id']}  {entry['kind']}  {entry['text']}", file=stream)
        if not result["memory"]:
            print("No repository memory yet.", file=stream)
        return
    if "forgotten" in result:
        print(f"Forgot memory entry {result['forgotten']}.", file=stream)
        return
    if "agents" in result:
        for name, definition in result["agents"].items():
            print(f"{name}\t{definition['protocol']}\t{definition['command'][0]}", file=stream)
        return
    if "operation" in result:
        print(f"{result['operation']}: {result['agent']}", file=stream)
        return
    print(f"{result.get('run_id', 'patchloop')}  {result['status']}", file=stream)
    if "applied" in result:
        target = result["applied"]
        print(f"  {target['repo']}  {target['branch']}  {target['base']} → {target['commit']}", file=stream)
    settings = result.get("settings", {})
    if "usage" in result:
        totals = result["usage"]
        spend = f"${totals['known_cost_usd']:.6f}"
        if totals["estimated_calls"]:
            spend += " (estimated)"
        if totals["missing_cost_calls"]:
            spend = f"unknown ({spend} known)" if totals["missing_cost_calls"] < totals["calls"] else "unknown"
        suffix = " (partial)" if totals["missing_token_calls"] else ""
        print(f"  Usage  {totals['calls']} calls, {totals['total_tokens']} tokens{suffix}, cost {spend}", file=stream)
        for key, group in totals["by_round"].items():
            suffix = " (partial)" if group["missing_token_calls"] else ""
            parts = f", {group['completed_parts']} completed parts" if "completed_parts" in group else ""
            print(f"    {key}  {group['calls']} calls{parts}, {group['total_tokens']} tokens{suffix}", file=stream)
        print(f"  Development attempts {result['tries']}/{settings.get('max_attempts', 3)}, "
              f"review rounds {result['review_rounds']}/{settings.get('max_review_rounds', 3)}", file=stream)
    if reason := result.get("stop_reason"):
        print(f"  {reason}", file=stream)
    issues = result.get("findings", [])
    for row in issues:
        if row["scope"] != "out_of_scope":
            print(f"  {row['status']} {row['severity']} {row['scope']} [{row['id']}] {row['message']}", file=stream)
    if suggestions := result.get("out_of_scope"):
        print("  Out of scope", file=stream)
        for row in suggestions:
            print(f"    {row['status']} {row['severity']} [{row['id']}] {row['message']}", file=stream)
    if "cleanup" in result:
        branch = "deleted" if result["cleanup"]["branch_deleted"] else "kept"
        print(f"  Worktree removed, local branch {branch}.", file=stream)
    if result["status"] == "error" and result.get("next"):
        print(f"  Failed step  {result['next'][0]}", file=stream)
    if result["status"] == "pending" and result.get("next"):
        print(f"  Step  {result['next'][0]}", file=stream)
    if partial := result.get("review_progress"):
        print(f"  Reviewed {partial['completed']} of {partial['total']} parts", file=stream)
        for item in partial["findings"]:
            print(f"    {item}", file=stream)
    gate = result.get("gate", {})
    if gate.get("kind") == "questions":
        for question in gate["questions"]:
            print(f"  {question}", file=stream)
    elif gate.get("kind") == "approval":
        plan = gate["plan"]
        print(plan["summary"], file=stream)
        for item in [*plan["steps"], *plan["criteria"]]:
            print(f"  - {item}", file=stream)
        for check in gate["checks"]:
            print(f"  Check  {check!r}", file=stream)
        print(f"  Approval code  {gate['approval']}", file=stream)
    elif gate.get("kind") == "retry_check":
        print(f"  Fix the check environment and run patchloop retry {result['run_id']}", file=stream)
    for key in ("worktree", "patch", "summary", "error"):
        if key in result:
            print(f"  {result[key]}", file=stream)
    if "roles" in result:
        for role, profile in result["roles"].items():
            print(f"  {role}  {profile['agent']} / {profile['model'] or 'default'}", file=stream)
    if "publication" in result:
        print(f"  {result['publication']['url']}", file=stream)
    for check in result.get("results", []):
        print(f"  {check['status']}  {check.get('command', check.get('detail'))}", file=stream)
        if check["status"] == "INCOMPLETE":
            print(f"    {check['detail']}", file=stream)
    for feedback in result.get("feedback", []) if result["status"] == "blocked" else ():
        if not any(row["message"] == feedback for row in issues):
            print(f"  {feedback}", file=stream)
    if result["status"] == "blocked" and result["review_rounds"] < settings.get("max_review_rounds", 3):
        print(f"  After a manual fix use patchloop retry {result['run_id']}", file=stream)
        if result["tries"] < settings.get("max_attempts", 3):
            print(f"  Or use patchloop resume {result['run_id']} --feedback TEXT", file=stream)


def _run(home: Path, args) -> dict:
    initial = _initialize(home, args) if args.command == "run" else None
    run_id = initial["run_id"] if initial else args.run_id
    if not runs.RUN_ID.fullmatch(run_id):
        raise PatchloopError("Invalid run ID.")
    directory = home / "runs" / run_id
    database = directory / "state.db"
    if not initial and not database.is_file():
        raise PatchloopError(f"Unknown run: {run_id}")
    config = {"configurable": {"thread_id": run_id}, "recursion_limit": 100_000}
    lock = nullcontext() if args.command == "status" else exclusive(directory / "run.lock")
    with lock, SqliteSaver.from_conn_string(str(database)) as saver:
        graph = workflow.build(saver)
        state = graph.get_state(config)
        if args.command == "status":
            return runs.snapshot(state, directory)
        if args.command == "apply":
            target = delivery.apply(state.values, dry_run=args.dry_run)
            if not args.dry_run and not state.values.get("applied"):
                graph.update_state(config, {"applied": target}, as_node="remember")
            return {"status": "preview" if args.dry_run else "applied", "run_id": run_id, "applied": target}
        if args.command == "cleanup":
            cleanup = runs.cleanup(state.values, directory, delete_branch=args.delete_branch)
            if cleanup != state.values.get("cleanup"):
                graph.update_state(config, {"cleanup": cleanup}, as_node="remember")
            return {"status": "cleaned", "run_id": run_id, "cleanup": cleanup}
        if args.command == "publish":
            if state.values.get("outcome") != "done":
                raise PatchloopError("Finish the local run before publishing a pull request.")
            if state.values.get("cleanup"):
                raise PatchloopError("This run's worktree was cleaned up. Publish before cleanup.")
            path = workflow.checked_worktree(state.values)
            draft = github.preview(state.values, path, args.remote, args.base)
            if not args.approve:
                return {"status": "preview", "run_id": run_id, "draft": draft}
            if args.approve != draft["approval"]:
                raise PatchloopError("The approval code no longer matches. Generate a new preview.")
            url = github.publish(path, draft)
            publication = {"url": url, "repository": draft["repository"], "base": draft["base"]}
            graph.update_state(config, {"publication": publication}, as_node="remember")
            return {"status": "published", "run_id": run_id, "publication": publication}
        if args.command == "abort":
            if state.values.get("outcome") not in {None, "blocked"}:
                raise PatchloopError("This run is already finished.")
            graph.update_state(config, {"outcome": "aborted"}, as_node="remember")
            return runs.snapshot(graph.get_state(config), directory)
        request = initial if initial else _response(args, state)
        error_path = directory / "last-error.txt"
        while True:
            error_path.unlink(missing_ok=True)
            try:
                graph.invoke(request, config, durability="sync")
            except (PatchloopError, OSError, subprocess.TimeoutExpired, KeyboardInterrupt) as error:
                message = str(error) or "Interrupted."
                error_path.write_text(message)
                return {
                    **runs.snapshot(graph.get_state(config), directory), "run_id": run_id,
                    "status": "error", "error": message,
                }
            result = runs.snapshot(graph.get_state(config), directory)
            if args.json or not sys.stdin.isatty() or result["status"] != "interrupted":
                return result
            _print_status(result, stream=sys.stderr)
            try:
                if result["gate"]["kind"] == "approval":
                    text = input("Approve, revise, or pause the plan? [y/r/N] ").strip().lower()
                    if text in {"y", "yes"}:
                        request = Command(resume={"approve": True})
                    elif text in {"r", "revise"}:
                        feedback = input("What should change? ").strip()
                        if not feedback:
                            return result
                        request = Command(resume={"feedback": feedback})
                    else:
                        return result
                else:
                    answer = input("Answer (blank to resume later): ").strip()
                    if not answer:
                        return result
                    request = Command(resume={"answer": answer})
            except (EOFError, KeyboardInterrupt):
                return result


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    agent_argv = []
    if "--" in arguments and [arg for arg in arguments if arg != "--json"][:2] == ["agent", "add"]:
        separator = arguments.index("--")
        arguments, agent_argv = arguments[:separator], arguments[separator + 1:]
    if "--json" in arguments:
        arguments.remove("--json")
        arguments.insert(0, "--json")
    args = _parser().parse_args(arguments)
    home = Path(os.environ.get("PATCHLOOP_HOME", "~/.local/state/patchloop")).expanduser().resolve()
    try:
        if getattr(args, "skill", False):
            args.skill_defaults = onboarding.load(home) or {}
        if args.command == "doctor":
            result = doctor.diagnose(home, _repo_root(args.repo), args)
        elif args.command == "list":
            if args.limit is not None and args.limit < 1:
                raise PatchloopError("Use a positive limit.")
            repo = memory.repository_root(_repo_root(args.repo)) if args.repo else None
            result = runs.history(home, repo=repo, status=args.status, limit=args.limit)
        elif args.command == "agent":
            result = _agent_command(home, args, agent_argv)
        elif args.command == "memory":
            result = _memory_command(args)
        elif args.command == "skill" and args.operation == "setup":
            result = onboarding.setup(home, args)
        elif args.command == "skill":
            root = _repo_root(Path.cwd()) if args.scope == "project" else Path.home()
            result = {"status": "ok", "skills": skill.install(root, args.agent, replace=args.replace)}
        else:
            with progress.reporting(getattr(args, "live", False), not args.json and sys.stderr.isatty()):
                result = _run(home, args)
    except (PatchloopError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        result = {"status": "error", "error": str(error)}
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        _print_status(result, stream=sys.stderr if result["status"] == "error" else sys.stdout)
    return int(result["status"] in {"error", "blocked", "incomplete"})


if __name__ == "__main__":
    raise SystemExit(main())
