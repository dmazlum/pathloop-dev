# Changelog

## 0.2.0

### New features

- Install the bundled skill for Codex and Claude Code with `patchloop skill install`.
- Set personal defaults on the first new task in Codex or Claude Code. Inspect or reset them with `patchloop skill setup`.
- Follow the new README quick start and the [full user guide](docs/guide.md).
- Run the CLI with `python -m patchloop` as well as `patchloop`.
- Select agents and models per role. Configure check discovery, timeouts, attempts and review part size.
- Inspect the environment with `doctor`, stream progress with `--live` and track usage with optional token and USD limits.
- Request a revised plan or redirect a blocked run with `resume --feedback`. Each plan revision gets a fresh approval code.
- Find saved runs with `list` and inspect persistent step errors with `status`.
- Review large patches in resumable parts and fast-forward the source branch with `apply`.
- Clean up finished worktrees and optionally remove their local branches.

### Checks and review

- Detect removed or weakened tests and run project checks in a separate worktree built from the staged changes.
- Verify that the delivery patch reproduces the checked files and that the worktree still matches before committing.
- Preserve development attempts and review rounds across recovery. Set the independent review limit with `--max-review-rounds`.
- Track blockers by ID, check repair diffs for regressions and show usage by role and round.
- Custom reviewers can return [structured findings](docs/guide.md#review-rounds-and-findings). Legacy string findings count as high severity and block delivery even if the reviewer approves.

### Fixes

- Recover from interrupted worktree creation when retrying setup.
- Show the Git version and author in `doctor` and report missing Git identity.
- Skip unnecessary `node_modules` warnings for dependency-free Node projects.

## 0.1.0

- Develop, check, and review a Git patch from one prompt in a separate worktree.
- Use Codex or Claude Code, or register a custom agent CLI.
- Continue interrupted runs and reuse compact repository memory.
- Preview and explicitly approve optional GitHub draft pull requests.
