import copy
import fcntl
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skill/scripts"))
from planner_core import PlannerError, timestamp
from planner_workspace import active_workspace, read_workspace, workspace_command


NOW = timestamp("2030-06-03T08:00:00+08:00")
EXPIRES = "2030-06-04T00:00:00+08:00"


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "private"

    def command(self, action, now=NOW, **fields):
        value = dict(schema="time-planner.workspace-command.v1", action=action,
                     timezone="Asia/Shanghai", **fields)
        return workspace_command(self.state, value, now=now)

    def draft(self, title="Plan", items=None, expires_at=EXPIRES):
        return self.command("draft.put", title=title, expires_at=expires_at,
                            items=items or [{"title": "First"}, {"title": "Second"}])["draft"]

    def assert_invalid(self, action, **fields):
        before = read_workspace(self.state)
        with self.assertRaises(PlannerError):
            self.command(action, **fields)
        self.assertEqual(read_workspace(self.state), before)

    def test_reads_do_not_create_any_files(self):
        state = read_workspace(self.state)
        self.assertEqual(state["drafts"], [])
        self.assertEqual(self.command("show")["workspace"]["accepted"], [])
        self.assertFalse(self.state.exists())

    def test_preference_requires_explicit_remember_and_instruction(self):
        self.assert_invalid("context.put", kind="preference", text="Write in mornings")
        self.assert_invalid("context.put", kind="preference", text="Write in mornings", remember=True)
        result = self.command("context.put", kind="preference", text="Write in mornings",
                              remember=True, instruction="Remember that mornings are for writing")
        later = active_workspace(read_workspace(self.state), timestamp("2031-01-01T08:00:00+08:00"), "Asia/Shanghai")
        self.assertEqual(later["preferences"][0]["id"], result["context"]["id"])

    def test_background_needs_expiry_and_expires_without_becoming_task(self):
        self.assert_invalid("context.put", kind="background", text="Out this afternoon")
        self.command("context.put", kind="background", text="Out this afternoon", expires_at=EXPIRES)
        self.assertEqual(len(self.command("show")["workspace"]["background"]), 1)
        after = self.command("show", now=timestamp(EXPIRES))["workspace"]
        self.assertEqual(after["background"], [])
        self.assertEqual(after["accepted"], [])

    def test_definite_busy_interval_is_preserved_and_invalid_pair_rejected(self):
        result = self.command("context.put", kind="background", text="Appointment",
                              expires_at=EXPIRES, busy_start="2030-06-03T10:00:00+08:00",
                              busy_end="2030-06-03T11:00:00+08:00")
        self.assertEqual(result["context"]["busy_end"], "2030-06-03T11:00:00+08:00")
        self.assert_invalid("context.put", kind="background", text="Broken", expires_at=EXPIRES,
                            busy_start="2030-06-03T10:00:00+08:00")

    def test_context_updates_need_existing_id_and_remove_preserves_other_entries(self):
        first = self.command("context.put", kind="background", text="A", expires_at=EXPIRES)["context"]
        second = self.command("context.put", kind="background", text="B", expires_at=EXPIRES)["context"]
        self.assert_invalid("context.put", id="missing", kind="background", text="C", expires_at=EXPIRES)
        updated = self.command("context.put", id=first["id"], kind="background", text="Changed", expires_at=EXPIRES)
        self.assertEqual(updated["context"]["id"], first["id"])
        self.command("context.remove", id=first["id"])
        self.assertEqual([x["id"] for x in read_workspace(self.state)["contexts"]], [second["id"]])

    def test_selection_is_exact_set_and_does_not_write_apps(self):
        draft = self.draft()
        result = self.command("draft.select", draft_id=draft["id"], numbers=[2])
        self.assertFalse(result["external_mutations"])
        active = result["workspace"]
        self.assertEqual([x["number"] for x in active["accepted"]], [2])
        self.assertEqual([x["number"] for x in active["suggestions"]], [1])
        self.command("draft.select", draft_id=draft["id"], numbers=[1])
        active = self.command("show")["workspace"]
        self.assertEqual([x["number"] for x in active["accepted"]], [1])
        self.assertEqual(active["suggestions"][0]["item_id"], draft["items"][1]["item_id"])
        self.assertEqual(read_workspace(self.state)["external_records"], [])
        self.command("draft.select", draft_id=draft["id"], numbers=[])
        self.assertEqual(self.command("show")["workspace"]["accepted"], [])

    def test_invalid_selection_never_partially_changes_state(self):
        draft = self.draft()
        for numbers in ([1, 99], [1, 1], [True], "2", [-1]):
            with self.subTest(numbers=numbers):
                self.assert_invalid("draft.select", draft_id=draft["id"], numbers=numbers)

    def test_compound_selection_and_dismissal_undo_as_one_change(self):
        draft = self.draft(items=[dict(title="First"), dict(title="Second"), dict(title="Walk")])
        self.command("draft.select", draft_id=draft["id"], numbers=[1])
        before = read_workspace(self.state)
        result = self.command("draft.select", draft_id=draft["id"], numbers=[2], dismiss_numbers=[3])
        self.assertEqual([x["number"] for x in result["workspace"]["accepted"]], [2])
        self.assertEqual([x["number"] for x in result["workspace"]["suggestions"]], [1])
        self.assertEqual([x["number"] for x in result["workspace"]["suppressed"]], [3])
        after = read_workspace(self.state)
        self.assertEqual(len(after["history"]), len(before["history"]) + 1)
        self.assertEqual(after["revision"], before["revision"] + 1)
        self.command("undo")
        undone = read_workspace(self.state)
        self.assertEqual(undone["drafts"], before["drafts"])
        self.assertEqual(undone["suppressions"], before["suppressions"])
        self.assertEqual(undone["external_records"], [])

    def test_invalid_compound_dismissal_never_partially_selects(self):
        draft = self.draft()
        self.command("draft.select", draft_id=draft["id"], numbers=[1])
        for dismiss_numbers in ([1, 99], [1, 1], [True], "1", [-1], None):
            with self.subTest(dismiss_numbers=dismiss_numbers):
                self.assert_invalid("draft.select", draft_id=draft["id"], numbers=[2], dismiss_numbers=dismiss_numbers)
        result = self.command("draft.select", draft_id=draft["id"], numbers=[2], dismiss_numbers=[])
        self.assertEqual([x["number"] for x in result["workspace"]["accepted"]], [2])
        self.assertEqual(result["workspace"]["suppressed"], [])

    def test_expired_drafts_are_inactive_and_cannot_be_selected(self):
        draft = self.draft()
        after = self.command("show", now=timestamp(EXPIRES))["workspace"]
        self.assertEqual(after["suggestions"], [])
        with self.assertRaises(PlannerError):
            self.command("draft.select", now=timestamp(EXPIRES), draft_id=draft["id"], numbers=[1])

    def test_source_suppression_survives_new_draft_and_resets_next_day(self):
        source = dict(provider="ticktick", project_id="demo", id="task")
        first = self.draft(items=[dict(title="Old name", source=source)], expires_at="2030-06-05T00:00:00+08:00")
        self.command("draft.dismiss", draft_id=first["id"], numbers=[1])
        self.draft(items=[dict(title="New name", source=source)], expires_at="2030-06-05T00:00:00+08:00")
        active = self.command("show")["workspace"]
        self.assertEqual(active["suggestions"], [])
        self.assertEqual(len(active["suppressed"]), 2)
        self.assertEqual(active["suppressed"][0]["source"], source)
        tomorrow = self.command("show", now=timestamp(EXPIRES))["workspace"]
        self.assertEqual(len(tomorrow["suggestions"]), 2)

    def test_unsourced_suppression_normalizes_title_and_preserves_accepted(self):
        first = self.draft(items=[dict(title=" Read  a BOOK ")])
        self.command("draft.dismiss", draft_id=first["id"], numbers=[1])
        second = self.draft(items=[dict(title="read a book")])
        self.assertEqual(self.command("show")["workspace"]["suggestions"], [])
        self.command("draft.select", draft_id=second["id"], numbers=[1])
        self.assertEqual(len(self.command("show")["workspace"]["accepted"]), 1)

    def test_suppression_midnight_uses_local_dst_boundary(self):
        start = timestamp("2030-03-10T00:30:00-05:00")
        value = dict(schema="time-planner.workspace-command.v1", timezone="America/New_York",
                     action="draft.put", title="DST", expires_at="2030-03-12T00:00:00-04:00", items=[dict(title="Walk")])
        draft = workspace_command(self.state, value, now=start)["draft"]
        value.update(action="draft.dismiss", draft_id=draft["id"], numbers=[1])
        workspace_command(self.state, value, now=start)
        self.assertEqual(read_workspace(self.state)["suppressions"][0]["expires_at"], "2030-03-11T00:00:00-04:00")

    def test_undo_restores_selection_but_keeps_preferences_and_external_receipts(self):
        draft = self.draft()
        self.command("draft.select", draft_id=draft["id"], numbers=[2])
        self.command("context.put", kind="preference", text="Mornings", remember=True, instruction="Remember mornings")
        self.command("external.record", instruction="Save second to TickTick", provider="ticktick",
                     operation="create", status="saved", external_id="external-demo", project_id="project-demo",
                     draft_id=draft["id"], item_id=draft["items"][1]["item_id"])
        result = self.command("undo")
        self.assertFalse(result["external_mutations"])
        self.assertEqual(result["workspace"]["accepted"], [])
        self.assertEqual(len(result["workspace"]["preferences"]), 1)
        self.assertEqual(len(read_workspace(self.state)["external_records"]), 1)
        self.assertEqual(result["external_followup"][0]["external_id"], "external-demo")

    def test_undo_dismiss_and_draft_creation_never_undo_context(self):
        self.command("context.put", kind="background", text="Busy", expires_at=EXPIRES)
        draft = self.draft()
        self.command("draft.dismiss", draft_id=draft["id"], numbers=[1])
        self.command("undo")
        self.assertEqual(len(self.command("show")["workspace"]["suggestions"]), 2)
        self.command("undo")
        self.assertEqual(read_workspace(self.state)["drafts"], [])
        self.assertEqual(len(read_workspace(self.state)["contexts"]), 1)
        self.assert_invalid("undo")

    def test_external_record_requires_instruction_and_preserves_unknown_outcome(self):
        self.assert_invalid("external.record", provider="ticktick", operation="create", status="saved", external_id="one")
        self.assert_invalid("external.record", instruction="Save it", provider="ticktick", operation="create", status="saved")
        result = self.command("external.record", instruction="Save it to TickTick", provider="ticktick", operation="create", status="unknown")
        self.assertFalse(result["record"]["safe_to_retry"])
        self.assertFalse(result["external_mutations"])

    def test_private_permissions_and_valid_atomic_json(self):
        self.draft()
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.state / "workspace.json").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.state / "workspace.lock").stat().st_mode), 0o600)
        self.assertEqual(json.loads((self.state / "workspace.json").read_text())["revision"], 1)
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), ["workspace.json", "workspace.lock"])

    def test_public_directory_and_symlink_are_rejected(self):
        self.state.mkdir(mode=0o755)
        with self.assertRaises(PlannerError):
            self.draft()
        self.state.rmdir()
        real = self.root / "actual"
        real.mkdir(mode=0o700)
        self.state.symlink_to(real, target_is_directory=True)
        with self.assertRaises(PlannerError):
            self.draft()

    def test_repository_state_directory_is_rejected(self):
        (self.root / ".git").mkdir()
        with self.assertRaises(PlannerError):
            self.draft()
        self.assertFalse(self.state.exists())

    def test_corrupt_state_is_reported_without_overwrite(self):
        self.draft()
        path = self.state / "workspace.json"
        path.write_text('{"schema": "broken"}')
        before = path.read_bytes()
        with self.assertRaises(PlannerError):
            self.command("show")
        with self.assertRaises(PlannerError):
            self.command("context.put", kind="background", text="A", expires_at=EXPIRES)
        self.assertEqual(path.read_bytes(), before)

    def test_nested_corrupt_state_and_symlink_are_not_read_as_valid(self):
        self.draft()
        path = self.state / "workspace.json"
        original = json.loads(path.read_text())
        for change in ({"items": [None]}, {"items": [{"item_id": []}]}, {"timezone": []}):
            value = copy.deepcopy(original)
            value["drafts"][0].update(change)
            path.write_text(json.dumps(value))
            with self.subTest(change=change), self.assertRaises(PlannerError) as error:
                read_workspace(self.state)
            self.assertEqual(error.exception.response["error"], "invalid_workspace_state")
        path.unlink()
        target = self.root / "elsewhere.json"
        target.write_text(json.dumps(original))
        target.chmod(0o600)
        path.symlink_to(target)
        with self.assertRaises(PlannerError) as error:
            read_workspace(self.state)
        self.assertEqual(error.exception.response["error"], "unsafe_state_file")

    def test_failed_atomic_replace_preserves_previous_workspace(self):
        self.draft()
        path = self.state / "workspace.json"
        original = path.read_bytes()
        with mock.patch.object(Path, "replace", side_effect=OSError("replacement unavailable")):
            with self.assertRaises(OSError):
                self.command("context.put", kind="background", text="New", expires_at=EXPIRES)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), ["workspace.json", "workspace.lock"])

    def test_prune_removes_expired_private_text_from_current_and_undo_state(self):
        self.command("context.put", kind="background", text="short background secret", expires_at=EXPIRES)
        first = self.draft(items=[dict(title="short draft secret")])
        self.command("draft.dismiss", draft_id=first["id"], numbers=[1])
        self.draft(title="Future", items=[dict(title="Keep future plan")], expires_at="2030-06-05T00:00:00+08:00")
        self.command("context.put", kind="preference", text="Keep remembered preference", remember=True, instruction="Remember this preference")
        self.command("external.record", instruction="Save task to TickTick", provider="ticktick", operation="create", status="saved", external_id="demo")
        result = self.command("prune", now=timestamp(EXPIRES))
        raw = (self.state / "workspace.json").read_text()
        self.assertNotIn("short background secret", raw)
        self.assertNotIn("short draft secret", raw)
        self.assertIn("Keep future plan", raw)
        self.assertEqual(len(result["workspace"]["preferences"]), 1)
        self.assertEqual(len(result["workspace"]["external_records"]), 1)
        self.assertEqual(result["pruned"]["background"], 1)
        self.command("undo", now=timestamp(EXPIRES))
        self.assertNotIn("short draft secret", (self.state / "workspace.json").read_text())

    def test_successful_mutation_prunes_expired_records_but_show_is_read_only(self):
        self.command("context.put", kind="background", text="expires soon", expires_at=EXPIRES)
        before = (self.state / "workspace.json").read_bytes()
        self.command("show", now=timestamp(EXPIRES))
        self.assertEqual((self.state / "workspace.json").read_bytes(), before)
        self.command("context.put", now=timestamp(EXPIRES), kind="background", text="new day", expires_at="2030-06-05T00:00:00+08:00")
        self.assertNotIn("expires soon", (self.state / "workspace.json").read_text())

    def test_undo_skips_history_of_expired_draft(self):
        self.draft(title="Future", expires_at="2030-06-05T00:00:00+08:00")
        self.draft(title="Expired")
        result = self.command("undo", now=timestamp(EXPIRES))
        self.assertEqual(result["workspace"]["suggestions"], [])
        self.assertEqual(result["pruned"]["drafts"], 1)

    def test_concurrent_writer_is_rejected_without_modification(self):
        self.draft()
        before = read_workspace(self.state)
        fd = os.open(self.state / "workspace.lock", os.O_WRONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with self.assertRaises(PlannerError) as error:
            self.command("context.put", kind="background", text="A", expires_at=EXPIRES)
        self.assertEqual(error.exception.response["error"], "writer_busy")
        self.assertEqual(read_workspace(self.state), before)

    def test_malformed_values_report_planner_error(self):
        for request in (None, [], dict(schema="wrong"), dict(schema="time-planner.workspace-command.v1", action=[], timezone="Asia/Shanghai")):
            with self.subTest(request=request), self.assertRaises(PlannerError):
                workspace_command(self.state, request, now=NOW)
        self.assert_invalid("draft.put", title="A", expires_at=EXPIRES, items=[dict(title="B", source=[])])


if __name__ == "__main__":
    unittest.main()
