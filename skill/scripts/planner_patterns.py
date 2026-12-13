"""Suggest patterns from explicit observations without reading or storing history."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta

from planner_core import PlannerError, local_timezone, nonempty, timestamp

EVIDENCE = ("actual", "correction")
SOURCES = EVIDENCE + ("planned", "accepted", "checked", "chat_timestamp",
                      "calendar", "inferred", "focus_timestamp")
WINDOW = timedelta(days=28)


def _invalid(message):
    raise PlannerError(message, "invalid_pattern_input")


def _observation(row, index):
    label = f"observations item {index}"
    if not isinstance(row, dict) or row.keys() - {"at", "activity", "source", "scene", "basis"}:
        _invalid(f"{label} must contain only at, activity, source and optional scene and basis.")
    if row.get("source") not in SOURCES:
        _invalid(f"{label} source must be one of {', '.join(SOURCES)}.")
    if "basis" in row and row["basis"] not in ("self_report", "timestamp", "inferred"):
        _invalid(f"{label} has an invalid basis.")
    try:
        activity = nonempty(row.get("activity"), f"{label} activity").strip()
        scene = nonempty(row["scene"], f"{label} scene").strip() if "scene" in row else ""
    except PlannerError as exc:
        _invalid(str(exc))
    if len(activity) > 80 or len(activity.splitlines()) > 1:
        _invalid(f"{label} activity must be a single line of at most 80 characters.")
    try:
        at = timestamp(row.get("at"))
    except (PlannerError, OverflowError):
        _invalid(f"{label} at must be an RFC3339 date-time with UTC offset.")
    return at, activity, row["source"], scene


def _suggestion(activity, scope, sources):
    counts = {source: sources.count(source) for source in EVIDENCE}
    return dict(activity=activity, scope=scope, days=len(sources),
                source_counts=counts, needs_confirmation=True)


def _group_days(observations, zone, now, require_report):
    # Use absolute instants so different offsets for the same event cannot
    # disguise contradictions. Other times in the same day remain independent.
    slots = defaultdict(dict)
    for index, row in enumerate(observations, 1):
        at, activity, source, scene = _observation(row, index)
        if source not in EVIDENCE or not timedelta(0) <= now - at <= WINDOW:
            continue
        # Unqualified legacy records still support raw analysis. They cannot
        # trigger a prompt, even if a caller classified a chat time as actual.
        if (require_report or "basis" in row) and row.get("basis") != "self_report":
            continue
        slots[at].setdefault(source, set()).add((activity, scene))

    groups = defaultdict(dict)
    for at, slot in slots.items():
        source = "correction" if "correction" in slot else "actual"
        # A correction can change the scene itself. Resolve the whole instant
        # before grouping by scene, dropping duplicate copies without labels.
        choices = slot[source]
        tagged = {activity for activity, scene in choices if scene}
        choices = [(a, s) for a, s in choices if s or a not in tagged]
        if len(choices) != 1:
            continue
        (activity, scene), = choices
        day = at.astimezone(zone).date()
        days = groups[activity, scene]
        if day not in days or source == "correction":
            days[day] = source
    return groups


def suggest_patterns(observations, timezone, now, *, require_report=False):
    """Return proposals only, from the last 28 elapsed days including both endpoints.

    Validate every row. Only actuals and corrections contribute to counts
    or participate in resolving conflicts at the same instant.
    Count each local date once per activity and scene, preferring corrections.
    A tie between observations at the same instant is discarded unless
    a unique correction resolves it. Keep scene evidence in that scene and
    narrow its scope to repeated weekdays when available. Without a scene,
    each weekday must have at least two dates independently.
    """
    if not isinstance(observations, list):
        _invalid("observations must be a list.")
    if not isinstance(now, datetime) or now.utcoffset() is None:
        _invalid("now must be a timezone-aware datetime.")
    if not isinstance(timezone, str):
        _invalid("timezone must be an IANA timezone name.")
    try:
        zone = local_timezone(timezone)
    except PlannerError:
        _invalid("timezone must be a valid IANA timezone name.")
    try:
        groups = _group_days(observations, zone, now.astimezone(UTC), require_report)
    except OverflowError:
        _invalid("Date-time is out of range in the requested timezone.")
    result = []
    for (activity, scene), days in sorted(groups.items()):
        if len(days) < 2:
            continue
        weekdays = defaultdict(list)
        for day, source in days.items():
            weekdays[day.isoweekday()].append(source)
        repeated = sorted(w for w, sources in weekdays.items() if len(sources) >= 2)
        if not scene:
            for w in repeated:
                result.append(_suggestion(activity, {"weekdays": [w]}, weekdays[w]))
        elif repeated:
            scope = {"scene": scene, "weekdays": repeated}
            result.append(_suggestion(activity, scope, [s for w in repeated for s in weekdays[w]]))
        else:
            result.append(_suggestion(activity, {"scene": scene}, list(days.values())))
    return result
