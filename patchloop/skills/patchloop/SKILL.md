---
name: patchloop
description: Use when the user invokes Patchloop, wants to set up its coding agents, or asks to start, continue, apply or publish a Patchloop run.
---

# Patchloop

Run the CLI in the target Git checkout. Keep the user's original brief and use their language. Patchloop manages the plan, isolated development, checks, review and saved state. Read JSON even on a nonzero exit. Let one command finish before starting another on the same run.

## First task and personal settings

Before **a new task** or an explicit setup request, run `patchloop --json skill setup`. This is read-only. Skip onboarding for existing runs, history, diagnostics and delivery. If `configured` is true, use the saved settings without asking again unless the user wants to change them.

When setup is pending or requested:

1. Use `available_agents` and `patchloop --json doctor --skill` to identify installed agents, selected roles, sign-in problems, detected commands and effective limits. Pass the intended `--repo` and any one-run overrides to doctor. If setup is requested outside a repository, defer project checks until the first task.
2. In one short message, describe the actual defaults and offer **keep defaults**, **customize** or **skip for now**. Ask only about choices the user has not made. For example, “Codex will plan, implement and review. I found pytest. You have three development attempts, three review rounds and no spending limit. Keep these defaults across both clients, customize them, or skip setup for this task?” Adapt the example to real findings. Wait for an answer before saving or starting work.
3. If customizing, ask together which agent or model should plan, develop and review, whether to discover checks automatically, how many development attempts and review rounds to allow, and whether to set a token or USD limit. Offer advanced timeout, first-turn model and review size settings only if useful. Keep unspecified options at their defaults. Explain that explicit project checks take precedence and that USD limits require reported costs or configured prices. Never request secrets.
4. To accept built-in and project defaults, run `patchloop --json skill setup --save` with no options. For custom preferences, include only the user's lasting choices, for example `patchloop --json skill setup --save --agent codex --review-agent claude --max-attempts 4 --max-review-rounds 3 --max-tokens 100000`. Use `--no-auto-checks` to disable discovery. See `patchloop skill setup --help` for supported options. Saving replaces all preferences, so include unchanged preferences when editing. Keep task-specific overrides on the run command. If skipped, save nothing and continue the current task. Use `patchloop --json skill setup --reset` only on request.
5. Confirm the effective settings with `patchloop --json doctor --skill` after changes. Surface failed checks or unavailable agents and any project settings that override preferences. For setup alone, stop here. Otherwise continue the original task without asking for the brief again.

## Start or continue

- Start with `patchloop --json run --skill "<development brief>"`. Use `--prompt-file` for long or multiline text and `--repo <path>` for another checkout. Preserve explicit agent, model and limit flags. Add `--live` for stderr progress if requested. Setup never grants approval. Use `--yes` only when the user has authorized skipping plan review for this task.
- For existing runs, start with `patchloop --json status <run-id>`. Find missing IDs with `patchloop --json list --repo .`. Continue with the same ID.
- For `gate.kind=questions`, ask the questions and use `patchloop --json resume <run-id> --answer "<answer>"`. For `approval`, present the summary, steps, criteria and check commands. Use `resume <run-id> --feedback "<changes>"` to revise. After approval, use `resume <run-id> --approve <code>` with the current `gate.approval`. Show any revised plan for fresh approval.
- For `error` or `incomplete`, report the run ID and failed step or unavailable check. Once the cause is resolved, use `patchloop --json retry <run-id>`. Show saved usage if a budget stops the run. Raise a budget with `retry <run-id> --max-tokens N` or `--budget-usd N` only with authorization.
- For `blocked`, show `stop_reason`, open blockers, separate suggestions and both counters. With review rounds left, retry after a manual fix. Only use `resume <run-id> --feedback "<guidance>"` if development attempts also remain. Neither action resets the limits. Use `abort` when the user asks to stop.

## Deliver the result

On `done`, report the worktree, reviewed commit and check results. Distinguish passed, skipped and incomplete checks, and distinguish estimated, reported and unknown costs.

- **Local update.** When requested, preview with `patchloop --json apply <run-id> --dry-run` and then use `patchloop --json apply <run-id>`. Preserve local changes if it refuses.
- **GitHub draft.** When requested, use `patchloop --json publish <run-id> --remote <remote> --base <branch>`. Show the destination, branch, title and body. After the user approves that preview, repeat with `--approve <approval-code>` from the draft. For stale approval, show the updated preview and ask again. Report the PR URL.
- **Cleanup.** When requested, publish any requested PR first. Use `patchloop --json cleanup <run-id>` on a clean done or aborted run. Add `--delete-branch` only if the user wants the local branch removed. Preserve files preventing cleanup.
