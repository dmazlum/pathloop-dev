# Patchloop user guide

[Quick start](../README.md) · [Skills](#use-patchloop-from-codex-or-claude-code) · [Run history](#find-and-recover-runs) · [Local delivery](#apply-a-reviewed-change-locally) · [GitHub](#publish-a-github-draft-pr) · [Agents](#choose-or-add-an-agent) · [Configuration](#configure-a-workflow) · [Budgets](#track-usage-and-budgets) · [Checks](#configure-checks) · [Memory](#repository-memory)

## Start a run

Run Patchloop anywhere inside a Git checkout with an initial commit. A new run starts from the current commit. Uncommitted changes in your checkout stay out of the agent's worktree.

```sh
patchloop run --agent codex --light-model luna "Update the CLI help"
patchloop run --agent claude "Explain invalid options in CLI errors"
patchloop run --prompt-file brief.md
```

Use `--prompt-file -` to read a brief from stdin. Run data, registered commands and skill preferences live under `~/.local/state/patchloop`. Set `PATCHLOOP_HOME` to use another directory.

### Approve, revise or pause

An interactive run shows the plan, acceptance criteria and selected commands. Enter `y` to approve, `r` to revise or press Enter to pause. Use `--yes` only if you trust the repository and approve the plan and its commands in advance. Product questions still pause the run.

With `--json`, each invocation returns one machine-readable response. Use the run ID and the current gate to continue.

| What Patchloop needs | Command |
| --- | --- |
| An answer to a product question | `patchloop resume RUN_ID --answer "Keep empty fields"` |
| A revision to the proposed plan | `patchloop resume RUN_ID --feedback "Preserve the existing file format"` |
| Approval of the current plan | `patchloop resume RUN_ID --approve APPROVAL_CODE` |
| A decision to stop | `patchloop abort RUN_ID` |

Each plan revision has a fresh approval code, even if the plan text repeats. Use `patchloop --json status RUN_ID` to find the current `gate.approval`.

## Use Patchloop from Codex or Claude Code

Install the bundled skill after installing Patchloop.

```sh
patchloop skill install
```

This installs the skill for both clients under your user account. To refresh an existing installation after upgrading Patchloop, use `patchloop skill install --replace` after preserving any local edits. Use `--agent codex` or `--agent claude` to install only one. Use `--scope project` from a Git checkout to install it for that project.

Open a new session in the target checkout. In Codex, enter `$patchloop Add a regression test for CSV export`. In Claude Code, enter `/patchloop Add a regression test for CSV export`. The interaction client and the backend are independent. Request a specific backend in the prompt or use the configured default.

### First use and personal defaults

Before the first new task, the skill checks available agents and shows the settings for this repository. Accept the defaults in one reply or choose agents, models, automatic check discovery, repair limits and optional budgets. You can defer setup for this run. A saved choice is shared by Codex and Claude Code under the same Patchloop home.

Ask the skill to change your setup at any time. The equivalent CLI commands are below.

```sh
patchloop skill setup
patchloop skill setup --save --agent codex --review-agent claude --max-attempts 4
patchloop doctor --skill
patchloop skill setup --reset
```

The first command reads the current preferences. `--save` replaces the complete set of personal preferences. Use it without other options to accept the defaults. `--reset` clears preferences so the next new task asks again.

The skill uses `run --skill` and `doctor --skill`. Explicit run flags take priority over committed project settings, followed by personal defaults. If both the project and the user set a budget, the lower limit applies unless explicitly overridden for a run. An explicit project check list always wins. Ordinary CLI runs and existing runs keep their own settings. Setup never approves a plan, changes the repository or grants permission to publish.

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

For a `blocked` run, inspect `stop_reason`, `feedback` and `findings`. The approved plan, worktree and both counters survive retries, feedback and restarts. Changing the project settings or personal defaults affects future runs only.

- With review rounds left, leave a manual fix uncommitted and use `retry`. Patchloop checks the files before review. An unchanged rejected candidate with open blockers stops without another review. You can use a manual fix after the last development attempt.
- With both allowances left, `resume --feedback TEXT` sends instructions and outstanding blockers to the developer. While a plan awaits approval the same option requests a revised plan.
- When review rounds run out, no further development or review can start. Preserve any needed work before using `abort`. A new run has its own limits.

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
  --review-model sonnet --max-attempts 4 --max-review-rounds 3 "Fix rounding in totals"
```

For each agent and model, a role flag takes precedence over a global flag, followed by the role setting and then the project default. Agent names resolve to built-ins or locally registered commands. Without a project default, Patchloop uses `PATCHLOOP_AGENT` or Codex. An explicit model overrides the Codex light model.

```toml
agent = "codex"
light_model = "luna"
max_attempts = 4
max_review_rounds = 3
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

Each agent or check command has its own timeout in seconds, configurable with `--agent-timeout` and `--check-timeout` (1–86400, default 900).

## Review rounds and findings

| Setting | Default | What consumes it |
| --- | --- | --- |
| `max_attempts` or `--max-attempts` | 3 (1–100) | Each developer dispatch, including the first and failed attempts |
| `max_review_rounds` or `--max-review-rounds` | 3 (1–100) | One review of a checked candidate, across all parts |
| `review_chunk_bytes` or `--review-chunk-bytes` | 120000 (1024–120000) | Maximum diff bytes per part |

For example, reviewing four parts with one failed call and a successful retry takes five reviewer calls, four completed parts and one round. A failed call leaves its part unfinished. `retry` resumes that part on the same checked tree. Earlier checkpoints without round labels use consecutive reviewer calls as an approximation, so adjacent manual reviews may be indistinguishable.

The first review covers the entire verified patch. Later reviews cover every change since the last completed review, including manual edits. Reviewers check outstanding issues in the current worktree and look for regressions anywhere in the changes. They receive check summaries and short issue history. Patchloop verifies that the full delivery patch reproduces the checked Git tree and checks that the worktree still matches before committing.

A custom reviewer can return the following JSON.

```json
{
  "approved": false,
  "findings": [
    {"id": "csv.reader.empty-field", "severity": "high", "scope": "defect", "message": "reader.py drops empty CSV fields, shifting later columns."}
  ]
}
```

- Reuse a stable `id` based on the file, symbol and root cause even when wording or line numbers change. Repeat unresolved blockers using that ID. A complete round marks omitted IDs `resolved`. Other states are `new`, `open` and `reopened`. Duplicate IDs within a round retain the highest severity.
- Use `defect` for concrete errors, `regression` for problems introduced by repairs and `out_of_scope` for unrelated suggestions. The latter also appear separately in `out_of_scope`. The fixed blocking threshold is `high`. Both `critical` and `high` override approval regardless of scope. Approve when only `medium` or `low` suggestions remain. Those suggestions alone never trigger automatic development.
- Legacy string findings count as high severity even with a positive vote. Patchloop derives IDs from normalized words and matches similar phrasing heuristically. Use structured IDs to avoid ambiguous matches.
- Delivery requires every part to approve and no remaining blockers. A rejection without a blocking explanation stops for inspection. Invalid output, an interrupted reviewer or a missing part cannot approve the candidate. If all previous blockers remain, automatic repair stops even when the reviewer adds more suggestions. Repeated check failures can also stop repairs early.

## Track usage and budgets

`status` shows reported tokens and cost. JSON includes `tries`, `review_rounds`, `usage.by_role` and `usage.by_round`. Keys such as `develop:2` and `review:1` use independent role counters. Each group shows calls, token totals, missing counts and known cost. Review groups also show `completed_parts`. A missing cost makes `cost_usd` null. The run records each dispatch before invoking the agent. If interrupted before the checkpoint, that reservation counts as an `unconfirmed` call with unknown usage even if the provider never received it. A provider's reported USD cost takes precedence. Custom commands can add `usage` with `input_tokens` and `output_tokens`, plus an optional top-level `cost_usd`, to their response. For estimates, supply your own input and output prices per million tokens for each model. The rates below are illustrative.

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

If `checks` is absent, Patchloop looks for root-level Node scripts (lint, test and build), pytest and Ruff configuration or Python tests, Cargo projects and Go modules. It selects npm, pnpm, Yarn or Bun by lockfile. Use `doctor` to preview the commands. For Node scripts it warns once about missing ignored dependencies when the committed manifest declares dependencies or workspaces, or the manifest is unavailable. Disable discovery with `--no-auto-checks` or `auto_checks = false`. An explicit list always wins, including `checks = []` to skip project commands.

Each check is a command with a list of arguments. With no selected commands, checks are reported as `SKIPPED`. Checks run together in a temporary detached worktree populated from the staged snapshot. Install tools on `PATH` or use absolute executable paths. Ignored files from the development worktree are unavailable. Changes to the staged snapshot during checks cause a failed attempt.

A missing executable or timeout returns `incomplete` with a nonzero exit code. Fix the environment and run `patchloop retry RUN_ID` to repeat the checks on the same candidate without rerunning development. Use `patchloop abort RUN_ID` to stop instead.

Patchloop also checks the staged change for removed conventional test files, moves out of test paths, and detectable test weakening in Python and JavaScript or TypeScript. The built-in check looks for fewer test cases or assertions, new skip or focus markers, and common always-passing assertions. Findings go back to the development agent before project check commands run. The check uses heuristics and independent review still assesses the actual coverage.

## Repository memory

Patchloop creates `.patchloop/memory/` in the main checkout and keeps the notes in an ignored `notes.json` file. Linked worktrees use the same notes. Separate repositories have separate memory.

Each run uses up to six entries as context for planning, development and the initial review. Task-word matches are preferred, with room for reminders and a recent workflow. After successful delivery, the reviewer can record up to three brief English observations or verified recurring procedures for future runs. Entries hold at most 180 characters, repeated observations refresh the existing entry, and the store holds up to 48 entries. When space runs out, the least recently observed automatic entry makes room. Manually added entries are kept until you remove them.

```sh
patchloop memory add --kind reminder "Keep the billing fixture offline."
patchloop memory add --kind workflow "Run the CSV round-trip tests after changing export."
patchloop memory list
patchloop memory forget ENTRY_ID
```

Write manual entries in English. Use `--kind note` for a durable repository convention. A workflow entry gives the agent context. Commands still come from the approved plan and the project's configured checks.
