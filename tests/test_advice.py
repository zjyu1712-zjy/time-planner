import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "skill/scripts"
sys.path.insert(0, str(SCRIPTS))
import time_planner
from planner_core import build_plan, local_timezone, timestamp

NOW = "2030-06-03T08:00:00+08:00"


def task(key="task", **changes):
    return dict(id=key, projectId="project", title=key, status=0, priority=0,
                isAllDay=True, dueDate="2030-06-03T00:00:00+0800", **changes)


def data(tasks=None):
    return dict(schema="time-planner.advice-input.v1", timezone="Asia/Shanghai",
                ticktick=dict(status="ok", captured_at=NOW, complete=True,
                              scope="selected test project", tasks=[task()] if tasks is None else tasks),
                health=dict(status="unavailable", notes=["No health data requested."]))


class AdviceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "should-not-exist"
        self.input = self.root / "input.json"

    def invoke(self, value, *arguments):
        self.input.write_text(json.dumps(value, ensure_ascii=False))
        stream = io.StringIO()
        with mock.patch.object(time_planner, "Runtime", side_effect=AssertionError("native runtime used")):
            with redirect_stdout(stream):
                try:
                    status = time_planner.main([
                        "--state-dir", str(self.state), "advise", "--input", str(self.input),
                        "--now", NOW, *arguments,
                    ])
                except SystemExit as exc:
                    self.fail(f"Read-only advise command is unavailable: {exc}")
        self.assertFalse(self.state.exists())
        return status, json.loads(stream.getvalue())

    def successful(self, value, *args):
        status, result = self.invoke(value, *args)
        self.assertEqual(status, 0, result)
        return result

    def test_without_availability_returns_ranked_advice_without_runtime_or_write_plan(self):
        result = self.successful(data())
        self.assertTrue(result["read_only"])
        self.assertEqual(result["mode"], "advice_only")
        self.assertTrue(result["needs_availability"])
        self.assertEqual(result["suggested_blocks"], [])
        self.assertIsNone(result["capacity"])
        self.assertIsNone(result["tasks"][0]["assumed_minutes"])
        self.assertIsNone(result["tasks"][0]["remaining_minutes"])
        self.assertEqual(result["tasks"][0]["reason"], "needs_estimate")
        self.assertNotIn("operations", result)
        self.assertNotIn("plan_version", result)
        with self.assertRaises(time_planner.PlannerError):
            time_planner.checked_plan(result)

    def test_priorities_statuses_and_provider_identity_are_preserved(self):
        tasks = [task("low"), task("high"), task("medium"), task("complete"), task("abandoned"), task("note")]
        for entry, priority in zip(tasks, [1, 5, 3, 5, 5, 5]):
            entry["priority"] = priority
        tasks[3]["status"] = 2
        tasks[4]["status"] = -1
        tasks[5]["kind"] = "NOTE"
        result = self.successful(data(tasks))
        self.assertEqual([item["task_key"] for item in result["tasks"]],
                         ["project:high", "project:medium", "project:low"])
        self.assertEqual([item["source_priority"] for item in result["tasks"]], [5, 3, 1])

    def test_all_day_uses_task_timezone_and_start_alone_is_not_a_deadline(self):
        first, second = task("date"), task("start-only")
        first.update(dueDate="2030-06-02T16:00:00+0000", timeZone="Asia/Shanghai")
        second.update(dueDate=None, startDate="2030-06-03T09:00:00+0800")
        result = self.successful(data([first, second]))
        self.assertEqual(result["tasks"][0]["source_due_date"], "2030-06-03")
        self.assertIsNone(result["tasks"][0]["due_date"])
        self.assertIsNone(result["tasks"][0]["due"])
        self.assertIsNone(result["tasks"][1]["due"])
        self.assertIsNone(result["tasks"][1]["due_date"])
        self.assertEqual(result["tasks"][1]["source_dates"]["startDate"], "2030-06-03T09:00:00+0800")

    def test_only_confirmed_source_date_becomes_a_hard_deadline(self):
        value = data([dict(task(), dueDate="2030-06-01T00:00:00+0800")])
        value["task_options"] = {"project:task": {"estimate_minutes": 30}}
        args = ("--window", "2030-06-03T09:00:00+08:00", "2030-06-03T12:00:00+08:00")
        unconfirmed = self.successful(value, *args)
        self.assertEqual(unconfirmed["tasks"][0]["scheduled_minutes"], 30)
        self.assertIsNone(unconfirmed["tasks"][0]["due_date"])
        value["task_options"]["project:task"]["deadline_confirmed"] = True
        confirmed = self.successful(value, *args)
        self.assertEqual(confirmed["tasks"][0]["scheduled_minutes"], 0)
        self.assertEqual(confirmed["tasks"][0]["reason"], "deadline_passed")
        self.assertEqual(confirmed["tasks"][0]["due_date"], "2030-06-01")

    def test_confirmed_all_day_cutoff_uses_task_timezone(self):
        value = data([dict(task(), timeZone="America/New_York", dueDate="2030-06-03T00:00:00-0400")])
        value["task_options"] = {"project:task": {"estimate_minutes": 30, "deadline_confirmed": True}}
        result = self.successful(value, "--window", "2030-06-04T09:00:00+08:00", "2030-06-04T12:00:00+08:00")
        self.assertEqual(result["tasks"][0]["scheduled_minutes"], 30)
        self.assertEqual(result["tasks"][0]["due_date"], "2030-06-03")

    def test_equal_identity_deduplicates_but_conflicting_identity_fails(self):
        item = task()
        self.assertEqual(len(self.successful(data([item, item.copy()]))["tasks"]), 1)
        changed = dict(item, title="Different task title")
        status, result = self.invoke(data([item, changed]))
        self.assertEqual(status, 1)
        self.assertEqual(result["error"], "invalid_advice_input")

    def test_missing_source_is_not_reported_as_an_empty_success(self):
        value = data()
        value["ticktick"] = dict(status="error", scope="selected project")
        status, result = self.invoke(value)
        self.assertEqual(status, 1)
        self.assertEqual(result["error"], "ticktick_unavailable")

    def test_successfully_read_empty_task_list_is_a_valid_empty_result(self):
        result = self.successful(data([]))
        self.assertEqual(result["tasks"], [])
        self.assertEqual(result["sources"]["ticktick"]["received_count"], 0)
        self.assertEqual(result["sources"]["ticktick"]["status"], "ok")

    def test_apply_rejects_advice_before_runtime_or_receipt_recovery(self):
        self.input.write_text(json.dumps(self.successful(data())))
        stream = io.StringIO()
        with mock.patch.object(time_planner, "Runtime", side_effect=AssertionError("native runtime used")):
            with redirect_stdout(stream):
                status = time_planner.main(["--state-dir", str(self.state), "apply", str(self.input)])
        self.assertEqual(status, 1)
        self.assertEqual(json.loads(stream.getvalue())["error"], "advice_read_only")
        self.assertFalse(self.state.exists())

    def test_apply_also_rejects_host_advice_input_without_native_runtime(self):
        self.input.write_text(json.dumps(data()))
        stream = io.StringIO()
        with mock.patch.object(time_planner, "Runtime", side_effect=AssertionError("native runtime used")):
            with redirect_stdout(stream):
                status = time_planner.main(["--state-dir", str(self.state), "apply", str(self.input)])
        self.assertEqual(status, 1)
        self.assertEqual(json.loads(stream.getvalue())["error"], "advice_read_only")
        self.assertFalse(self.state.exists())

    def test_partial_task_scope_and_unchecked_calendar_are_visible(self):
        value = data()
        value["ticktick"]["complete"] = False
        result = self.successful(value, "--window", "2030-06-03T09:00:00+08:00", "2030-06-03T12:00:00+08:00")
        codes = {item["code"] for item in result["warnings"]}
        self.assertIn("partial_task_scope", codes)
        self.assertIn("calendar_unchecked", codes)
        self.assertFalse(result["sources"]["calendar"]["checked"])

    def test_invalid_task_values_are_errors_not_silently_scheduled(self):
        for change in ({"priority": 4}, {"status": None}, {"dueDate": "2030-06-03T09:00:00"},
                       {"dueDate": "2030-06-03T09:00:00+0899"},
                       {"isAllDay": "yes"}, {"projectId": None}):
            with self.subTest(change=change):
                status, result = self.invoke(data([dict(task(), **change)]))
                self.assertEqual(status, 1)
                self.assertEqual(result["error"], "invalid_advice_input")

    def test_explicit_remaining_effort_takes_precedence_without_using_progress(self):
        value = data([dict(task(), progress=90)])
        value["task_options"] = {"project:task": {"estimate_minutes": 80, "remaining_minutes": 45, "splittable": False}}
        result = self.successful(value)
        item = result["tasks"][0]
        self.assertEqual(item["remaining_minutes"], 45)
        self.assertEqual(item["estimate_minutes"], 80)
        self.assertIsNone(item["assumed_minutes"])
        self.assertFalse(item["splittable"])

    def test_user_order_prefix_overrides_source_dates_and_priorities(self):
        value = data([dict(task("old"), dueDate="2030-06-01T00:00:00+0800", priority=5),
                      dict(task("chosen"), dueDate=None), task("other")])
        value["task_options"] = {f"project:{key}": {"estimate_minutes": 20}
                                 for key in ("old", "chosen", "other")}
        value["task_order"] = ["project:chosen"]
        result = self.successful(value, "--window", "2030-06-03T09:00:00+08:00", "2030-06-03T12:00:00+08:00")
        self.assertEqual([item["task_key"] for item in result["tasks"]],
                         ["project:chosen", "project:old", "project:other"])
        self.assertEqual(result["suggested_blocks"][0]["task_key"], "project:chosen")
        self.assertIsNone(result["tasks"][1]["due_date"])

    def test_user_order_cannot_remove_confirmed_deadline(self):
        value = data([dict(task("old"), dueDate="2030-06-01T00:00:00+0800"), task("other")])
        value["task_options"] = {"project:old": {"estimate_minutes": 20, "deadline_confirmed": True},
                                 "project:other": {"estimate_minutes": 20}}
        value["task_order"] = ["project:old"]
        result = self.successful(value, "--window", "2030-06-03T09:00:00+08:00", "2030-06-03T12:00:00+08:00")
        self.assertEqual(result["tasks"][0]["reason"], "deadline_passed")
        self.assertEqual(result["tasks"][0]["unscheduled_minutes"], 20)

    def test_task_order_must_be_unique_active_provider_identities(self):
        tasks = [task("open"), dict(task("done"), status=2), dict(task("note"), kind="NOTE")]
        for order in (None, "project:open", [True], [[]], ["project:open", "project:open"],
                      ["project:missing"], ["project:done"], ["project:note"]):
            with self.subTest(order=order):
                value = data(tasks)
                value["task_order"] = order
                status, result = self.invoke(value)
                self.assertEqual(status, 1)
                self.assertEqual(result["error"], "invalid_advice_input")
        value = data(tasks)
        value["task_order"] = []
        self.assertEqual([item["task_key"] for item in self.successful(value)["tasks"]], ["project:open"])

    def test_unknown_effort_is_not_shrunk_or_filled_to_fit_availability(self):
        value = data([dict(task(), content="Historical estimate: 90 minutes", estimate_minutes=90)])
        for end in ("09:40", "12:00"):
            with self.subTest(end=end):
                result = self.successful(value, "--window", "2030-06-03T09:00:00+08:00",
                                         f"2030-06-03T{end}:00+08:00")
                item = result["tasks"][0]
                self.assertIsNone(item["remaining_minutes"])
                self.assertIsNone(item["assumed_minutes"])
                self.assertIsNone(item["unscheduled_minutes"])
                self.assertEqual(item["scheduled_minutes"], 0)
                self.assertEqual(item["reason"], "needs_estimate")
                self.assertEqual(result["suggested_blocks"], [])
                self.assertEqual(result["workload"]["unknown_task_keys"], ["project:task"])

    def test_current_user_estimate_is_preserved_over_source_note_and_raw_fields(self):
        value = data([dict(task(), content="Historical estimate: 90 minutes", estimate_minutes=90,
                           remaining_minutes=80)])
        value["task_options"] = {"project:task": {"estimate_minutes": 20, "estimate_source": "user"}}
        result = self.successful(value, "--window", "2030-06-03T09:00:00+08:00", "2030-06-03T12:00:00+08:00")
        item = result["tasks"][0]
        self.assertEqual(item["estimate_minutes"], 20)
        self.assertEqual(item["remaining_minutes"], 20)
        self.assertEqual(item["scheduled_minutes"], 20)
        self.assertEqual(item["estimate_source"], "user")
        self.assertEqual(item["estimate_kind"], "expected")

    def test_unknown_task_budget_is_only_a_timebox(self):
        for budget in (0, 20):
            with self.subTest(budget=budget):
                value = data()
                value["task_options"] = {"project:task": {"budget_minutes": budget}}
                result = self.successful(value, "--window", "2030-06-03T09:00:00+08:00", "2030-06-03T12:00:00+08:00")
                item = result["tasks"][0]
                self.assertIsNone(item["estimate_minutes"])
                self.assertIsNone(item["remaining_minutes"])
                self.assertIsNone(item["assumed_minutes"])
                self.assertIsNone(item["unscheduled_minutes"])
                self.assertTrue(item["timebox_only"])
                self.assertEqual(item["budget_minutes"], budget)
                self.assertEqual(item["scheduled_minutes"], budget)
                self.assertEqual(item["reason"], "timebox_only")
                self.assertEqual(result["workload"]["known_remaining_minutes"], 0)
                self.assertEqual(result["workload"]["unknown_task_keys"], ["project:task"])

    def test_known_task_budget_caps_allocation_without_rewriting_effort(self):
        value = data()
        value["task_options"] = {"project:task": {"estimate_minutes": 100, "remaining_minutes": 80,
                                                   "budget_minutes": 20}}
        result = self.successful(value, "--window", "2030-06-03T09:00:00+08:00", "2030-06-03T12:00:00+08:00")
        item = result["tasks"][0]
        self.assertEqual(item["estimate_minutes"], 100)
        self.assertEqual(item["remaining_minutes"], 80)
        self.assertEqual(item["scheduled_minutes"], 20)
        self.assertEqual(item["unscheduled_minutes"], 60)
        self.assertEqual(item["reason"], "budget_limited")
        self.assertFalse(item["timebox_only"])
        self.assertEqual(result["workload"]["known_remaining_minutes"], 80)

    def test_budget_does_not_inflate_known_effort_or_turn_explicit_zero_into_unknown(self):
        for remaining in (0, 20):
            with self.subTest(remaining=remaining):
                value = data()
                value["task_options"] = {"project:task": {"remaining_minutes": remaining, "budget_minutes": 80}}
                result = self.successful(value, "--window", "2030-06-03T09:00:00+08:00", "2030-06-03T12:00:00+08:00")
                item = result["tasks"][0]
                self.assertEqual(item["remaining_minutes"], remaining)
                self.assertEqual(item["scheduled_minutes"], remaining)
                self.assertEqual(item["unscheduled_minutes"], 0)
                self.assertFalse(item["timebox_only"])
                self.assertEqual(result["workload"]["unknown_task_keys"], [])

    def test_unknown_budget_that_cannot_fit_does_not_become_known_remaining_effort(self):
        value = data()
        value["task_options"] = {"project:task": {"budget_minutes": 30}}
        result = self.successful(value, "--window", "2030-06-03T09:00:00+08:00", "2030-06-03T09:20:00+08:00")
        item = result["tasks"][0]
        self.assertEqual(item["scheduled_minutes"], 0)
        self.assertIsNone(item["remaining_minutes"])
        self.assertIsNone(item["unscheduled_minutes"])
        self.assertTrue(item["timebox_only"])
        self.assertEqual(item["reason"], "insufficient_capacity")

    def test_upper_bound_remains_distinct_from_expected_workload(self):
        value = data([task("bound"), task("expected"), task("unknown")])
        value["task_options"] = {"project:bound": {"estimate_minutes": 180, "estimate_kind": "upper_bound",
                                                    "estimate_source": "task_note"},
                                 "project:expected": {"estimate_minutes": 10}}
        result = self.successful(value, "--window", "2030-06-03T09:00:00+08:00", "2030-06-03T10:00:00+08:00")
        bound = next(item for item in result["tasks"] if item["task_key"] == "project:bound")
        self.assertEqual(bound["estimate_minutes"], 180)
        self.assertEqual(bound["estimate_kind"], "upper_bound")
        self.assertEqual(bound["estimate_source"], "task_note")
        self.assertEqual(bound["reason"], "upper_bound_not_fully_scheduled")
        self.assertEqual(result["workload"]["upper_bound_task_keys"], ["project:bound"])
        self.assertEqual(result["workload"]["unknown_task_keys"], ["project:unknown"])
        expected = next(item for item in result["tasks"] if item["task_key"] == "project:expected")
        self.assertEqual(expected["estimate_source"], "unspecified")

    def test_estimate_metadata_and_budget_are_validated(self):
        for change in ({"estimate_kind": "certain"}, {"estimate_kind": None}, {"estimate_kind": []},
                       {"estimate_source": "guessed"}, {"estimate_source": None}, {"estimate_source": []},
                       {"budget_minutes": -1}, {"budget_minutes": True}, {"budget_minutes": 1.5},
                       {"budget_minutes": "20"}, {"budget_minutes": None}):
            with self.subTest(change=change):
                value = data()
                value["task_options"] = {"project:task": dict(estimate_minutes=30, **change)}
                status, result = self.invoke(value)
                self.assertEqual(status, 1)
                self.assertEqual(result["error"], "invalid_advice_input")

    def test_work_sequence_interleaves_sections_of_the_same_source_task(self):
        value = data([task("writing"), task("chapter"), task("other")])
        value["task_options"] = {"project:writing": {"remaining_minutes": 100, "budget_minutes": 30},
                                 "project:chapter": {"estimate_minutes": 20},
                                 "project:other": {"estimate_minutes": 10}}
        value["work_sequence"] = [
            {"task_key": "project:writing", "minutes": 15, "label": "Write the opening"},
            {"task_key": "project:chapter", "minutes": 20, "label": "Read one chapter"},
            {"task_key": "project:writing", "minutes": 10, "label": "Review the opening"},
        ]
        result = self.successful(value, "--window", "2030-06-03T09:00:00+08:00", "2030-06-03T10:15:00+08:00")
        blocks = result["suggested_blocks"]
        self.assertEqual([item["task_key"] for item in blocks],
                         ["project:writing", "project:chapter", "project:writing"])
        self.assertEqual([(item["start"], item["end"]) for item in blocks], [
            ("2030-06-03T09:00:00+08:00", "2030-06-03T09:15:00+08:00"),
            ("2030-06-03T09:20:00+08:00", "2030-06-03T09:40:00+08:00"),
            ("2030-06-03T09:45:00+08:00", "2030-06-03T09:55:00+08:00"),
        ])
        writing = next(item for item in result["tasks"] if item["task_key"] == "project:writing")
        self.assertEqual(writing["scheduled_minutes"], 25)
        self.assertEqual(writing["remaining_minutes"], 100)
        self.assertEqual(writing["unscheduled_minutes"], 75)
        other = next(item for item in result["tasks"] if item["task_key"] == "project:other")
        self.assertEqual(other["scheduled_minutes"], 0)
        self.assertEqual(other["unscheduled_minutes"], 10)
        self.assertEqual(result["work_sequence"][2]["label"], "Review the opening")
        self.assertEqual(result["workload"]["known_remaining_minutes"], 130)
        self.assertTrue(result["read_only"])
        self.assertNotIn("operations", result)

    def test_unknown_work_sequence_is_time_invested_without_completion_estimate(self):
        value = data()
        value["work_sequence"] = [{"task_key": "project:task", "minutes": 15}]
        result = self.successful(value, "--window", "2030-06-03T09:00:00+08:00", "2030-06-03T09:20:00+08:00")
        item = result["tasks"][0]
        self.assertEqual(item["scheduled_minutes"], 15)
        self.assertIsNone(item["remaining_minutes"])
        self.assertIsNone(item["unscheduled_minutes"])
        self.assertIsNone(item["assumed_minutes"])
        self.assertIsNone(item["budget_minutes"])
        self.assertTrue(item["timebox_only"])
        self.assertEqual(item["reason"], "timebox_only")
        self.assertEqual(result["work_sequence"][0]["scheduled_minutes"], 15)
        self.assertEqual(result["workload"]["unknown_task_keys"], ["project:task"])

    def test_work_sequence_and_task_order_cannot_be_combined(self):
        value = data()
        value["work_sequence"] = [{"task_key": "project:task", "minutes": 15}]
        for order in ([], ["project:task"]):
            with self.subTest(order=order):
                value["task_order"] = order
                status, result = self.invoke(value)
                self.assertEqual(status, 1)
                self.assertEqual(result["error"], "invalid_advice_input")

    def test_sequence_without_windows_remains_a_proposal(self):
        value = data()
        value["work_sequence"] = [{"task_key": "project:task", "minutes": 15}]
        result = self.successful(value)
        self.assertTrue(result["needs_availability"])
        self.assertEqual(result["suggested_blocks"], [])
        self.assertIsNone(result["capacity"])
        self.assertEqual(result["work_sequence"][0]["scheduled_minutes"], 0)
        self.assertEqual(result["work_sequence"][0]["reason"], "needs_availability")
        self.assertTrue(result["tasks"][0]["timebox_only"])

    def test_sequence_gap_requires_a_sequence_and_nonnegative_minutes(self):
        for gap in (None, True, -1, 1.5, "5"):
            with self.subTest(gap=gap):
                value = data()
                value["work_sequence"] = [{"task_key": "project:task", "minutes": 15}]
                value["sequence_gap_minutes"] = gap
                status, result = self.invoke(value)
                self.assertEqual(status, 1)
                self.assertEqual(result["error"], "invalid_advice_input")
        value = data()
        value["sequence_gap_minutes"] = 0
        status, result = self.invoke(value)
        self.assertEqual(status, 1)
        self.assertEqual(result["error"], "invalid_advice_input")

    def test_health_freshness_uses_measurement_end_not_fetch_time(self):
        value = data()
        value["health"] = dict(status="ok", captured_at=NOW, metrics=[dict(
            metric="steps", value=6000, unit="count", start="2030-05-29T00:00:00+08:00",
            end="2030-05-30T00:00:00+08:00", complete=True)])
        result = self.successful(value)
        self.assertTrue(result["health"]["metrics"][0]["stale"])
        self.assertFalse(result["health"]["metrics"][0]["usable_for_planning"])
        self.assertIn("stale_health", {item["code"] for item in result["warnings"]})

    def test_health_validation_rejects_wrong_units_nonfinite_and_unknown_metrics(self):
        measure = dict(metric="steps", value=6000, unit="count", start="2030-06-02T00:00:00+08:00",
                       end="2030-06-03T00:00:00+08:00", complete=True)
        for change in ({"unit": "min"}, {"value": float("nan")}, {"value": True},
                       {"metric": "diagnosis"}, {"metric": []}, {"metric": {}},
                       {"complete": None}, {"value": -1}):
            with self.subTest(change=change):
                value = data()
                value["health"] = dict(status="ok", captured_at=NOW, metrics=[dict(measure, **change)])
                status, result = self.invoke(value)
                self.assertEqual(status, 1)
                self.assertEqual(result["error"], "invalid_advice_input")

    def test_missing_and_partial_health_never_become_zero_or_reduce_capacity(self):
        value = data()
        args = ("--window", "2030-06-03T09:00:00+08:00", "2030-06-03T12:00:00+08:00")
        missing = self.successful(value, *args)
        self.assertEqual(missing["health"]["metrics"], [])
        value["health"] = dict(status="ok", captured_at=NOW, metrics=[dict(
            metric="sleep_minutes", value=200, unit="min", start="2030-06-02T20:00:00+08:00",
            end="2030-06-03T07:00:00+08:00", complete=False)])
        partial = self.successful(value, *args)
        self.assertEqual(missing["suggested_blocks"], partial["suggested_blocks"])
        self.assertEqual(missing["capacity"], partial["capacity"])
        self.assertFalse(partial["health"]["metrics"][0]["usable_for_planning"])

    def test_all_existing_managed_calendar_events_remain_busy(self):
        value = data()
        value["task_options"] = {"project:task": {"estimate_minutes": 60}}
        snapshot = dict(ok=True, reminders=[], snapshot_start="2030-06-03T08:50:00+08:00",
                        snapshot_end="2030-06-03T12:10:00+08:00", captured_at=NOW, events=[dict(
                            id="private-native-id", block_id="private-block", task_id="project:task",
                            managed=True, busy=False, locked=False, start="2030-06-03T09:00:00+08:00",
                            end="2030-06-03T10:00:00+08:00")])
        path = self.root / "calendar.json"
        path.write_text(json.dumps(snapshot))
        result = self.successful(value, "--window", "2030-06-03T09:00:00+08:00", "2030-06-03T12:00:00+08:00",
                                 "--calendar-snapshot", str(path))
        self.assertEqual(result["suggested_blocks"][0]["start"], "2030-06-03T10:10:00+08:00")
        self.assertTrue(result["sources"]["calendar"]["checked"])
        self.assertNotIn("private-native-id", json.dumps(result))
        snapshot["snapshot_end"] = "2030-06-03T12:00:00+08:00"
        path.write_text(json.dumps(snapshot))
        status, failed = self.invoke(value, "--window", "2030-06-03T09:00:00+08:00", "2030-06-03T12:00:00+08:00",
                                     "--calendar-snapshot", str(path))
        self.assertEqual(status, 1)
        self.assertEqual(failed["error"], "invalid_snapshot")

    def test_engine_accepts_explicit_order_without_changing_legacy_priority_order(self):
        tasks = [dict(task_id=key, title=key, completed=False, priority=priority,
                      due=None, due_date=None, estimate_minutes=30, remaining_minutes=None,
                      splittable=False, fingerprint=key)
                 for key, priority in (("low", 9), ("high", 1))]
        snapshot = dict(ok=True, reminders=tasks, events=[])
        windows = [(timestamp("2030-06-03T09:00:00+08:00"), timestamp("2030-06-03T12:00:00+08:00"))]
        legacy = build_plan(snapshot, windows, timestamp(NOW), local_timezone("Asia/Shanghai"))
        self.assertEqual(legacy["operations"][0]["task_id"], "high")
        ordered = build_plan(snapshot, windows, timestamp(NOW), local_timezone("Asia/Shanghai"), task_order=["low", "high"])
        self.assertEqual(ordered["operations"][0]["task_id"], "low")

    def test_calendar_snapshot_requires_valid_nonfuture_capture_time(self):
        snapshot = dict(ok=True, events=[], snapshot_start="2030-06-03T08:50:00+08:00",
                        snapshot_end="2030-06-03T12:10:00+08:00")
        path = self.root / "calendar.json"
        for captured_at in (None, "not-a-date", "2030-06-03T08:00:00", "2030-06-03T08:06:00+08:00"):
            with self.subTest(captured_at=captured_at):
                path.write_text(json.dumps(dict(snapshot, captured_at=captured_at)))
                status, result = self.invoke(data(), "--calendar-snapshot", str(path))
                self.assertEqual(status, 1)
                self.assertEqual(result["error"], "invalid_snapshot")

    def test_stale_calendar_snapshot_is_explicitly_disclosed(self):
        snapshot = dict(ok=True, events=[], snapshot_start="2030-06-03T08:50:00+08:00",
                        snapshot_end="2030-06-03T12:10:00+08:00",
                        captured_at="2030-06-02T07:59:00+08:00")
        path = self.root / "calendar.json"
        path.write_text(json.dumps(snapshot))
        result = self.successful(data(), "--calendar-snapshot", str(path))
        self.assertTrue(result["sources"]["calendar"]["checked"])
        self.assertTrue(result["sources"]["calendar"]["stale"])
        self.assertIn("stale_calendar", {item["code"] for item in result["warnings"]})

    def test_core_timestamp_rejects_invalid_offset_components(self):
        for offset in ("+08:99", "-08:99", "+24:00", "-99:00"):
            with self.subTest(offset=offset):
                with self.assertRaises(time_planner.PlannerError):
                    timestamp(f"2030-06-03T08:00:00{offset}")


if __name__ == "__main__":
    unittest.main()
