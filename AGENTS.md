# AGENTS.md

**Read [`CLAUDE.md`](./CLAUDE.md) first — it is the single source of truth** for
this repository: repository role (submodule under the cookbook repo), branching,
Alembic migrations, architecture, `uv` commands, environment variables, CI,
testing, GBrain (`--source gstack-code-backend`), and behavioral guidelines.

When working inside the cookbook superproject checkout (`Backend/` under
`tasteslikegoodtheangularsvegancookbook`), also follow the superproject's
`../CLAUDE.md` and `../AGENTS.md` for release-train, submodule-pointer, and PM
tooling rules.

This file used to be a parallel copy of `CLAUDE.md`. That drifted behind the
accuracy passes on `CLAUDE.md` (missing agent-tool and Markdown-for-agents env
vars, GBrain `--source gstack-code-backend` rules, and the corrected Gemini
credential notes). Everything shared now lives in `CLAUDE.md` only. What
remains here is the delta for non-Claude agents (Antigravity `agy`, Gemini CLI,
OpenCode, Codex).

## What to skip in CLAUDE.md

- **MCP servers (`.mcp.json`)** — `.mcp.json` auto-spawn is Claude Code
  behaviour. The underlying scripts (`scripts/mcp/run_parent_mcp.sh` proxying to
  the cookbook superproject's `pm-daemon` and `gcp-monitor`) work in any harness
  that configures those MCP servers.

## Installing gstack (`garrytan/gstack`)

`gemstack` is retired. The canonical source for `gstack` skills is
[`garrytan/gstack`](https://github.com/garrytan/gstack):

```bash
# Fresh install, from any directory (skip cloning if this checkout exists):
git clone --single-branch --depth 1 https://github.com/garrytan/gstack.git ~/.claude/skills/gstack

# From either a new or existing gstack checkout, choose one host option:
cd ~/.claude/skills/gstack
./setup --host agy     # Antigravity CLI (agy)
# Or: ./setup --host auto    # every detected agent on the machine
./setup --status
```

A bare `./setup` links only gstack's Core-10 skills since v1.106.4.0. Add
`--pack full` to link the rest, which the routing below needs for
`document-release` and `retro`.

## Skill loading by harness

- **Antigravity (`agy`):** `./setup --host agy` installs global skills at
  `~/.gemini/antigravity-cli/skills/gstack-*/SKILL.md` (prefixed with `gstack-`
  so `/gstack-plan-*` does not collide with Antigravity's built-in `/plan`).
  Project skills in the superproject live under `.agents/skills/<name>/SKILL.md`.
  Load a skill by reading its `SKILL.md` with `view_file` (read remaining line
  ranges if truncated at 800 lines). Translate Claude tool names in skill docs
  to Antigravity tools:
  - `Bash` → `run_command`
  - `Read` → `view_file`
  - `Write` → `write_to_file`
  - `Edit` → `replace_file_content` (or `multi_replace_file_content` for multiple blocks)
  - `Agent` → `invoke_subagent`
  - `AskUserQuestion` → `ask_question`

  Tool names follow the [official supported-tools list](https://antigravity.google/docs/hooks#supported-tools).

- **Gemini CLI (`gemini`):** Reads `GEMINI.md` and loads skills from
  `~/.gemini/skills/` and `.agents/skills/`. In GitHub Actions
  (`run-gemini-cli`), `GEMINI_CLI_TRUST_WORKSPACE: 'true'` is required.
- **OpenCode:** Loads skills from `.opencode/skills/` and
  `~/.config/opencode/skills/` via the `skill` tool.
- **Capy (cloud threads):** the project Setup installs gstack on every machine
  with upstream's Capy installer (checkout at `~/.local/share/gstack`), so do
  not clone it again. Capy lists skills only from a repository's
  `.agents/skills/` or `.claude/skills/`, Capy Drive, and plugins, so the gstack
  skills are not in its skill list. Before a gstack workflow, read upstream's
  Capy entrypoint in the checkout,
  `~/.local/share/gstack/capy/skill/gstack/SKILL.md`, and follow it. It names
  what to load for each workflow: `ship/DRIVER.md` for `/gstack-ship` and
  `autoplan/DRIVER.md` for `/autoplan`, both in the checkout, and for the others
  `~/.claude/skills/<name>/SKILL.md` (Claude models) or
  `${CODEX_HOME:-$HOME/.codex}/skills/gstack-<name>/SKILL.md` (GPT models;
  `gstack-ship` keeps its single prefix there,
  `${CODEX_HOME:-$HOME/.codex}/skills/gstack-ship/`). Refresh and certify the
  checkout first, from the repository directory, with
  `GSTACK_CAPY_ROOT="$HOME/.local/share/gstack" bash "$HOME/.local/share/gstack/capy/skill/gstack/scripts/install.sh" --for <skill>`.
  The bootstrapper prints `GSTACK_LAUNCH_FILE`; because each Capy Bash call
  starts a fresh shell, source that file in every call that runs a gstack
  command (`docs/capy-install.md` in the checkout).

## Skill routing

When the user's request matches an available skill, load it as your FIRST
action (`skill` tool in OpenCode, `view_file` on the matching `SKILL.md` in
Antigravity, `read_file` in Gemini CLI, or in Capy the entrypoint named above
and then the file it points to):

- Product ideas, "is this worth building", brainstorming → `office-hours` (`/gstack-office-hours`)
- Ship, deploy, push, create PR → `gstack-ship` (`/gstack-ship`)
- QA, test the site, find bugs → `qa` (`/gstack-qa`)
- Code review, check my diff → `review` (`/gstack-review`)
- Update docs after shipping → `document-release` (`/gstack-document-release`)
- Weekly retro → `retro` (`/gstack-retro`)
- Architecture review → `plan-eng-review` (`/gstack-plan-eng-review`)

## Editing this file

Add something here only if it is **false or inapplicable for Claude Code**.
Anything true for every agent belongs in [`CLAUDE.md`](./CLAUDE.md).
