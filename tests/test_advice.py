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
        self.assertEqual(result["tasks"][0]["assumed_minutes"], 30)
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
        args = ("--window", "2030-06-03T09:00:00+08:00", "2030-06-03T12:00:00+08:00")
        unconfirmed = self.successful(value, *args)
        self.assertEqual(unconfirmed["tasks"][0]["scheduled_minutes"], 30)
        self.assertIsNone(unconfirmed["tasks"][0]["due_date"])
        value["task_options"] = {"project:task": {"deadline_confirmed": True}}
        confirmed = self.successful(value, *args)
        self.assertEqual(confirmed["tasks"][0]["scheduled_minutes"], 0)
        self.assertEqual(confirmed["tasks"][0]["reason"], "deadline_passed")
        self.assertEqual(confirmed["tasks"][0]["due_date"], "2030-06-01")

    def test_confirmed_all_day_cutoff_uses_task_timezone(self):
        value = data([dict(task(), timeZone="America/New_York", dueDate="2030-06-03T00:00:00-0400")])
        value["task_options"] = {"project:task": {"deadline_confirmed": True}}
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

    def test_explicit_estimates_override_provisional_effort_not_progress(self):
        value = data([dict(task(), progress=90)])
        value["task_options"] = {"project:task": {"estimate_minutes": 80, "remaining_minutes": 45, "splittable": False}}
        result = self.successful(value)
        item = result["tasks"][0]
        self.assertEqual(item["remaining_minutes"], 45)
        self.assertEqual(item["estimate_minutes"], 80)
        self.assertIsNone(item["assumed_minutes"])
        self.assertFalse(item["splittable"])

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
