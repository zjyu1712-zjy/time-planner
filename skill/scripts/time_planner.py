#!/usr/bin/env python3
"""CLI for local time planning and the TimePlannerBridge macOS app."""

import argparse
import fcntl
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from planner_core import (
    BLOCK_ALARM, DAY_RE, GAP, HORIZON, MINUTE, PlannerError,
    active_deadline_alarms, alarm_safe_start, build_plan, ceil_minute,
    clean_completed, day, integer, interval, local_timezone, merge, nonempty,
    records, stamp, subtract, task_fingerprints, timestamp,
)

STATE_DIR = Path.home() / "Library/Application Support/TimePlanner"
BRIDGE_APP = Path.home() / "Applications/TimePlannerBridge.app"
DEFAULT_CONFIG = {"timezone": None, "windows": [], "calendar_ids": None}
PLAN_VERSION = 1
ACTION_TIMEOUTS = {"authorize": 180, "snapshot": 90, "apply": 90,
                   "authorize-calendar": 180, "calendar-snapshot": 90, "calendar-apply": 90}
WRITE_ACTIONS = {"apply", "setup", "calendar-apply", "setup-calendar"}
UNKNOWN_WRITE_ERRORS = {"bridge_timeout", "bridge_no_response", "bridge_invalid_response"}
APPLY_FIELDS = {"operations", "calendar_ids", "task_fingerprints",
                "expected_task_list_id", "expected_plan_calendar_id"}
CALENDAR_APPLY_FIELDS = {"operation", "calendar_ids", "expected_plan_calendar_id"}


def json_object(path):
    try:
        with path.open(encoding="utf-8") as source:
            value = json.load(source)
    except (OSError, UnicodeError, ValueError) as exc:
        raise PlannerError(f"Could not read JSON from {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise PlannerError(f"Expected a JSON object in {path}.")
    return value


def bridge_response(path, action, operation=None):
    result = json_object(path)
    if type(result.get("ok")) is not bool:
        raise PlannerError("Missing boolean ok field.")
    if not result["ok"] and not all(isinstance(result.get(key), str) for key in ("error", "message")):
        raise PlannerError("Missing bridge error code or message.")
    if action in ("apply", "calendar-apply") and (result["ok"] or "results" in result):
        items = result.get("results")
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise PlannerError("Invalid apply results.")
        if action == "calendar-apply":
            if len(items) > 1 or (result["ok"] and len(items) != 1):
                raise PlannerError("A calendar write must identify its single result.")
            for item in items:
                kind = item.get("op")
                statuses = {"create_event": ("created", "unchanged"),
                            "update_event": ("updated", "unchanged"),
                            "delete_event": ("deleted", "unchanged")}
                if not isinstance(kind, str) or kind not in statuses or item.get("status") not in statuses[kind]:
                    raise PlannerError("Invalid standalone event result.")
                nonempty(item.get("id"), "Saved native event ID")
                nonempty(item.get("event_id"), "Saved logical event ID")
                if operation is not None and (kind != operation.get("op") or item["event_id"] != operation.get("event_id")):
                    raise PlannerError("Calendar result does not identify the requested operation.")
    return result


def save_json(path, value):
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    stage = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        stage.replace(path)
    finally:
        stage.unlink(missing_ok=True)


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise PlannerError(f"Use a private state directory owned by you with mode 0700: {path}",
                           "unsafe_state_dir")
    return path


class Runtime:
    def __init__(self, state_dir, bridge_app):
        self.state = private_dir(state_dir.expanduser().absolute())
        self.app = bridge_app.expanduser().absolute()

    @contextmanager
    def locked(self, *, mutation=False):
        # Serialize commands that can mutate state or EventKit.
        fd = os.open(self.state / "write.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise PlannerError("Another Time Planner command is writing. Try again after it exits.",
                                   "writer_busy") from exc
            recovered = self.resolve_pending_writes() if mutation else []
            yield recovered
        finally:
            os.close(fd)

    def receipt_files(self):
        path = self.state / "receipts"
        if path.exists():
            yield from sorted(private_dir(path).glob("*.json"))

    def read_late_response(self, value, receipt):
        if not isinstance(value, str):
            raise PlannerError("The earlier write has no retained response path.")
        response = Path(value)
        transaction = response.parent
        if (response.name != "response.json" or transaction.parent != self.state
                or not transaction.name.startswith("bridge-") or not transaction.is_dir()):
            raise PlannerError("The earlier response path is outside its private transaction.")
        private_dir(transaction)
        request = transaction / "request.json"
        for file, allowed_modes in ((request, {0o600}), (response, {0o600, 0o644})):
            info = file.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) not in allowed_modes):
                raise PlannerError("The retained transaction files must be owner-controlled regular files.")
        action = receipt.get("bridge_action", "apply")
        if action not in WRITE_ACTIONS:
            raise PlannerError("The receipt does not describe a bridge write.")
        names = APPLY_FIELDS if action == "apply" else CALENDAR_APPLY_FIELDS if action == "calendar-apply" else set()
        fields = {key: receipt[key] for key in names if key in receipt}
        if json_object(request) != dict(action=action, **fields):
            raise PlannerError("The retained bridge request differs from the earlier write receipt.")
        outcome = bridge_response(response, action, fields.get("operation"))
        # Older bridges relied on the 0700 transaction directory for response privacy.
        response.chmod(0o600)
        return outcome

    def resolve_pending_writes(self):
        recovered = []
        for path in self.receipt_files():
            receipt = json_object(path)
            previous = receipt.get("response")
            if (isinstance(previous, dict) and type(previous.get("ok")) is bool
                    and previous.get("error") not in UNKNOWN_WRITE_ERRORS):
                continue
            location = previous.get("response_path") if isinstance(previous, dict) else None
            try:
                outcome = self.read_late_response(location, receipt)
            except (OSError, ValueError) as exc:
                details = {"receipt_path": str(path)}
                if isinstance(location, str):
                    details["response_path"] = location
                raise PlannerError(
                    f"A previous write has no confirmed result. New Calendar and Reminders writes are paused. {exc}",
                    "previous_write_unknown", **details,
                ) from exc
            receipt["response"] = outcome
            recovered.append((path, receipt))
        for path, receipt in recovered:
            save_json(path, receipt)
        return recovered

    def config(self):
        path = self.state / "config.json"
        return validate_config(json_object(path)) if path.exists() else DEFAULT_CONFIG.copy()

    def call(self, action, **fields):
        if not self.app.is_dir() or self.app.suffix != ".app":
            raise PlannerError(f"TimePlannerBridge app was not found at {self.app}.", "bridge_missing")
        transaction = Path(tempfile.mkdtemp(prefix="bridge-", dir=self.state))
        request = transaction / "request.json"
        response = transaction / "response.json"
        keep_transaction = False
        try:
            save_json(request, dict(action=action, **fields))
            try:
                process = subprocess.run(
                    ["/usr/bin/open", "-n", "-W", str(self.app), "--args",
                     "--request", str(request), "--response", str(response)],
                    capture_output=True, timeout=ACTION_TIMEOUTS.get(action, 45),
                )
            except subprocess.TimeoutExpired as exc:
                if not response.is_file():
                    keep_transaction = True
                    raise PlannerError(
                        "Timed out waiting for TimePlannerBridge. It may still be waiting for "
                        "macOS or finishing a write. Check the private response path before retrying.",
                        "bridge_timeout", response_path=str(response),
                    ) from exc
                process = None
            if not response.is_file():
                if process is not None and process.returncode:
                    context = process.stderr.decode(errors="replace").strip()
                    detail = f" macOS open exited {process.returncode}: {context}" if context else ""
                else:
                    detail = ""
                keep_transaction = action in WRITE_ACTIONS
                context = {"response_path": str(response)} if keep_transaction else {}
                raise PlannerError(f"TimePlannerBridge exited without a response.{detail}",
                                   "bridge_no_response", **context)
            try:
                result = bridge_response(response, action, fields.get("operation"))
            except PlannerError as exc:
                keep_transaction = True
                raise PlannerError(
                    "TimePlannerBridge returned a malformed response. A write outcome may be unknown.",
                    "bridge_invalid_response", response_path=str(response),
                ) from exc
            return result
        finally:
            if not keep_transaction:
                shutil.rmtree(transaction)

    def snapshot(self, start, end, calendar_ids):
        result = require_success(self.call(
            "snapshot", start=stamp(start), end=stamp(end), calendar_ids=calendar_ids,
        ))
        records(result)
        return result

    def bind_replay_ids(self, plan_id, operations):
        new_blocks = {
            operation["block_id"] for operation in operations
            if operation["op"] == "upsert_block" and "id" not in operation
        }
        if not new_blocks:
            return operations
        native_ids = {}
        for path in self.receipt_files():
            receipt = json_object(path)
            if receipt.get("command") != "apply" or receipt.get("plan_id") != plan_id:
                continue
            response = receipt.get("response", {})
            for result in response.get("results", []):
                block_id = result.get("block_id")
                if (result.get("op") == "upsert_block" and block_id in new_blocks
                        and result.get("status") in ("created", "updated", "unchanged")):
                    native_id = nonempty(result.get("id"), "Previously committed native block ID")
                    native_ids.setdefault(block_id, native_id)
        # A receipt binds an originally new block to an existing native event.
        # The bridge can accept an identical replay but cannot create a missing event with an ID.
        return [
            dict(operation, id=native_ids[operation["block_id"]])
            if operation.get("block_id") in native_ids else operation
            for operation in operations
        ]

    def bind_calendar_replay(self, operation, calendar_id):
        if operation["op"] != "create_event":
            return operation
        native_ids = set()
        for path in self.receipt_files():
            receipt = json_object(path)
            previous = receipt.get("operation", {})
            if (receipt.get("bridge_action") != "calendar-apply"
                    or previous.get("op") != "create_event"
                    or previous.get("event_id") != operation["event_id"]):
                continue
            for result in receipt.get("response", {}).get("results", []):
                if (result.get("op") == "create_event" and result.get("event_id") == operation["event_id"]
                        and result.get("status") in ("created", "unchanged")):
                    if receipt.get("expected_plan_calendar_id") != calendar_id:
                        raise PlannerError("This event identity was previously saved in a different calendar.",
                                           "calendar_identity_conflict")
                    native_ids.add(nonempty(result.get("id"), "Previously committed standalone native ID"))
        if len(native_ids) > 1 or (native_ids and operation.get("id") is not None and operation["id"] not in native_ids):
            raise PlannerError("Conflicting native IDs for the standalone event identity.", "calendar_identity_conflict")
        return dict(operation, id=next(iter(native_ids))) if native_ids else operation

    def write(self, action, operations, calendar_ids, *, guards=None, **context):
        if not operations:
            return dict(ok=True, results=[], local_only=True, **context)
        fields = dict(operations=operations, calendar_ids=calendar_ids, **(guards or {}))
        return self.write_with_receipt(action, "apply", fields, **context)

    def write_with_receipt(self, command, action, fields, **context):
        folder = private_dir(self.state / "receipts")
        path = folder / f"{uuid4()}.json"
        receipt = {
            "command": command, "bridge_action": action, "submitted_at": stamp(datetime.now(UTC)),
            **fields, **context,
        }
        save_json(path, receipt)
        try:
            response = self.call(action, **fields)
        except PlannerError as exc:
            response = exc.response
        receipt["response"] = response
        try:
            save_json(path, receipt)
        except (OSError, ValueError) as exc:
            # Keep the bridge's results visible even if the local receipt cannot be stored.
            return dict(
                ok=False, error="receipt_write_failed",
                message=f"Bridge returned a response but the execution receipt could not be saved: {exc}",
                bridge_response=response, receipt_path=str(path), **context,
            )
        return dict(response, receipt_path=str(path), **context)


def require_success(response):
    if not response["ok"]:
        extra = {key: value for key, value in response.items() if key not in {"ok", "error", "message"}}
        raise PlannerError(response["message"], response["error"], **extra)
    return response


def calendar_selection(value):
    if value is None:
        return None
    if not isinstance(value, list):
        raise PlannerError("calendar_ids must be null or a list of calendar IDs.")
    for item in value:
        nonempty(item, "Calendar ID")
    return list(dict.fromkeys(value))


def validate_config(value):
    unknown = value.keys() - DEFAULT_CONFIG.keys()
    if unknown:
        raise PlannerError(f"Unknown configuration fields: {', '.join(sorted(unknown))}.")
    settings = DEFAULT_CONFIG | value
    local_timezone(settings["timezone"])
    if not isinstance(settings["windows"], list):
        raise PlannerError("windows must be a list of [start, end] pairs.")
    for pair in settings["windows"]:
        interval(pair)
    settings["calendar_ids"] = calendar_selection(settings["calendar_ids"])
    return settings


def container_guards(source):
    return {
        "expected_task_list_id": nonempty(source.get("task_list_id"), "Snapshot task list ID"),
        "expected_plan_calendar_id": nonempty(source.get("plan_calendar_id"), "Snapshot plan calendar ID"),
    }


def plan_command(runtime, args, now):
    settings = runtime.config()
    zone = local_timezone(settings["timezone"])
    pairs = args.window if args.window is not None else settings["windows"]
    if not pairs:
        raise PlannerError("Provide one or more --window START END pairs or configure windows.")
    windows = merge(interval(pair) for pair in pairs)
    selection = settings["calendar_ids"]
    if args.snapshot:
        source = json_object(args.snapshot)
        try:
            read_start, read_end = interval((source.get("snapshot_start"), source.get("snapshot_end")))
        except PlannerError as exc:
            raise PlannerError("An offline snapshot requires snapshot_start and snapshot_end.",
                               "invalid_snapshot") from exc
        if any(end > now and (max(start, now) - GAP < read_start or end + GAP > read_end)
               for start, end in windows):
            raise PlannerError(
                "Offline snapshot must cover every requested future window and its ten-minute buffers.",
                "invalid_snapshot",
            )
        if "calendar_ids" in source:
            selection = calendar_selection(source["calendar_ids"])
    else:
        read_start = now - GAP
        read_end = max(windows[-1][1] + GAP, now + timedelta(days=7))
        source = runtime.snapshot(read_start, read_end, selection)
        now = datetime.now(UTC)
    container_guards(source)
    proposed = build_plan(source, windows, now, zone)
    plan = dict(
        ok=True, plan_version=PLAN_VERSION, plan_id=str(uuid4()),
        generated_at=stamp(now, zone), snapshot_captured_at=source.get("captured_at"),
        snapshot_start=stamp(read_start, zone), snapshot_end=stamp(read_end, zone),
        task_list_id=source.get("task_list_id"), plan_calendar_id=source.get("plan_calendar_id"),
        calendar_ids=selection, windows=[[stamp(start, zone), stamp(end, zone)] for start, end in windows],
        **proposed,
    )
    folder = private_dir(runtime.state / "plans")
    path = folder / f"{plan['plan_id']}.json"
    save_json(path, plan)
    return dict(plan, plan_path=str(path))


def checked_task_updates(value):
    if value.keys() - {"operations", "calendar_ids"}:
        raise PlannerError("Task update files accept operations and optional calendar_ids.")
    operations = value.get("operations")
    if not isinstance(operations, list) or not operations:
        raise PlannerError("Task update operations must be a non-empty list.")
    identity = {"op", "task_id", "id", "expected_fingerprint"}
    allowed = {"title", "notes", "due", "due_date", "priority", "estimate_minutes",
               "remaining_minutes", "splittable", "completed"}
    seen = set()
    for operation in operations:
        if not isinstance(operation, dict) or operation.get("op") != "upsert_task":
            raise PlannerError("A task update file can only edit existing reminders.")
        fields = operation.keys() - identity
        if not fields or fields - allowed:
            raise PlannerError("Each task update needs valid changed fields.")
        for key in ("task_id", "id", "expected_fingerprint"):
            nonempty(operation.get(key), f"Task update {key}")
        if operation["task_id"] in seen:
            raise PlannerError("Each task can be updated at most once per file.")
        seen.add(operation["task_id"])
        if operation.get("due") is not None:
            timestamp(operation["due"])
        if operation.get("due_date") is not None:
            day(operation["due_date"])
        if operation.get("due") is not None and operation.get("due_date") is not None:
            raise PlannerError("Task due and due_date cannot both be set.")
        if "title" in operation:
            nonempty(operation["title"], "Task title")
        if "notes" in operation:
            task_notes(operation["notes"])
        for key in ("estimate_minutes", "remaining_minutes"):
            if operation.get(key) is not None:
                integer(operation[key], key)
        if "priority" in operation:
            integer(operation["priority"], "Task priority", high=9)
        for key in ("splittable", "completed"):
            if key in operation and type(operation[key]) is not bool:
                raise PlannerError(f"Task {key} must be a boolean.")
    return operations, calendar_selection(value.get("calendar_ids"))


def checked_plan(value):
    if "plan_version" not in value:
        operations, selection = checked_task_updates(value)
        return operations, selection, {}
    guards = container_guards(value)
    fingerprints = value.get("task_fingerprints")
    if not isinstance(fingerprints, dict):
        raise PlannerError("A saved plan requires snapshot task fingerprints.")
    for task_id, fingerprint in fingerprints.items():
        nonempty(task_id, "Saved task ID")
        nonempty(fingerprint, "Saved task fingerprint")
    guards["task_fingerprints"] = fingerprints
    if value.get("ok") is not True or type(value["plan_version"]) is not int or value["plan_version"] != PLAN_VERSION:
        raise PlannerError("Expected a Time Planner version 1 plan.")
    nonempty(value.get("plan_id"), "Plan ID")
    operations = value.get("operations")
    if not isinstance(operations, list):
        raise PlannerError("Plan operations must be a list.")
    common = {"op", "block_id", "id", "expected_fingerprint"}
    block_fields = {"task_id", "title", "start", "end", "alarm_minutes", "locked"}
    block_ids = set()
    for operation in operations:
        if not isinstance(operation, dict) or operation.get("op") not in (
                "delete_block", "upsert_block"):
            raise PlannerError("A saved plan can only apply block changes.")
        upsert = operation["op"] == "upsert_block"
        fields = common | block_fields if upsert else common
        if operation.keys() - fields:
            raise PlannerError("Plan operation contains unknown fields.")
        block_id = nonempty(operation.get("block_id"), "Plan block ID")
        if block_id in block_ids:
            raise PlannerError(f"Plan contains more than one operation on block {block_id!r}.")
        block_ids.add(block_id)
        if not upsert or "id" in operation or "expected_fingerprint" in operation:
            nonempty(operation.get("id"), "Native block ID")
            nonempty(operation.get("expected_fingerprint"), "Plan block fingerprint")
        if upsert:
            task_id = nonempty(operation.get("task_id"), "Plan task ID")
            if task_id not in fingerprints:
                raise PlannerError(f"Plan is missing the snapshot fingerprint of task {task_id!r}.")
            nonempty(operation.get("title"), "Plan block title")
            interval((operation.get("start"), operation.get("end")))
            if (integer(operation.get("alarm_minutes"), "Block alarm") != BLOCK_ALARM
                    or operation.get("locked") is not False):
                raise PlannerError("Plan blocks require an unlocked block with a five-minute alarm.")
    return operations, calendar_selection(value.get("calendar_ids")), guards


def task_notes(value):
    markers = {"[time-planner]", "[/time-planner]"}
    if not isinstance(value, str) or "\x00" in value or markers & set(value.splitlines()):
        raise PlannerError("Task notes must be text without reserved metadata markers or NUL.")


def recovered_creation(recovered, command, intent):
    previous = []
    for path, receipt in recovered:
        original = receipt["command"]
        if original not in ("add", "test-notification"):
            continue
        context = {"task_id": receipt.get("task_id")} if original == "add" else {"test": receipt.get("test")}
        previous.append(dict(command=original, receipt_path=str(path), response=receipt["response"], **context))
        if len(recovered) == 1 and original == command:
            if command == "add":
                matches = receipt.get("operations") == [dict(intent, task_id=context["task_id"])]
            else:
                test = receipt.get("test", {})
                matches = all(test.get(key) == value for key, value in intent.items())
            if matches:
                return dict(receipt["response"], recovered=True, receipt_path=str(path), **context)
    if previous:
        return dict(
            ok=False, error="previous_write_recovered",
            message="A prior creation finished after the bridge disconnected. The requested new creation was not sent.",
            previous_writes=previous,
        )
    return None


def add_command(runtime, args):
    title = nonempty(args.title.strip(), "Task title")
    operation = dict(
        op="upsert_task", title=title,
        estimate_minutes=args.estimate, remaining_minutes=args.remaining,
        priority=integer(args.priority, "Priority", high=9), splittable=not args.unsplittable,
    )
    for field in ("estimate_minutes", "remaining_minutes"):
        if operation[field] is not None:
            integer(operation[field], field)
    if args.due is not None:
        if DAY_RE.fullmatch(args.due):
            operation["due_date"] = day(args.due).isoformat()
        else:
            timestamp(args.due)
            operation["due"] = args.due
    if args.notes is not None:
        task_notes(args.notes)
        operation["notes"] = args.notes
    with runtime.locked(mutation=True) as recovered:
        resumed = recovered_creation(recovered, "add", operation)
        if resumed is not None:
            return resumed
        operation["task_id"] = str(uuid4())
        return runtime.write("add", [operation], None, task_id=operation["task_id"])


def completion_command(runtime, args, now, only_task=None):
    until = timestamp(args.until) if args.until else now + HORIZON
    if until <= now:
        raise PlannerError("--until must be in the future.")
    with runtime.locked(mutation=not args.preview):
        selection = runtime.config()["calendar_ids"]
        snapshot = runtime.snapshot(now, until, selection)
        operations = clean_completed(snapshot, datetime.now(UTC), until, only_task)
        if args.preview:
            return dict(ok=True, operations=operations, checked_through=stamp(until))
        guards = dict(container_guards(snapshot), task_fingerprints=task_fingerprints(snapshot, operations))
        return runtime.write(args.command, operations, selection, guards=guards, checked_through=stamp(until))


def notification_command(runtime, args, now):
    minutes = integer(args.minutes, "Notification lead time", low=2, high=60)
    intent = {"mode": args.mode, "lead_minutes": minutes}
    with runtime.locked(mutation=True) as recovered:
        resumed = recovered_creation(recovered, "test-notification", intent)
        if resumed is not None:
            return resumed
        zone = local_timezone(runtime.config()["timezone"])
        base = ceil_minute(now + minutes * MINUTE)
        through = base + timedelta(hours=4)
        snapshot = runtime.snapshot(now - GAP, through, None)
        tasks, events = records(snapshot)
        # Refresh the clock after the read so an interactive or slow snapshot cannot
        # consume all the lead time before we submit these test items.
        base = max(base, ceil_minute(datetime.now(UTC) + minutes * MINUTE))
        past_alarms = active_deadline_alarms(tasks) | {
            start.replace(second=0, microsecond=0) - BLOCK_ALARM * MINUTE
            for start, _, event in events if event["managed"]
        }
        reminder_due = None
        if args.mode in ("reminders", "both"):
            reminder_due = alarm_safe_start(base, past_alarms, alarm_minutes=0)
            past_alarms.add(reminder_due)
        prefix = f"时间规划提醒测试 · {uuid4().hex[:8]}"
        task_id = str(uuid4())
        task = dict(
            op="upsert_task", task_id=task_id, title=f"{prefix} · 提醒事项",
            notes="用于核对 iPhone 通知。", estimate_minutes=0, remaining_minutes=0,
            priority=0, splittable=False,
        )
        operations = [task]
        test = dict(**intent, task_title=task["title"], task_id=task_id)
        if reminder_due is not None:
            task["due"] = stamp(reminder_due, zone)
            test["reminder_alarm_at"] = task["due"]
        if args.mode in ("calendar", "both"):
            alarm_floor = max(base, reminder_due + 2 * MINUTE) if reminder_due else base
            first = alarm_floor + BLOCK_ALARM * MINUTE
            occupied = [(start, end) for start, end, event in events
                        if event["busy"] or event["managed"]]
            available = subtract([(first, through)], occupied) if first < through else []
            for left, right in available:
                start = alarm_safe_start(left, past_alarms)
                end = start + 10 * MINUTE
                if end <= right:
                    break
            else:
                raise PlannerError("No free ten-minute test event slot in the next four hours.",
                                   "insufficient_capacity")
            block = dict(
                op="upsert_block", block_id=str(uuid4()), task_id=task_id,
                title=f"{prefix} · 日历", start=stamp(start, zone), end=stamp(end, zone),
                alarm_minutes=BLOCK_ALARM, locked=False,
            )
            operations.append(block)
            test.update(block_id=block["block_id"], calendar_title=block["title"],
                        calendar_alarm_at=stamp(start - BLOCK_ALARM * MINUTE, zone),
                        calendar_start_at=block["start"], calendar_end_at=block["end"])
        return runtime.write("test-notification", operations, None, guards=container_guards(snapshot), test=test)


def action(runtime, args):
    command = args.command
    if command == "config":
        if args.config_command == "show":
            return dict(ok=True, **runtime.config())
        settings = validate_config(json_object(args.config_path))
        with runtime.locked():
            save_json(runtime.state / "config.json", settings)
        return dict(ok=True, **settings)
    if command == "doctor":
        return runtime.call(command)
    if command == "authorize":
        with runtime.locked():
            return runtime.call(command)
    if command == "setup":
        with runtime.locked(mutation=True):
            return runtime.write_with_receipt("setup", "setup", {})

    now = datetime.now(UTC)
    if command == "snapshot":
        start, end = interval((args.start, args.end))
        selection = runtime.config()["calendar_ids"]
        response = runtime.snapshot(start, end, selection)
        output = dict(response, calendar_ids=selection, snapshot_start=stamp(start), snapshot_end=stamp(end))
        with runtime.locked():
            save_json(runtime.state / "snapshot.json", output)
        return output
    if command == "plan":
        if args.now is not None:
            if args.snapshot is None:
                raise PlannerError("--now is available only with an offline --snapshot.")
            now = timestamp(args.now)
        return plan_command(runtime, args, now)
    if command == "apply":
        value = json_object(args.plan_path)
        with runtime.locked(mutation=True):
            operations, selection, guards = checked_plan(value)
            context = {"plan_id": value["plan_id"]} if "plan_id" in value else {}
            if context:
                operations = runtime.bind_replay_ids(context["plan_id"], operations)
            return runtime.write("apply", operations, selection, guards=guards, **context)
    if command == "add":
        return add_command(runtime, args)
    if command == "complete":
        return completion_command(runtime, args, now, only_task=nonempty(args.task_id, "Task ID"))
    if command == "reconcile":
        return completion_command(runtime, args, now)
    if command == "test-notification":
        return notification_command(runtime, args, now)
    raise AssertionError(f"Unknown command {command!r}")


def calendar_command(runtime, args, command=None):
    from planner_calendar import checked_calendar_snapshot
    operation = args.calendar_command
    if operation == "authorize":
        with runtime.locked():
            return runtime.call("authorize-calendar")
    if operation == "setup":
        with runtime.locked(mutation=True):
            return runtime.write_with_receipt("calendar-setup", "setup-calendar", {})
    if operation == "snapshot":
        start, end = interval((args.start, args.end))
        selection = runtime.config()["calendar_ids"]
        result = require_success(runtime.call("calendar-snapshot", start=stamp(start), end=stamp(end),
                                              calendar_ids=selection))
        checked_calendar_snapshot(result)
        output = dict(result, snapshot_start=stamp(start), snapshot_end=stamp(end), calendar_ids=selection)
        with runtime.locked():
            save_json(runtime.state / "calendar-snapshot.json", output)
        return output
    if operation == "write":
        with runtime.locked(mutation=True):
            event = runtime.bind_calendar_replay(command["operation"], command["expected_plan_calendar_id"])
            fields = dict(operation=event, expected_plan_calendar_id=command["expected_plan_calendar_id"],
                          calendar_ids=command["calendar_ids"])
            return runtime.write_with_receipt("calendar-write", "calendar-apply", fields,
                                              instruction=command["instruction"])
    raise AssertionError(f"Unknown calendar command {operation!r}")


def parser():
    root = argparse.ArgumentParser(
        description="Keep private planning drafts, summarize connected sources, and explicitly manage Apple tasks.",
    )
    root.add_argument("--state-dir", type=Path, default=STATE_DIR, help=f"Private state directory (default: {STATE_DIR})")
    root.add_argument("--bridge-app", type=Path, default=BRIDGE_APP, help=f"Bridge app (default: {BRIDGE_APP})")
    commands = root.add_subparsers(dest="command", required=True)
    calendar = commands.add_parser("calendar", help="explicit standalone calendar operations, independent of reminders")
    calendar_commands = calendar.add_subparsers(dest="calendar_command", required=True)
    calendar_commands.add_parser("authorize", help="request Calendar permission only")
    calendar_commands.add_parser("setup", help="find or create only the dedicated iCloud calendar")
    calendar_snapshot = calendar_commands.add_parser("snapshot", help="read events without reading reminders")
    calendar_snapshot.add_argument("--start", required=True, help="RFC3339 start with UTC offset")
    calendar_snapshot.add_argument("--end", required=True, help="RFC3339 end with UTC offset")
    calendar_write = calendar_commands.add_parser("write", help="execute one explicitly instructed standalone event operation")
    calendar_write.add_argument("--input", type=Path, required=True, help="Private calendar-command JSON with explicit user instruction")
    calendar_write.add_argument("--preview", action="store_true", help="validate proposed fields without app access or local state")
    workspace = commands.add_parser("workspace", help="read or update private planning context and drafts; never write to apps")
    workspace.add_argument("--input", type=Path, required=True, help="Private workspace command JSON")
    workspace.add_argument("--now", metavar="RFC3339", help="As-of time for reproducible local operations")
    overview = commands.add_parser("overview", help="read-only today/week view of host-fetched sources and private drafts")
    overview.add_argument("--input", type=Path, required=True, help="Minimized overview input JSON")
    overview.add_argument("--period", choices=("today", "week"), default="today")
    overview.add_argument("--now", metavar="RFC3339", help="As-of time for reproducible offline views")
    advice = commands.add_parser("advise", help="produce read-only advice from host-fetched TickTick and Health JSON")
    advice.add_argument("--input", type=Path, required=True, help="Minimized read-only integration input JSON")
    advice.add_argument("--calendar-snapshot", type=Path, help="Optional existing calendar snapshot for conflict checking")
    advice.add_argument("--personalize", action="store_true",
                        help="Read local busy times, accepted blocks, and matching break rules")
    advice.add_argument("--scene", help="Context for this personalized run, e.g. a workshop")
    advice.add_argument("--window", nargs=2, action="append", metavar=("START", "END"),
                        help="Explicit RFC3339 availability, repeatable; omitted means task advice only")
    advice.add_argument("--now", metavar="RFC3339", help="As-of time for reproducible offline advice")
    commands.add_parser("doctor", help="report EventKit permissions without prompting")
    commands.add_parser("authorize", help="ask macOS for EventKit full access")
    commands.add_parser("setup", help="create or find the dedicated iCloud list and calendar")
    snap = commands.add_parser("snapshot", help="read reminders and events and save a local snapshot")
    snap.add_argument("--start", required=True, help="RFC3339 interval start with UTC offset")
    snap.add_argument("--end", required=True, help="RFC3339 interval end with UTC offset")

    add = commands.add_parser("add", help="save a task in the dedicated reminder list")
    add.add_argument("title")
    add.add_argument("--due", help="YYYY-MM-DD date or RFC3339 date-time with UTC offset")
    add.add_argument("--estimate", type=int, metavar="MINUTES")
    add.add_argument("--remaining", type=int, metavar="MINUTES")
    add.add_argument("--priority", type=int, default=0, help="1 is highest, 9 is lowest, 0 is unset")
    add.add_argument("--unsplittable", action="store_true", help="allocate all remaining minutes together")
    add.add_argument("--notes")

    plan = commands.add_parser("plan", help="save proposed operations without writing to EventKit")
    plan.add_argument("--window", nargs=2, action="append", metavar=("START", "END"),
                      help="RFC3339 working window, repeatable (defaults to config windows)")
    plan.add_argument("--snapshot", type=Path, help="use an offline snapshot JSON file")
    plan.add_argument("--now", metavar="RFC3339", help="as-of date-time for an offline snapshot")
    apply = commands.add_parser("apply", help="explicitly apply a saved plan or task update to EventKit")
    apply.add_argument("plan_path", type=Path)

    complete = commands.add_parser("complete", help="complete a task and remove its future editable blocks")
    complete.add_argument("task_id", help="task_id returned by add or snapshot")
    reconcile = commands.add_parser("reconcile", help="remove future editable blocks for completed reminders")
    for item in (complete, reconcile):
        item.add_argument("--until", help="RFC3339 cleanup horizon (default: 366 days from now)")
        item.add_argument("--preview", action="store_true", help="show the cleanup operations without writing")

    notify = commands.add_parser("test-notification", help="save clearly named notification test items")
    notify.add_argument("--mode", choices=("both", "reminders", "calendar"), default="both")
    notify.add_argument("--minutes", type=int, default=5, help="first alarm lead time in minutes (2–60, default: 5)")

    config = commands.add_parser("config", help="read or replace local JSON preferences")
    config_commands = config.add_subparsers(dest="config_command", required=True)
    config_commands.add_parser("show", help="show effective preferences")
    set_config = config_commands.add_parser("set", help="validate and replace preferences from a JSON file")
    set_config.add_argument("config_path", type=Path)
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "calendar":
            from planner_calendar import calendar_preview, checked_calendar_command
            value = checked_calendar_command(json_object(args.input)) if args.calendar_command == "write" else None
            if args.calendar_command == "snapshot":
                interval((args.start, args.end))
            if args.calendar_command == "write" and args.preview:
                response = calendar_preview(value)
            else:
                response = calendar_command(Runtime(args.state_dir, args.bridge_app), args, value)
        elif args.command == "workspace":
            from planner_workspace import workspace_command
            response = workspace_command(args.state_dir, json_object(args.input),
                                         now=timestamp(args.now) if args.now else None)
        elif args.command == "overview":
            from planner_overview import generate_overview
            from planner_workspace import read_workspace
            response = generate_overview(json_object(args.input), read_workspace(args.state_dir),
                                         period=args.period, now=timestamp(args.now) if args.now else None)
        elif args.command == "advise":
            from planner_advice import generate_advice
            from planner_workspace import read_workspace
            if args.scene is not None and not args.personalize:
                raise PlannerError("--scene requires --personalize.", "invalid_advice_input")
            response = generate_advice(
                json_object(args.input), windows=args.window,
                now=timestamp(args.now) if args.now else None,
                calendar_snapshot=json_object(args.calendar_snapshot) if args.calendar_snapshot else None,
                workspace=read_workspace(args.state_dir) if args.personalize else None,
                scene=args.scene,
            )
        else:
            if args.command == "apply":
                value = json_object(args.plan_path)
                if (value.get("schema") in (
                        "time-planner.advice.v1", "time-planner.advice-input.v1",
                        "time-planner.workspace-command.v1", "time-planner.workspace.v1",
                        "time-planner.overview-input.v1", "time-planner.overview.v1", "time-planner.draft.v1",
                        "time-planner.calendar-command.v1", "time-planner.calendar-preview.v1",
                    )
                        or value.get("scope") == "calendar_only"
                        or value.get("mode") == "advice_only" or value.get("read_only") is True):
                    raise PlannerError("Advice, private drafts and overviews cannot be applied as app write plans.",
                                       "advice_read_only")
            response = action(Runtime(args.state_dir, args.bridge_app), args)
    except PlannerError as exc:
        response = exc.response
    except (OSError, UnicodeError, OverflowError) as exc:
        response = dict(ok=False, error="local_io_error", message=str(exc))
    print(json.dumps(response, ensure_ascii=False, indent=2))
    return 0 if response["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
