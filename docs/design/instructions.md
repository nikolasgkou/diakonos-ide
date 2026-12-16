# What reaches an agent session?

A repository can give Claude Code and Codex the same task while the two tools load different guidance. An early marker experiment put recognizable text in repository files, personal settings and the launch prompt. Both agents saw the launch text. Claude skipped machine-level guidance in that configuration. Codex still saw personal instructions and skills. The Codex probe reproduced selected flags only.

## The managed launch path

The [environment controller](../../src/runtime/diakonos-env.py) takes an instruction snapshot when it starts a stopped managed environment. It appends available layers in this order.

| Layer | Source | Purpose |
| --- | --- | --- |
| Product | [agent-instructions.md](../../src/runtime/agent-instructions.md) | Worktree, readiness and build protocol |
| Common | `instructions.md` | Defaults for this installation |
| Profile | `profiles/<profile>/instructions.md` | Shared conventions for a group of projects |
| Project | `projects/<key>/instructions.md` | Local guidance for one enrollment |

The last three paths are relative to the Diakonos configuration directory. Text is concatenated. Contradictions can survive, so inspect the effective text when debugging. The [MCP selector](../../src/runtime/diakonos-mcp.py) instead replaces a server by name at each layer. A later entry with `{"enabled":false}` removes that server from the active set.

The controller hashes the serialized selection, records the revision on the environment and verifies it when loading. The [launcher](../../src/runtime/diakonos-agent.py) adds channel, task and review instructions and renders the result for each CLI. Repository guidance can also enter through the CLI's own discovery rules. A matching snapshot proves which product configuration was selected. It cannot prove identical model context.

## Reproduce the marker experiment

Use a disposable project and synthetic markers. Assign a different marker to each layer, each repository instruction file and the host defaults. Run both providers in the same managed project and compare the selected revision, the generated launch text and the markers each provider reports. Then change one project marker, detach, reattach and repeat after stopping and starting the environment. Record the provider versions and distinguish launch evidence from model responses.

## Open design work

A proposed inspector would show the origin of each instruction and flag contradictions before launch. Applying an edit to a running session needs a separate restart and resume policy. An import assistant could propose a reviewed change to remove duplicated project guidance. Automatic repository rewrites and live instruction propagation remain outside this design.
