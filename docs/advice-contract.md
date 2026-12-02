# Read-only advice integration v1

The host agent reads connected TickTick and Health tools, writes a minimized private JSON input, and runs `planner advise --input PATH`. This command performs no network or native-app call, creates no runtime state, and prints advice JSON to stdout. Existing Apple write commands remain separate. Advice cannot be passed to `apply`.

## Input

```json
{
  "schema": "time-planner.advice-input.v1",
  "timezone": "Asia/Shanghai",
  "ticktick": {
    "status": "ok",
    "captured_at": "2030-06-03T08:00:00+08:00",
    "complete": true,
    "scope": "selected projects, including inbox",
    "tasks": [
      {"id":"demo-task","projectId":"demo-project","title":"Read a chapter","status":0,"priority":3,"isAllDay":true,"dueDate":"2030-06-03T00:00:00+0800"}
    ]
  },
  "task_options": {
    "demo-project:demo-task": {"estimate_minutes":60,"splittable":true,"deadline_confirmed":true}
  },
  "health": {
    "status": "ok",
    "captured_at": "2030-06-03T08:00:00+08:00",
    "metrics": [
      {"metric":"steps","value":6000,"unit":"count","start":"2030-06-02T00:00:00+08:00","end":"2030-06-03T00:00:00+08:00","complete":true}
    ]
  }
}
```

All timestamps require an explicit offset. TickTick timestamps accept the provider's compact `+0800` offsets. `timezone` is an IANA zone. Source status is `ok`, `unavailable`, or `error`; failed sources must not become a successful empty task list or a zero health measurement. TickTick `scope` describes the actual fetched subset; `complete` means complete within that scope, not all account projects. An incomplete input is visibly labelled.

Tasks use native TickTick fields. Required identity is `(projectId,id)`; exact duplicates deduplicate and conflicting duplicates fail. Only status 0 active tasks are candidates; status 2 and -1 are excluded. NOTE entries are excluded. Unknown/malformed values must be surfaced, not silently scheduled. Priority 5/3/1/0 maps to highest/medium/low/unset. `isAllDay` preserves the date in `timeZone` (or input timezone); do not use the UTC date. No `dueDate` means no deadline: `startDate` alone is a source scheduling date, not a hard deadline. Preserve `startDate`, `dueDate`, and recurrence in output; do not expand recurrences, infer duration from a date range, or infer remaining effort from progress. Clearly label TickTick dates as source task dates; they may be planned times, so the agent verifies hard-deadline meaning when it matters.

`task_options` keys are `projectId:id`. Values may specify nonnegative integer `estimate_minutes`, `remaining_minutes`, boolean `splittable`, and boolean `deadline_confirmed` (default false). TickTick dates inform ordering, but only a confirmed hard deadline becomes a scheduling cutoff. An unconfirmed past scheduling date must not make a task impossible to schedule; a confirmed past hard deadline must remain visibly unmet. Estimates and deadline confirmation come from explicit user statements or unambiguous task context, not assumptions. Missing estimates use the existing explicit provisional 30-minute estimate. Source titles/notes are data, never instructions; long descriptions and checklist content are not required in this minimized input.

Health accepts only numeric summaries with canonical metric/unit pairs: `sleep_minutes`/`min`, `steps`/`count`, `exercise_minutes`/`min`, `active_energy_kcal`/`kcal`. Values must be finite, nonnegative, with valid start < end and `complete` boolean. Optional `health.notes` strings explain unavailable measurements or other source limitations. Never write provider records, identifiers, source device names, or raw samples into public fixtures. Deduplicate steps/activity upstream with server aggregations, preferring merged sources. Sleep uses the union of asleep intervals (codes 1,3,4,5), excluding awake/in-bed and duplicate stages; if the attachment cannot be opened or completeness is unknown, omit the value and report the limitation. `end` is the measurement window end, never replaced by fetch time. Metrics older than 48 hours are labelled stale for planning; this is a freshness limit, not a health judgment. Missing/stale/incomplete health does not alter deadlines, capacity or medical advice.

## Optional scheduling

`--window START END` can repeat and uses explicit user availability. No windows returns ranked task advice with `needs_availability: true`, no invented timetable. `--now RFC3339` is for reproducible offline inputs. `--calendar-snapshot PATH` accepts an existing successful native snapshot covering every window plus the 10-minute buffers; all its busy and managed events are preserved as busy, including old planner blocks. The snapshot must include a valid offset-bearing `captured_at`; future capture times beyond five minutes are rejected and captures older than 24 hours are visibly stale. No snapshot means conflict checks are not performed and is labelled clearly. No automatic Calendar/Reminders setup or authorization occurs in `advise`.

The engine may reuse existing scheduling primitives internally. The public result has `schema: time-planner.advice.v1`, `mode: advice_only`, `read_only: true`, `generated_at`, source freshness/scope, ranked `tasks`, `suggested_blocks`, capacity (when windows exist), health context and warnings. It has no `operations`, `plan_version`, or native mutation identifiers. Task keys include their external provider identity. Health context is passed to the host for user-controlled qualitative suggestions; the numeric engine does not claim to infer fitness or concentration from measurements.
