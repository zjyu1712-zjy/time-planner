"""Normalize host-fetched data and produce advice without external effects."""

import hashlib
import json
import math
import re
from datetime import UTC, datetime, time, timedelta

from planner_core import (
    GAP, PROVISIONAL_MINUTES, PlannerError, build_plan, interval,
    local_timezone, merge, stamp, timestamp,
)

INPUT_SCHEMA = "time-planner.advice-input.v1"
OUTPUT_SCHEMA = "time-planner.advice.v1"
PRIORITIES = {5: 1, 3: 5, 1: 9, 0: 0}
HEALTH_UNITS = {"sleep_minutes": "min", "steps": "count", "exercise_minutes": "min",
                "active_energy_kcal": "kcal"}


def invalid(message):
    raise PlannerError(message, "invalid_advice_input")


def object_value(value, label):
    if not isinstance(value, dict):
        invalid(f"{label} must be an object.")
    return value


def text_value(value, label):
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        invalid(f"{label} must be non-empty text.")
    return value


def instant(value, label, compact=False):
    if compact and isinstance(value, str):
        value = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", value)
    try:
        return timestamp(value)
    except PlannerError as exc:
        invalid(f"Invalid {label}: {exc}")


def zone_value(value):
    try:
        return local_timezone(text_value(value, "timezone"))
    except PlannerError as exc:
        invalid(str(exc))


def warn(warnings, code, message):
    if not any(item["code"] == code for item in warnings):
        warnings.append(dict(code=code, message=message))


def nonnegative_integer(value, label):
    if type(value) is not int or value < 0:
        invalid(f"{label} must be a nonnegative integer.")
    return value


def boolean(value, label):
    if type(value) is not bool:
        invalid(f"{label} must be boolean.")
    return value


def source_state(source, label, now):
    object_value(source, label)
    status = source.get("status")
    if status not in ("ok", "unavailable", "error"):
        invalid(f"Unknown {label} source status.")
    captured = source.get("captured_at")
    if captured is not None:
        captured_time = instant(captured, f"{label} captured_at")
        if captured_time > now + timedelta(minutes=5):
            invalid(f"{label} capture time is in the future.")
    elif status == "ok":
        invalid(f"{label} captured_at is required for a successful source.")
    return dict(status=status, captured_at=captured)


def normalize_tasks(source, options, zone, now, warnings):
    state = source_state(source, "ticktick", now)
    if state["status"] != "ok":
        raise PlannerError("TickTick tasks were not successfully read; no task plan was produced.",
                           "ticktick_unavailable", source_status=state["status"])
    state["scope"] = text_value(source.get("scope"), "TickTick scope")
    state["complete"] = boolean(source.get("complete"), "TickTick complete")
    captured = instant(state["captured_at"], "TickTick captured_at")
    state["stale"] = now - captured > timedelta(hours=24)
    if state["stale"]:
        warn(warnings, "stale_tasks", "Task snapshot is over 24 hours old; refresh before acting on advice.")
    if not state["complete"]:
        warn(warnings, "partial_task_scope", "The task list is incomplete within the stated scope.")
    rows = source.get("tasks")
    if not isinstance(rows, list):
        invalid("TickTick tasks must be a list.")
    object_value(options, "task_options")
    seen, result = {}, []
    for raw in rows:
        object_value(raw, "TickTick task")
        identifiers = [text_value(raw.get(field), f"TickTick {field}") for field in ("projectId", "id")]
        if any(":" in value for value in identifiers):
            invalid("TickTick identity components cannot contain colons.")
        key = ":".join(identifiers)
        status = raw.get("status")
        if type(status) is not int or status not in (0, 2, -1):
            invalid(f"Unknown status for task {key}.")
        if key in seen:
            if raw != seen[key]:
                invalid(f"Conflicting duplicate task identity {key}.")
            continue
        seen[key] = raw
        if status != 0 or raw.get("kind") == "NOTE":
            continue
        if raw.get("kind") not in (None, "TEXT", "CHECKLIST"):
            invalid(f"Unknown task kind for {key}.")
        title = text_value(raw.get("title"), "TickTick title")
        priority = raw.get("priority")
        priority = 0 if priority is None else priority
        if type(priority) is not int or priority not in PRIORITIES:
            invalid(f"Unknown priority for task {key}.")
        task_zone = zone_value(raw["timeZone"]) if raw.get("timeZone") else zone
        has_dates = any(raw.get(field) is not None for field in ("startDate", "dueDate"))
        all_day = raw.get("isAllDay", False)
        if all_day is None and not has_dates:
            all_day = False
        boolean(all_day, "TickTick isAllDay")
        if raw.get("isFloating") not in (None, False):
            invalid(f"Floating dates for {key} need an explicit timezone interpretation.")
        parsed_dates = {}
        for field in ("startDate", "dueDate"):
            value = raw.get(field)
            parsed_dates[field] = instant(value, f"TickTick {field}", compact=True) if value is not None else None
        due_time = parsed_dates["dueDate"]
        source_due = stamp(due_time, task_zone) if due_time and not all_day else None
        source_day = due_time.astimezone(task_zone).date() if due_time and all_day else None
        repeat = raw.get("repeatFlag")
        if repeat is not None:
            text_value(repeat, "repeatFlag")
            warn(warnings, "recurrence_not_expanded", "Recurring tasks describe only returned occurrences; future repeats were not inferred.")
        choice = object_value(options.get(key, {}), f"task_options[{key}]")
        if choice.keys() - {"estimate_minutes", "remaining_minutes", "splittable", "deadline_confirmed"}:
            invalid(f"Unknown task options for {key}.")
        estimate = choice.get("estimate_minutes")
        remaining = choice.get("remaining_minutes")
        for label, amount in (("estimate_minutes", estimate), ("remaining_minutes", remaining)):
            if amount is not None:
                nonnegative_integer(amount, label)
        splittable = boolean(choice.get("splittable", True), "splittable")
        confirmed = boolean(choice.get("deadline_confirmed", False), "deadline_confirmed")
        if confirmed and due_time is None:
            invalid(f"A confirmed deadline requires dueDate for task {key}.")
        if due_time and not confirmed:
            warn(warnings, "source_date_not_deadline", "TickTick task dates are ordering hints until their hard-deadline meaning is confirmed.")
        # An all-day deadline closes at the next midnight in the task's own zone.
        cutoff = (datetime.combine(source_day + timedelta(days=1), time.min, task_zone).astimezone(UTC)
                  if source_day and confirmed else due_time if confirmed else None)
        assumed = PROVISIONAL_MINUTES if remaining is None and estimate is None else None
        amount = remaining if remaining is not None else estimate if estimate is not None else assumed
        result.append(dict(
            task_key=key, title=title, source_priority=priority,
            source_due=source_due, source_due_date=source_day.isoformat() if source_day else None,
            due=source_due if confirmed else None, due_date=source_day.isoformat() if source_day and confirmed else None,
            deadline_confirmed=confirmed, estimate_minutes=estimate, remaining_minutes=amount,
            assumed_minutes=assumed, splittable=splittable,
            source_dates={field: raw.get(field) for field in ("startDate", "dueDate", "timeZone", "isAllDay", "repeatFlag")},
            _ordering_date=due_time, _cutoff=cutoff,
        ))
    if options.keys() - seen.keys():
        invalid("task_options contains an identity absent from the task input.")
    result.sort(key=lambda item: (item["_ordering_date"] or datetime.max.replace(tzinfo=UTC),
                                 PRIORITIES[item["source_priority"]] or 10, item["task_key"]))
    state.update(received_count=len(rows), unique_count=len(seen), active_count=len(result))
    return result, state


def normalize_health(source, now, warnings):
    source = {"status": "unavailable"} if source is None else source
    state = source_state(source, "health", now)
    notes = source.get("notes", [])
    if not isinstance(notes, list) or any(not isinstance(note, str) for note in notes):
        invalid("Health notes must be a list of text.")
    output = dict(**state, metrics=[], notes=notes, interpretation="planning_context_only")
    if state["status"] != "ok":
        warn(warnings, "health_unavailable", "Health context is unavailable; ordinary planning is unchanged.")
        return output
    metrics = source.get("metrics")
    if not isinstance(metrics, list):
        invalid("Health metrics must be a list.")
    identities = set()
    for item in metrics:
        object_value(item, "Health metric")
        name = item.get("metric")
        if not isinstance(name, str) or name not in HEALTH_UNITS or item.get("unit") != HEALTH_UNITS[name]:
            invalid("Unknown health metric or unit.")
        value = item.get("value")
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            invalid("Health values must be finite nonnegative numbers.")
        start, end = instant(item.get("start"), "health start"), instant(item.get("end"), "health end")
        if start >= end or end > now:
            invalid("Health measurement windows must end after they start and not in the future.")
        complete = boolean(item.get("complete"), "Health metric complete")
        identity = (name, start, end)
        if identity in identities:
            invalid("Duplicate health aggregation window; combine sources upstream.")
        identities.add(identity)
        stale = now - end > timedelta(hours=48)
        if stale:
            warn(warnings, "stale_health", "Health measurement windows are over 48 hours old; do not infer today's state.")
        if not complete:
            warn(warnings, "partial_health", "Some health summaries are incomplete; missing samples are not zeros.")
        output["metrics"].append(dict(metric=name, value=value, unit=HEALTH_UNITS[name],
                                      start=item["start"], end=item["end"], complete=complete,
                                      stale=stale, usable_for_planning=complete and not stale))
    if not metrics:
        warn(warnings, "health_missing", "No usable health measurements were supplied; ordinary planning is unchanged.")
    return output


def calendar_events(snapshot, windows, now, warnings):
    if snapshot is None:
        if windows:
            warn(warnings, "calendar_unchecked", "No calendar snapshot was supplied; suggested blocks have not been checked against existing events.")
        return [], dict(checked=False)
    if not isinstance(snapshot, dict) or snapshot.get("ok") is not True or not isinstance(snapshot.get("events"), list):
        raise PlannerError("A successful calendar snapshot with events is required.", "invalid_snapshot")
    try:
        captured = timestamp(snapshot.get("captured_at"))
        if captured > now + timedelta(minutes=5):
            raise PlannerError("Calendar captured_at is more than five minutes in the future.")
        stale = now - captured > timedelta(hours=24)
        read_start, read_end = interval((snapshot.get("snapshot_start"), snapshot.get("snapshot_end")))
        if any(end > now and (max(start, now) - GAP < read_start or end + GAP > read_end)
               for start, end in windows):
            raise PlannerError("Calendar snapshot must cover every future window plus ten-minute buffers.")
        events = []
        for item in snapshot["events"]:
            if not isinstance(item, dict) or type(item.get("managed")) is not bool or type(item.get("busy")) is not bool:
                raise PlannerError("Calendar event busy/managed flags must be explicit booleans.")
            start, end = timestamp(item.get("start")), timestamp(item.get("end"))
            if start == end and not item["managed"]:
                continue
            if start >= end:
                raise PlannerError("Calendar event must end after its start.")
            events.append(dict(start=item["start"], end=item["end"], managed=False,
                               busy=item["busy"] or item["managed"]))
    except PlannerError as exc:
        raise PlannerError(str(exc), "invalid_snapshot") from exc
    if stale:
        warn(warnings, "stale_calendar", "Calendar snapshot is over 24 hours old; newer events may be missing.")
    return events, dict(checked=True, captured_at=snapshot["captured_at"], stale=stale,
                        snapshot_start=snapshot["snapshot_start"], snapshot_end=snapshot["snapshot_end"])


def generate_advice(payload, *, windows=None, now=None, calendar_snapshot=None):
    object_value(payload, "Advice input")
    if payload.get("schema") != INPUT_SCHEMA:
        invalid(f"Expected {INPUT_SCHEMA}.")
    zone = zone_value(payload.get("timezone"))
    now = now or datetime.now(UTC)
    windows = merge(interval(pair) for pair in (windows or []))
    warnings = []
    tasks, task_source = normalize_tasks(payload.get("ticktick"), payload.get("task_options", {}), zone, now, warnings)
    health = normalize_health(payload.get("health"), now, warnings)
    events, calendar = calendar_events(calendar_snapshot, windows, now, warnings)
    blocks, capacity = [], None
    if windows:
        internal, originals = [], {}
        for task in tasks:
            identity = f"ticktick:{task['task_key']}"
            originals[identity] = task
            # Only confirmed deadlines become scheduling cutoffs; source date
            # ordering is supplied separately from identity and native priority.
            item = dict(task_id=identity, title=task["title"], completed=False,
                        priority=PRIORITIES[task["source_priority"]],
                        due=stamp(task["_cutoff"]) if task["_cutoff"] else None, due_date=None,
                        estimate_minutes=task["estimate_minutes"], remaining_minutes=task["remaining_minutes"],
                        splittable=task["splittable"])
            item["fingerprint"] = hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()
            internal.append(item)
        plan = build_plan(dict(ok=True, reminders=internal, events=events), windows, now, zone,
                          task_order=[item["task_id"] for item in internal])
        capacity = plan["capacity"]
        for item in plan["tasks"]:
            originals[item["task_id"]].update({key: item[key] for key in
                                             ("scheduled_minutes", "unscheduled_minutes", "reason")})
        blocks = [dict(task_key=originals[item["task_id"]]["task_key"], title=item["title"],
                       start=item["start"], end=item["end"])
                  for item in plan["operations"] if item["op"] == "upsert_block"]
    public_tasks = [{key: value for key, value in task.items() if not key.startswith("_")} for task in tasks]
    return dict(ok=True, schema=OUTPUT_SCHEMA, mode="advice_only", read_only=True,
                generated_at=stamp(now, zone), timezone=payload["timezone"], needs_availability=not bool(windows),
                sources=dict(ticktick=task_source, calendar=calendar, health=dict(
                    status=health["status"], captured_at=health["captured_at"])),
                tasks=public_tasks, suggested_blocks=blocks, capacity=capacity, health=health, warnings=warnings)
