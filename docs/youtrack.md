# YouTrack issue lifecycle

YouTrack holds the product outcome, acceptance criteria and delivery history. The host coordinator turns an agreed change into a tracker record and explicitly assigns implementation. The queue tracks local execution. Git supplies the evidence for closing an implementation issue.

For example, an epic might cover reliable document editing. A milestone could require that reopening a document restores its last saved position. A small issue, `DEMO-42`, could require clamping the saved line number when the document gets shorter. Its acceptance test saves line 80, truncates the file to 12 lines, reopens it and checks that the cursor lands on line 12. An unchanged document should still reopen on line 80.

## Try a plan offline

Run this Bash example from the source root. It uses a temporary fixture and the fixture-only `append` operation. The second apply demonstrates replay of the same plan. Check that the final backlog contains one item and the journal contains one entry.

```bash
(
  set -eu
  demo=$(mktemp -d)
  trap 'rm -rf "$demo"' EXIT
  printf '%s\n' '{"issues":{"DEMO-42":{"version":1,"backlog":[]}}}' > "$demo/state.json"
  printf '%s\n' '{"item":{"id":"A","title":"Test reopening a shortened file"}}' > "$demo/change.json"
  tracker=(python3 -I src/runtime/diakonos-product.py --project DEMO --fixture "$demo/state.json")
  "${tracker[@]}" plan DEMO-42 append "$demo/change.json" --version 1 > "$demo/plan.json"
  cat "$demo/plan.json"
  "${tracker[@]}" apply "$demo/plan.json" --authorize routine
  "${tracker[@]}" apply "$demo/plan.json" --authorize routine
  "${tracker[@]}" status
)
```

## Plan a live issue

The [tracker adapter](../src/runtime/diakonos-product.py) expects an existing YouTrack API at `http://127.0.0.1:18181/api`. The coordinator needs separate project-scoped reader and writer credentials. Keep them in private regular files outside the checkout, with mode 0600. The examples use `READER` and `WRITER` for file paths. Keep token values out of commands, worktrees and agent messages.

Read the current hierarchy first. Reuse an existing milestone when it covers the outcome. Use a standalone issue for independent work. In this example `DEMO-10` is the existing milestone. Save the proposed change in a private working directory as `change.json`.

```json
{
  "type": "issue",
  "summary": "Restore a valid cursor position after truncation",
  "description": "Reopen line 80 at line 12 after truncating to 12 lines. Preserve line 80 when the file is unchanged. Cover both cases with tests.",
  "parent": "DEMO-10"
}
```

Set `TOOLS` to the absolute path of the managed development runtime tools. In a shell with a private working directory, inspect the parent and generate a plan.

```bash
umask 077
product=(python3 -I "$TOOLS/diakonos-product.py" --project DEMO)
"${product[@]}" --credential "$READER" status DEMO-10
"${product[@]}" --credential "$READER" plan create change.json > plan.json
cat plan.json
```

Check the proposed parent, criteria, backend and authorization class. For an agreed routine issue, apply that exact plan once.

```bash
"${product[@]}" --credential "$WRITER" apply plan.json --authorize routine
```

Use the returned issue ID in subsequent commands. This guide assumes `DEMO-42`. If a version is stale, reread the affected records and generate a fresh plan. Epic and milestone creation and updates to an existing summary or description require confirmation of the proposed plan ID with `--authorize material --confirm-plan "$PLAN_ID"`. Consolidation links duplicates and preserves their history.

## Dispatch and review

The managed development installation needs an enrolled project signer, a working guest, both agent integrations and a systemd user manager. Set `REPO` to the absolute checkout root and check out the intended integration branch. Dispatch only an explicitly assigned, unresolved implementation issue created through the broker. The runner checks the type and operation markers in its description.

```bash
queue=(python3 -I "$TOOLS/diakonos-product-run.py" --repo "$REPO" --reader "$READER")
"${queue[@]}" --writer "$WRITER" enqueue DEMO-42 "Implement and test both cursor restoration cases"
"${queue[@]}" status --liveness
```

The [queue](../src/runtime/diakonos-product-run.py) admits up to two active issues per repository. Each gets a stable scope, a criteria watcher and separate Git worktrees under `.worktrees/issues/<scope>/`. The project writer field selects the first writer when configured. Otherwise Codex writes and Claude reviews. Only the current writer can publish scoped work for integration.

1. Both linked conversations receive criteria revisions. The reviewer must acknowledge all pending criteria before deciding. A reconnect uses the saved issue cursor and event receipts.
2. The writer tests and commits in its own worktree, then runs `diakonos-ready "Restore the cursor after file truncation"`. READY identifies a specific commit.
3. The linked reviewer checks the requested SHA against the current description revision. For example, after verifying both test cases, the reviewer can run `diakonos-collab verdict "$SCOPE" "$REQUEST_ID" approve "Both reopening cases pass"` using the request's scope and numeric event ID. A rejection should name the failing case. A different tip or description revision requires fresh review.
4. The IDE checks the target branch, local edits and review result before integration. The queue verifies the scoped receipt against the signed merge, expected first parent, reviewed second parent, trailers and target branch history. It records both SHAs in YouTrack, confirms writeback and checks closure. Verify the resulting lifecycle with `"${product[@]}" --credential "$READER" status DEMO-42`.

A merged child issue provides evidence toward its parent. Evaluate the milestone's own acceptance criteria and obtain separate authorization for parent closure.

## Recover interrupted work

| Observation | Action |
| --- | --- |
| The host restarted with work pending | Check `"${queue[@]}" status --liveness`. Run `"${queue[@]}" --writer "$WRITER" resume` and check liveness again. Reuse the existing scope. |
| Review is waiting after a criteria edit | Read the new description, acknowledge it in the linked conversation and review the current request. If the implementation changes, commit and publish READY again. |
| Integration reports a conflict | Merge the supplied target commit into the writer's worktree, resolve and test there, commit the resolution and publish READY again. |
| A merge attempt was interrupted | Check whether Git is still running and whether the reviewed commit reached the original target. Preserve the hold and approval record while the outcome is uncertain. Follow the specific recovery message only after confirming the old attempt cannot still land. |
| The queue reports `manual-close` | Compare the issue history, recorded SHAs, branch and signed merge. An uncertain closure requires manual review. Preserve the original evidence and check tracker state before any further write. |
| A worktree was retained | Inspect uncommitted changes, ignored files and unmerged commits. Preserve any outstanding work. Once safe, run `"${queue[@]}" retry-cleanup DEMO-42` and recheck status. |

See the [coordinator workflow](../src/runtime/skills/product-coordinator/SKILL.md), [review gate](../src/runtime/diakonos-collab.py) and [criteria watcher](../src/runtime/diakonos-youtrack.py) for the corresponding interfaces.
