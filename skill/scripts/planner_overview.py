"""Build a read-only local-day/week overview from minimized provider records."""

import json
from datetime import UTC, datetime, time, timedelta

from planner_core import PlannerError, day, local_timezone, stamp, timestamp

INPUT_SCHEMA = 'time-planner.overview-input.v1'
OUTPUT_SCHEMA = 'time-planner.overview.v1'
PROVIDERS = ('ticktick', 'apple_calendar', 'apple_reminders')
CONTEXT_FIELDS = ('id', 'kind', 'text', 'timezone', 'created_at', 'updated_at', 'topic',
                  'gap_minutes', 'expires_at', 'busy_start', 'busy_end')


def invalid(message):
    raise PlannerError(message, 'invalid_overview_input')


def text(value, label):
    if not isinstance(value, str) or not value.strip() or '\x00' in value:
        invalid(f'{label} must be non-empty text.')
    return value


def instant(value, label):
    try:
        return timestamp(value)
    except PlannerError as exc:
        invalid(f'{label}: {exc}')


def date_value(value, label):
    try:
        return day(value)
    except PlannerError as exc:
        invalid(f'{label}: {exc}')


def midnight(value, zone):
    return datetime.combine(value, time.min, tzinfo=zone)


def warn(warnings, code, provider, message):
    warnings.append(dict(code=code, provider=provider, message=message))


def source_states(values, now, warnings):
    if not isinstance(values, list):
        invalid('sources must be an array.')
    states = {}
    for value in values:
        if not isinstance(value, dict):
            invalid('Each source must be an object.')
        provider = value.get('provider')
        if provider not in PROVIDERS:
            invalid('Unknown source provider.')
        if provider in states:
            invalid(f'Combine all selected scopes for {provider} into one source entry.')
        status = value.get('status')
        if status not in ('ok', 'error', 'unavailable'):
            invalid(f'Invalid source status for {provider}.')
        scope = value.get('scope')
        if scope is not None:
            scope = text(scope, 'scope')
        captured = value.get('captured_at')
        stale = False
        if captured is not None:
            captured_time = instant(captured, 'captured_at')
            if captured_time > now + timedelta(minutes=5):
                invalid(f'{provider} captured_at is in the future.')
            stale = now - captured_time > timedelta(hours=24)
        complete = value.get('complete', False)
        if type(complete) is not bool:
            invalid('Source complete must be boolean.')
        if status == 'ok':
            if captured is None or scope is None or 'complete' not in value:
                invalid('Successful sources require captured_at, scope and complete.')
            if not complete:
                warn(warnings, 'partial_source', provider, 'Only the reported source scope was partially read.')
            if stale:
                warn(warnings, 'stale_source', provider, 'This source was captured more than 24 hours ago.')
        else:
            warn(warnings, 'source_unavailable', provider, 'Source failure is not an empty task list or calendar.')
        states[provider] = dict(provider=provider, status=status, captured_at=captured,
                                complete=complete if status == 'ok' else False,
                                scope=scope, stale=stale)
    for provider in PROVIDERS:
        if provider not in states:
            states[provider] = dict(provider=provider, status='unread', captured_at=None,
                                    complete=False, scope=None, stale=False)
            warn(warnings, 'source_unread', provider, 'This provider was not read for this overview.')
    return states


def normalize_items(values, states, zone, now):
    if not isinstance(values, list):
        invalid('items must be an array.')
    found = {}
    for value in values:
        if not isinstance(value, dict):
            invalid('Each item must be an object.')
        provider = value.get('provider')
        if provider not in PROVIDERS or states[provider]['status'] != 'ok':
            invalid('Items require a successfully read provider source.')
        identity = text(value.get('id'), 'id')
        project = value.get('project_id')
        if provider == 'ticktick' or project is not None:
            text(project, 'project_id')
        kind = value.get('kind')
        if kind not in ('task', 'event', 'reminder'):
            invalid('Item kind must be task, event or reminder.')
        status = value.get('status')
        if status not in ('open', 'completed', 'cancelled'):
            invalid('Item status must be open, completed or cancelled.')
        result = dict(provider=provider, id=identity, kind=kind,
                      title=text(value.get('title'), 'title'), status=status)
        source = dict(provider=provider, id=identity)
        if project is not None:
            result['project_id'] = project
            source['project_id'] = project
        result['source'] = source
        result['source_key'] = json.dumps([provider, project, identity], separators=(',', ':'))
        parsed = {}
        for field in ('start', 'end', 'due'):
            if value.get(field) is not None:
                parsed[field] = instant(value[field], field)
                result[field] = value[field]
        for field in ('start_date', 'end_date', 'planned_date', 'due_date'):
            if value.get(field) is not None:
                parsed[field] = date_value(value[field], field)
                result[field] = value[field]
        if ('due' in parsed and 'due_date' in parsed):
            invalid('Use due or due_date, not both.')
        if ('start' in parsed) != ('end' in parsed):
            invalid('Timed intervals require both start and end.')
        if ('start_date' in parsed) != ('end_date' in parsed):
            invalid('All-day intervals require both start_date and exclusive end_date.')
        if 'start' in parsed and parsed['start'] >= parsed['end']:
            invalid('end must be after start.')
        if 'start_date' in parsed and parsed['start_date'] >= parsed['end_date']:
            invalid('end_date must be after start_date.')
        if 'start' in parsed and 'start_date' in parsed:
            invalid('Use a timed or an all-day interval, not both.')
        if kind == 'event' and not any(k in parsed for k in ('start', 'start_date')):
            invalid('Events require a timed or all-day interval.')
        result['overdue'] = bool(
            ('due' in parsed and parsed['due'] < now)
            or ('due_date' in parsed and midnight(parsed['due_date'] + timedelta(days=1), zone) <= now)
        )
        if result['source_key'] in found:
            if found[result['source_key']][0] != result:
                invalid('Conflicting items share the same provider identity.')
            continue
        found[result['source_key']] = (result, parsed)
    return list(found.values())


def overlaps(parsed, start, end, zone):
    if 'start' in parsed:
        return parsed['start'] < end and parsed['end'] > start
    if 'start_date' in parsed:
        return midnight(parsed['start_date'], zone) < end and midnight(parsed['end_date'], zone) > start
    return False


def local_in_period(value, start, end, zone):
    if value.get('start') is not None or value.get('end') is not None:
        left = instant(value.get('start'), 'local start')
        right = instant(value.get('end'), 'local end')
        return left < end and right > start
    if value.get('date') is not None:
        item_zone = local_timezone(value.get('timezone')) if value.get('timezone') else zone
        local_date = date_value(value['date'], 'local date')
        left = midnight(local_date, item_zone)
        right = midnight(local_date + timedelta(days=1), item_zone)
        return left < end and right > start
    return True


def sort_key(value, zone):
    when = float('inf')
    for field in ('due', 'due_date', 'start', 'start_date', 'planned_date'):
        if field not in value:
            continue
        parsed = (instant(value[field], field) if field in ('due', 'start')
                  else midnight(date_value(value[field], field), zone))
        when = parsed.timestamp()
        break
    return (not value.get('overdue', False), when,
            value.get('title', ''), value.get('source_key', ''))


def generate_overview(value, workspace, period='today', now=None):
    """Return grouped source records and active local plans without mutating either."""
    if not isinstance(value, dict) or value.get('schema') != INPUT_SCHEMA:
        invalid(f'Expected schema {INPUT_SCHEMA}.')
    if period not in ('today', 'week'):
        invalid('period must be today or week.')
    zone_name = text(value.get('timezone'), 'timezone')
    try:
        zone = local_timezone(zone_name)
    except PlannerError as exc:
        invalid(str(exc))
    if now is None:
        now = datetime.now(UTC)
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        invalid('now must be a timezone-aware datetime.')
    now = now.astimezone(UTC)
    first_date = now.astimezone(zone).date()
    if period == 'week':
        first_date -= timedelta(days=first_date.weekday())
    last_date = first_date + timedelta(days=7 if period == 'week' else 1)
    start, end = midnight(first_date, zone), midnight(last_date, zone)
    warnings = []
    states = source_states(value.get('sources'), now, warnings)
    records = normalize_items(value.get('items'), states, zone, now)
    groups = dict(fixed=[], tasks=[], reminders=[], backlog=[])
    source_status = {}
    for record, parsed in records:
        source_status[record['source_key']] = record['status']
        if record['status'] != 'open':
            continue
        if record['kind'] == 'event':
            if overlaps(parsed, start, end, zone):
                groups['fixed'].append(record)
            continue
        if not parsed:
            groups['backlog'].append(record)
            continue
        # Past plan dates remain visible for reconsideration, without becoming deadlines.
        planned_before = bool(
            ('planned_date' in parsed and parsed['planned_date'] < first_date)
            or ('end' in parsed and parsed['end'] <= start)
            or ('end_date' in parsed and parsed['end_date'] <= first_date)
        )
        scheduled = overlaps(parsed, start, end, zone)
        planned = 'planned_date' in parsed and parsed['planned_date'] < last_date
        due_in_period = (
            ('due' in parsed and start <= parsed['due'] < end)
            or ('due_date' in parsed and first_date <= parsed['due_date'] < last_date)
        )
        if scheduled or planned or planned_before or due_in_period or record['overdue']:
            record['planned_before_period'] = planned_before
            groups['reminders' if record['kind'] == 'reminder' else 'tasks'].append(record)
    for group in groups.values():
        group.sort(key=lambda record: sort_key(record, zone))
    from planner_workspace import active_workspace
    active = active_workspace(workspace, now, zone_name)
    local = dict(resolved=[])
    for name in ('accepted', 'suggestions'):
        local[name] = []
        for original in active[name]:
            if not local_in_period(original, start, end, zone):
                continue
            record = dict(original)
            source = record.get('source')
            if source is not None:
                key = json.dumps([source['provider'], source.get('project_id'), source['id']], separators=(',', ':'))
                record['source_key'] = key
                record['source_status'] = source_status.get(key, 'not_in_snapshot')
                if record['source_status'] in ('completed', 'cancelled'):
                    if name == 'accepted':
                        local['resolved'].append(record)
                    continue
            local[name].append(record)
    # A day or week has no single scene or target time. Use recall for scoped rules.
    local['scoped_context_count'] = 0
    for name in ('background', 'preferences'):
        local[name] = []
        for entry in active[name]:
            if 'scope' in entry:
                local['scoped_context_count'] += 1
                continue
            if 'busy_start' in entry and (instant(entry['busy_start'], 'busy_start') >= end
                                          or instant(entry['busy_end'], 'busy_end') <= start):
                continue
            local[name].append({key: entry[key] for key in CONTEXT_FIELDS if key in entry})
    return dict(ok=True, schema=OUTPUT_SCHEMA, mode='overview_only', read_only=True,
                generated_at=stamp(now, zone), timezone=zone_name,
                period=dict(name=period, start=stamp(start, zone), end=stamp(end, zone)),
                **groups, **local,
                sources=[states[p] for p in PROVIDERS], warnings=warnings)
