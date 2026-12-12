---
name: patchloop
description: Use the Patchloop CLI to develop a requested change in a Git repository, continue a Patchloop run, or preview and publish its reviewed patch. Use when the user explicitly invokes Patchloop or asks to work with a Patchloop run.
---

# Patchloop

Run the CLI from the target Git checkout. Patchloop owns the worktree, development loop, checks, review, and run state. Use the user's requested backend with `--agent` when specified. Otherwise use the configured default.

## Start or continue

- Use `patchloop --json doctor` to inspect the selected agents, authentication and project checks. Pass the same role flags as the intended run. Use `--plan-agent`, `--develop-agent`, `--review-agent` and the corresponding model flags when requested. Use `--live` for stderr progress if needed.
- Start a new request with `patchloop --json run "<development brief>"`. Pass long or multiline briefs verbatim using `--prompt-file`. Include `--repo <path>` if the user names a different checkout. Use `--yes` only if the user has already authorized proceeding without a separate plan review.
- For an existing run, start with `patchloop --json status <run-id>` and use that same ID to continue. Find missing IDs with `patchloop --json list --repo .`, optionally filtering by `--status` or `--limit`. Let each CLI command finish before starting another command for the same run. Read the JSON result even when the exit code is nonzero.
- When `gate.kind` is `questions`, show the questions and pass the user's answer with `patchloop --json resume <run-id> --answer "<answer>"`. When it is `approval`, show the summary, steps, acceptance criteria, and configured check commands. Pass changes with `patchloop --json resume <run-id> --feedback "<requested changes>"` and present the revised plan. After the user approves the current plan, use `patchloop --json resume <run-id> --approve <code>` with the `gate.approval` from that exact plan. If the code is stale, show the current plan and ask again.
- On a failed step, report the saved error, failed step and run ID. Once the cause is resolved, use `patchloop --json retry <run-id>` to retry the failed step. For `incomplete`, explain the unavailable or timed-out check and retry after the environment is fixed.
- For `blocked`, show the findings. Use `patchloop --json retry <run-id>` to recheck after a manual fix or `patchloop --json resume <run-id> --feedback "<guidance>"` for another bounded repair under the approved plan. Use `abort` when the user asks to stop the run.
- When the user requests cleanup, publish any requested PR first. Use `patchloop --json cleanup <run-id>` on a clean done or aborted run. Include `--delete-branch` only when the user wants the local branch removed. Preserve any files preventing cleanup.
- If a budget stops the run, show saved usage. Raise the limit with `retry --max-tokens` or `retry --budget-usd` only when the user authorizes the increase. Keep unknown cost separate from estimated and reported cost.
- On `done`, report the worktree, patch or reviewed commit, and check results. Preserve the distinction between passed, skipped, and incomplete checks. When the user asks to apply locally, preview with `patchloop --json apply <run-id> --dry-run` and use `patchloop --json apply <run-id>` to fast-forward the original branch. Preserve local changes if the command refuses.

## Publish a draft pull request

Use `patchloop --json publish <run-id> --remote <remote> --base <branch>` when the user asks for a GitHub PR. Show the destination, branch, title, and body from the returned draft. After the user approves that preview, repeat the command with `--approve <approval-code>` from the draft. If approval became stale, show the new preview before publishing. Report the resulting PR URL.
