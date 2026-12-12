"""Pure, ordered work-unit suggestions; never create or execute calendar plans."""

from datetime import timedelta

from planner_core import GAP, PlannerError, ceil_minute, duration, merge, stamp, subtract, timestamp


def invalid(message):
    raise PlannerError(message, "invalid_advice_input")


def prepare_sequence(value, tasks):
    """Validate explicit units against normalized active tasks, without inferring effort.

    The caller distinguishes a missing work_sequence field from an explicit empty
    array. Repeated task keys refer to the same source task and share its limits.
    Unknown remaining effort stays unknown even when units have stated minutes.
    """
    if not isinstance(value, list):
        invalid("work_sequence must be a list.")
    by_key = {task["task_key"]: task for task in tasks}
    totals, sequence = {}, []
    for index, row in enumerate(value, 1):
        label = f"work_sequence segment {index}"
        if not isinstance(row, dict) or row.keys() - {"task_key", "minutes", "label", "required_scene"}:
            invalid(f"{label} supports task_key, minutes, label and required_scene.")
        key, minutes = row.get("task_key"), row.get("minutes")
        if not isinstance(key, str) or key not in by_key:
            invalid(f"{label} must reference an active task_key.")
        if type(minutes) is not int or minutes <= 0:
            invalid(f"{label} minutes must be a positive integer.")
        for field in ("label", "required_scene"):
            if field not in row:
                continue
            text = row[field]
            if not isinstance(text, str) or not text.strip() or "\x00" in text:
                invalid(f"{label} {field} must be non-empty text.")
        totals[key] = totals.get(key, 0) + minutes
        limits = [by_key[key].get(field) for field in ("remaining_minutes", "budget_minutes")
                  if by_key[key].get(field) is not None]
        if limits and totals[key] > min(limits):
            invalid(f"work_sequence minutes for {key} exceed its remaining effort or budget.")
        sequence.append(dict(row))
    return sequence


def scene_availability(free, timeline, name):
    """Intersect whole-minute free time with the requested scene only."""
    ranges = merge((start, end) for start, end, label in timeline if label == name)
    for left, right in free:
        for start, end in ranges:
            begin = max(left, ceil_minute(start))
            finish = min(right, end.replace(second=0, microsecond=0))
            if begin < finish:
                yield begin, finish


def schedule_sequence(sequence, tasks, windows, now, zone, events, gap_minutes=5, *,
                      reserved=(), gap_for=None, timeline=(), scene=None):
    """Place complete units in order within parsed datetime windows and deadlines.

    Inputs are normalized tasks and calendar_events output from planner_advice.
    A missing fit stops the sequence so dependent units cannot leapfrog it.
    Capacity counts whole usable minutes after busy-event buffers. Only gaps
    between successfully placed units count as consumed, and only where those
    gaps intersect otherwise available time. No reserve or alarm lead is added.
    """
    if type(gap_minutes) is not int or gap_minutes < 0:
        invalid("sequence_gap_minutes must be a nonnegative integer.")
    sequence = prepare_sequence(sequence, tasks)
    by_key = {task["task_key"]: task for task in tasks}
    scheduled_by_task = {key: 0 for key in by_key}
    work_sequence = [dict(row, segment_number=index, scheduled_minutes=0,
                          reason="needs_availability")
                     for index, row in enumerate(sequence, 1)]
    requirements = [unit.pop("required_scene", None) for unit in work_sequence]
    if any(requirements) and not timeline and scene is None:
        invalid("required_scene needs a scene timeline or a single scene.")
    result = dict(suggested_blocks=[], work_sequence=work_sequence,
                  capacity=None, scheduled_by_task=scheduled_by_task)
    if not windows:
        return result

    windows = merge((max(start, now), end) for start, end in windows if end > max(start, now))
    busy = [(timestamp(event["start"]) - GAP, timestamp(event["end"]) + GAP)
            for event in events if event["busy"] or event.get("managed", False)]
    busy.extend(reserved)  # Local reservations already have explicit boundaries.
    # Work units occupy whole minutes; drop fractional boundary fragments.
    free = [(ceil_minute(start), end.replace(second=0, microsecond=0))
            for start, end in subtract(windows, busy)]
    free = [(start, end) for start, end in free if start < end]
    capacity = dict(free_minutes=sum(duration(start, end) for start, end in free),
                    reserve_minutes=0, consumed_minutes=0, work_minutes=0, gap_minutes=0)
    result["capacity"] = capacity
    cursor, previous_end, blocked = ceil_minute(now), None, False
    scenes = {None: free}
    for name in set(requirements) - {None}:
        if timeline:
            scenes[name] = list(scene_availability(free, timeline, name))
        else:
            scenes[name] = free if scene == name else []
    for unit, required in zip(work_sequence, requirements):
        if blocked:
            unit["reason"] = "previous_segment_unscheduled"
            continue
        task = by_key[unit["task_key"]]
        cutoff = task.get("_cutoff")
        if cutoff is not None and cutoff <= now:
            unit["reason"], blocked = "deadline_passed", True
            continue
        chosen = None
        for start, end in scenes[required]:
            if cursor is None:
                break
            start = max(start, cursor)
            end = min(end, cutoff) if cutoff is not None else end
            # Compare integer minutes before creating timedelta: arbitrarily
            # large input budgets must fail to fit, not overflow datetime.
            if start < end and duration(start, end) >= unit["minutes"]:
                chosen = start, start + timedelta(minutes=unit["minutes"])
                break
        if chosen is None:
            unit["reason"] = "insufficient_scene_capacity" if required else "insufficient_capacity"
            blocked = True
            continue

        start, end = chosen
        if previous_end is not None:
            capacity["gap_minutes"] += sum(
                duration(max(available_start, previous_end), min(available_end, cursor))
                for available_start, available_end in free
                if available_start < cursor and available_end > previous_end)
        block = dict(task_key=unit["task_key"], title=task["title"],
                     segment_number=unit["segment_number"], start=stamp(start, zone), end=stamp(end, zone))
        if "label" in unit:
            block["label"] = unit["label"]
        result["suggested_blocks"].append(block)
        unit.update(scheduled_minutes=unit["minutes"],
                    reason="timebox_only" if task.get("remaining_minutes") is None else None)
        scheduled_by_task[unit["task_key"]] += unit["minutes"]
        capacity["work_minutes"] += unit["minutes"]
        previous_end = end
        gap = gap_for(start, unit["segment_number"]) if gap_for else gap_minutes
        cursor = (end + timedelta(minutes=gap)
                  if gap <= duration(end, free[-1][1]) else None)
    capacity["consumed_minutes"] = capacity["work_minutes"] + capacity["gap_minutes"]
    return result
