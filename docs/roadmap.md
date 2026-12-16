# Roadmap

Diakonos targets Linux x86-64. The milestones below describe proposed
checks for the experimental build. A fresh installation and end-to-end
desktop workflow still need verification.

## 1. Reproduce the desktop build

Follow the [build guide](build.md) on a clean machine. Verify the installed
files, launch the IDE, open a repository and reopen it after a restart.
Exercise the development and stable channels side by side, then restore
a previous installation and confirm that it starts.

## 2. Recover a managed session

Provision a fresh local Incus environment and import a disposable repository.
Start both agents, detach their tabs and restart the IDE. Confirm that each
terminal reconnects to the intended conversation and accepts input and
resize events. Exercise Stop Project and restore a local snapshot. Compare
the restored files with the snapshot and verify that the original checkout
is unchanged.

## 3. Verify review and integration

Start with one author and one reviewer on a single issue. Confirm that both
acknowledge the same criteria after reconnecting. Change the criteria and
the submitted commit in separate trials. Each change should invalidate
the previous approval. Interrupt integration and verify that recovery
records exactly one merge.

Then run two issues against the same repository. Check that approvals stay
with their issue and that a conflict preserves both worktrees. Additional
reviewers per issue need a rule for whose approval authorizes integration.

Scheduled dispatch has a separate recovery limit. After a reboot, the
[queue watcher](../src/runtime/diakonos-product-run.py) requires an explicit
`resume`. By default, a dispatch more than 15 minutes late is marked missed
and needs rescheduling.

## 4. Exercise the browser in a development session

Open a local application in the browser editor. Verify profile separation,
keyboard and pointer input, resizing and reconnect behavior. Repeat under
memory pressure and check that the user can recover the browser without
interrupting an agent terminal.

## Further work

Evaluate IDE-backed symbol search against a repository with concurrent
worktrees. Measure indexing cost and check which checkout supplies each
result. Remote execution and macOS support need separate validation of
terminal attachment, filesystem access and browser isolation.

See [architecture](architecture.md) for component boundaries and source links.
