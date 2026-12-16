# Should two agents share a language server?

**Decision pending.** Two worktrees can contain different definitions of the same symbol. An index that answers from the wrong checkout can return a plausible, incorrect result. Shared project memory and branch-specific code intelligence therefore need separate tests.

## Evidence from the prototype

The experiments used a Serena development build at `7f7d6245` and synthetic clients. The figures below describe individual runs and workload sizes. They are unsuitable for sizing the complete IDE.

| Experiment | Observation |
| --- | --- |
| Memory tools only | About 90 MB for one process |
| Python, tiny project | About 236 MB across four processes |
| Python, medium project, two agents | 1.2 to 1.4 GB |
| Java, small project, two agents | About 3.3 GB |
| Two independent writers editing one memory | 5 of 3,000 edits lost despite success responses |
| Four writers under stress | 904 of 2,000 edits lost |
| Shared memory service, one trial | About 107 MB and 0 of 3,000 edits lost |
| Cold restart after idle stop | 3 to 8 seconds for Python and 39 seconds for Java |

No torn files appeared in the concurrency run. A complete file can still silently overwrite another writer's update. Count acknowledged operations against the final contents. File integrity alone misses this failure.

## Thirteen decisions to settle before integration

| Decision | Proposed experiment or acceptance condition |
| --- | --- |
| 1. Role | Start with memory tools. Measure the incremental benefit of symbol tools. |
| 2. Sharing | Read one project note from both worktrees. Deny a different project access. |
| 3. Concurrency | Repeat the single-writer service trial under contention, crash and replay. Check every acknowledged edit. |
| 4. Storage | Keep state outside Git. Verify a clean working tree after onboarding and shutdown. |
| 5. General knowledge | Make shared guidance read-only for project agents and test attempted edits. |
| 6. Instructions | Compare the effective launch text with the [instruction map](instructions.md) and measure added tokens. |
| 7. Onboarding | Run the import twice and check for duplicate notes and repository changes. |
| 8. Code backend | Give the same symbol different definitions on two branches. Check definitions and references after edits on each. |
| 9. Execution boundary | Verify service lifetime, authentication and isolation from other projects and local processes. |
| 10. Reporting | Inspect what leaves the guest with telemetry and dashboard features disabled. |
| 11. Upstream | Pin a reviewed version and document each change needed for correctness. |
| 12. Delivery | Test offline startup, upgrade and rollback with populated state. |
| 13. Adoption | Repeat with both native clients in a managed environment on a large project before enabling a default. |

A shared read-only base index saved roughly 29 to 39 percent in a follow-up experiment but returned incorrect results near edits. A smaller Java heap saved about 690 to 800 MB per server in the measured workload. The next comparison should measure memory, response latency and branch correctness together.
