"""Local memory exercised through the public CLI, with a fresh, synthetic workspace."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skill/scripts"))
import time_planner


NOW = "2032-03-05T06:00:00Z"


class PersonalizationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "state"

    def run_cli(self, action, payload, *args, success=True):
        path = self.root / "input.json"
        path.write_text(json.dumps(payload))
        out = io.StringIO()
        with patch.object(time_planner, "Runtime", side_effect=AssertionError("native app used")):
            with redirect_stdout(out):
                code = time_planner.main(["--state-dir", str(self.state), action,
                                          "--input", str(path), "--now", NOW, *args])
        result = json.loads(out.getvalue())
        self.assertEqual(code, 0 if success else 1, result)
        return result

    def command(self, action, success=True, **fields):
        return self.run_cli("workspace", dict(schema="time-planner.workspace-command.v1",
                                             action=action, timezone="UTC", **fields), success=success)

    def remember(self, text="Check ink", **fields):
        return self.command("context.put", kind="preference", text=text, remember=True,
                            instruction="Explicit test consent", **fields)["context"]["id"]

    def advice(self, *args, start="2032-03-05T09:00:00Z", end="2032-03-05T12:00:00Z",
               count=2, success=True, **fields):
        data = dict(schema="time-planner.advice-input.v1", timezone="UTC",
                    ticktick=dict(status="ok", captured_at=NOW, complete=True, scope="demo",
                                  tasks=[dict(id="tile", projectId="demo", title="Tile", status=0)]))
        if count:
            data["work_sequence"] = [dict(task_key="demo:tile", minutes=15)] * count
        data.update(fields)
        return self.run_cli("advise", data, "--window", start, end, *args, success=success)

    def test_recall_uses_the_target_slot_and_does_not_expose_unrelated_data(self):
        self.remember("Elsewhere", scope={"scene": "press"})
        default = self.remember("Glaze", topic="activity")
        specific = self.remember("Polish", topic="activity", scope={"weekdays": [5], "scene": "studio"})
        before = (self.state / "workspace.json").read_bytes()
        answer = self.command("recall", at="2032-03-05T12:00:00Z", scene="studio")
        self.assertEqual([m["id"] for m in answer["matches"]], [specific])
        self.assertEqual(answer["overridden_ids"], [default])
        self.assertNotIn("Elsewhere", json.dumps(answer))
        self.assertNotIn("Explicit test consent", json.dumps(answer))
        self.assertEqual((self.state / "workspace.json").read_bytes(), before)
        self.command("context.remove", id=specific)
        future = self.command("recall", at="2032-03-12T12:00:00Z", scene="studio")
        self.assertEqual([m["id"] for m in future["matches"]], [default])

    def test_malformed_scope_and_unauthorized_memory_never_become_global(self):
        self.command("context.put", kind="preference", remember=True, instruction="test",
                     text="Engrave", scope={"weekdys": [5]}, success=False)
        self.command("context.put", kind="preference", text="Engrave", scope={"scene": "lab"},
                     success=False)
        self.assertEqual(self.command("show")["workspace"]["preferences"], [])

    def test_pattern_detection_is_not_storage_or_permission(self):
        observations = [dict(at=f"2032-02-{day}T14:00:00Z", activity="Sketch", scene="gallery",
                             source="actual") for day in (13, 20, 27)]
        answer = self.command("patterns", observations=observations)
        self.assertTrue(answer["read_only"])
        self.assertTrue(answer["candidates"][0]["needs_confirmation"])
        self.assertEqual(answer["candidates"][0]["days"], 3)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.command("recall", at=NOW)["matches"], [])

    def test_even_non_git_skill_folders_cannot_store_personal_state(self):
        import planner_workspace
        self.state = self.root / "package" / "state"
        script = self.root / "package" / "scripts" / "planner_workspace.py"
        with patch.object(planner_workspace, "__file__", str(script)):
            self.command("context.put", kind="preference", text="Private", remember=True,
                         instruction="Remember this", success=False)
        self.assertFalse(self.state.exists())

    @staticmethod
    def reports(scene, activity="Proof"):
        return [dict(at=f"2032-02-{day}T08:30:00Z", scene=scene, activity=activity,
                     source="actual", basis="self_report") for day in (13, 20, 27)]

    @staticmethod
    def target(scene, **options):
        return dict(at="2032-03-05T08:30:00Z", scene=scene, needs_decision=True) | options

    def test_review_is_quiet_by_default_and_never_treats_coincidence_as_evidence(self):
        reports = self.reports("studio")
        target = self.target("studio")
        for data, selected in [
            (reports, {"scene": "studio", "at": target["at"]}),
            (reports, self.target("studio", needs_decision=False)),
            (reports, self.target("hall")),
            (reports, self.target("studio", at="2032-03-06T08:30:00Z")),
            (reports, self.target("studio", at="2032-03-05T05:00:00Z")),
            ([dict(o, source="chat_timestamp") for o in reports], target),
            ([{k: v for k, v in o.items() if k != "basis"} for o in reports], target),
            ([dict(o, basis="timestamp") for o in reports], target),
            ([{k: v for k, v in o.items() if k != "scene"} for o in reports], target),
        ]:
            result = self.command("review", observations=data, targets=[selected])
            self.assertIsNone(result["candidate"])
            self.assertTrue(result["read_only"])
            self.assertFalse(result["external_mutations"])
        self.assertFalse(self.state.exists())

    def test_review_returns_only_one_new_decision_and_hides_saved_text(self):
        scenes = ["room-%d" % i for i in range(12)]
        targets = [self.target(s) for s in scenes]
        observations = [dict(o, at=o["at"].replace("08:30", f"{i:02d}:15"))
                        for i, scene in enumerate(scenes) for o in self.reports(scene)]
        self.remember("Private standing rule", topic="activity", scope={"scene": scenes[0]})
        self.command("context.put", kind="background", topic="activity", text="Private exception",
                     scope={"scene": scenes[1]}, expires_at="2032-03-05T12:00:00Z")
        before = (self.state / "workspace.json").read_bytes()
        result = self.command("review", observations=observations, targets=targets)
        self.assertEqual(result["candidate"]["scope"]["scene"], scenes[2])
        self.assertTrue(result["candidate"]["needs_confirmation"])
        self.assertEqual(result["candidate"]["days"], 3)
        for term in ("Private", "consent", "room-11", "observations", "workspace.json"):
            self.assertNotIn(term, json.dumps(result))
        self.assertNotIn("candidates", result)
        self.assertEqual(before, (self.state / "workspace.json").read_bytes())

    def test_review_skips_busy_accepted_and_ambiguous_choices(self):
        reports = self.reports("press")
        other = [dict(o, at=o["at"].replace("08:30", "10:30")) for o in self.reports("press", "Sort")]
        targets = [self.target("press")]
        self.assertIsNone(self.command("review", observations=reports + other, targets=targets)["candidate"])
        self.command("context.put", kind="background", text="Busy", expires_at="2032-03-05T09:00:00Z",
                     busy_start="2032-03-05T08:00:00Z", busy_end="2032-03-05T09:00:00Z")
        self.assertIsNone(self.command("review", observations=reports, targets=targets)["candidate"])
        targets = [self.target("press", at="2032-03-05T09:00:00Z")]
        draft = self.command("draft.put", title="Local", expires_at="2032-03-05T11:00:00Z",
                             items=[dict(title="Delivery", start="2032-03-05T09:00:00Z",
                                         end="2032-03-05T09:30:00Z")])
        self.assertIsNotNone(self.command("review", observations=reports, targets=targets)["candidate"])
        self.command("draft.select", draft_id=draft["draft"]["id"], numbers=[1])
        self.assertIsNone(self.command("review", observations=reports, targets=targets)["candidate"])

    def test_review_checks_all_inputs_and_never_writes(self):
        reports = self.reports("press")
        valid = self.target("press")
        for invalid in (None, {}, [], [valid, self.target("press", needs_decision="yes")],
                        [valid, self.target("press", scene_name="archive")],
                        [dict(at="yesterday")]):
            self.command("review", observations=reports, targets=invalid, success=False)
        self.assertFalse(self.state.exists())

    def test_one_temporary_change_across_scenes_preserves_exceptions_and_long_term_rules(self):
        defaults = {"studio": "Proof", "shop": "Sort", "gallery": "Lights"}
        for scene, activity in defaults.items():
            self.remember(activity, topic="activity", scope={"scene": scene})
        before = self.command("show")["workspace"]["preferences"]
        # This week: check supplies everywhere except the gallery.
        for scene in defaults.keys() - {"gallery"}:
            self.command("context.put", kind="background", topic="activity", text="Supplies",
                         scope={"scene": scene}, expires_at="2032-03-08T00:00:00Z")
        for scene, activity in defaults.items():
            current = self.command("recall", scene=scene, at=NOW)["matches"]
            self.assertEqual([r["text"] for r in current], ["Lights" if scene == "gallery" else "Supplies"])
            next_week = self.command("recall", scene=scene, at="2032-03-08T00:00:00Z")["matches"]
            self.assertEqual([r["text"] for r in next_week], [activity])
        self.assertEqual(self.command("show")["workspace"]["preferences"], before)

    def test_review_applies_local_weekday_and_ignores_expired_overrides(self):
        self.command("context.put", kind="background", topic="activity", text="One-off",
                     scope={"scene": "press"}, expires_at="2032-03-05T07:00:00Z")
        reports = self.reports("press")
        for row in reports:
            row["at"] = row["at"].replace("08:30", "23:30")
        result = self.run_cli("workspace", dict(schema="time-planner.workspace-command.v1",
                              timezone="Europe/Paris", action="review", observations=reports,
                              targets=[self.target("press", at="2032-03-05T23:30:00Z")]))
        self.assertEqual(result["candidate"]["scope"]["weekdays"], [6])

    def test_mixed_scenes_match_actual_block_starts_without_disclosing_the_timetable(self):
        studio = self.remember("Drying", topic="break", gap_minutes=15,
                               scope={"weekdays": [5], "scene": "studio"})
        shop = self.remember("Check labels", topic="activity", scope={"scene": "shop"})
        self.remember("Wrap", topic="break", gap_minutes=2, scope={"scene": "shop"})
        scenes = [dict(start="2032-03-05T09:30:00Z", end="2032-03-05T09:45:00Z", scene="shop"),
                  dict(start="2032-03-05T09:00:00Z", end="2032-03-05T09:30:00Z", scene="studio")]
        result = self.advice("--personalize", scene_windows=scenes, count=4)
        self.assertEqual([b["start"][11:16] for b in result["suggested_blocks"]],
                         ["09:00", "09:30", "09:47", "10:07"])
        segments = result["personalization"]["segments"]
        self.assertEqual(segments[0]["break_id"], studio)
        self.assertIn(shop, segments[1]["matched_ids"])
        self.assertNotIn(shop, segments[2]["matched_ids"])
        self.assertNotIn("Check labels", json.dumps(result))
        self.assertNotIn("studio", json.dumps(result))
        self.advice(scene_windows=scenes, success=False)
        self.advice("--personalize", "--scene", "studio", scene_windows=scenes, success=False)
        self.advice("--personalize", scene_windows=scenes * 2, success=False)

    def test_accepted_reservations_stop_at_draft_expiry(self):
        draft = self.command("draft.put", title="Fixture", expires_at="2032-03-05T09:12:00Z",
                             items=[dict(title="Mix", start="2032-03-05T08:55:00Z",
                                         end="2032-03-05T09:25:00Z"),
                                    dict(title="Pack", start="2032-03-05T09:25:00Z",
                                         end="2032-03-05T09:40:00Z")])
        self.command("draft.select", draft_id=draft["draft"]["id"], numbers=[1, 2])
        result = self.advice("--personalize")
        self.assertEqual(result["suggested_blocks"][0]["start"][11:16], "09:12")
        self.assertEqual(result["capacity"]["free_minutes"], 168)

    def test_required_scene_must_cover_the_entire_segment(self):
        scenes = [dict(start="2032-03-05T09:00:00Z", end="2032-03-05T10:00:00Z", scene="press"),
                  dict(start="2032-03-05T10:00:00Z", end="2032-03-05T11:00:00Z", scene="store")]
        units = [dict(task_key="demo:tile", minutes=20, required_scene=name)
                 for name in ("press", "press", "store", "store")]
        result = self.advice("--personalize", work_sequence=units, scene_windows=scenes,
                             sequence_gap_minutes=3)
        self.assertEqual([b["start"][11:16] for b in result["suggested_blocks"]],
                         ["09:00", "09:23", "10:00", "10:23"])
        self.assertNotIn("required_scene", json.dumps(result))
        self.assertEqual(result["capacity"]["gap_minutes"], 9)
        units[2]["required_scene"] = "press"  # Only fourteen minutes left in this scene.
        result = self.advice("--personalize", work_sequence=units, scene_windows=scenes,
                             sequence_gap_minutes=3)
        self.assertEqual([s["reason"] for s in result["work_sequence"][2:]],
                         ["insufficient_scene_capacity", "previous_segment_unscheduled"])
        self.advice("--personalize", work_sequence=units, success=False)
        self.advice(work_sequence=units, success=False)
        single = self.advice("--personalize", "--scene", "press", work_sequence=units)
        self.assertEqual(len(single["suggested_blocks"]), 3)
        self.assertEqual(single["work_sequence"][-1]["reason"], "insufficient_scene_capacity")

    def test_recalled_break_changes_real_blocks_only_when_enabled_and_in_scope(self):
        key = self.remember("Air the studio", topic="break", scope={"scene": "studio"},
                            gap_minutes=17)
        before = (self.state / "workspace.json").read_bytes()
        for args, expected in [((), "09:20"), (("--personalize", "--scene", "press"), "09:20"),
                               (("--personalize", "--scene", "studio"), "09:32")]:
            result = self.advice(*args)
            self.assertEqual(result["suggested_blocks"][1]["start"][11:16], expected)
            self.assertNotIn("Air the studio", json.dumps(result))
        self.assertEqual(result["personalization"]["segments"][0]["break_id"], key)
        direct = self.advice("--personalize", "--scene", "studio", sequence_gap_minutes=0)
        self.assertEqual(direct["suggested_blocks"][1]["start"][11:16], "09:15")
        self.assertNotIn("break_id", direct["personalization"]["segments"][0])
        self.assertEqual(before, (self.state / "workspace.json").read_bytes())

    def test_temporary_override_expires_between_segments_and_leaves_preference_intact(self):
        self.remember("Drying", gap_minutes=12, topic="break")
        self.command("context.put", kind="background", text="Quick break", topic="break",
                     gap_minutes=3, expires_at="2032-03-05T09:17:00Z")
        res = self.advice("--personalize", count=3)
        self.assertEqual([row["start"][11:16] for row in res["suggested_blocks"]],
                         ["09:00", "09:18", "09:45"])
        self.assertEqual(res["capacity"]["gap_minutes"], 15)

    def test_exclude_confirmed_busy_and_accepted_slots_only(self):
        self.command("context.put", kind="background", text="Delivery",
                     busy_start="2032-03-05T08:00:00Z", busy_end="2032-03-05T09:20:00Z",
                     expires_at="2032-03-05T10:00:00Z")
        result = self.command("draft.put", title="Local", expires_at="2032-03-06T00:00:00Z",
                              items=[dict(title="Glaze", start="2032-03-05T09:15:00Z",
                                          end="2032-03-05T09:40:00Z"),
                                     dict(title="Polish", start="2032-03-05T09:40:00Z",
                                          end="2032-03-05T10:30:00Z")])
        self.command("draft.select", draft_id=result["draft"]["id"], numbers=[1])
        output = self.advice("--personalize")
        self.assertEqual(output["suggested_blocks"][0]["start"][11:16], "09:40")
        self.assertEqual(output["capacity"]["free_minutes"], 140)
        full = self.advice("--personalize", end="2032-03-05T09:40:00Z")
        self.assertFalse(full["needs_availability"])
        self.assertEqual(full["capacity"]["free_minutes"], 0)
        self.assertEqual(full["suggested_blocks"], [])
        self.assertEqual(full["work_sequence"][0]["reason"], "insufficient_capacity")
        regular = self.advice("--personalize", count=0,
                              task_options={"demo:tile": {"budget_minutes": 20}})
        self.assertEqual(regular["suggested_blocks"][0]["start"][11:16], "09:40")

    def test_context_replacement_cannot_silently_widen_a_scoped_preference(self):
        key = self.remember("Mix paint", scope={"scene": "studio"}, topic="activity")
        self.command("context.put", id=key, kind="preference", text="Mix clay",
                     remember=True, instruction="Replace test text")
        self.assertEqual(self.command("recall", at=NOW, scene="elsewhere")["matches"], [])
        match = self.command("recall", at=NOW, scene="studio")["matches"][0]
        self.assertEqual((match["topic"], match["text"]), ("activity", "Mix clay"))

    def test_edit_keeps_original_time_zone_when_preserving_scope(self):
        key = self.remember("Mix", scope=dict(start_time="09:00", end_time="10:00"))
        self.run_cli("workspace", dict(schema="time-planner.workspace-command.v1",
                     action="context.put", timezone="America/New_York", kind="preference",
                     text="Glaze", id=key, remember=True, instruction="Update the label"))
        self.assertEqual([m["id"] for m in self.command("recall", at="2032-03-05T09:10:00Z")["matches"]],
                         [key])

    def test_busy_wording_update_preserves_bounds_and_whole_window_reserve(self):
        expiry = "2032-03-05T12:00:00Z"
        key = self.command("context.put", kind="background", text="Meeting", expires_at=expiry,
                           busy_start="2032-03-05T09:45:00Z",
                           busy_end="2032-03-05T10:15:00Z")["context"]["id"]
        self.command("context.put", kind="background", text="Review", id=key, expires_at=expiry)
        self.assertEqual(self.command("recall", at=NOW)["matches"], [])
        self.assertEqual(self.command("recall", at="2032-03-05T09:45:00Z")["busy"][0]["id"], key)
        result = self.advice("--personalize", count=0, end="2032-03-05T11:00:00Z",
                             task_options={"demo:tile": {"estimate_minutes": 45, "splittable": False}})
        self.assertEqual(result["capacity"]["free_minutes"], 90)
        self.assertEqual(result["suggested_blocks"][0]["end"][11:16], "09:45")

    def test_explicitly_resolved_source_releases_only_its_matching_slot(self):
        draft = self.command("draft.put", title="Fixture", expires_at="2032-03-05T12:00:00Z",
                             items=[dict(title="Prep", start="2032-03-05T09:00:00Z",
                                         end="2032-03-05T10:00:00Z",
                                         source=dict(provider="ticktick", project_id="demo", id="prep"))])
        self.command("draft.select", draft_id=draft["draft"]["id"], numbers=[1])
        for project, status, expected in [("demo", 2, "09:00"), ("demo", -1, "09:00"),
                                          ("demo", 0, "10:00"), ("other", 2, "10:00")]:
            result = self.advice("--personalize", ticktick=dict(status="ok", captured_at=NOW,
                scope="demo", complete=True, tasks=[
                    dict(id="tile", projectId="demo", title="Tile", status=0),
                    dict(id="prep", projectId=project, title="Prep", status=status)]))
            self.assertEqual(result["suggested_blocks"][0]["start"][11:16], expected)
