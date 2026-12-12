# Patchloop

Patchloop turns a development prompt into a reviewed Git patch. It plans the change, works in a separate Git worktree, runs configured checks, and requests an independent review. Failed checks or review findings go back to the developer agent for a bounded number of attempts.

## Quick start

Use Python 3.12+, Git with a configured author identity, and a signed-in Codex CLI. A registered agent can replace Codex.

```sh
python -m pip install .
patchloop run "Preserve empty fields in the CSV export and add a regression test"
```

Run the command from any directory in a Git repo with an initial commit. Patchloop starts from the current commit and leaves changes in the source checkout intact. The default workflow asks you to approve the plan and shows configured or detected checks. Use `--yes` only if you trust the repository and approve those commands up front. Product questions still pause the run. The result includes the worktree, branch, commit, and patch path.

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

## Check the environment and follow progress

```sh
patchloop doctor
patchloop doctor --repo . --review-agent claude
patchloop run --live "Fix the CSV exporter"
patchloop --json retry RUN_ID --live
```

`doctor` inspects the committed configuration, Git identity, role executables, built-in login status, check tools and Python module availability. It returns a nonzero exit code for failed probes. Custom agent authentication and dependencies that may be missing from a fresh worktree can require manual verification. It never runs project checks or starts a model turn.

Interactive terminals show workflow steps. Add `--live` to `run`, `resume` or `retry` to also follow agent and check output on stderr. Output can contain project data. Some tools buffer their output until exit. JSON mode keeps stdout available for a single response. From another terminal, use `status RUN_ID` to inspect the latest saved step.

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

A `blocked` run reached the configured attempt limit (three by default) or repeated the same failure. Choose how to continue in the existing worktree with the approved plan and recorded agent calls.

- Use `retry` after a manual fix or environment change. Patchloop checks the current files first, then requests review if checks pass. Leave manual fixes uncommitted.
- Use `resume --feedback TEXT` to send repair instructions and the previous findings to the developer immediately. While a plan is awaiting approval, the same option still requests a revised plan.
- Either recovery allows another bounded repair cycle. Use `abort` to stop the run permanently.

## Apply a reviewed change locally

```sh
patchloop apply RUN_ID --dry-run
patchloop apply RUN_ID
```

The second command fast-forwards the original local branch to the reviewed commit. It requires a completed run, a clean checkout on the original branch and the original base commit. It refuses a moved base, hidden index changes and collisions with ignored files. Repeating it at the reviewed commit is harmless. It never pushes. Apply before deleting the run branch so the commit remains available.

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

## Configure a workflow

Patchloop reads `patchloop.toml` and detects checks at the starting commit. It saves the resolved commands, role profiles and limits for the lifetime of the run. Review the settings before running an unfamiliar project. Planning uses its selected agent before plan approval.

```sh
patchloop run --plan-agent codex --develop-agent codex --review-agent claude \
  --review-model sonnet --max-attempts 4 "Fix rounding in totals"
```

For each agent and model, a role flag takes precedence over a global flag, followed by the role setting and then the project default. Agent names resolve to built-ins or locally registered commands. Without a project default, Patchloop uses `PATCHLOOP_AGENT` or Codex. An explicit model overrides the Codex light model.

```toml
agent = "codex"
light_model = "luna"
max_attempts = 4
review_chunk_bytes = 80000
agent_timeout = 900
check_timeout = 600
auto_checks = true

[roles.plan]
agent = "codex"
model = "gpt-6.2-astra"

[roles.develop]
agent = "codex"

[roles.review]
agent = "claude"
model = "sonnet"
```

`--max-attempts` accepts 1–100 development turns including the first. Repeated identical findings can stop repairs sooner. Each agent or check command has its own timeout in seconds, configurable with `--agent-timeout` and `--check-timeout` (1–86400, default 900). Use `--review-chunk-bytes` to set the review part size (1024–120000, default 120000). Patchloop verifies the entire patch against the checked tree, prefers file and hunk boundaries, and saves each part's review. Every part must pass before delivery. A failed reviewer call can be retried from the unfinished part.

## Track usage and budgets

`status` shows reported tokens and cost. JSON includes `usage.by_role`, missing counts and the known portion of the cost. A provider's reported USD cost takes precedence. Custom commands can add `usage` with `input_tokens` and `output_tokens`, plus an optional top-level `cost_usd`, to their response. For estimates, supply your own input and output prices per million tokens for each model. The rates below are illustrative.

```toml
max_tokens = 100000
budget_usd = 2.50

[pricing."my-model"]
input = 1.00
output = 4.00
```

Alternatively use `run --max-tokens 100000 --budget-usd 2.50`. Limits apply to saved calls across retries and repairs. Patchloop checks them before each new agent call. A single call can exceed the remaining allowance, and failed calls without a saved result may still incur provider charges. If usage required for a limit is unavailable, the next call stops. If a limit is reached, use `retry RUN_ID --max-tokens 150000` or `retry RUN_ID --budget-usd 5` to raise it. Pricing estimates use flat input and output rates, including cached input at the input rate.

## Configure checks

Set the top-level `checks` key before any TOML table to specify exact commands.

```toml
checks = [
  ["python", "-m", "pytest", "-q"],
]
```

If `checks` is absent, Patchloop looks for root-level Node scripts (lint, test and build), pytest and Ruff configuration or Python tests, Cargo projects and Go modules. It selects npm, pnpm, Yarn or Bun by lockfile. Use `doctor` to preview the commands. Disable discovery with `--no-auto-checks` or `auto_checks = false`. An explicit list always wins, including `checks = []` to skip project commands.

Each check is a command with a list of arguments. With no selected commands, checks are reported as `SKIPPED`. Checks run together in a temporary detached worktree populated from the staged snapshot. Install tools on `PATH` or use absolute executable paths. Ignored files from the development worktree are unavailable. Changes to the staged snapshot during checks cause a failed attempt.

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
