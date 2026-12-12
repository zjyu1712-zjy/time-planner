import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/scripts'))
from planner_core import PlannerError, timestamp
from planner_overview import generate_overview
from planner_workspace import read_workspace, workspace_command

NOW = '2030-06-05T10:00:00+08:00'


def source(provider='ticktick', **changes):
    return dict(provider=provider, status='ok', captured_at=NOW, complete=True,
                scope='synthetic selected list', **changes)


def item(key='one', provider='ticktick', kind='task', **changes):
    value = dict(provider=provider, id=key, kind=kind, title=key,
                 status='open', **changes)
    if provider == 'ticktick':
        value.setdefault('project_id', 'project')
    return value


def data(items=None, sources=None, timezone='Asia/Shanghai'):
    return dict(schema='time-planner.overview-input.v1', timezone=timezone,
                sources=[source()] if sources is None else sources,
                items=[] if items is None else items)


class OverviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'missing'
        self.workspace = read_workspace(self.path)

    def overview(self, value, **kwargs):
        return generate_overview(value, self.workspace, now=timestamp(NOW), **kwargs)

    def test_read_only_overview_does_not_create_state_and_is_not_a_write_plan(self):
        value = self.overview(data([item()]))
        self.assertFalse(self.path.exists())
        self.assertTrue(value['read_only'])
        self.assertEqual(value['mode'], 'overview_only')
        self.assertEqual(value['scoped_context_count'], 0)
        self.assertEqual([r['id'] for r in value['backlog']], ['one'])
        self.assertNotIn('operations', value)
        self.assertNotIn('plan_version', value)

    def test_today_groups_sources_and_preserves_real_completion(self):
        records = [item('dated', planned_date='2030-06-05'),
                   item('late', due_date='2030-06-04'),
                   item('future', due_date='2030-06-08'),
                   item('undated'),
                   dict(item('completed'), status='completed'),
                   dict(item('cancelled'), status='cancelled'),
                   item('ping', 'apple_reminders', 'reminder', due='2030-06-05T09:00:00+08:00')]
        result = self.overview(data(records, [source(), source('apple_reminders')]))
        self.assertEqual({r['id'] for r in result['tasks']}, {'dated', 'late'})
        late = next(r for r in result['tasks'] if r['id'] == 'late')
        self.assertTrue(late['overdue'])
        self.assertEqual(result['reminders'][0]['status'], 'open')
        self.assertEqual([r['id'] for r in result['backlog']], ['undated'])

    def test_overnight_and_all_day_end_are_exclusive(self):
        rows = [item('overnight', 'apple_calendar', 'event', start='2030-06-04T23:00:00+08:00', end='2030-06-05T01:00:00+08:00'),
                item('ended', 'apple_calendar', 'event', start='2030-06-04T23:00:00+08:00', end='2030-06-05T00:00:00+08:00'),
                item('all-day', 'apple_calendar', 'event', start_date='2030-06-05', end_date='2030-06-06'),
                item('yesterday', 'apple_calendar', 'event', start_date='2030-06-04', end_date='2030-06-05')]
        result = self.overview(data(rows, [source('apple_calendar')]))
        self.assertEqual({r['id'] for r in result['fixed']}, {'overnight', 'all-day'})

    def test_week_is_current_local_monday_to_next_monday(self):
        result = self.overview(data([item('weekend', planned_date='2030-06-09'), item('next', planned_date='2030-06-10')]), period='week')
        self.assertEqual(result['period']['start'], '2030-06-03T00:00:00+08:00')
        self.assertEqual(result['period']['end'], '2030-06-10T00:00:00+08:00')
        self.assertEqual([r['id'] for r in result['tasks']], ['weekend'])

    def test_local_day_and_dst_boundaries_use_timezone_not_utc_or_24h(self):
        value = data([], [], 'America/New_York')
        result = generate_overview(value, self.workspace, now=timestamp('2030-03-10T12:00:00-04:00'))
        self.assertEqual(result['period']['start'], '2030-03-10T00:00:00-05:00')
        self.assertEqual(result['period']['end'], '2030-03-11T00:00:00-04:00')
        span = timestamp(result['period']['end']) - timestamp(result['period']['start'])
        self.assertEqual(span.total_seconds(), 23 * 3600)

    def test_missing_partial_failed_and_stale_sources_remain_visible(self):
        stale = dict(source(), captured_at='2030-06-03T08:00:00+08:00', complete=False)
        failed = dict(provider='apple_calendar', status='error', scope='calendar unavailable')
        result = self.overview(data([], [stale, failed]))
        states = {s['provider']: s for s in result['sources']}
        self.assertEqual(states['apple_calendar']['status'], 'error')
        self.assertEqual(states['apple_reminders']['status'], 'unread')
        self.assertTrue(states['ticktick']['stale'])
        self.assertFalse(states['ticktick']['complete'])
        self.assertTrue(result['warnings'])
        with self.assertRaises(PlannerError):
            self.overview(data([item('no', 'apple_calendar', 'event', start_date='2030-06-05', end_date='2030-06-06')], [failed]))

    def test_exact_identity_dedup_but_conflict_fails_and_titles_do_not_merge(self):
        first = item('same', project_id='p1')
        result = self.overview(data([first, first.copy(), item('same', project_id='p2'), dict(item('different'), title='same')]))
        self.assertEqual(len(result['backlog']), 3)
        self.assertEqual(len({r['source_key'] for r in result['backlog']}), 3)
        with self.assertRaises(PlannerError):
            self.overview(data([first, dict(first, title='changed')]))

    def test_invalid_input_is_a_structured_error(self):
        mutations = [dict(timezone='No/SuchZone'), dict(period='month')]
        for update in mutations:
            with self.subTest(update=update), self.assertRaises(PlannerError):
                if 'period' in update:
                    self.overview(data(), **update)
                else:
                    self.overview(dict(data(), **update))
        invalid_items = [dict(item(), status='maybe'), item(due='2030-06-05T10:00:00'),
                         item(due_date='2030-02-31'), item(due_date='2030-06-05', due=NOW),
                         item('event', 'apple_calendar', 'event', start_date='2030-06-06', end_date='2030-06-05')]
        for row in invalid_items:
            with self.subTest(row=row), self.assertRaises(PlannerError):
                self.overview(data([row], [source(), source('apple_calendar')]))
        with self.assertRaises(PlannerError):
            self.overview(data([], [dict(source(), captured_at='2030-06-05T10:06:00+08:00')]))

    def test_past_planned_date_is_never_a_hard_overdue_deadline(self):
        result = self.overview(data([item('old-plan', planned_date='2030-06-04')]))
        shown = result['tasks'] + result['backlog']
        self.assertTrue(shown)
        self.assertFalse(shown[0]['overdue'])

    def test_timed_events_sort_by_actual_instant_across_offsets(self):
        rows = [item('late', 'apple_calendar', 'event', start='2030-06-04T20:00:00-07:00', end='2030-06-04T21:00:00-07:00'),
                item('early', 'apple_calendar', 'event', start='2030-06-05T09:00:00+08:00', end='2030-06-05T10:00:00+08:00')]
        result = self.overview(data(rows, [source('apple_calendar')]))
        self.assertEqual([r['id'] for r in result['fixed']], ['early', 'late'])

    def test_past_task_time_window_does_not_hide_an_open_task(self):
        result = self.overview(data([item('unfinished', start='2030-06-04T09:00:00+08:00', end='2030-06-04T10:00:00+08:00')]))
        self.assertEqual([r['id'] for r in result['tasks']], ['unfinished'])
        self.assertFalse(result['tasks'][0]['overdue'])
        self.assertTrue(result['tasks'][0]['planned_before_period'])

    def test_source_completion_stops_recommending_and_resolves_accepted_plan(self):
        workspace_command(self.path, dict(schema='time-planner.workspace-command.v1',
            timezone='Asia/Shanghai', action='draft.put', title='Synthetic plan',
            expires_at='2030-06-06T00:00:00+08:00', items=[
                dict(title='Accepted completed', source=dict(provider='ticktick', project_id='project', id='done')),
                dict(title='Suggested cancelled', source=dict(provider='ticktick', project_id='project', id='cancelled'))]), now=timestamp(NOW))
        draft_id = read_workspace(self.path)['drafts'][0]['id']
        workspace_command(self.path, dict(schema='time-planner.workspace-command.v1',
            timezone='Asia/Shanghai', action='draft.select', draft_id=draft_id, numbers=[1]), now=timestamp(NOW))
        self.workspace = read_workspace(self.path)
        result = self.overview(data([dict(item('done'), status='completed'), dict(item('cancelled'), status='cancelled')]))
        self.assertEqual(result['accepted'], [])
        self.assertEqual(result['suggestions'], [])
        self.assertEqual([r['source_status'] for r in result['resolved']], ['completed'])
        self.assertEqual(self.workspace['drafts'][0]['items'][0]['status'], 'accepted')

    def test_definite_background_outside_period_is_not_a_today_constraint(self):
        workspace_command(self.path, dict(schema='time-planner.workspace-command.v1',
            timezone='Asia/Shanghai', action='context.put', kind='background', text='Tomorrow appointment',
            expires_at='2030-06-07T00:00:00+08:00', busy_start='2030-06-06T09:00:00+08:00',
            busy_end='2030-06-06T10:00:00+08:00'), now=timestamp(NOW))
        self.workspace = read_workspace(self.path)
        self.assertEqual(self.overview(data())['background'], [])
        self.assertEqual(len(self.overview(data(), period='week')['background']), 1)

    def test_overview_counts_scoped_contexts_without_disclosing_them_or_consent(self):
        def put(kind, text, **fields):
            request = dict(schema='time-planner.workspace-command.v1', timezone='Asia/Shanghai',
                           action='context.put', kind=kind, text=text, **fields)
            if kind == 'preference':
                request.update(remember=True, instruction='Private authorization')
            return workspace_command(self.path, request, now=timestamp(NOW))['context']['id']

        put('preference', 'Regular break', topic='break', gap_minutes=7)
        put('background', 'Short day', expires_at='2030-06-06T00:00:00+08:00')
        preference_id = put('preference', 'Private preference', scope={'scene': 'Closed studio'})
        background_id = put('background', 'Private background', scope={'weekdays': [3]},
                            expires_at='2030-06-05T11:00:00+08:00')
        self.workspace = read_workspace(self.path)
        before = copy.deepcopy(self.workspace)
        for period in ('today', 'week'):
            result = self.overview(data(), period=period)
            self.assertEqual(result['scoped_context_count'], 2)
            self.assertEqual([row['text'] for row in result['preferences']], ['Regular break'])
            self.assertEqual(result['preferences'][0]['gap_minutes'], 7)
            self.assertEqual([row['text'] for row in result['background']], ['Short day'])
            output = json.dumps(result)
            for private in ('Private', 'Closed studio', preference_id, background_id, 'remember', 'instruction'):
                self.assertNotIn(private, output)
        after = generate_overview(data(), self.workspace, now=timestamp('2030-06-05T11:00:00+08:00'))
        self.assertEqual(after['scoped_context_count'], 1)
        self.assertEqual(self.workspace, before)

    def test_local_date_uses_draft_timezone_when_view_timezone_changes(self):
        workspace_command(self.path, dict(schema='time-planner.workspace-command.v1',
            timezone='America/New_York', action='draft.put', title='Different local day',
            expires_at='2030-06-06T00:00:00-04:00', items=[dict(title='Local date', date='2030-06-04')]),
            now=timestamp(NOW))
        self.workspace = read_workspace(self.path)
        self.assertEqual([r['title'] for r in self.overview(data())['suggestions']], ['Local date'])

    def test_local_drafts_are_filtered_but_suppression_keeps_source_task_visible(self):
        def command(action, **fields):
            return workspace_command(self.path, dict(schema='time-planner.workspace-command.v1',
                timezone='Asia/Shanghai', action=action, **fields), now=timestamp(NOW))
        command('draft.put', title='Synthetic plan', expires_at='2030-06-06T00:00:00+08:00', items=[
            dict(title='Draft same', source=dict(provider='ticktick', project_id='project', id='one'), date='2030-06-05'),
            dict(title='Chosen', start='2030-06-05T11:00:00+08:00', end='2030-06-05T12:00:00+08:00'),
            dict(title='Tomorrow', date='2030-06-06')])
        state = read_workspace(self.path)
        draft_id = state['drafts'][0]['id']
        command('draft.select', draft_id=draft_id, numbers=[2])
        command('draft.dismiss', draft_id=draft_id, numbers=[1])
        self.workspace = read_workspace(self.path)
        before = copy.deepcopy(self.workspace)
        result = self.overview(data([item(planned_date='2030-06-05')]))
        self.assertEqual(len(result['tasks']), 1)
        self.assertEqual([r['title'] for r in result['accepted']], ['Chosen'])
        self.assertEqual(result['suggestions'], [])
        self.assertEqual(self.workspace, before)


if __name__ == '__main__':
    unittest.main()
