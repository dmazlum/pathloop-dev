# Patchloop release plan

## First implementation

- Use one workflow for any Git checkout. The user provides a prompt, approves the plan, and receives a local worktree and patch after checks and independent review. `--yes` approves the plan in advance. Questions that need a user decision still interrupt the run.
- Use one Git repository per run. Create a unique run and branch, record the source commit, and keep run state in SQLite so interrupted work can continue. Keep the original checkout intact.
- Ship Codex and Claude Code profiles. Use Astra for planning and review, Sol for implementation, and optionally Luna for the first development turn. Allow users to register a trusted command and select its profile with `--agent`.
- Keep test, lint, and build commands as project data in an optional `patchloop.toml`. Cap corrective turns. Include the model used for each role, the check results, and the reviewed commit in the run record.
- Keep the source distribution, tests, examples, and default settings independent of organization accounts, trackers, and private services.

## First release verification

- The distribution is `patchloop-dev`, the executable is `patchloop`, and the release license is MIT.
- Authenticated Codex smoke runs completed in Python and JavaScript repositories, with Astra for planning and review and Sol or Luna for development. Claude Code has a built-in adapter and still needs a signed-in smoke run.
- CI builds distribution artifacts and tests the installed wheel on Linux and macOS.
- GitHub delivery previews the draft PR, verifies the reviewed commit and merge base, and reuses the same open PR on retry.
- The public repository starts from a new Git root commit assembled from reviewed release files.

Multi-repository runs can follow the first release using an explicit list of Git roots and a single workflow.
