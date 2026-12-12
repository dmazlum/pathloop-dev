# Patchloop

Patchloop turns a development prompt into a reviewed Git patch. It plans the change, works in a separate Git worktree, runs configured checks, and requests an independent review. Failed checks or review findings go back to the developer agent for a bounded number of attempts.

## Quick start

Use Python 3.12+, Git with a configured author identity, and a signed-in Codex CLI. A registered agent can replace Codex.

```sh
python -m pip install .
patchloop run "Preserve empty fields in the CSV export and add a regression test"
```

Run the command from any directory in a Git repo with an initial commit. Patchloop starts from the current commit and leaves changes in the source checkout intact. The default workflow asks you to approve the plan and shows any configured check commands at that point. Use `--yes` to approve the plan and checks up front. Product questions still pause the run. The result includes the worktree, branch, commit, and patch path.

```sh
patchloop run --agent codex --light-model luna "Update the CLI help"
patchloop run --agent claude "Explain invalid options in CLI errors"
patchloop status RUN_ID
patchloop resume RUN_ID --feedback "Keep the existing export format"
patchloop resume RUN_ID --approve APPROVAL_CODE
patchloop resume RUN_ID --answer "Preserve rows with empty fields"
patchloop retry RUN_ID
patchloop abort RUN_ID
```

For noninteractive approval, use the code shown with the plan (`gate.approval` in JSON). Each new approval request has its own code, even if the plan text repeats. Use `patchloop status RUN_ID` to see the current plan and code. Interactive approval still accepts `y`.

Use `--json` for one machine-readable response without interactive prompts. Use `--prompt-file FILE` or `--prompt-file -` for long instructions. Run data and agent commands are stored locally under `~/.local/state/patchloop`. Set `PATCHLOOP_HOME` to use another directory.

The Python distribution is named `patchloop-dev`. The executable is `patchloop`.

## Find and recover runs

```sh
patchloop list
patchloop list --repo . --status blocked --limit 10
patchloop --json status RUN_ID
patchloop retry RUN_ID
patchloop resume RUN_ID --feedback "Use decimal arithmetic to fix the rounding failure"
```

`list` reads saved runs across repositories, newest checkpoint first. The filters are optional. A linked worktree matches its main repository. The unfiltered list marks damaged databases as `unreadable` and continues. Use `--json` for structured results.

After a step fails, `status` reports the error and failed step even in another terminal. Fix the cause and use `retry` to run that step again. The current error clears on a successful retry.

A `blocked` run reached three development attempts or repeated the same failure. Choose how to continue in the existing worktree with the approved plan and recorded agent calls.

- Use `retry` after a manual fix or environment change. Patchloop checks the current files first, then requests review if checks pass. Leave manual fixes uncommitted.
- Use `resume --feedback TEXT` to send repair instructions and the previous findings to the developer immediately. While a plan is awaiting approval, the same option still requests a revised plan.
- Either recovery allows another bounded repair cycle. Use `abort` to stop the run permanently.

## Clean up a run

```sh
patchloop cleanup RUN_ID
patchloop cleanup RUN_ID --delete-branch
```

Publish any GitHub draft **before cleanup**. Publishing needs the worktree. Cleanup removes a clean worktree for a `done` or `aborted` run and keeps its history, patch and local branch. Use `--delete-branch` during cleanup or later to also remove the unchanged local run branch. Remote branches are untouched.

Cleanup refuses changed commits, staged or unstaged changes, untracked files and ignored files. Save your work elsewhere and restore the worktree to its original state before retrying. Cleanup can be repeated. The original outcome remains visible in `status`.

## Use Patchloop from Codex or Claude Code

Install the bundled skill after installing Patchloop:

```sh
patchloop skill install
```

This installs the skill for both clients under your user account. Use `--agent codex` or `--agent claude` to install only one. Use `--scope project` from a Git checkout to install it for that project.

Open a new session in the target checkout. In Codex, enter `$patchloop Add a regression test for CSV export`. In Claude Code, enter `/patchloop Add a regression test for CSV export`. The interaction client and the backend are independent. Request a specific backend in the prompt or use the configured default.

## Publish a GitHub draft PR

The default delivery is local. To publish a completed run, install and authenticate the GitHub CLI, then preview the draft against a branch on the selected GitHub.com remote.

```sh
patchloop publish RUN_ID --remote origin --base main
patchloop publish RUN_ID --remote origin --base main --approve APPROVAL_CODE
```

The preview shows the destination, title, and body. The approval code binds that draft to the reviewed commit and the current remote base. A matching approval pushes the reviewed commit and opens a draft PR. Repeating the command reuses an existing open PR for the same commit. If the base moves, regenerate the preview. If the merge base differs from the one reviewed, run Patchloop from the updated base.

## Choose or add an agent

Codex uses Astra for planning and review, and Sol for development. With `--light-model luna`, Luna takes the first development turn, and corrective turns use Sol. Claude Code uses Sonnet. Use `--model MODEL` to override the selected agent's model for a run.

```sh
patchloop agent list
patchloop agent add grok -- /path/to/grok-wrapper
patchloop run --agent grok "Add pagination to the list command"
patchloop agent remove grok
```

Register a trusted executable and any arguments after `--`. Patchloop runs it in the worktree and sends the role instructions and expected JSON schema on stdin. The command must return one JSON object on stdout and can use stderr for logs. If the CLI expects a prompt argument, include a literal `'{prompt}'` argument in the registration. The command can also receive `'{role}'` and `'{model}'` as arguments, or read `PATCHLOOP_ROLE`, `PATCHLOOP_MODEL`, and `PATCHLOOP_MODE` from its environment. Add `--model MODEL` before `--` to set a registered model. A wrapper can adapt a CLI that emits a different output format.

Custom commands run with your account's permissions. The wrapper is responsible for honoring the requested read or write mode. Codex uses a read-only sandbox for planning and review and a worktree-scoped sandbox for development. A custom executable compatible with the Codex or Claude command format can use `agent add --protocol codex` or `agent add --protocol claude`.

## Configure checks

Optionally commit a `patchloop.toml` file in the project root. Patchloop reads the commands from the commit used as the run's base.

```toml
checks = [
  ["python", "-m", "pytest", "-q"],
]
```

Each check is a command with a list of arguments. Install any project dependencies needed by those commands. With no commands configured, checks are reported as `SKIPPED`. Checks run together in a temporary detached worktree populated from the staged snapshot. Install tools on `PATH` or use absolute executable paths. Ignored files from the development worktree are unavailable. Changes to the staged snapshot during checks cause a failed attempt.

A missing executable or timeout returns `incomplete` with a nonzero exit code. Fix the environment and run `patchloop retry RUN_ID` to repeat the checks on the same candidate without rerunning development. Use `patchloop abort RUN_ID` to stop instead.

Patchloop also checks the staged change for removed conventional test files, moves out of test paths, and detectable test weakening in Python and JavaScript or TypeScript. The built-in check looks for fewer test cases or assertions, new skip or focus markers, and common always-passing assertions. Findings go back to the development agent before project check commands run. The check uses heuristics and independent review still assesses the actual coverage.

## Repository memory

Patchloop creates `.patchloop/memory/` in the main checkout and keeps the notes in an ignored `notes.json` file. Linked worktrees use the same notes. Separate repositories have separate memory.

Each run uses up to six entries as context for planning, development, and review. Task-word matches are preferred, with room for reminders and a recent workflow. After successful delivery, the reviewer can record up to three brief English observations or verified recurring procedures for future runs. Entries hold at most 180 characters, repeated observations refresh the existing entry, and the store holds up to 48 entries. When space runs out, the least recently observed automatic entry makes room. Manually added entries are kept until you remove them.

```sh
patchloop memory add --kind reminder "Keep the billing fixture offline."
patchloop memory add --kind workflow "Run the CSV round-trip tests after changing export."
patchloop memory list
patchloop memory forget ENTRY_ID
```

Write manual entries in English. Use `--kind note` for a durable repository convention. A workflow entry gives the agent context. Commands still come from the approved plan and the project's configured checks.
