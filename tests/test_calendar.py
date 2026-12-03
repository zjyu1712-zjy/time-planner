import copy
import io
import json
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / 'skill/scripts'
sys.path.insert(0, str(SCRIPTS))
import time_planner
from planner_core import build_plan, clean_completed, local_timezone, timestamp


def command(**changes):
    value = dict(schema='time-planner.calendar-command.v1', instruction='Add this synthetic meeting to Calendar',
                 expected_plan_calendar_id='calendar', operation=dict(
                     op='create_event', event_id='logical-event', title='Synthetic meeting',
                     start='2030-06-03T09:00:00+08:00', end='2030-06-03T10:00:00+08:00'))
    value.update(changes)
    return value


def saved(status='created', op='create_event', native='native-event'):
    return dict(ok=True, local_only=True, results=[dict(op=op, event_id='logical-event', id=native, status=status)])


class CalendarTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / 'state'
        self.app = self.root / 'Bridge.app'
        self.app.mkdir()
        self.input = self.root / 'command.json'
        self.requests = []

    def cli(self, *args, value=None, answers=(), forbid_runtime=False):
        if value is not None:
            self.input.write_text(json.dumps(value))
            args = (*args, '--input', str(self.input))
        pending = iter(answers)
        def transport(arguments, **kwargs):
            request = Path(arguments[arguments.index('--request') + 1])
            response = Path(arguments[arguments.index('--response') + 1])
            payload = json.loads(request.read_text())
            self.requests.append(payload)
            answer = next(pending)
            if isinstance(answer, Exception):
                raise answer
            if callable(answer):
                answer = answer(payload)
            response.write_text(json.dumps(answer))
            response.chmod(0o600)
            return subprocess.CompletedProcess(arguments, 0, stdout=b'', stderr=b'')
        output = io.StringIO()
        guard = mock.patch.object(time_planner, 'Runtime', side_effect=AssertionError('Runtime used')) if forbid_runtime else mock.patch.object(time_planner.subprocess, 'run', side_effect=transport)
        with guard, redirect_stdout(output):
            result = time_planner.main(['--state-dir', str(self.state), '--bridge-app', str(self.app), *args])
        return result, json.loads(output.getvalue())

    def test_preview_is_pure_and_carries_no_implicit_notification(self):
        status, result = self.cli('calendar', 'write', '--preview', value=command(), forbid_runtime=True)
        self.assertEqual(status, 0, result)
        self.assertTrue(result['read_only'])
        self.assertTrue(result['preview'])
        self.assertFalse(result['conflicts_checked'])
        self.assertNotIn('alarm_minutes', result['operation'])
        self.assertFalse(self.state.exists())

    def test_malformed_or_unauthorized_documents_fail_before_runtime(self):
        invalid = [command(instruction=''), command(schema='time-planner.advice.v1'), command(extra=True),
                   command(expected_plan_calendar_id=None)]
        for patch in ({'task_id': 'task'}, {'op': 'upsert_task'}, {'end': None}, {'alarm_minutes': True},
                      {'alarm_minutes': -1}, {'alarm_minutes': 10081}, {'timezone': 'Not/A_Zone'},
                      {'notes': None}, {'start': '2030-06-03T09:00:00'}, {'title': ''}):
            value = command()
            value['operation'].update(patch)
            invalid.append(value)
        for value in invalid:
            with self.subTest(value=value):
                status, result = self.cli('calendar', 'write', value=value, forbid_runtime=True)
                self.assertEqual(status, 1)
                self.assertEqual(result['error'], 'invalid_calendar_command')
                self.assertFalse(self.state.exists())

    def test_patch_requires_identified_target_and_preserves_omitted_fields(self):
        value = command(operation=dict(op='update_event', event_id='logical-event', id='native-event',
                                       expected_fingerprint='fp', title='Changed', alarm_minutes=None, notes=None))
        status, result = self.cli('calendar', 'write', '--preview', value=value, forbid_runtime=True)
        self.assertEqual(status, 0, result)
        self.assertEqual(result['operation'], value['operation'])
        for patch in ({'expected_fingerprint': None}, {'id': ''}, {'start': '2030-06-03T10:00:00+08:00'}):
            changed = copy.deepcopy(value)
            changed['operation'].update(patch)
            status, result = self.cli('calendar', 'write', value=changed, forbid_runtime=True)
            self.assertEqual(status, 1, result)

    def test_calendar_time_overflow_is_a_command_error_before_runtime(self):
        value = command()
        value['operation']['start'] = '0001-01-01T01:00:00+08:00'
        status, result = self.cli('calendar', 'write', '--preview', value=value, forbid_runtime=True)
        self.assertEqual(status, 1)
        self.assertEqual(result['error'], 'invalid_calendar_command')
        self.assertFalse(self.state.exists())

    def test_calendar_fractional_seconds_match_native_nine_digit_limit(self):
        for field in ('start', 'end'):
            with self.subTest(field=field):
                value = command()
                value['operation'][field] = value['operation'][field].replace('+08:00', '.1234567890+08:00')
                status, result = self.cli('calendar', 'write', '--preview', value=value, forbid_runtime=True)
                self.assertEqual(status, 1)
                self.assertEqual(result['error'], 'invalid_calendar_command')
                value['operation'][field] = value['operation'][field].replace('.1234567890', '.123456789')
                status, result = self.cli('calendar', 'write', '--preview', value=value, forbid_runtime=True)
                self.assertEqual(status, 0, result)

    def test_delete_has_no_mutable_fields_and_never_routes_through_legacy_apply(self):
        value = command(operation=dict(op='delete_event', event_id='logical-event', id='native-event', expected_fingerprint='fp'))
        status, result = self.cli('calendar', 'write', value=value, answers=[saved('deleted', 'delete_event')])
        self.assertEqual(status, 0, result)
        self.assertEqual(self.requests[0]['action'], 'calendar-apply')
        self.assertNotIn('operations', self.requests[0])
        self.assertNotIn('expected_task_list_id', self.requests[0])

    def test_create_sends_only_calendar_action_and_persists_private_instruction_receipt(self):
        value = command()
        status, result = self.cli('calendar', 'write', value=value, answers=[saved()])
        self.assertEqual(status, 0, result)
        self.assertEqual(self.requests, [dict(action='calendar-apply', operation=value['operation'],
                                            expected_plan_calendar_id='calendar', calendar_ids=None)])
        receipt = json.loads(Path(result['receipt_path']).read_text())
        self.assertEqual(receipt['instruction'], value['instruction'])
        self.assertEqual(receipt['bridge_action'], 'calendar-apply')
        self.assertEqual(stat.S_IMODE(Path(result['receipt_path']).stat().st_mode), 0o600)

    def test_authorization_and_setup_only_call_calendar_variants(self):
        status, result = self.cli('calendar', 'authorize', answers=[dict(ok=True, permissions={'events': 'full_access'})])
        self.assertEqual(status, 0, result)
        status, result = self.cli('calendar', 'setup', answers=[dict(ok=True, plan_calendar_id='calendar', local_only=True)])
        self.assertEqual(status, 0, result)
        self.assertEqual([r['action'] for r in self.requests], ['authorize-calendar', 'setup-calendar'])

    def test_calendar_snapshot_is_separate_and_does_not_claim_reminders_were_read(self):
        self.state.mkdir(mode=0o700)
        legacy = self.state / 'snapshot.json'
        legacy.write_text('legacy content')
        snap = dict(ok=True, scope='calendar_only', captured_at='2030-06-03T08:00:00+08:00',
                    plan_calendar_id='calendar', calendars=[], events=[])
        status, result = self.cli('calendar', 'snapshot', '--start', '2030-06-03T00:00:00+08:00',
                                  '--end', '2030-06-04T00:00:00+08:00', answers=[snap])
        self.assertEqual(status, 0, result)
        self.assertEqual(legacy.read_text(), 'legacy content')
        self.assertEqual(self.requests[0]['action'], 'calendar-snapshot')
        self.assertNotIn('reminders', result)
        self.assertEqual(json.loads((self.state / 'calendar-snapshot.json').read_text()), result)

    def test_legacy_apply_rejects_calendar_document_before_runtime(self):
        for value in (command(), {'schema': 'time-planner.calendar-preview.v1'}, {'scope': 'calendar_only'}):
            self.input.write_text(json.dumps(value))
            status, result = self.cli('apply', str(self.input), forbid_runtime=True)
            self.assertEqual(status, 1)
            self.assertFalse(self.state.exists())

    def test_replay_binds_committed_native_id_including_readback_failure(self):
        response = dict(saved(), ok=False, error='readback_failed', message='Saved but readback failed')
        status, result = self.cli('calendar', 'write', value=command(), answers=[response])
        self.assertEqual(status, 1)
        def missing_bound_event(request):
            self.assertEqual(request['operation']['id'], 'native-event')
            return dict(ok=False, error='event_not_found', message='Bound event was deleted')
        status, result = self.cli('calendar', 'write', value=command(), answers=[missing_bound_event])
        self.assertEqual(status, 1)
        self.assertEqual(result['error'], 'event_not_found')

    def timeout_create(self):
        status, result = self.cli('calendar', 'write', value=command(), answers=[subprocess.TimeoutExpired('open', 90)])
        self.assertEqual(status, 1)
        self.assertEqual(result['error'], 'bridge_timeout')
        return result

    def test_unknown_calendar_write_blocks_new_writes_and_accepts_late_identified_result(self):
        timeout = self.timeout_create()
        status, result = self.cli('calendar', 'setup', answers=[])
        self.assertEqual(status, 1)
        self.assertEqual(result['error'], 'previous_write_unknown')
        path = Path(timeout['response_path'])
        path.write_text(json.dumps(saved()))
        path.chmod(0o600)
        status, result = self.cli('calendar', 'write', value=command(), answers=[saved('unchanged')])
        self.assertEqual(status, 0, result)
        self.assertEqual(self.requests[-1]['operation']['id'], 'native-event')

    def test_recovery_refuses_a_retained_calendar_request_with_changed_guard(self):
        timeout = self.timeout_create()
        path = Path(timeout['response_path'])
        path.write_text(json.dumps(saved()))
        path.chmod(0o600)
        request = path.with_name('request.json')
        changed = json.loads(request.read_text())
        changed['expected_plan_calendar_id'] = 'changed'
        request.write_text(json.dumps(changed))
        status, result = self.cli('calendar', 'write', value=command(), answers=[])
        self.assertEqual(status, 1)
        self.assertEqual(result['error'], 'previous_write_unknown')

    def test_malformed_calendar_success_is_retained_as_unknown(self):
        status, result = self.cli('calendar', 'write', value=command(), answers=[dict(ok=True, results=[])])
        self.assertEqual(status, 1)
        self.assertEqual(result['error'], 'bridge_invalid_response')
        self.assertTrue(Path(result['response_path']).exists())

    def test_nontext_native_operation_is_reported_as_unknown_not_a_traceback(self):
        result = saved()
        result['results'][0]['op'] = []
        status, payload = self.cli('calendar', 'write', value=command(), answers=[result])
        self.assertEqual(status, 1)
        self.assertEqual(payload['error'], 'bridge_invalid_response')

    def test_result_identity_must_match_the_requested_event(self):
        result = saved()
        result['results'][0]['event_id'] = 'different-event'
        status, payload = self.cli('calendar', 'write', value=command(), answers=[result])
        self.assertEqual(status, 1)
        self.assertEqual(payload['error'], 'bridge_invalid_response')

    def test_replay_rejects_reusing_identity_for_a_changed_calendar_or_native_id(self):
        self.cli('calendar', 'write', value=command(), answers=[saved()])
        changed = command(expected_plan_calendar_id='another-calendar')
        status, result = self.cli('calendar', 'write', value=changed, answers=[])
        self.assertEqual(status, 1)
        self.assertEqual(result['error'], 'calendar_identity_conflict')
        changed = command()
        changed['operation']['id'] = 'another-native-event'
        status, result = self.cli('calendar', 'write', value=changed, answers=[])
        self.assertEqual(status, 1)
        self.assertEqual(result['error'], 'calendar_identity_conflict')

    def test_standalone_events_are_busy_and_not_legacy_cleanup_targets(self):
        source = dict(ok=True, reminders=[], events=[dict(id='native-event', event_id='logical-event',
                      standalone=True, task_id=None, block_id=None, managed=False, busy=True, locked=True,
                      title='Meeting', start='2030-06-03T09:00:00+08:00', end='2030-06-03T10:00:00+08:00')])
        now = timestamp('2030-06-03T08:00:00+08:00')
        self.assertEqual(clean_completed(source, now, timestamp('2030-06-04T00:00:00+08:00')), [])
        result = build_plan(source, [(timestamp('2030-06-03T09:00:00+08:00'), timestamp('2030-06-03T11:00:00+08:00'))], now=now,
                            zone=local_timezone('Asia/Shanghai'))
        self.assertFalse(any(op.get('id') == 'native-event' for op in result['operations']))
        self.assertEqual(result['capacity']['free_minutes'], 50)


if __name__ == '__main__':
    unittest.main()
