"""Private planning memory. No network, native-app calls, or external writes."""

import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
from datetime import UTC, datetime, time, timedelta
from uuid import uuid4

from planner_core import PlannerError, day, interval, local_timezone, stamp, timestamp
from planner_memory import recall, validate_memory

STATE_SCHEMA = "time-planner.workspace.v1"
COMMAND_SCHEMA = "time-planner.workspace-command.v1"
PROVIDERS = ("ticktick", "apple_calendar", "apple_reminders")
HISTORY_LIMIT = 20


def fail(message, code="invalid_workspace_input"):
    raise PlannerError(message, code)


def text(value, name):
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        fail(f"{name} must be nonempty text.")
    return value


def object_value(value, name):
    if not isinstance(value, dict):
        fail(f"{name} must be an object.")
    return value


def now_value(value):
    value = datetime.now(UTC) if value is None else value
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        fail("now must be an aware datetime.")
    return value.astimezone(UTC)


def empty_workspace():
    return dict(schema=STATE_SCHEMA, revision=0, contexts=[], drafts=[], suppressions=[],
                history=[], external_records=[])


def source_value(value):
    object_value(value, "source")
    provider = value.get("provider")
    if provider not in PROVIDERS:
        fail("Unknown source provider.")
    output = dict(provider=provider, id=text(value.get("id"), "source id"))
    if provider == "ticktick" or value.get("project_id") is not None:
        output["project_id"] = text(value.get("project_id"), "source project_id")
    return output


def suggestion_key(item):
    if "source" in item:
        source = source_value(item["source"])
        return "source:" + json.dumps(source, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    normalized = " ".join(text(item.get("title"), "title").split()).casefold()
    return "title:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def validate_schedule(item):
    if "start" in item or "end" in item:
        interval((item.get("start"), item.get("end")))
        if "date" in item:
            fail("Use either start/end or date on a draft item.")
    if "date" in item:
        day(item["date"])


def validate_context(context):
    object_value(context, "context")
    text(context.get("id"), "context id")
    text(context.get("text"), "context text")
    local_timezone(text(context.get("timezone"), "context timezone"))
    timestamp(context.get("created_at"))
    timestamp(context.get("updated_at"))
    if context.get("kind") == "background":
        expiry = timestamp(context.get("expires_at"))
        if "busy_start" in context or "busy_end" in context:
            _, end = interval((context.get("busy_start"), context.get("busy_end")))
            if end > expiry:
                fail("Busy interval extends beyond background expiry.")
    elif context.get("kind") == "preference":
        if context.get("remember") is not True:
            fail("Permanent preferences require explicit remember:true.")
        text(context.get("instruction"), "remember instruction")
        if "expires_at" in context or "busy_start" in context or "busy_end" in context:
            fail("Use an expiring background entry for temporary constraints.")
    else:
        fail("Context kind must be background or preference.")
    validate_memory(context)


def validate_draft(draft):
    object_value(draft, "draft")
    text(draft.get("id"), "draft id")
    text(draft.get("title"), "draft title")
    local_timezone(text(draft.get("timezone"), "draft timezone"))
    timestamp(draft.get("expires_at"))
    timestamp(draft.get("created_at"))
    if not isinstance(draft.get("items"), list) or not draft["items"]:
        fail("A draft requires a nonempty items array.")
    seen = set()
    for number, item in enumerate(draft["items"], 1):
        object_value(item, "draft item")
        identifier = text(item.get("item_id"), "item_id")
        if identifier in seen or type(item.get("number")) is not int or item["number"] != number:
            fail("Draft item IDs and displayed numbering must be unique and stable.")
        seen.add(identifier)
        text(item.get("title"), "item title")
        if item.get("status") not in ("accepted", "suggested"):
            fail("Invalid draft item status.")
        validate_schedule(item)
        if "source" in item:
            source_value(item["source"])


def validate_records(records, validator, label, id_key="id"):
    if not isinstance(records, list):
        fail(f"{label} must be an array.")
    seen = set()
    for record in records:
        validator(record)
        identifier = record[id_key]
        if identifier in seen:
            fail(f"Duplicate {label} identity.")
        seen.add(identifier)


def validate_suppression(item):
    object_value(item, "suppression")
    text(item.get("key"), "suppression key")
    timestamp(item.get("expires_at"))


def validate_external(item):
    object_value(item, "external record")
    text(item.get("id"), "external record id")
    text(item.get("instruction"), "external write instruction")
    timestamp(item.get("recorded_at"))
    if item.get("provider") not in PROVIDERS:
        fail("Unknown external provider.")
    if item.get("operation") not in ("create", "update", "delete", "complete"):
        fail("Unknown external operation.")
    if item.get("status") not in ("saved", "unknown", "failed"):
        fail("Unknown external outcome.")
    if item["status"] == "saved" or "external_id" in item:
        text(item.get("external_id"), "external_id")
    if "project_id" in item:
        text(item["project_id"], "project_id")
    if "draft_id" in item or "item_id" in item:
        text(item.get("draft_id"), "draft_id")
        text(item.get("item_id"), "item_id")
    if item.get("safe_to_retry") is not False:
        fail("External receipts never grant retry authorization.")


def validate_state(value):
    object_value(value, "workspace")
    if value.get("schema") != STATE_SCHEMA or type(value.get("revision")) is not int or value["revision"] < 0:
        fail("Unknown or invalid workspace schema.")
    validate_records(value.get("contexts"), validate_context, "contexts")
    validate_records(value.get("drafts"), validate_draft, "drafts")
    validate_records(value.get("suppressions"), validate_suppression, "suppressions", "key")
    validate_records(value.get("external_records"), validate_external, "external_records")
    history = value.get("history")
    if not isinstance(history, list) or len(history) > HISTORY_LIMIT:
        fail("Invalid local undo history.")
    for event in history:
        object_value(event, "history entry")
        text(event.get("id"), "history id")
        timestamp(event.get("at"))
        if event.get("action") not in ("draft.put", "draft.select", "draft.dismiss"):
            fail("Unknown local undo action.")
        before = object_value(event.get("before"), "history before")
        validate_records(before.get("drafts"), validate_draft, "history drafts")
        validate_records(before.get("suppressions"), validate_suppression, "history suppressions", "key")
    return value


def state_path(state_dir, *, create=False):
    path = Path(state_dir).expanduser().absolute()
    # Personal records must not be stored even in an ignored subdirectory of a repository.
    resolved = path.resolve()
    if resolved.is_relative_to(Path(__file__).resolve().parents[1]):
        fail("Store private records outside the skill installation.", "unsafe_state_dir")
    if any((parent / ".git").exists() for parent in (resolved, *resolved.parents)):
        fail("Store personal workspace data outside Git repositories.", "unsafe_state_dir")
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            fail("Use an owned, nonsymlink private state directory with mode 0700.", "unsafe_state_dir")
    return path


def check_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        fail("Workspace files must be owned regular files with mode 0600.", "unsafe_state_file")


def read_workspace(state_dir):
    folder = state_path(state_dir)
    path = folder / "workspace.json"
    if not path.exists() and not path.is_symlink():
        return empty_workspace()
    check_file(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            value = json.load(stream)
        return validate_state(value)
    except (ValueError, TypeError, KeyError, UnicodeError) as exc:
        raise PlannerError("Workspace state is invalid; it was not overwritten.", "invalid_workspace_state") from exc


def active_workspace(state, now, timezone):
    validate_state(state)
    now = now_value(now)
    local_timezone(text(timezone, "timezone"))
    output = dict(background=[], preferences=[], accepted=[], suggestions=[], suppressed=[],
                  external_records=copy.deepcopy(state["external_records"]))
    for context in state["contexts"]:
        if context["kind"] == "preference":
            output["preferences"].append(copy.deepcopy(context))
        elif timestamp(context["expires_at"]) > now:
            output["background"].append(copy.deepcopy(context))
    suppressions = {item["key"]: item["expires_at"] for item in state["suppressions"]
                    if timestamp(item["expires_at"]) > now}
    for draft in state["drafts"]:
        if timestamp(draft["expires_at"]) <= now:
            continue
        for item in draft["items"]:
            entry = dict(copy.deepcopy(item), draft_id=draft["id"], draft_title=draft["title"],
                         expires_at=draft["expires_at"], timezone=draft["timezone"])
            if item["status"] == "accepted":
                output["accepted"].append(entry)
            elif suggestion_key(item) in suppressions:
                entry["dismissed_until"] = suppressions[suggestion_key(item)]
                output["suppressed"].append(entry)
            else:
                output["suggestions"].append(entry)
    return output


def find(records, identifier, label):
    identifier = text(identifier, f"{label} id")
    for record in records:
        if record["id"] == identifier:
            return record
    fail(f"Unknown {label} id.", "workspace_not_found")


def selection(request, draft, now, field="numbers"):
    if timestamp(draft["expires_at"]) <= now:
        fail("This draft has expired; generate a current draft first.", "draft_expired")
    numbers = request.get(field)
    if (not isinstance(numbers, list) or any(type(n) is not int or n < 1 or n > len(draft["items"]) for n in numbers)
            or len(set(numbers)) != len(numbers)):
        fail(f"{field} must be unique displayed 1-based item numbers.")
    return set(numbers)


def prune_expired(state, now):
    counts = dict(background=0, drafts=0, suppressions=0, history=0)
    contexts = [item for item in state["contexts"]
                if item["kind"] == "preference" or timestamp(item["expires_at"]) > now]
    counts["background"] = len(state["contexts"]) - len(contexts)
    state["contexts"] = contexts
    for key in ("drafts", "suppressions"):
        retained = [item for item in state[key] if timestamp(item["expires_at"]) > now]
        counts[key] = len(state[key]) - len(retained)
        state[key] = retained
    live_drafts = {item["id"] for item in state["drafts"]}
    history = []
    for event in state["history"]:
        # An expired arrangement is no longer a target for "undo the last arrangement".
        if event.get("draft_id") not in live_drafts:
            counts["history"] += 1
            continue
        for key in ("drafts", "suppressions"):
            event["before"][key] = [item for item in event["before"][key]
                                     if timestamp(item["expires_at"]) > now]
        history.append(event)
    state["history"] = history
    return counts


def apply_request(state, request, now, zone):
    action = request["action"]
    at = stamp(now, zone)
    details = {}
    early_pruned = prune_expired(state, now) if action == "undo" else {}
    before = {key: copy.deepcopy(state[key]) for key in ("drafts", "suppressions")}
    if action == "prune":
        pass
    elif action == "context.put":
        previous = find(state["contexts"], request["id"], "context") if "id" in request else None
        if request.keys() - {"schema", "action", "timezone", "kind", "id", "text", "expires_at",
                             "remember", "instruction", "busy_start", "busy_end", "scope", "topic",
                             "gap_minutes"}:
            fail("Unsupported context field. Put applicability constraints inside scope.")
        context = dict(id=previous["id"] if previous else uuid4().hex,
                       kind=request.get("kind"), text=request.get("text"), timezone=zone.key,
                       created_at=previous["created_at"] if previous else at, updated_at=at)
        # A wording-only correction must not turn a scoped rule into a global one.
        # Never inherit consent or its supporting instruction from the previous edit.
        if previous and "scope" in previous and "scope" not in request:
            context["timezone"] = previous["timezone"]
        if previous and "busy_start" in previous and not request.keys() & {"busy_start", "busy_end"}:
            context.update(busy_start=previous["busy_start"], busy_end=previous["busy_end"])
        for key in ("topic", "scope", "gap_minutes"):
            if key in request:
                context[key] = copy.deepcopy(request[key])
            elif previous and key in previous:
                context[key] = copy.deepcopy(previous[key])
        for key in ("expires_at", "remember", "instruction", "busy_start", "busy_end"):
            if key in request:
                context[key] = request[key]
        validate_context(context)
        if context["kind"] == "background" and timestamp(context["expires_at"]) <= now:
            fail("Background expiry must be in the future.")
        if previous:
            state["contexts"].remove(previous)
        state["contexts"].append(context)
        details["context"] = context
    elif action == "context.remove":
        context = find(state["contexts"], request.get("id"), "context")
        state["contexts"].remove(context)
        details["removed_id"] = context["id"]
    elif action == "draft.put":
        draft = dict(id=uuid4().hex, title=request.get("title"), timezone=zone.key,
                     expires_at=request.get("expires_at"), created_at=at, items=[])
        if not isinstance(request.get("items"), list):
            fail("items must be an array.")
        for number, raw in enumerate(request["items"], 1):
            object_value(raw, "draft item")
            item = dict(item_id=uuid4().hex, number=number, title=raw.get("title"), status="suggested")
            for key in ("start", "end", "date"):
                if key in raw:
                    item[key] = raw[key]
            if "source" in raw:
                item["source"] = source_value(raw["source"])
            draft["items"].append(item)
        validate_draft(draft)
        if timestamp(draft["expires_at"]) <= now:
            fail("Draft expiry must be in the future.")
        state["drafts"].append(draft)
        details["draft"] = draft
    elif action in ("draft.select", "draft.dismiss"):
        draft = find(state["drafts"], request.get("draft_id"), "draft")
        numbers = selection(request, draft, now)
        dismiss_numbers = numbers if action == "draft.dismiss" else (
            selection(request, draft, now, "dismiss_numbers") if "dismiss_numbers" in request else set())
        if action == "draft.select":
            for item in draft["items"]:
                item["status"] = "accepted" if item["number"] in numbers else "suggested"
        if dismiss_numbers:
            tomorrow = now.astimezone(zone).date() + timedelta(days=1)
            expiry = stamp(datetime.combine(tomorrow, time.min, tzinfo=zone), zone)
            for item in draft["items"]:
                if item["number"] in dismiss_numbers:
                    key = suggestion_key(item)
                    state["suppressions"] = [entry for entry in state["suppressions"] if entry["key"] != key]
                    state["suppressions"].append(dict(key=key, expires_at=expiry))
        details["draft"] = draft
    elif action == "undo":
        if not state["history"]:
            fail("There is no local draft change to undo.", "nothing_to_undo")
        event = state["history"].pop()
        old = {draft["id"]: draft for draft in event["before"]["drafts"]}
        current = {draft["id"]: draft for draft in state["drafts"]}
        changed = {key for key in old.keys() | current.keys() if old.get(key) != current.get(key)}
        # Dismissals can have unchanged draft records but still require an honest external-state notice.
        if event.get("draft_id"):
            changed.add(event["draft_id"])
        details["external_followup"] = [copy.deepcopy(record) for record in state["external_records"]
                                        if record["status"] != "failed" and
                                        (record.get("draft_id") in changed or
                                         ("draft_id" not in record and timestamp(record["recorded_at"]) >= timestamp(event["at"])))]
        for key in ("drafts", "suppressions"):
            state[key] = copy.deepcopy(event["before"][key])
        details.update(undone_action=event["action"], undone_history_id=event["id"],
                       message="Only the local draft change was undone; application records were not changed.")
    elif action == "external.record":
        record = dict(id=uuid4().hex, recorded_at=at, safe_to_retry=False)
        for key in ("instruction", "provider", "operation", "status", "external_id", "project_id", "draft_id", "item_id"):
            if key in request:
                record[key] = request[key]
        validate_external(record)
        if "draft_id" in record:
            draft = find(state["drafts"], record["draft_id"], "draft")
            if not any(item["item_id"] == record["item_id"] for item in draft["items"]):
                fail("Unknown draft item for external receipt.")
        state["external_records"].append(record)
        details["record"] = record
    else:
        fail("Unknown workspace action.")
    if action in ("draft.put", "draft.select", "draft.dismiss"):
        event = dict(id=uuid4().hex, action=action, at=at, before=before,
                     draft_id=details["draft"]["id"])
        state["history"].append(event)
        state["history"] = state["history"][-HISTORY_LIMIT:]
        details["history_id"] = event["id"]
    state["revision"] += 1
    details["pruned"] = prune_expired(state, now)
    for key, count in early_pruned.items():
        details["pruned"][key] += count
    validate_state(state)
    return details


def write_state(path, state):
    fd, temporary = tempfile.mkstemp(prefix=".workspace.", dir=path.parent)
    staged = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        staged.replace(path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        staged.unlink(missing_ok=True)


def review_activity(state, request, now, zone):
    """Return at most one suggestion for an unresolved decision, never a profile."""
    from planner_patterns import suggest_patterns

    targets = request.get("targets")
    if not isinstance(targets, list) or not targets:
        fail("review requires a nonempty list of targets.")
    pending = []
    for target in targets:
        if not isinstance(target, dict) or target.keys() - {"at", "scene", "needs_decision"}:
            fail("Expected a target with at, optional scene and needs_decision.")
        required = target.get("needs_decision", False)
        if type(required) is not bool:
            fail("needs_decision must be a boolean.")
        scene = text(target["scene"], "scene").strip() if "scene" in target else None
        try:
            at = timestamp(target.get("at"))
            weekday = at.astimezone(zone).isoweekday()
        except (PlannerError, OverflowError):
            fail("Each review target requires an offset-bearing timestamp.")
        if required and at >= now:
            pending.append((at, weekday, scene))

    candidates = suggest_patterns(request.get("observations"), zone.key, now, require_report=True)
    if not candidates or not pending:
        return None
    accepted = active_workspace(state, now, zone.key)["accepted"]
    for at, weekday, scene in pending:
        # Never transfer a weekday-only observation into a particular scene.
        choices = [c for c in candidates if c["scope"].get("scene") == scene
                   and ("weekdays" not in c["scope"] or weekday in c["scope"]["weekdays"])]
        if len(choices) != 1:
            continue
        known = recall(state, at, zone.key, scene, now=now)
        if known["busy"] or any(r.get("topic") == "activity" for r in known["matches"]):
            continue
        if any("start" in item and timestamp(item["start"]) <= at < timestamp(item["end"])
               and at < timestamp(item["expires_at"]) for item in accepted):
            continue
        return choices[0]
    return None


def workspace_command(state_dir, request, now=None):
    object_value(request, "request")
    if request.get("schema") != COMMAND_SCHEMA:
        fail("Expected a workspace-command.v1 request.")
    action = text(request.get("action"), "action")
    zone = local_timezone(text(request.get("timezone"), "timezone"))
    now = now_value(now)
    base = dict(ok=True, schema=STATE_SCHEMA, external_mutations=False, generated_at=stamp(now, zone))
    if action == "patterns":
        from planner_patterns import suggest_patterns
        return dict(base, read_only=True,
                    candidates=suggest_patterns(request.get("observations"), zone.key, now))
    if action == "review":
        state = read_workspace(state_dir)
        return dict(base, read_only=True, revision=state["revision"],
                    candidate=review_activity(state, request, now, zone))
    if action == "recall":
        state = read_workspace(state_dir)
        at = timestamp(request["at"]) if "at" in request else now
        result = recall(state, at, zone.key, request.get("scene"), now=now)
        return dict(base, read_only=True, revision=state["revision"], at=stamp(at, zone), **result)
    if action == "show":
        state = read_workspace(state_dir)
        return dict(base, read_only=True, revision=state["revision"], workspace=active_workspace(state, now, zone.key))
    if action not in ("context.put", "context.remove", "draft.put", "draft.select", "draft.dismiss", "undo", "external.record", "prune"):
        fail("Unknown workspace action.")
    folder = state_path(state_dir, create=True)
    lock_path = folder / "workspace.lock"
    if lock_path.exists() or lock_path.is_symlink():
        check_file(lock_path)
    fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise PlannerError("Another workspace writer is active; retry after it finishes.", "writer_busy") from exc
        state = read_workspace(folder)
        details = apply_request(state, request, now, zone)
        write_state(folder / "workspace.json", state)
        return dict(base, read_only=False, revision=state["revision"], workspace=active_workspace(state, now, zone.key), **details)
    finally:
        os.close(fd)
