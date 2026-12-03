"""Validate explicit standalone-calendar commands without invoking EventKit."""

import copy
import re

from planner_core import PlannerError, integer, interval, local_timezone, nonempty, timestamp

COMMAND_SCHEMA = 'time-planner.calendar-command.v1'
PREVIEW_SCHEMA = 'time-planner.calendar-preview.v1'
MUTABLE_FIELDS = {'title', 'start', 'end', 'notes', 'location', 'timezone', 'alarm_minutes'}
CALENDAR_FIELDS = {'operation', 'expected_plan_calendar_id', 'calendar_ids'}


def checked_calendar_command(value):
    """Require an explicit instruction and validate the exact calendar-only request."""
    try:
        if not isinstance(value, dict) or value.get('schema') != COMMAND_SCHEMA:
            raise PlannerError(f'Expected {COMMAND_SCHEMA}.')
        if value.keys() - ({'schema', 'instruction'} | CALENDAR_FIELDS):
            raise PlannerError('Unknown calendar command fields.')
        instruction = nonempty(value.get('instruction'), 'Explicit user instruction')
        calendar_id = nonempty(value.get('expected_plan_calendar_id'), 'Calendar ID from the latest snapshot')
        ids = value.get('calendar_ids')
        if ids is not None:
            if not isinstance(ids, list):
                raise PlannerError('calendar_ids must be null or an array.')
            ids = list(dict.fromkeys(nonempty(item, 'Calendar ID') for item in ids))
        operation = value.get('operation')
        if not isinstance(operation, dict):
            raise PlannerError('operation must be one object.')
        kind = operation.get('op')
        if kind not in ('create_event', 'update_event', 'delete_event'):
            raise PlannerError('Only standalone calendar event operations are allowed.')
        allowed = {'op', 'event_id', 'id'}
        if kind != 'create_event':
            allowed.add('expected_fingerprint')
        if kind != 'delete_event':
            allowed |= MUTABLE_FIELDS
        if operation.keys() - allowed:
            raise PlannerError('Unknown fields on the standalone event operation.')
        nonempty(operation.get('event_id'), 'Stable standalone event ID')
        if 'id' in operation or kind != 'create_event':
            nonempty(operation.get('id'), 'Native event ID')
        if kind != 'create_event':
            nonempty(operation.get('expected_fingerprint'), 'Fresh event fingerprint')
        if kind == 'create_event' or 'title' in operation:
            nonempty(operation.get('title'), 'Event title')
        if kind == 'create_event' or 'start' in operation or 'end' in operation:
            for field in ('start', 'end'):
                value = operation.get(field)
                if isinstance(value, str) and re.search(r'\.\d{10,}(?:Z|[+-]\d{2}:\d{2})$', value):
                    raise PlannerError('Calendar timestamps support at most nine fractional-second digits.')
            interval((operation.get('start'), operation.get('end')))
        for field in ('notes', 'location'):
            if field in operation and not (isinstance(operation[field], str)
                    and '\x00' not in operation[field]):
                if kind != 'update_event' or operation[field] is not None:
                    raise PlannerError(f'{field} must be text; null is only allowed to clear an update.')
        if 'timezone' in operation:
            local_timezone(nonempty(operation['timezone'], 'Event timezone'))
        if operation.get('alarm_minutes') is not None:
            integer(operation['alarm_minutes'], 'Alarm minutes', low=0, high=10080)
        if kind == 'update_event' and not (operation.keys() & MUTABLE_FIELDS):
            raise PlannerError('An update requires at least one changed field.')
        return dict(instruction=instruction, operation=copy.deepcopy(operation),
                    expected_plan_calendar_id=calendar_id, calendar_ids=ids)
    except (PlannerError, OverflowError) as exc:
        raise PlannerError(str(exc), 'invalid_calendar_command') from exc


def calendar_preview(command):
    return dict(ok=True, schema=PREVIEW_SCHEMA, read_only=True, preview=True,
                conflicts_checked=False, ownership_checked=False, external_mutations=False,
                message='Validated proposed fields only; current calendar conflicts and ownership were not checked.',
                **copy.deepcopy(command))


def checked_calendar_snapshot(value):
    try:
        if not isinstance(value, dict) or value.get('ok') is not True or value.get('scope') != 'calendar_only':
            raise PlannerError('A successful calendar-only snapshot is required.')
        if 'reminders' in value or 'task_list_id' in value:
            raise PlannerError('A calendar-only snapshot cannot claim that reminders were read.')
        nonempty(value.get('plan_calendar_id'), 'Plan calendar ID')
        timestamp(value.get('captured_at'))
        if not isinstance(value.get('events'), list) or not isinstance(value.get('calendars'), list):
            raise PlannerError('Calendar snapshot requires event and calendar arrays.')
        for event in value['events']:
            if not isinstance(event, dict):
                raise PlannerError('Calendar events must be objects.')
            nonempty(event.get('id'), 'Event ID')
            if type(event.get('busy')) is not bool or type(event.get('managed')) is not bool:
                raise PlannerError('Event busy and managed fields must be boolean.')
            start, end = timestamp(event.get('start')), timestamp(event.get('end'))
            if start > end or (start == end and event['managed']):
                raise PlannerError('Invalid event interval.')
            if event.get('standalone') is True:
                nonempty(event.get('event_id'), 'Standalone event identity')
                if event['managed'] or event.get('task_id') is not None or event.get('block_id') is not None:
                    raise PlannerError('Standalone events must not be task-linked managed blocks.')
        return value
    except PlannerError as exc:
        raise PlannerError(str(exc), 'invalid_snapshot') from exc
