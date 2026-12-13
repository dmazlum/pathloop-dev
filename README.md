<div align="center">

# Patchloop

**Coordinate coding agents from the first plan to the final review.**

[Quick start](#quick-start) · [Codex & Claude Code](#work-from-your-coding-assistant) · [Workflow](#how-a-run-works) · [User guide](docs/guide.md) · [Contributing](CONTRIBUTING.md)

</div>

Describe a change in your own words. Patchloop asks a coding agent to plan it, gives a developer agent a separate workspace, and sends the result through your project checks and an independent review. If a test fails or the reviewer finds a problem, the developer gets the feedback and another attempt.

You approve the plan, keep working in your checkout, and decide whether to bring the result into your branch or open a draft pull request.

## Requirements

Patchloop requires a POSIX system (Linux or macOS), Python 3.12+, Git with an author identity and a signed-in coding agent. Windows is not supported.

## Quick start

Patchloop defaults to Codex. You can also use Claude Code or [register another agent](docs/guide.md#choose-or-add-an-agent).

**1. Install from a clone of this repository.**

```sh
python -m pip install .
```

**2. Open the project you want to change.** Check the environment and start a task from a Git checkout with at least one commit.

```sh
patchloop doctor
patchloop run "Preserve empty CSV fields and add a regression test"
```

**3. Review the plan.** Check the proposed steps, acceptance criteria and commands. Enter `y` to approve, `r` to request a revision or press Enter to pause.

When the run finishes, you get a summary, check results, a reviewed commit and a separate working directory where you can try the change.

## Work from your coding assistant

Install the bundled skill once, then open a new session in your project.

```sh
patchloop skill install
```

| Client | Try this in chat |
| --- | --- |
| Codex | `$patchloop Preserve empty CSV fields and add a regression test` |
| Claude Code | `/patchloop Preserve empty CSV fields and add a regression test` |

On your first task, the skill asks which agents to use, how to run checks and whether to set limits. Accept the defaults in one reply, customize them or skip setup for now. Your preferences follow you across both clients. [Manage skill settings →](docs/guide.md#first-use-and-personal-defaults)

## How a run works

```mermaid
flowchart LR
    A[Your task] --> B[Plan]
    B -->|You approve| C[Develop]
    C --> D[Checks]
    D -->|Pass or skipped| E[Review]
    D -->|Failure| C
    E -->|Blocking defects within limits| C
    E -->|Approved| F[Ready to try]
```

**One task, three roles.** Use one agent throughout or bring in another for review. For example, let Codex plan and implement the change, then ask Claude Code to review it.

```sh
patchloop run --agent codex --review-agent claude --live \
  "Preserve empty CSV fields and add a regression test"
```

- **Isolated work.** Development starts from your current commit in a separate Git worktree. Checks run on a fresh copy of the proposed change.
- **Bounded repairs.** Each run defaults to three development attempts and three [review rounds](docs/guide.md#review-rounds-and-findings). Retries and feedback preserve both counters. Unresolved blockers can stop repairs early.
- **Independent review.** All parts of a change count as one round. Each must pass. Follow-up reviews check prior blockers and new regressions. If no project checks are selected, the result shows `SKIPPED`.
- **Resumable runs.** Plans, agent calls, check results and review progress are saved locally. Use `patchloop list` to find a run after closing your terminal.

## Choose what happens next

Replace `RUN_ID` with the ID from your run. Changes stay local until you explicitly publish them.

| I want to… | Command |
| --- | --- |
| See the result or find a failed step | `patchloop status RUN_ID` |
| Give a blocked run another direction | `patchloop resume RUN_ID --feedback "Keep the original column order"` |
| Retry after fixing the environment | `patchloop retry RUN_ID` |
| Preview a local update | `patchloop apply RUN_ID --dry-run` |
| Fast-forward my original branch | `patchloop apply RUN_ID` |
| Preview a draft pull request | `patchloop publish RUN_ID --base main` |
| Remove the clean worktree when finished | `patchloop cleanup RUN_ID` |

Publishing requires a separate approval code from the preview. Publish before cleanup. [Local delivery](docs/guide.md#apply-a-reviewed-change-locally) · [GitHub publishing](docs/guide.md#publish-a-github-draft-pr)

## Make it fit your project

Patchloop can discover checks for Python, Node.js, Go and Rust. Commit a `patchloop.toml` to share exact commands, models and limits with your team.

```toml
checks = [["python", "-m", "pytest", "-q"]]
max_attempts = 4
max_review_rounds = 3

[roles.review]
agent = "claude"
```

[Workflow settings](docs/guide.md#configure-a-workflow) · [Check discovery](docs/guide.md#configure-checks) · [Usage and budgets](docs/guide.md#track-usage-and-budgets) · [Repository memory](docs/guide.md#repository-memory)

---

**Patchloop** · Python package `patchloop-dev` · [Changelog](CHANGELOG.md) · [MIT license](LICENSE)
