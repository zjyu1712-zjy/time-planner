# Intent-aware planning workspace

## Accepted behavior

The user approved a TickTick-first planner with optional Apple inputs and destinations. External writes require an explicit user instruction identifying the action and destination; ambiguous requests and assistant-proposed writes require clarification. Accepting advice never authorizes an external write. Long-term preferences require an explicit request to remember them; a possible preference may be proposed for saving. Temporary background needs an expiry. Personal state remains outside the public repository.

The assistant maintains drafts and acceptance state, displays today/current Monday–Sunday week across selected sources, supports accepting numbered suggestions, undoing the last local plan change, and suppressing a suggestion until the end of the user's local day. Suppression does not hide the underlying real task or change its completion status. A passed time never implies task completion.

## Architecture

Keep `advise` a pure read-only function. Add a private JSON workspace and a pure overview builder; neither invokes native apps or network tools. Host connectors continue to read actual applications and perform explicitly requested writes. The workspace is local to this machine, not cross-device memory. Use the existing global `--state-dir` (default private TimePlanner application-support directory), with a separate workspace file and lock; read-only commands must not create it. Files are 0600, the directory 0700; mutations are locked and atomic, corrupt state fails visibly.

CLI additions: `workspace --input PATH [--now RFC3339]` and `overview --input PATH --period today|week [--now RFC3339]`. Dispatch before native Runtime construction. Both output JSON; overview is read-only. Reject workspace, draft and overview schemas in native `apply` before Runtime construction.

Module interface: `planner_workspace.workspace_command(state_dir, request, now=None) -> dict`; `planner_workspace.read_workspace(state_dir) -> dict`; `planner_workspace.active_workspace(state, now, timezone) -> dict`; `planner_overview.generate_overview(value, workspace, period="today", now=None) -> dict`. Raise `planner_core.PlannerError` for invalid inputs. `now` is an aware datetime; timezone is IANA and required in mutation input or overview input.

## Workspace command contract

Input schema `time-planner.workspace-command.v1`, `action`, `timezone`. The module implementer may add validated optional fields and must document final JSON examples.

- `context.put`: `kind` background|preference, `text`; background requires `expires_at`; preference requires `remember:true` and nonempty verbatim `instruction`. Optional `id` updates a known entry. Background can include a definite `busy_start`/`busy_end`; uncertain plans stay text. No inferred permanent preference.
- `context.remove`: `id`.
- `recall` accepts an optional offset-bearing `at` (default now) and exact `scene`. It returns `matches`, fixed `busy` intervals containing that instant and `overridden_ids` without consent text, draft history or external receipts. It never creates the workspace.
- `patterns` accepts only the supplied `observations` as evidence. Each has `at`, `activity`, `source` and optionally `scene`. Only actual observations and corrections within the last 28 days count, at most once per activity, scene and local date. The result contains `candidates` with `needs_confirmation:true`. This action neither reads nor writes workspace state.
- `review` is a read-only check for one unresolved activity decision. Supply all `targets` in priority order, each with `at`, optional exact `scene` and optional Boolean `needs_decision` (defaults to false). Only `actual` or `correction` observations with `basis:"self_report"` qualify. The host must verify that the person explicitly described the activity and its setting. The command cannot verify provenance independently. The first eligible target with exactly one applicable candidate returns `candidate`, otherwise it returns null. It skips past instants, matched activity rules, fixed busy times and accepted timed blocks valid at that instant. The host excludes decisions already addressed or declined in the conversation, checks other commitments, and skips preference questions if a safe default exists. A candidate neither authorizes a write nor proves availability.

Both actions ignore `planned`, `accepted`, `checked`, `chat_timestamp`, `calendar`, `focus_timestamp` and `inferred` sources. The optional observation `basis` can be `self_report`, `timestamp` or `inferred`. The latter two never count, even on records marked `actual`. Only raw `patterns` analysis accepts legacy observations without a basis.

### Other workspace actions
- `draft.put`: `title`, `expires_at`, `items` in displayed stable order; each item has `title`, optional `source` {provider,id,project_id} (project_id is required for TickTick), optional `start`/`end` or `date`. Generate draft/item IDs and preserve numbered ordering. Every item starts suggested.
- `draft.select`: `draft_id`, `numbers` unique 1-based displayed numbers; the complete selected set becomes accepted and remaining items suggested. It only updates the private plan. Reject expired drafts and invalid selection without partial writes. Optional `dismiss_numbers` applies same-day suppression atomically alongside selection, creating one undo entry for a compound user instruction.
- `draft.dismiss`: `draft_id`, `numbers`; suppress by source identity (or normalized title when unsourced) until next local midnight, across regenerated drafts. The external task remains visible.
- `undo`: revert last local draft mutation (put/select/dismiss), never execute an app action. Keep recent bounded local history; never roll back preferences when asked to undo an arrangement. If the change has externally saved bindings, report them as external follow-up without claiming those records were undone.
- `external.record`: record the result of an explicitly instructed host write, with `instruction`, `provider`, `operation`, `status` saved|unknown|failed, `external_id` when saved, optional `project_id`, `draft_id` and `item_id`. It is a receipt, not a request executor. Unknown outcomes are not safe to retry. Keep these receipts outside undo snapshots.
- `show`: read active state; no directory creation.
- `prune`: explicitly discard expired background, drafts and suppressions from the local store and undo snapshots. Every successful local mutation also performs this cleanup; preferences and external receipts remain. There is no background deletion daemon.

`active_workspace` returns `background`, `preferences`, `accepted`, `suggestions`, `suppressed` and related source identifiers. Entries carry draft_id/item_id/number where applicable. Expired background/drafts are inactive; unaccepted drafts do not become overdue tasks. Suppression expires at midnight in the command timezone, including DST. Read-only views immediately stop using expired records. Disk cleanup occurs on `prune` or the next successful local mutation, including expired entries in undo snapshots; this is ordinary local deletion, not a claim of secure erasure or deletion from independent backups.

## Context matching

Optional context fields are `topic`, `scope` and `gap_minutes` (integer 0–1440 with topic `break`). A fixed busy interval cannot carry those fields. An omitted scope is global. A nonempty scope intersects any specified `weekdays` (ISO 1–7), `scene`, inclusive `from_date` and `through_date`, and paired `start_time` and `end_time` (HH:MM, half-open). Overnight rules use the starting date in the rule's timezone. Contexts must be valid at query time and at the target time. A temporary exception wins over a confirmed preference on the same topic. More specific scene, date, time and weekday conditions then win, followed by the latest update. Independent untagged records remain available. Text edits retain existing conditions and require fresh consent for preferences.

The private workspace must reside outside Git and the installed skill. The general overview omits scoped records and consent fields. `scoped_context_count` counts records with conditions regardless of the target date. See [personalization examples](../skill/references/personalization.md).

## Overview contract

Input schema `time-planner.overview-input.v1`, `timezone`, `sources` array, `items` array. Source entries use `provider` (ticktick|apple_calendar|apple_reminders), `status` (ok|error|unavailable), `captured_at` for successful reads, `complete`, `scope`. Group list scopes under each provider before constructing input. Missing providers must be shown as unread, not as successfully empty. Retain partial scope and stale captures (>24h), reject future captures beyond 5 minutes.

Items: `provider`, `id`, `project_id` (required for TickTick, optional otherwise), `kind` (task|event|reminder), `title`, `status` (open|completed|cancelled); optional timed `start`/`end`, all-day event `start_date`/`end_date` (exclusive end), `planned_date`, confirmed `due` or `due_date`. TickTick unconfirmed dates belong in planned_date, not due/due_date. Preserve provider identity; deduplicate exact duplicates and fail conflicting duplicates; no title-based merge of external records. Only accept items whose source was read successfully.

Output groups: `fixed` (overlapping calendar events), `tasks` (scheduled/due/overdue task obligations in the period), `reminders`, `backlog` (undated external tasks), `accepted`, `suggestions`, `resolved` (local plans whose source is already completed/cancelled), `background`, `preferences`, `sources`, `warnings`. Read active workspace through the module interface and filter local time blocks to the chosen period. Retain accepted suggestions separately from underlying task records as linked plan entries, not duplicate new tasks. Events spanning midnight and all-day exclusive ends must be correct. Suppression removes only suggestions; source tasks remain. Unavailable sources must not masquerade as no commitments.

## External writes and undo

Skill instructions map clear user requests to connector tools (TickTick) or supported native CLI operations (Apple). Inspect exact tool schemas before unfamiliar calls. Do not copy task records across apps to create a reminder or calendar block. The standalone calendar path supports explicitly requested timed one-off events without an intermediary reminder; see [standalone calendar contract](standalone-calendar-contract.md). Existing task-linked blocks retain their separate API. A TickTick task remains in TickTick when an execution event is explicitly created; no automatic cross-source completion or rescheduling is implied. Unsupported all-day/recurring/invitation/other-calendar operations need a concrete limitation rather than fabricated success. External undo identifies the actual operation and reads current app state first; ambiguous or destructive unrelated effects require clarification. Local undo output must say it did not mutate apps.

## Validation

Synthetic fixtures only. Test preference consent, background expiry, stable numbered selection, selection-only local side effects, same-day suppression across drafts, next-day reset, undo and external receipt preservation, file permissions/atomic writes/invalid and concurrent mutations; overview source errors, all-day and overnight boundaries, DST/week boundaries, source identity and no false completion. CLI must not instantiate Runtime, and native apply rejects the new schemas. Preserve existing advice and native tests.
