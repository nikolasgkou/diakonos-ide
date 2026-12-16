# Architecture

A session is an IntelliJ project window. The platform manages editor tabs,
splits and window layout. Diakonos adds agent terminals, a browser editor
and a Sessions tool window. A terminal can detach while its process keeps
running, so window state and process state have separate owners.

## Where the code lives

| Component | Responsibility |
| --- | --- |
| [Product](../src/product/) | Defines the distribution, bundled modules, branding and build target. |
| [Agents](../src/modules/agents/) | Presents terminal tabs, session status, browser frames and input. |
| [Supervisor](../src/modules/supervisor/) | Connects project events to environment lifecycle, agent state, worktrees and Git integration. |
| [Runtime](../src/runtime/) | Runs services and command-line helpers for environments, terminals, collaboration, builds and browser control. |

The [build](build.md) overlays these sources on pinned upstream checkouts.
Keep changes to upstream code in [patches](../patches/) so developers can
inspect them separately when updating the platform.

## Opening and closing a project

[Import](../src/runtime/diakonos-import.py) copies a Git working tree into
an independent Btrfs volume. Pause writes during import. Subsequent edits
in the imported project belong to that copy.

For a managed project, the [environment helper](../src/runtime/diakonos-env.py)
starts an existing stopped Incus instance when the project opens. Starting
an agent is a separate action. The [agent service](../src/runtime/diakonos-agent.py)
maintains the terminal connection across editor detaches.

| Action | Result |
| --- | --- |
| Close the project window | Running agents and the environment stay active. |
| Stop Project | The environment stops and project data persists. |
| Reboot the host | The environment stays stopped until the project opens again. |

## From a worktree to a merge

Separate worktrees let agents edit the same repository concurrently.
Integration happens at a specific commit.

1. An agent runs [diakonos-ready](../src/runtime/diakonos-ready.py) or a
   user chooses **Integrate now**. The request identifies the commit to merge.
   Later commits need their own request.
2. When cross-review is enabled, the [collaboration helper](../src/runtime/diakonos-collab.py)
   checks the linked reviewer conversation and acknowledgement of the issue
   criteria. Review applies to the submitted revision.
3. [AgentIntegration](../src/modules/supervisor/src/org/diakonos/supervisor/AgentIntegration.kt)
   checks the request and records the merge outcome. During recovery it
   compares the merge parents and Git trailers with the saved intent.
   This lets it recognize a completed merge after an interruption.

## Browser ownership

The [browser service](../src/runtime/diakonos-browser.py) owns a local
browser profile and compositor. The [editor](../src/modules/agents/src/org/diakonos/agents/browser/)
presents captured frames and forwards input. When diagnosing an unresponsive
tab, check service ownership, frame delivery and input handling separately.

See the [roadmap](roadmap.md) for the remaining validation work.
