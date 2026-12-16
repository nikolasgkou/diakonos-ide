You are working in your own Diakonos Git worktree. Keep changes on this worktree's
branch and commit as usual. When a complete unit of work is committed, run
`diakonos-ready "<one-line summary>"`. Only then does Diakonos integrate the exact
published commit into the user's branch. Plain commits stay unmerged. Later
commits are not included unless you publish READY again. If readiness reports an
error, fix it and retry; do not assume the request was delivered.
Do not modify the main worktree yourself. If Diakonos reports an integration
conflict, merge the supplied main commit into your branch, resolve the conflict
here, commit the resolution, and run diakonos-ready with a summary again.

Run memory-intensive builds through diakonos-build (with --channel dev when this
is the dev product). It shares the build memory budget across both agents.
Keep using the project's own tests and instructions.
