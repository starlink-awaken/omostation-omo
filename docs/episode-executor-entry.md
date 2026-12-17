---
type: feature
last_updated: 2026-12-17
owner: omo-team
status: proposed (item 110 / e2633, pending non-implementer review)
---

# Episode Executor Entry (`omo ledger episode-*`)

This is the minimal implementation of item 110 (e2633): native ledger entry points for
task/run episodes plus the worker→agent executor authority mapping, with non-implementer
review evidence. It adds three read/write subcommands to `omo_ledger.py` backed by a new
module `omo_episode.py`.

## What was added

| Command | Purpose | Writes |
|---|---|---|
| `episode-create` | Record one `Episode.Decision.v1` for a task/run | 1 event (idempotent replay returns the existing event) |
| `episode-bind` | Bind an existing mandate to an episode (`Episode.Bound.v1`) | 1 event (idempotent replay returns the existing event) |
| `episode-status` | Read decision + bindings + chain verification | none |

`episode-create` requires an **executable** task (status `pending`, `in_progress` or
`review`) under `.omo/tasks/`, and validates the executor mapping before writing:

- `executor_id` must be `agent:<id>` — the agent principal, not a frontend label
- for a local worker backend, `--backend-label pi|oh-my-pi` resolves through the
  registry worker's `frontend_labels` to exactly one admitted worker; explicit
  `--worker-id` must match the label and the mapped agent (`agent:<worker-id>` or
  optional `executor_id`/`agent_id` field) must equal `--executor-id`
- the mapped worker must be `enabled` + `admission_state: admitted`, have a
  transport command and the `omo-worker-origin-ack/v1` ack protocol
- worker provenance is mandatory: `approved_by` must be `principal:<id>`,
  `approval_ref` non-empty, `artifact_sha256` 64 hex chars; missing →
  `worker_provenance_missing`, malformed → `worker_provenance_invalid`
- a bare label without a unique worker mapping fails closed with
  `executor_mapping_missing`
- before writing, active governance run records under `<omo>/workers/runs/*-dispatch.yaml`
  for the same task are scanned read-only: an active claim held by another mapped
  agent fails with `governance_run_conflict`; unreadable records fail with
  `governance_scan_error`

Deterministic episode id: `episode_task_` + sha256(task_id|run_id|request_id)[:20].
The same request replayed is idempotent (returns the existing event, `idempotent: true`);
a **different** decision for the same id fails closed with `episode_decision_conflict`.

`episode-bind` requires the mandate to be active, bound to the same episode, and its
executor/role-context/responsibility to match the episode decision. Cross-episode bind
fails with `mandate_episode_mismatch`; a second, different mandate fails with
`episode_already_bound`.

`episode-status --verify --verifier-id <id> --evidence-ref <ref> [--evidence-ref ...]`
performs read-only non-implementer acceptance validation: `verifier_id` must differ
from the decision provenance `implementer_id` (default: `executor_id`) and every
`evidence_ref` must be a non-empty `scheme:value` reference. Failures return
`verification_rejected` with no ledger write.

The decision payload includes `provenance: {implementer_id, source_ref}`; CLI overrides
are `--implementer-id` and `--source-ref`.

## Design decisions

1. **Native subcommands, not an `append` schema extension.** `append` stays a raw
   event writer; episode semantics (task validation, executor admission, mandate
   matching, idempotency) belong in a dedicated service module with fail-closed
   receipt semantics. One `Episode.Decision.v1` per episode; binding is a separate
   command so a mandate can be granted (and independently inspected) first.
2. **Reuses the existing event log.** Both new event types are rows in `event_log`
   (`payload_json` + `episode_id` column) — no schema change, no new tables.
3. **Reuses existing authority machinery.** `MandateManager` for grants;
   `omo_worker_core` admission checks for the executor mapping. No parallel registry.

## Migration

None required. There is no schema change and no data backfill: old ledgers work
as-is, and the new event types are inert to older readers (unknown event types are
skipped by existing consumers).

## Rollback

The change is pure code addition (one new module + one dispatch/parser addition in
`omo_ledger.py`). Rollback = revert those two files. Events already written remain in
the append-only log; they are inert without the reading commands, and deleting log rows
is prohibited by the append-only invariant — leave them in place.

## Environment note: explicit `--omo-dir`

`find_omo_dir()` (`omo_paths.py:291`) resolves `OMO_ROOT = WORKSPACE_ROOT/.omo`
first, where `WORKSPACE_ROOT` is an import-time constant derived from the package
location (`_MODULE_DIR.parents[3]`). In a nested checkout (worktree root has a
tracked `.omo/`) the resolved root is the checkout, not the caller's cwd — a
sandbox cwd alone never points the command at a synthetic registry. The episode
commands therefore accept `--omo-dir` / the `omo_dir` service parameter: isolated
tests and any out-of-tree invocation must pass it explicitly. In-repo runtime use
against the real workspace registry omits it and gets the declared root.

## Review evidence (isolated r2 worktree, baseline `a07fe3ab`)

- TDD suite `tests/test_omo_episode.py` — 20/20 pass: happy path with
  deterministic id, idempotent replay (`decision_event_id` equality), decision
  conflict, candidate/missing-task rejection, frontend-label resolution/rejection,
  provenance admission, active-claim conflict/corrupt-run scan, non-agent executor
  rejection, bind+status full chain (chain verified, decoded payload, bindings),
  unknown episode/mandate, cross-episode mismatch and non-implementer verify
  accept/reject cases.
- E2E smoke (23/23 pass, CLI subprocess level): happy path, idempotent replays,
  grant→bind→status chain verification, 8 fail-closed negatives, cross-episode
  mismatch. Script: `/tmp/b02-ep-e2e-smoke-r2.sh` (repo-external sandbox, fresh
  temp ledger; passes `--omo-dir` explicitly per the note above).
- Existing suites: `tests/test_omo_ledger.py`, `tests/test_sovereignty_mandates.py`,
  `tests/test_omo_worker_admission_gate.py` plus event-ledger/worker-core/mandate
  suites — 364/364 pass after the three increments.
- Reference-implementation provenance: ported from the r3 isolated worktree
  (baseline `5b46237`); the nine key files (`omo_ledger.py`, `broker.py`,
  `surface.py`, `schema.py`, `mandates.py`, `enforcement.py`, `omo_worker_core.py`,
  `omo_task_schema.py`, `omo_ledger_mandates.py`) are byte-identical between
  `5b46237` and `a07fe3ab`, so the port carries no line-drift risk. Full-suite
  stash-compare was run on r3 (`3233 passed / 55 pre-existing environment
  failures, byte-identical diff, zero new); not re-run on r2.
