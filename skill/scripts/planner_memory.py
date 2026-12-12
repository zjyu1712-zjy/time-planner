"""Read-only, local-time matching of explicitly recorded workspace contexts."""

from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
import re

from planner_core import PlannerError, day, integer, interval, local_timezone, nonempty, timestamp


SCOPE_FIELDS = {"scene", "weekdays", "from_date", "through_date", "start_time", "end_time"}
PUBLIC_FIELDS = ("id", "kind", "text", "topic", "scope", "gap_minutes")
CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def invalid(message):
    raise PlannerError(message, "invalid_workspace_input")


def _date_bounds(scope):
    first = day(scope["from_date"]) if "from_date" in scope else date.min
    last = day(scope["through_date"]) if "through_date" in scope else date.max
    if first > last:
        invalid("through_date cannot precede from_date.")
    return first, last


def validate_memory(context):
    """Validate the optional rule fields; base context validation lives in the workspace."""
    if not isinstance(context, dict):
        invalid("context must be an object.")
    if ("busy_start" in context or "busy_end" in context) and (
            context.keys() & {"topic", "scope", "gap_minutes"}):
        invalid("A fixed busy interval cannot have a topic, scope, or gap_minutes.")
    if "topic" in context:
        nonempty(context["topic"], "topic")
    if "gap_minutes" in context:
        if context.get("topic") != "break":
            invalid("gap_minutes requires the break topic.")
        integer(context["gap_minutes"], "gap_minutes", 0, 1440)
    if "scope" not in context:
        return
    scope = context["scope"]
    if not isinstance(scope, dict) or not scope or scope.keys() - SCOPE_FIELDS:
        invalid("scope must be a nonempty object containing only supported fields.")
    if "scene" in scope:
        nonempty(scope["scene"], "scene")
    if "weekdays" in scope:
        days = scope["weekdays"]
        if (not isinstance(days, list) or not days
                or any(type(d) is not int or not 1 <= d <= 7 for d in days)
                or len(set(days)) != len(days)):
            invalid("weekdays must be a nonempty list of unique ISO weekdays (1 to 7).")
    if "start_time" in scope or "end_time" in scope:
        start, end = scope.get("start_time"), scope.get("end_time")
        if start == end or not all(isinstance(t, str) and CLOCK.fullmatch(t) for t in (start, end)):
            invalid("start_time and end_time must be distinct HH:MM values.")
    _date_bounds(scope)


def _instant(value, name):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        invalid(f"{name} must be an aware datetime.")
    return value.astimezone(UTC)


def _applies(scope, local, scene):
    if "scene" in scope and scene != scope["scene"]:
        return False
    anchor = local.date()
    if "start_time" in scope:
        start, end = scope["start_time"], scope["end_time"]
        clock = local.strftime("%H:%M")
        if start < end:
            if not start <= clock < end:
                return False
        elif clock < end:
            # Post-midnight hours belong to the date and weekday on which the slot began.
            if anchor == date.min:
                return False
            anchor -= timedelta(days=1)
        elif clock < start:
            return False
    return (("weekdays" not in scope or anchor.isoweekday() in scope["weekdays"])
            and ("from_date" not in scope or scope["from_date"] <= anchor.isoformat())
            and ("through_date" not in scope or anchor.isoformat() <= scope["through_date"]))


def _minutes(clock):
    return int(clock[:2]) * 60 + int(clock[3:])


def _priority(context, index):
    # Lexicographic priority: temporary overrides, scene, date bounds, time, weekdays.
    # Narrower ranges win within a dimension. Equal scopes use the last update
    # instant, then the later workspace position for deterministic ties.
    scope = context.get("scope", {})
    first, last = _date_bounds(scope)
    bounds = int("from_date" in scope) + int("through_date" in scope)
    span = 1440
    if "start_time" in scope:
        span = (_minutes(scope["end_time"]) - _minutes(scope["start_time"])) % 1440
    return (context["kind"] == "background", "scene" in scope, bounds, -(last - first).days,
            -span, -len(scope["weekdays"]) if "weekdays" in scope else -7,
            timestamp(context.get("updated_at")), index)


def _public(context):
    return {key: deepcopy(context[key]) for key in PUBLIC_FIELDS if key in context}


def recall(state, at, timezone, scene=None, *, now=None):
    """Select matching rules from a validated workspace, without changing it."""
    if not isinstance(state, dict) or not isinstance(state.get("contexts"), list):
        invalid("A workspace with a contexts array is required.")
    local_timezone(nonempty(timezone, "timezone"))
    at = _instant(at, "at")
    now = datetime.now(UTC) if now is None else _instant(now, "now")
    if scene is not None:
        nonempty(scene, "scene")
    candidates, winners, busy = [], {}, []
    for index, context in enumerate(state["contexts"]):
        validate_memory(context)
        nonempty(context.get("id"), "context id")
        nonempty(context.get("text"), "context text")
        if context.get("kind") == "background":
            if timestamp(context.get("expires_at")) <= max(at, now):
                continue
            if "busy_start" in context or "busy_end" in context:
                start, end = interval((context.get("busy_start"), context.get("busy_end")))
                if start <= at < end:
                    busy.append(dict(_public(context), busy_start=context["busy_start"],
                                     busy_end=context["busy_end"]))
                continue
        elif context.get("kind") != "preference" or context.get("remember") is not True:
            invalid("Expected a background or a confirmed preference.")
        if "scope" in context:
            zone = local_timezone(nonempty(context.get("timezone"), "context timezone"))
            if not _applies(context["scope"], at.astimezone(zone), scene):
                continue
        candidates.append((index, context))
        if "topic" in context:
            topic = context["topic"]
            rank = _priority(context, index)
            if topic not in winners or rank > winners[topic]:
                winners[topic] = rank

    # Preserve workspace order and only disclose the IDs of displaced candidates.
    matches, overridden = [], []
    for index, context in candidates:
        if "topic" in context and winners[context["topic"]][-1] != index:
            overridden.append(context["id"])
        else:
            matches.append(_public(context))
    return dict(matches=matches, busy=busy, overridden_ids=overridden)
