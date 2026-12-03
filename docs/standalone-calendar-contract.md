# Standalone Apple calendar events

## Authorized scope

Add explicit standalone event creation/update/deletion in the dedicated iCloud calendar 时间规划·安排 without creating or reading reminders, needing reminder permission, or requiring a reminder list. User instructions are still required for writes; advice and local draft acceptance never authorize them. No real app records are created as part of implementation or tests. Existing task-linked block workflows remain compatible.

## Native contract

New actions: `authorize-calendar`, `setup-calendar`, `calendar-snapshot`, `calendar-apply`. Authorization requests only event full access. Setup creates/finds only the owned iCloud calendar; require one writable, unambiguous iCloud destination and never silently fall back to another provider. Snapshot requires only event access and returns events, calendar metadata, plan_calendar_id, captured_at, scope:"calendar_only". Do not include a fake empty reminders array: legacy task planning must not mistake this snapshot for a complete task read.

`calendar-snapshot` request uses start/end RFC3339 and optional calendar_ids; response matches event fields available in ordinary snapshots.

`calendar-apply` takes `operation` (exactly one), `expected_plan_calendar_id` (required), optional `calendar_ids` (for conflict checks). It returns `results:[{op,event_id,id,status}]`, local_only:true, and no task/reminder result. Request fields must be strict; never allow task/block operations or task_id. No implicit setup or authorization within apply.

Operation forms:
- create_event: event_id (stable logical ID), title, start/end (RFC3339), optional id for bound replay, notes/location strings, timezone IANA, alarm_minutes integer 0..10080 or null. Default no alarm; no unexpected notification. An existing same logical event with identical requested fields is unchanged; changed contents are a conflict, never an implicit update. An explicit native ID that went missing must not permit recreation.
- update_event: event_id, id, expected_fingerprint required. Mutable fields title, start/end (paired), notes/location (null clears), timezone, alarm_minutes (null removes). Omitted mutable fields preserve current values, including phone-created alarms. Require at least one mutable field.
- delete_event: event_id, id, expected_fingerprint required; no mutable fields. Missing identified event is an idempotent no-op, but a mismatched existing native ID must not be touched.

Standalone metadata has kind:"standalone_event", event_id, saved_start/saved_end; no task_id/block_id. Native snapshots expose standalone:true and event_id on these events; keep managed:false for task-block engine compatibility, task_id/block_id null. They are normal busy commitments to legacy scheduling and are never removed by reminder completion/reconciliation. Include notes, location, timezone and alarm signatures in standalone fingerprints, plus recurrence/attendee-relevant state so unsupported phone edits cannot be silently overwritten. Do not mutate recurring/detached/all-day or invited events in this initial timed one-off implementation. Do not modify already-started events; exact create replay remains unchanged.

Conflict checks run natively immediately before save. Reject overlap with actual busy events except self; no automatic moving/rescheduling. Validate start<end and future event start; specified alarms must also be future. alarm_minutes:null/omitted on create means no alarm. Respect the current container ID and native ownership/fingerprint. Preserve notes outside the owned metadata envelope. Never create EKReminder or query reminder lists in this path.

Snapshot identity should remain visible after manual editing. Foreign or task-linked objects cannot be mutated through standalone APIs. Stable ID lookup plus a bound native ID from retained local receipts prevents ordinary retry duplicates. Unbound lookup scans one year back/five years forward plus the requested interval; after moving machines or losing receipts, recover the native ID from a fresh snapshot instead of blindly replaying an old create command. Returned success follows native readback where feasible; if save succeeded but readback failed, include the committed result so callers do not recreate. Unknown outcomes block subsequent native writes until reconciled.

## CLI contract

Add `calendar authorize`, `calendar setup`, `calendar snapshot --start RFC3339 --end RFC3339`, `calendar write --input PATH [--preview]`. calendar write input schema is `time-planner.calendar-command.v1`, nonempty `instruction` containing the actual explicit user instruction, `operation`, `expected_plan_calendar_id`, optional `calendar_ids`. Operation mirrors the native forms. Reject unknown fields and malformed/ambiguous commands before creating native Runtime. A nonempty instruction is an audit record, not machine proof of semantic authorization; the skill must ground it in the user message.

Preview validates and returns the proposed operation only, without Runtime, app calls, state directories, or receipts. It does not certify current conflicts/ownership. write runs under the existing native write lock and receipt protocol with action calendar-apply. Extend timeout/response/pending-write recovery field checks for calendar-apply and setup-calendar. Persist stable event_id and recover/bind native IDs from earlier successful create receipts before retry; never recreate a vanished bound event. Existing unknown pending writes continue to block. calendar-snapshot saves a separate calendar-snapshot.json and labels bounds/calendar selection, never overwrites the complete legacy snapshot. Native apply must reject calendar-command documents before Runtime to prevent accidental routing.

## Skill and documentation

Use skill-creator conventions. Explain explicit user instruction → calendar-only snapshot → one standalone write, with no intermediary reminder. Only initialize/authorize when actually requested/needed for the explicit calendar operation. Ask when title/time/intent/destination is ambiguous. Missing end time requires clarification, not a fabricated duration. Read-only advice stays read-only. After saved result, record external receipt and optional draft association using existing workspace external.record; local acceptance/undo remain separate. True app undo needs fresh native ID/fingerprint and explicit target, never a local undo masquerading as deletion.

Initial scope: timed, non-recurring events in the dedicated iCloud calendar, optional notification, notes and location. Ordinary existing calendars remain read-only conflict sources. All-day, recurring, attendee invitations and arbitrary other-calendar writes are not included.

## Verification

Behavior tests before implementation: native request validation, metadata ownership separation, allowed time/alarm rules, foreign ID/fingerprint/replay logic, and event field mapping without writing real stores. CLI tests prove no reminder/legacy setup calls, preview no Runtime, receipt recovery includes exact calendar fields, bound replay cannot duplicate, and old apply rejects new schema. Legacy scheduler must leave standalone events busy and untouched. Build/sign native app with warnings-as-errors; run full Python suite, native tests, skill validation and independent review. Install via backup-preserving installer, compare files/app hash and signature; only use --validate-request for installed binary tests, never real event writes. Publish public code/docs/synthetic tests, verify remote commit/tree.
