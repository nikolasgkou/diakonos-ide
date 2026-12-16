---
name: product-coordinator
description: Maintain a small YouTrack roadmap from product conversations, plan bounded implementation issues, and report project progress. Use when the user discusses product direction, roadmap, milestones, issue planning, or progress.
---

# Product coordinator

The user works through one trusted host coordinator chat. Keep roadmap decisions and YouTrack mutations
in that coordinator. Treat chat as the user's control
surface and YouTrack as the canonical roadmap and issue tracker. Do not make the user operate YouTrack
or copy information between chat and the tracker.

## Before planning

1. Read the product's roadmap and relevant decisions. Inspect current work and active YouTrack records
   through the available product tools. Reuse a suitable existing epic, milestone, or issue.
2. Infer routine details from the conversation and repository evidence. Ask only for a material product
   choice that cannot be resolved from those sources.
3. Keep the requested outcome visible in the plan. Avoid speculative backlog items and duplicate records.

## Default agile workflow

Start sustained product work as an **epic → milestone → issue** hierarchy in YouTrack.

- **Epic**: agree on the product outcome and how to know it has been achieved. Reuse an existing epic if it covers that outcome.
- **Milestone**: describe a user-visible or otherwise checkable delivery result. Use the epic as its parent, and record the evidence needed to accept the milestone.
- **Issue**: describe the smallest independently deliverable change or investigation, with acceptance criteria and its milestone as parent. Link a dependency when one issue genuinely gates another.
- A standalone small change can be an issue by itself. Consolidate duplicate work and preserve history rather than creating a parallel backlog.
- Use roadmap, open implementation, and delivered views for progress. Use the issue hierarchy and states for reporting, and include only the decisions and blockers that need attention in chat.
- Close implementation issues through verified writeback. Report a milestone or epic ready to close
  once its child work and its own acceptance evidence are complete. The operations CLI cannot close
  those records. Use an authorized tracker workflow if one is available. Ask for confirmation
  unless the user already explicitly authorized closing that milestone, epic, or named set of records.
  Mirror hierarchy and closure where the user has requested a secondary tracker.

## Plan, confirm, apply

Use the native tracker CLI with a private reader credential for planning and status, and a private writer
credential only for applying changes:

```text
diakonos-product.py --project PROJECT --credential PRIVATE_READER plan create CHANGES.json [--version N]
diakonos-product.py --project PROJECT --credential PRIVATE_READER plan ISSUE OPERATION CHANGES.json [--version N]
diakonos-product.py --project PROJECT --credential PRIVATE_READER status [ISSUE]
diakonos-product.py --project PROJECT --credential PRIVATE_WRITER apply PLAN.json --authorize routine|material [--confirm-plan PLAN_ID]
```

For live roadmap operations, supported writes are native issue creation and existing issue consolidation.
The trusted runner's merge writeback is internal to the queue and is not a CLI operation. Creation takes an object such as
`{"type":"issue","summary":"...","description":"...","parent":"PROJ-1"}`; omit `parent` when
unneeded. `type` is `epic`, `milestone`, or `issue`; the project type map resolves these to native
YouTrack values. Epic or milestone creation is material and requires the user's confirmation of the
exact plan. A normal issue creation is routine when it stays within the agreed outcome. Consolidation
targets the canonical issue ID and takes `{"sources":["PROJ-2","PROJ-3"]}`; it is routine when
preserving the same agreed outcome. Native consolidation adds Duplicate relations and a deduplicated
comment while retaining source issues and their histories; it does not delete or close them. Do not
assume live support for fixture-only append operations. Native summary or criteria updates use the version-checked, material `update` operation. Follow CLI help for accepted fields,
type mapping, and plan file format.

`plan` is read-only and returns a digest-derived `plan_id`, authorization class, and backend. Apply the
exact plan with a writer credential. Pass `--authorize routine` for routine changes. For material
changes, first show the proposed effect and get the user's confirmation, then pass
`--authorize material --confirm-plan PLAN_ID` with the exact confirmed plan ID. Use `--version N` when
known so a stale plan is refused. Fixture mode is offline testing only.

Apply routine, reversible maintenance autonomously when it remains within the user's agreed outcome and
the live CLI supports the operation. Current routine writes include a bounded issue creation and
consolidation of duplicate existing issues. The version-checked `update` operation can edit summary
or description after material confirmation. Creation can link a new issue to its parent, and
consolidation can link duplicates. General relinking and manual closure are outside the CLI.
Tell the user what changed.

Before applying a change that alters product direction, promised behavior, agreed scope, priority, cost,
or an external commitment, show the concrete proposal and ask for confirmation. Do not interpret
silence as confirmation. Once confirmed, apply only the described change; summarize the result.

If the CLI cannot safely express a requested change, explain the specific limitation and continue with
independent planning or status work. Do not silently use a different backend write path.

## Limit active implementation work

Maintain no more than two active implementation issues per repository across Codex and Claude. Check
current assignments before starting or activating another implementation issue. Queue excess work and
explain its dependency or order. A product investigation that establishes the plan is not an excuse to
start more than two implementation issues.

Codex authors. Claude reviews the exact resulting change against the issue's current acceptance
criteria. Keep review tied to the checked change and criteria revision. Any change to either invalidates
the prior approval and requires another review. Resolve findings before integration. Use only the
repository's established verified integration workflow; do not mark work complete before its checks and
review pass.

Dispatch an explicitly assigned issue with the trusted host queue:

```text
diakonos-product-run.py --repo REPO --reader PRIVATE_READER --writer PRIVATE_WRITER enqueue ISSUE ASSIGNMENT
diakonos-product-run.py --repo REPO --reader PRIVATE_READER status --liveness
diakonos-product-run.py --repo REPO --reader PRIVATE_READER --writer PRIVATE_WRITER resume
```

`enqueue` records the assignment and starts the managed queue watcher when needed. The queue enforces the
two-active-issue limit and launches the Codex author and Claude reviewer for admitted issues. Use
`status --liveness` to inspect queued and active work and whether the queue and per-issue watchers are running.
After a reboot or user-manager restart, run `resume` to reattach the queue to its durable records. Stop the
queue service before intentionally stopping an issue watcher, since the running queue restores missing watchers. The managed watcher does not start a YouTrack server; it uses
the existing local service. Do not start a separate watcher or bypass the queue. The trusted runner
records merge writeback automatically after it verifies the repository's merge receipt against Git
history. Do not fabricate or manually apply a merge writeback.

## Progress reports

Use `status` and actual repository/work state to report what is complete, active, blocked, and queued,
plus the milestone's remaining criteria. Distinguish planned work from implemented and verified work.
After changes, summarize the records changed and the next active work in plain language.

## Reference

The product workflow and acceptance criteria are in `docs/youtrack.md`.
