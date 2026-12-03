import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/scripts'))
import time_planner


class WorkspaceCliTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state = self.root / 'private-state'
        self.input = self.root / 'input.json'

    def invoke(self, command, value, *extra):
        self.input.write_text(json.dumps(value))
        stream = io.StringIO()
        with mock.patch.object(time_planner, 'Runtime', side_effect=AssertionError('native Runtime called')):
            with redirect_stdout(stream):
                args = ['--state-dir', str(self.state), '--bridge-app', str(self.root / 'missing.app'), command]
                args += [str(self.input)] if command == 'apply' else ['--input', str(self.input)]
                status = time_planner.main(args + list(extra))
        return status, json.loads(stream.getvalue())

    def test_empty_workspace_show_does_not_create_state_or_use_native_runtime(self):
        status, result = self.invoke('workspace', {
            'schema': 'time-planner.workspace-command.v1', 'action': 'show', 'timezone': 'Asia/Shanghai',
        }, '--now', '2030-06-03T08:00:00+08:00')
        self.assertEqual(status, 0, result)
        self.assertTrue(result['ok'])
        self.assertFalse(self.state.exists())

    def test_empty_overview_does_not_create_state_or_use_native_runtime(self):
        status, result = self.invoke('overview', {
            'schema': 'time-planner.overview-input.v1', 'timezone': 'Asia/Shanghai', 'sources': [], 'items': [],
        }, '--period', 'week', '--now', '2030-06-03T08:00:00+08:00')
        self.assertEqual(status, 0, result)
        self.assertTrue(result['read_only'])
        self.assertFalse(self.state.exists())

    def test_workspace_and_overview_documents_are_rejected_before_native_runtime(self):
        for schema in ('time-planner.workspace-command.v1', 'time-planner.workspace.v1',
                       'time-planner.overview-input.v1', 'time-planner.overview.v1', 'time-planner.draft.v1'):
            with self.subTest(schema=schema):
                status, result = self.invoke('apply', {'schema': schema})
                self.assertEqual(status, 1)
                self.assertEqual(result['error'], 'advice_read_only')
                self.assertFalse(self.state.exists())

    def test_remembering_preference_without_consent_is_a_structured_error(self):
        status, result = self.invoke('workspace', {
            'schema': 'time-planner.workspace-command.v1', 'action': 'context.put',
            'timezone': 'Asia/Shanghai', 'kind': 'preference', 'text': 'Prefer morning writing',
        }, '--now', '2030-06-03T08:00:00+08:00')
        self.assertEqual(status, 1)
        self.assertFalse(result['ok'])


if __name__ == '__main__':
    unittest.main()
