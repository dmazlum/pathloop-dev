# Changelog

## Unreleased

- Set personal defaults on the first new task in Codex or Claude Code. Inspect or reset them with `patchloop skill setup`.
- Follow the new README quick start and the [full user guide](docs/guide.md).
- Select agents and models per role. Configure check discovery, timeouts, attempts and review part size.
- Inspect the environment with `doctor`, stream progress with `--live` and track usage with optional token and USD limits.
- Review large patches in resumable parts and fast-forward the source branch with `apply`.
- Find saved runs with `list` and inspect persistent step errors with `status`.
- Preserve development attempts and review rounds across recovery. Set the independent review limit with `--max-review-rounds`.
- Track blockers by ID, check repair diffs for regressions and show usage by role and round.
- Skip unnecessary `node_modules` warnings for dependency-free Node projects.
- Clean up finished worktrees and optionally remove their local branches.

## 0.1.0

- Develop, check, and review a Git patch from one prompt in a separate worktree.
- Use Codex or Claude Code, or register a custom agent CLI.
- Continue interrupted runs and reuse compact repository memory.
- Preview and explicitly approve optional GitHub draft pull requests.
