"""Build deterministic, reviewable time plans without touching EventKit."""

from collections import Counter
import re
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MINUTE = timedelta(minutes=1)
GAP = 10 * MINUTE
BLOCK_ALARM = 5
PROVISIONAL_MINUTES = 30
DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
STAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})")
HORIZON = timedelta(days=366)


class PlannerError(ValueError):
    def __init__(self, message, code="invalid_request", **details):
        super().__init__(message)
        self.response = dict(ok=False, error=code, message=message, **details)


def timestamp(value):
    if not isinstance(value, str) or not STAMP_RE.fullmatch(value):
        raise PlannerError(f"Expected an RFC3339 date-time with UTC offset, got {value!r}.")
    if not value.endswith("Z") and (int(value[-5:-3]) > 23 or int(value[-2:]) > 59):
        raise PlannerError(f"Invalid UTC offset in date-time {value!r}.")
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except ValueError as exc:
        raise PlannerError(f"Invalid date-time {value!r}.") from exc


def day(value):
    if not isinstance(value, str) or not DAY_RE.fullmatch(value):
        raise PlannerError(f"Expected a date in YYYY-MM-DD form, got {value!r}.")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise PlannerError(f"Invalid date {value!r}.") from exc


def local_timezone(name=None):
    try:
        if name is not None:
            if not isinstance(name, str):
                raise PlannerError("timezone must be an IANA timezone name or null.")
            return ZoneInfo(name)
        with Path("/etc/localtime").open("rb") as source:
            return ZoneInfo.from_file(source)
    except (OSError, ZoneInfoNotFoundError, ValueError) as exc:
        if name is not None:
            raise PlannerError(f"Unknown IANA timezone {name!r}.") from exc
        raise PlannerError("System timezone could not be read. Set timezone with config set.") from exc


def stamp(value, zone=UTC):
    return value.astimezone(zone).isoformat()


def ceil_minute(value):
    whole = value.replace(second=0, microsecond=0)
    return whole + MINUTE if value != whole else whole


def interval(pair):
    if not isinstance(pair, (tuple, list)) or len(pair) != 2:
        raise PlannerError("Each window must contain its RFC3339 start and end.")
    begin, end = map(timestamp, pair)
    if begin >= end:
        raise PlannerError("A window must end after it starts.")
    return begin, end


def merge(intervals):
    merged = []
    for start, end in sorted(intervals):
        if not merged or start > merged[-1][1]:
            merged.append((start, end))
        elif end > merged[-1][1]:
            merged[-1] = (merged[-1][0], end)
    return merged


def subtract(windows, exclusions):
    exclusions = merge(exclusions)
    available = []
    for start, end in windows:
        cursor = start
        for blocked_start, blocked_end in exclusions:
            if blocked_start >= end:
                break
            if blocked_end <= cursor:
                continue
            if cursor < blocked_start:
                available.append((cursor, blocked_start))
            cursor = max(cursor, blocked_end)
        if cursor < end:
            available.append((cursor, end))
    return available


def duration(start, end):
    return max(0, (end - start) // MINUTE)


def free_minutes(windows):
    return sum(duration(ceil_minute(start), end) for start, end in windows)


def integer(value, description, low=0, high=None):
    if type(value) is not int or value < low or (high is not None and value > high):
        limits = f"at least {low}" if high is None else f"between {low} and {high}"
        raise PlannerError(f"{description} must be an integer {limits}.")
    return value


def nonempty(value, label):
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise PlannerError(f"{label} must be non-empty text.")
    return value


def records(snapshot):
    """Validate the fields needed to make a scheduling or mutation decision."""
    if not isinstance(snapshot, dict) or snapshot.get("ok") is not True:
        raise PlannerError("A successful bridge snapshot is required.", "invalid_snapshot")
    tasks = snapshot.get("reminders")
    events = snapshot.get("events")
    if (not isinstance(tasks, list) or not isinstance(events, list)
            or not all(isinstance(item, dict) for item in [*tasks, *events])):
        raise PlannerError("Snapshot must contain reminders and events.", "invalid_snapshot")
    task_ids = set()
    for task in tasks:
        task_id = nonempty(task.get("task_id"), "Snapshot task_id")
        nonempty(task.get("title"), "Snapshot task title")
        if task_id in task_ids:
            raise PlannerError(f"Duplicate task identity {task_id!r} in snapshot.", "invalid_snapshot")
        task_ids.add(task_id)
        if type(task.get("completed")) is not bool:
            raise PlannerError(f"Invalid completion status for {task_id!r}.", "invalid_snapshot")
        if task.get("due") is not None:
            timestamp(task["due"])
        if task.get("due_date") is not None:
            day(task["due_date"])
        if task.get("due") is not None and task.get("due_date") is not None:
            raise PlannerError(f"Two due values for {task_id!r}.", "invalid_snapshot")
        if type(task.get("splittable", True)) is not bool:
            raise PlannerError(f"Invalid split status for {task_id!r}.", "invalid_snapshot")
        for field in ("estimate_minutes", "remaining_minutes"):
            if task.get(field) is not None:
                integer(task[field], field)
        integer(task.get("priority", 0), "priority", high=9)
    normalized = []
    block_ids = Counter()
    for event in events:
        if type(event.get("busy")) is not bool or type(event.get("managed")) is not bool:
            raise PlannerError("Invalid busy or ownership status on an event.", "invalid_snapshot")
        start, end = timestamp(event.get("start")), timestamp(event.get("end"))
        if start == end and not event["managed"]:
            continue
        if start >= end:
            raise PlannerError("An event ends before its start.", "invalid_snapshot")
        if event["managed"]:
            block_id = nonempty(event.get("block_id"), "Snapshot block_id")
            nonempty(event.get("task_id"), "Snapshot block task_id")
            if type(event.get("locked")) is not bool:
                raise PlannerError(f"Invalid lock status for managed block {block_id!r}.", "invalid_snapshot")
            block_ids[block_id] += 1
        normalized.append((start, end, event))
    normalized = [
        (start, end, dict(event, locked=True) if block_ids[event.get("block_id")] > 1 else event)
        for start, end, event in normalized
    ]
    normalized.sort(key=lambda item: (item[0], item[1], item[2].get("id") or ""))
    return tasks, normalized


def with_identity(item):
    return {
        "id": nonempty(item.get("id"), "Saved item ID"),
        "expected_fingerprint": nonempty(item.get("fingerprint"), "Saved item fingerprint"),
    }


def delete_operation(event):
    return dict(op="delete_block", block_id=event["block_id"], **with_identity(event))


def task_fingerprints(snapshot, operations):
    block_owners = {
        event["block_id"]: event["task_id"] for event in snapshot["events"] if event["managed"]
    }
    affected = {
        operation.get("task_id") or block_owners.get(operation.get("block_id"))
        for operation in operations
    }
    return {
        task["task_id"]: nonempty(task.get("fingerprint"), "Saved task fingerprint")
        for task in snapshot["reminders"] if task["task_id"] in affected
    }


def clean_completed(snapshot, now, until, only_task=None):
    tasks, events = records(snapshot)
    completed_ids = {task["task_id"] for task in tasks if task["completed"]}
    operations = []
    if only_task is not None:
        target = next((task for task in tasks if task["task_id"] == only_task), None)
        if target is None:
            raise PlannerError(f"Task {only_task!r} is absent from the managed reminder list.", "task_not_found")
        completed_ids = {only_task}
        if not target["completed"]:
            operations.append(dict(op="complete_task", task_id=only_task, **with_identity(target)))
    for start, _, event in events:
        if (now < start < until and event["managed"] and not event["locked"]
                and event["task_id"] in completed_ids):
            operations.append(delete_operation(event))
    return operations


def task_deadline(task, zone):
    if task.get("due"):
        return timestamp(task["due"])
    if task.get("due_date"):
        next_day = day(task["due_date"]) + timedelta(days=1)
        return datetime.combine(next_day, time.min, zone).astimezone(UTC)
    return None


def active_deadline_alarms(tasks):
    return {timestamp(task["due"]).replace(second=0, microsecond=0)
            for task in tasks if not task["completed"] and task.get("due")}


def alarm_safe_start(start, deadline_alarms, alarm_minutes=BLOCK_ALARM):
    start = ceil_minute(start)
    while start - alarm_minutes * MINUTE in deadline_alarms:
        start += MINUTE
    return start


def propose(available, budgets, needed, splittable, deadline, alarms):
    """Find one focus block within the reserve of every affected window."""
    before = list(map(free_minutes, available))
    for index, window_slots in enumerate(available):
        for free_start, free_end in window_slots:
            start = alarm_safe_start(free_start, alarms)
            end_limit = min(free_end, deadline) if deadline is not None else free_end
            room = min(duration(start, end_limit), budgets[index])
            if not splittable or needed < 45:
                candidates = (needed,) if room >= needed else ()
            else:
                preferred = min(60, needed)
                if 60 < needed < 105:
                    preferred = max(45, needed - 45)
                candidates = range(min(preferred, room), 44, -1)
            for length in candidates:
                end = start + length * MINUTE
                exclusion = [(start - GAP, end + GAP)]
                next_available = [subtract(slots, exclusion) for slots in available]
                next_budgets = [
                    budget - (current - free_minutes(slots))
                    for budget, current, slots in zip(budgets, before, next_available)
                ]
                if min(next_budgets) >= 0:
                    return (start, end), next_available, next_budgets
    return None


def block_operations(task, wanted, editable, zone):
    """Keep block identities for equal time slots before matching moved slots."""
    matches = []
    remaining = editable.copy()
    for start, end in wanted:
        existing = next((entry for entry in remaining if entry[:2] == (start, end)), None)
        if existing is not None:
            remaining.remove(existing)
        matches.append(((start, end), existing))
    operations = []
    for (start, end), existing in matches:
        if existing is None and remaining:
            existing = remaining.pop(0)
        if existing is None:
            key = f"time-planner:{task['task_id']}:{stamp(start)}:{stamp(end)}"
            operation = {"block_id": str(uuid5(NAMESPACE_URL, key))}
        else:
            event = existing[2]
            operation = dict(block_id=event["block_id"], **with_identity(event))
        operation.update(
            op="upsert_block", task_id=task["task_id"], title=task["title"],
            start=stamp(start, zone), end=stamp(end, zone),
            alarm_minutes=BLOCK_ALARM, locked=False,
        )
        operations.append(operation)
    return operations, [delete_operation(event) for _, _, event in remaining]


def build_plan(snapshot, windows, now, zone, *, task_order=None, reserved=()):
    tasks, events = records(snapshot)
    known = {task["task_id"] for task in tasks}
    editable = {task_id: [] for task_id in known}
    preserved = {task_id: [] for task_id in known}
    # Deduct local reservations inside each original window, keeping its single reserve budget.
    busy = list(reserved)
    for start, end, event in events:
        task_id = event.get("task_id")
        owned = event["managed"] and task_id in known
        if (owned and not event["locked"] and start > now
                and any(left <= start and end <= right for left, right in windows)):
            editable[task_id].append((start, end, event))
            continue
        if event["busy"] or event["managed"]:
            busy.append((start - GAP, end + GAP))
        if owned and start > now:
            preserved[task_id].append((start, end))

    # Leave enough lead time for a newly created block's five-minute alarm.
    first_start = ceil_minute(now + BLOCK_ALARM * MINUTE + timedelta(microseconds=1))
    future = [(max(start, first_start), end) for start, end in windows if end > first_start]
    available = [subtract([window], busy) for window in future]
    window_minutes = list(map(free_minutes, available))
    free = sum(window_minutes)
    window_reserves = [(minutes + 3) // 4 for minutes in window_minutes]
    reserve = sum(window_reserves)
    budgets = [minutes - keep for minutes, keep in zip(window_minutes, window_reserves)]

    alarms = active_deadline_alarms(tasks)
    active = [(task, task_deadline(task, zone)) for task in tasks if not task["completed"]]
    if task_order is None:
        active.sort(key=lambda pair: (
            pair[1] or datetime.max.replace(tzinfo=UTC),
            pair[0].get("priority") or 10, pair[0]["task_id"],
        ))
    else:
        active_ids = {task["task_id"] for task, _ in active}
        if (not isinstance(task_order, list) or any(not isinstance(item, str) for item in task_order)
                or len(task_order) != len(active_ids) or set(task_order) != active_ids):
            raise PlannerError("Explicit task order must name each active task exactly once.")
        ranks = {task_id: index for index, task_id in enumerate(task_order)}
        active.sort(key=lambda pair: ranks[pair[0]["task_id"]])

    task_results = []
    deletes = [delete_operation(event) for task in tasks if task["completed"]
               for _, _, event in editable[task["task_id"]]]
    upserts = []
    for task, deadline in active:
        task_id = task["task_id"]
        estimate = task.get("estimate_minutes")
        amount = task.get("remaining_minutes")
        assumed = None
        if amount is None:
            amount = estimate
        if amount is None:
            amount = assumed = PROVISIONAL_MINUTES
        # Count each preserved minute once, even if phone edits overlap two blocks.
        usable = [(start, end) for start, end in preserved[task_id]
                  if deadline is None or end <= deadline]
        pinned_minutes = min(amount, sum(duration(*bounds) for bounds in merge(usable)))
        unscheduled = amount - pinned_minutes
        wanted = []
        while unscheduled:
            choice = propose(available, budgets, unscheduled, task.get("splittable", True),
                             deadline, alarms)
            if choice is None:
                break
            bounds, available, budgets = choice
            wanted.append(bounds)
            unscheduled -= duration(*bounds)
        writes, removals = block_operations(task, wanted, editable[task_id], zone)
        upserts.extend(writes)
        deletes.extend(removals)
        reason = None
        if unscheduled:
            reason = "deadline_passed" if deadline is not None and deadline <= now else "insufficient_capacity"
        task_results.append(dict(
            task_id=task_id, title=task["title"],
            due=task.get("due"), due_date=task.get("due_date"),
            deadline=stamp(deadline, zone) if deadline is not None else None,
            estimate_minutes=estimate, remaining_minutes=amount, assumed_minutes=assumed,
            preserved_minutes=pinned_minutes, scheduled_minutes=amount - pinned_minutes - unscheduled,
            unscheduled_minutes=unscheduled, reason=reason,
        ))

    operations = deletes + upserts
    return dict(
        capacity=dict(free_minutes=free, reserve_minutes=reserve,
                      consumed_minutes=free - reserve - sum(budgets)),
        tasks=task_results, operations=operations,
        task_fingerprints=task_fingerprints(snapshot, operations),
    )
