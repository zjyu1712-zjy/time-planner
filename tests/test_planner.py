import io
import json
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from unittest import mock
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "skill/scripts"
CLI = SCRIPTS / "planner"
NOW = "2026-12-02T08:00:00+08:00"


def stamp(time, day=2):
    return f"2026-12-{day:02d}T{time}:00+08:00"


def reminder(task_id, minutes, **fields):
    return dict(
        id=f"reminder-{task_id}", task_id=task_id, title=task_id, notes="",
        due=None, due_date=None, completed=False, priority=0, splittable=True,
        estimate_minutes=minutes, remaining_minutes=None,
        fingerprint=f"task-fingerprint-{task_id}",
    ) | fields


def event(block_id, start, end, task_id=None, **fields):
    return dict(
        id=f"event-{block_id}", block_id=block_id if task_id else None,
        task_id=task_id, title=task_id or block_id, start=start, end=end,
        all_day=False, managed=bool(task_id), busy=True, locked=False,
        fingerprint=f"block-fingerprint-{block_id}",
    ) | fields


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.fixture = self.root / "snapshot.json"

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(CLI), "--state-dir", str(self.state),
             "--bridge-app", str(self.root / "missing.app"), *args],
            capture_output=True, text=True, timeout=10,
        )

    def set_snapshot(self, tasks, events):
        self.fixture.write_text(json.dumps(dict(
            ok=True, reminders=tasks, events=events, calendars=[],
            task_list_id="task-list", plan_calendar_id="plan-calendar",
            captured_at=NOW, snapshot_start=stamp("00:00"), snapshot_end=stamp("23:59", 6),
        )))

    def plan(self, tasks, events, *windows):
        self.set_snapshot(tasks, events)
        if not (self.state / "config.json").is_file():
            settings = self.root / "default-config.json"
            settings.write_text(json.dumps({"timezone": "Asia/Shanghai"}))
            result = self.run_cli("config", "set", str(settings))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        args = [arg for pair in windows for arg in ("--window", *pair)]
        result = self.run_cli("plan", "--snapshot", str(self.fixture),
                              "--now", NOW, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        saved = Path(payload.pop("plan_path"))
        self.assertEqual(json.loads(saved.read_text()), payload)
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        return payload

    def test_splits_work_around_busy_overlap_with_gap_and_reserve(self):
        result = self.plan(
            [reminder("analysis", 110)],
            [event("meeting", stamp("08:30"), stamp("09:20"))],
            (stamp("09:00"), stamp("13:00")),
        )
        blocks = [op for op in result["operations"] if op["op"] == "upsert_block"]
        self.assertEqual(
            [(b["start"], b["end"]) for b in blocks],
            [(stamp("09:30"), stamp("10:30")), (stamp("10:40"), stamp("11:30"))],
        )
        self.assertEqual(result["capacity"]["reserve_minutes"], 53)
        self.assertEqual(result["tasks"][0]["unscheduled_minutes"], 0)

    def test_date_only_deadline_is_the_exclusive_following_midnight(self):
        agenda = self.root / "config.json"
        agenda.write_text(json.dumps({"timezone": "Asia/Shanghai", "windows": []}))
        self.assertEqual(self.run_cli("config", "set", str(agenda)).returncode, 0)
        result = self.plan(
            [reminder("report", 45, due_date="2026-12-02")], [],
            (stamp("23:00"), stamp("02:00", 3)),
        )
        [block] = result["operations"]
        self.assertEqual((block["start"], block["end"]), (stamp("23:00"), stamp("23:45")))
        self.assertEqual(result["tasks"][0]["deadline"], stamp("00:00", 3))
        self.assertEqual(result["tasks"][0]["due_date"], "2026-12-02")
        self.assertNotIn("due", block)
        self.assertNotIn("due_date", block)

    def test_unsplittable_task_is_not_partially_scheduled(self):
        result = self.plan(
            [reminder("filing", 90, splittable=False)],
            [event("call", stamp("10:20"), stamp("10:30"))],
            (stamp("09:00"), stamp("12:00")),
        )
        self.assertEqual(result["operations"], [])
        self.assertEqual(result["tasks"][0]["unscheduled_minutes"], 90)

    def test_deduplicates_overlapping_windows_and_reports_capacity_shortfall(self):
        result = self.plan(
            [reminder("coding", 120)], [],
            (stamp("09:00"), stamp("10:30")),
            (stamp("09:30"), stamp("11:00")),
        )
        self.assertEqual(result["capacity"]["free_minutes"], 120)
        self.assertEqual(result["capacity"]["reserve_minutes"], 30)
        self.assertGreater(result["tasks"][0]["unscheduled_minutes"], 0)

    def test_replan_respects_manual_and_past_blocks_and_leaves_fingerprints(self):
        result = self.plan(
            [reminder("design", 120, remaining_minutes=100)],
            [
                event("past", stamp("07:00"), stamp("07:55"), "design"),
                event("moved", stamp("09:00"), stamp("09:50"), "design", locked=True),
                event("editable", stamp("11:00"), stamp("11:50"), "design"),
            ],
            (stamp("07:00"), stamp("13:00")),
        )
        [op] = result["operations"]
        self.assertEqual(op["op"], "upsert_block")
        self.assertEqual(op["block_id"], "editable")
        self.assertEqual(op["expected_fingerprint"], "block-fingerprint-editable")
        self.assertEqual(op["start"], stamp("10:00"))
        self.assertEqual(result["tasks"][0]["preserved_minutes"], 50)
        self.assertEqual(result["tasks"][0]["scheduled_minutes"], 50)
        self.assertEqual(result["task_fingerprints"], {"design": "task-fingerprint-design"})

    def test_completed_cleanup_skips_past_locked_outside_and_ordinary_blocks(self):
        result = self.plan(
            [reminder("finished", 60, completed=True)],
            [
                event("past", stamp("07:00"), stamp("07:55"), "finished"),
                event("moved", stamp("09:00"), stamp("09:50"), "finished", locked=True),
                event("delete", stamp("11:00"), stamp("11:50"), "finished"),
                event("outside", stamp("15:00"), stamp("15:50"), "finished"),
                event("ordinary", stamp("11:00"), stamp("11:50")),
            ],
            (stamp("07:00"), stamp("13:00")),
        )
        self.assertEqual(result["tasks"], [])
        self.assertEqual(result["task_fingerprints"], {"finished": "task-fingerprint-finished"})
        self.assertEqual(result["operations"], [{
            "op": "delete_block", "block_id": "delete", "id": "event-delete",
            "expected_fingerprint": "block-fingerprint-delete",
        }])

    def test_ordering_uses_deadline_then_priority_and_estimates_provisionally(self):
        result = self.plan(
            [reminder("a-normal", 60), reminder("urgent", 60, priority=1),
             reminder("deadline", None, priority=9, due=stamp("10:00"))],
            [],
            (stamp("09:00"), stamp("11:40")),
        )
        self.assertEqual([t["task_id"] for t in result["tasks"]],
                         ["deadline", "urgent", "a-normal"])
        self.assertEqual(result["tasks"][0]["assumed_minutes"], 30)
        self.assertEqual(result["tasks"][0]["scheduled_minutes"], 30)

    def test_does_not_pass_through_past_starts_or_alarm_collisions(self):
        result = self.plan(
            [reminder("work", 45), reminder("deadline", 0, due=stamp("08:00"))],
            [],
            (stamp("07:30"), stamp("11:00")),
        )
        [block] = result["operations"]
        self.assertGreater(block["start"], NOW)
        self.assertNotEqual(block["start"], stamp("08:05"))

    def test_all_day_and_cross_midnight_events_are_busy(self):
        result = self.plan(
            [reminder("focus", 45)],
            [event("overnight", stamp("21:00"), stamp("01:00", 3)),
             event("offsite", stamp("00:00", 4), stamp("00:00", 5), all_day=True),
             event("free", stamp("01:10", 3), stamp("03:00", 3), busy=False)],
            (stamp("00:30", 3), stamp("03:00", 3)),
            (stamp("09:00", 4), stamp("13:00", 4)),
        )
        [block] = result["operations"]
        self.assertEqual(block["start"], stamp("01:10", 3))

    def test_requires_an_explicit_or_configured_window(self):
        self.set_snapshot([], [])
        result = self.run_cli("plan", "--snapshot", str(self.fixture), "--now", NOW)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(result.stdout, result.stderr)
        self.assertEqual(json.loads(result.stdout)["error"], "invalid_request")

    def test_offline_config_windows_and_calendar_selection_are_saved_with_plan(self):
        agenda = self.root / "config.json"
        agenda.write_text(json.dumps({
            "timezone": "Asia/Shanghai", "windows": [[stamp("09:00"), stamp("12:00")]],
            "calendar_ids": ["selected-calendar"],
        }))
        self.assertEqual(self.run_cli("config", "set", str(agenda)).returncode, 0)
        result = self.plan([reminder("work", 45)], [])
        self.assertEqual(result["calendar_ids"], ["selected-calendar"])
        self.assertEqual(result["operations"][0]["start"], stamp("09:00"))

    def test_zero_duration_calendar_marker_does_not_prevent_planning(self):
        result = self.plan(
            [reminder("reading", 45)],
            [event("marker", stamp("09:00"), stamp("09:00"))],
            (stamp("09:00"), stamp("12:00")),
        )
        self.assertEqual(result["operations"][0]["start"], stamp("09:00"))

    def test_reserve_is_kept_in_each_disjoint_work_window(self):
        result = self.plan(
            [reminder("focus", 110)], [],
            (stamp("09:00"), stamp("11:00")),
            (stamp("13:00"), stamp("17:00")),
        )
        self.assertEqual([op["start"] for op in result["operations"]],
                         [stamp("09:00"), stamp("13:00")])
        self.assertEqual(result["capacity"]["reserve_minutes"], 90)

    def test_duplicate_owned_metadata_is_preserved_as_a_busy_commitment(self):
        result = self.plan(
            [reminder("study", 150)],
            [event("copy", stamp("09:00"), stamp("09:50"), "study"),
             event("copy", stamp("10:00"), stamp("10:50"), "study", id="other-copy")],
            (stamp("09:00"), stamp("14:00")),
        )
        [op] = result["operations"]
        self.assertNotEqual(op["block_id"], "copy")
        self.assertEqual(op["start"], stamp("11:00"))
        self.assertEqual(result["tasks"][0]["preserved_minutes"], 100)

    def test_offline_plan_rejects_a_window_outside_the_archived_snapshot(self):
        self.set_snapshot([], [])
        details = json.loads(self.fixture.read_text())
        details.update(snapshot_start=stamp("09:00"), snapshot_end=stamp("10:00"))
        self.fixture.write_text(json.dumps(details))
        result = self.run_cli(
            "plan", "--snapshot", str(self.fixture), "--now", NOW,
            "--window", stamp("09:00"), stamp("12:00"),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)["error"], "invalid_snapshot")


class BridgeCliTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SCRIPTS))
        self.addCleanup(sys.path.remove, str(SCRIPTS))
        import time_planner
        self.cli = time_planner
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.app = self.root / "TimePlannerBridge.app"
        self.app.mkdir()
        self.now = datetime.now(UTC)
        self.requests = []

    def run_cli(self, *args, answers):
        replies = iter(answers)

        def launch(argv, *, capture_output, timeout):
            self.assertEqual(argv[:5], ["/usr/bin/open", "-n", "-W", str(self.app), "--args"])
            self.assertEqual(argv[5:8:2], ["--request", "--response"])
            request_file, response_file = Path(argv[6]), Path(argv[8])
            self.assertEqual(stat.S_IMODE(request_file.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(request_file.parent.stat().st_mode), 0o700)
            request = json.loads(request_file.read_text())
            self.requests.append(request)
            answer = next(replies)
            if isinstance(answer, BaseException):
                raise answer
            if isinstance(answer, subprocess.CompletedProcess):
                return answer
            response = answer(request) if callable(answer) else answer
            response_file.write_text(json.dumps(response))
            return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

        out = io.StringIO()
        with mock.patch.object(self.cli.subprocess, "run", side_effect=launch), redirect_stdout(out):
            status = self.cli.main(["--state-dir", str(self.state), "--bridge-app", str(self.app), *args])
        self.assertIsNone(next(replies, None), "a bridge command was skipped")
        return status, json.loads(out.getvalue())

    def when(self, minutes):
        return (self.now + timedelta(minutes=minutes)).isoformat()

    def snap(self, tasks, events):
        return dict(
            ok=True, reminders=tasks, events=events, calendars=[],
            task_list_id="task-list", plan_calendar_id="plan-calendar",
            captured_at=self.now.isoformat(),
        )

    def test_add_preserves_date_only_and_does_not_invent_estimate(self):
        status, payload = self.run_cli(
            "add", "Send draft", "--due", "2027-01-01",
            answers=[dict(ok=True, results=[], local_only=True)],
        )
        self.assertEqual(status, 0)
        [operation] = self.requests[0]["operations"]
        self.assertEqual(operation["due_date"], "2027-01-01")
        self.assertNotIn("due", operation)
        self.assertIsNone(operation["estimate_minutes"])
        self.assertIsNone(operation["remaining_minutes"])
        self.assertEqual(payload["task_id"], operation["task_id"])
        self.assertEqual(stat.S_IMODE(Path(payload["receipt_path"]).stat().st_mode), 0o600)

    def test_apply_task_update_keeps_fingerprint_and_failed_partial_receipt(self):
        plan = self.root / "update.json"
        operations = [
            dict(op="upsert_task", task_id="task-1", id="native-1",
                 expected_fingerprint="fp1", remaining_minutes=30),
            dict(op="upsert_task", task_id="task-2", id="native-2",
                 expected_fingerprint="fp2", due=None, due_date="2027-01-01"),
        ]
        plan.write_text(json.dumps(dict(operations=operations)))
        response = dict(
            ok=False, error="write_failed", message="second update failed",
            results=[dict(op="upsert_task", id="native-1", task_id="task-1", status="updated")],
        )
        status, payload = self.run_cli("apply", str(plan), answers=[response])
        self.assertEqual(status, 1)
        self.assertEqual(self.requests, [dict(action="apply", operations=operations, calendar_ids=None)])
        receipt = json.loads(Path(payload["receipt_path"]).read_text())
        self.assertEqual(receipt["operations"], operations)
        self.assertEqual(receipt["response"], response)

    def test_apply_rejects_a_task_patch_without_snapshot_fingerprint(self):
        plan = self.root / "unsafe-update.json"
        plan.write_text(json.dumps(dict(operations=[
            dict(op="upsert_task", task_id="task-1", id="native-1", remaining_minutes=30),
        ])))
        status, payload = self.run_cli("apply", str(plan), answers=[])
        self.assertEqual(status, 1)
        self.assertEqual(payload["error"], "invalid_request")
        self.assertIn("fingerprint", payload["message"].lower())

    def test_reconcile_deletes_only_fresh_completed_tasks_future_editable_blocks(self):
        current = self.snap(
            [reminder("done", 30, completed=True), reminder("active", 30)],
            [
                event("past", self.when(-80), self.when(-30), "done"),
                event("started", self.when(-10), self.when(30), "done"),
                event("moved", self.when(30), self.when(80), "done", locked=True),
                event("future", self.when(80), self.when(130), "done"),
                event("keep", self.when(130), self.when(180), "active"),
                event("ordinary", self.when(80), self.when(130)),
            ],
        )
        status, _ = self.run_cli(
            "reconcile", answers=[current, dict(ok=True, results=[], local_only=True)],
        )
        self.assertEqual(status, 0)
        self.assertEqual([request["action"] for request in self.requests], ["snapshot", "apply"])
        self.assertEqual(self.requests[1]["operations"], [{
            "op": "delete_block", "block_id": "future", "id": "event-future",
            "expected_fingerprint": "block-fingerprint-future",
        }])
        self.assertEqual(self.requests[1]["task_fingerprints"], {"done": "task-fingerprint-done"})

    def test_complete_records_completion_with_snapshot_fingerprint_and_cleans_its_block(self):
        current = self.snap(
            [reminder("target", 30), reminder("other", 30, completed=True)],
            [event("remove", self.when(20), self.when(50), "target"),
             event("leave", self.when(50), self.when(80), "other")],
        )
        status, _ = self.run_cli(
            "complete", "target", answers=[current, dict(ok=True, results=[], local_only=True)],
        )
        self.assertEqual(status, 0)
        self.assertEqual(self.requests[1]["operations"], [
            {"op": "complete_task", "task_id": "target", "id": "reminder-target",
             "expected_fingerprint": "task-fingerprint-target"},
            {"op": "delete_block", "block_id": "remove", "id": "event-remove",
             "expected_fingerprint": "block-fingerprint-remove"},
        ])

    def test_notification_uses_different_alarm_times_and_avoids_busy_events(self):
        current = self.snap([], [event("meeting", self.when(6), self.when(40))])
        status, payload = self.run_cli(
            "test-notification", "--minutes", "5",
            answers=[current, dict(ok=True, results=[], local_only=True)],
        )
        self.assertEqual(status, 0)
        self.assertTrue(payload["local_only"])
        task, block = self.requests[1]["operations"]
        info = payload["test"]
        self.assertIn("测试", task["title"])
        self.assertIn("测试", block["title"])
        self.assertEqual(task["task_id"], block["task_id"])
        self.assertEqual(task["due"], info["reminder_alarm_at"])
        self.assertNotEqual(info["reminder_alarm_at"], info["calendar_alarm_at"])
        start = datetime.fromisoformat(block["start"])
        self.assertGreaterEqual(start, self.now + timedelta(minutes=40))
        self.assertEqual(start - datetime.fromisoformat(info["calendar_alarm_at"]), timedelta(minutes=5))

    def test_authorization_timeout_keeps_private_response_path_with_honest_status(self):
        status, payload = self.run_cli(
            "authorize", answers=[subprocess.TimeoutExpired("open", timeout=180)],
        )
        self.assertEqual(status, 1)
        self.assertEqual(payload["error"], "bridge_timeout")
        response_path = Path(payload["response_path"])
        self.assertTrue((response_path.parent / "request.json").is_file())
        self.assertEqual(stat.S_IMODE(response_path.parent.stat().st_mode), 0o700)

    def test_saved_plan_passes_its_original_task_and_container_guards(self):
        fixture = self.root / "calendar.json"
        captured = self.snap([reminder("draft", 60)], [])
        captured.update(snapshot_start=self.when(-10), snapshot_end=self.when(300),
                        calendar_ids=["other-calendar"])
        fixture.write_text(json.dumps(captured))
        status, planned = self.run_cli(
            "plan", "--window", self.when(30), self.when(240),
            "--snapshot", str(fixture), answers=[],
        )
        self.assertEqual(status, 0, planned)
        status, payload = self.run_cli(
            "apply", planned["plan_path"],
            answers=[dict(ok=False, error="fingerprint_conflict", message="task changed")],
        )
        self.assertEqual(status, 1)
        self.assertEqual(payload["error"], "fingerprint_conflict")
        [request] = self.requests
        self.assertEqual(request["task_fingerprints"], {"draft": "task-fingerprint-draft"})
        self.assertEqual(request["expected_task_list_id"], "task-list")
        self.assertEqual(request["expected_plan_calendar_id"], "plan-calendar")
        self.assertEqual(request["calendar_ids"], ["other-calendar"])

    def test_replaying_started_identical_block_is_left_for_native_preflight(self):
        plan = self.root / "replay.json"
        operation = dict(op="upsert_block", block_id="saved", task_id="same", title="same",
                         start=self.when(-15), end=self.when(45), alarm_minutes=5, locked=False)
        plan.write_text(json.dumps(dict(
            ok=True, plan_version=1, plan_id="previously-applied",
            task_list_id="task-list", plan_calendar_id="plan-calendar",
            task_fingerprints={"same": "task-fingerprint-same"}, operations=[operation],
        )))
        status, payload = self.run_cli(
            "apply", str(plan),
            answers=[dict(ok=True, local_only=True, results=[
                dict(op="upsert_block", id="saved-native", block_id="saved", status="unchanged"),
            ])],
        )
        self.assertEqual(status, 0, payload)
        self.assertEqual(payload["results"][0]["status"], "unchanged")
        self.assertEqual(self.requests[0]["operations"], [operation])

    def test_replay_binds_a_partially_committed_creation_to_its_native_id(self):
        plan = self.root / "saved-plan.json"
        block = dict(op="upsert_block", task_id="task", title="task",
                     start=self.when(45), end=self.when(95), alarm_minutes=5, locked=False)
        operations = [
            dict(block, block_id="committed"),
            dict(block, block_id="pending", start=self.when(105), end=self.when(155)),
        ]
        plan.write_text(json.dumps(dict(
            ok=True, plan_version=1, plan_id="saved",
            task_list_id="task-list", plan_calendar_id="plan-calendar",
            task_fingerprints={"task": "task-fingerprint-task"}, operations=operations,
        )))
        [created, pending] = operations
        created_result = dict(op="upsert_block", block_id="committed", id="native-created", status="created")
        first = dict(ok=False, error="write_failed", message="pending block failed", results=[created_result])
        status, _ = self.run_cli("apply", str(plan), answers=[first])
        self.assertEqual(status, 1)

        def replay_after_phone_deletion(request):
            if request["operations"][0].get("id") == "native-created":
                return dict(ok=False, error="fingerprint_conflict", message="previously saved block missing")
            return dict(ok=True, results=[created_result], local_only=True)

        status, payload = self.run_cli("apply", str(plan), answers=[replay_after_phone_deletion])
        self.assertEqual(status, 1)
        self.assertEqual(payload["error"], "fingerprint_conflict")
        self.assertEqual(self.requests[-1]["operations"], [dict(created, id="native-created"), pending])

        status, _ = self.run_cli("apply", str(plan), answers=[dict(
            ok=True, local_only=True, results=[dict(created_result, status="unchanged")],
        )])
        self.assertEqual(status, 0)
        self.assertEqual(self.requests[-1]["operations"], [dict(created, id="native-created"), pending])

    def test_offline_snapshot_must_include_gap_before_and_after_window(self):
        fixture = self.root / "calendar.json"
        captured = self.snap([reminder("draft", 60)], [])
        for start, end in ((30, 250), (20, 240)):
            with self.subTest(start=start, end=end):
                captured.update(snapshot_start=self.when(start), snapshot_end=self.when(end))
                fixture.write_text(json.dumps(captured))
                status, payload = self.run_cli(
                    "plan", "--window", self.when(30), self.when(240),
                    "--snapshot", str(fixture), answers=[],
                )
                self.assertEqual(status, 1, payload)
                self.assertEqual(payload["error"], "invalid_snapshot")

    def time_out_plan_write(self):
        plan = self.root / "timed-out-plan.json"
        operation = dict(op="upsert_block", block_id="created-after-timeout", task_id="task",
                         title="task", start=self.when(45), end=self.when(95),
                         alarm_minutes=5, locked=False)
        plan.write_text(json.dumps(dict(
            ok=True, plan_version=1, plan_id="timed-out",
            task_list_id="task-list", plan_calendar_id="plan-calendar",
            task_fingerprints={"task": "task-fingerprint"}, operations=[operation],
        )))
        status, payload = self.run_cli(
            "apply", str(plan), answers=[subprocess.TimeoutExpired("open", timeout=90)],
        )
        self.assertEqual(status, 1)
        self.assertEqual(payload["error"], "bridge_timeout")
        return plan, payload

    def late_create(self, timeout):
        response = Path(timeout["response_path"])
        response.write_text(json.dumps(dict(ok=True, local_only=True, results=[
            dict(op="upsert_block", block_id="created-after-timeout",
                 id="late-native-id", status="created"),
        ])))
        response.chmod(0o600)
        return response

    def test_replay_adopts_a_late_creation_receipt_before_sending_operations(self):
        plan, timeout = self.time_out_plan_write()
        response = self.late_create(timeout)
        response.chmod(0o644)  # Legacy native app relied on its private transaction directory.

        def phone_deleted_created_block(request):
            if request["operations"][0].get("id") == "late-native-id":
                return dict(ok=False, error="fingerprint_conflict", message="previously saved block missing")
            return dict(ok=True, results=[], local_only=True)

        status, payload = self.run_cli("apply", str(plan), answers=[phone_deleted_created_block])
        self.assertEqual(status, 1, payload)
        self.assertEqual(payload["error"], "fingerprint_conflict")
        resolved = json.loads(Path(timeout["receipt_path"]).read_text())
        self.assertEqual(resolved["response"]["results"][0]["id"], "late-native-id")
        self.assertEqual(stat.S_IMODE(response.stat().st_mode), 0o600)

    def test_pending_write_blocks_other_commands_that_would_write(self):
        plan, timeout = self.time_out_plan_write()
        for args in (("apply", str(plan)), ("add", "An independent task"), ("setup",)):
            with self.subTest(command=args[0]):
                status, payload = self.run_cli(*args, answers=[])
                self.assertEqual(status, 1, payload)
                self.assertEqual(payload["error"], "previous_write_unknown")
                self.assertEqual(payload["receipt_path"], timeout["receipt_path"])
                self.assertEqual(payload["response_path"], timeout["response_path"])

    def test_late_response_is_ignored_when_retained_request_guards_differ(self):
        plan, timeout = self.time_out_plan_write()
        saved = self.late_create(timeout)
        request = saved.with_name("request.json")
        changed = json.loads(request.read_text())
        changed["expected_plan_calendar_id"] = "other-calendar"
        request.write_text(json.dumps(changed))
        status, payload = self.run_cli("apply", str(plan), answers=[])
        self.assertEqual(status, 1, payload)
        self.assertEqual(payload["error"], "previous_write_unknown")
        original = json.loads(Path(timeout["receipt_path"]).read_text())
        self.assertEqual(original["response"]["error"], "bridge_timeout")

    def test_pre_written_receipt_without_final_response_blocks_new_mutation(self):
        _, timeout = self.time_out_plan_write()
        receipt = Path(timeout["receipt_path"])
        interrupted = json.loads(receipt.read_text())
        del interrupted["response"]
        receipt.write_text(json.dumps(interrupted))
        status, payload = self.run_cli("add", "Next task", answers=[])
        self.assertEqual(status, 1, payload)
        self.assertEqual(payload["error"], "previous_write_unknown")
        self.assertEqual(payload["receipt_path"], str(receipt))

    def test_nonzero_launch_exit_without_response_retains_the_unconfirmed_write(self):
        status, result = self.run_cli(
            "add", "May already be saved",
            answers=[subprocess.CompletedProcess("open", 1, stdout=b"", stderr=b"open did not finish")],
        )
        self.assertEqual(status, 1, result)
        self.assertEqual(result["error"], "bridge_no_response")
        request = Path(result["response_path"]).with_name("request.json")
        self.assertEqual(json.loads(request.read_text())["operations"][0]["title"], "May already be saved")
        status, blocked = self.run_cli("add", "Wait for outcome", answers=[])
        self.assertEqual(status, 1, blocked)
        self.assertEqual(blocked["error"], "previous_write_unknown")

    def late_result(self, timeout, results):
        response = Path(timeout["response_path"])
        response.write_text(json.dumps(dict(ok=True, local_only=True, results=results)))
        response.chmod(0o600)

    def test_matching_add_retry_returns_the_late_original_creation(self):
        args = ("add", "One interview", "--estimate", "60")
        status, timeout = self.run_cli(
            *args, answers=[subprocess.TimeoutExpired("open", timeout=90)],
        )
        self.assertEqual(status, 1)
        prior_task = self.requests[0]["operations"][0]["task_id"]
        self.late_result(timeout, [dict(op="upsert_task", id="native-task",
                                       task_id=prior_task, status="created")])
        status, payload = self.run_cli(*args, answers=[])
        self.assertEqual(status, 0, payload)
        self.assertEqual(payload["task_id"], prior_task)
        self.assertEqual(payload["results"][0]["id"], "native-task")
        self.assertEqual(payload["receipt_path"], timeout["receipt_path"])
        self.assertTrue(payload["recovered"])
        self.assertEqual(len(self.requests), 1)

    def test_matching_notification_retry_returns_original_titles_times_and_results(self):
        args = ("test-notification", "--mode", "both", "--minutes", "7")
        status, timeout = self.run_cli(
            *args, answers=[self.snap([], []), subprocess.TimeoutExpired("open", timeout=90)],
        )
        self.assertEqual(status, 1)
        task, block = self.requests[1]["operations"]
        self.late_result(timeout, [
            dict(op="upsert_task", id="notified-task", task_id=task["task_id"], status="created"),
            dict(op="upsert_block", id="notified-event", block_id=block["block_id"], status="created"),
        ])
        status, payload = self.run_cli(*args, answers=[])
        self.assertEqual(status, 0, payload)
        self.assertEqual(payload["test"], timeout["test"])
        self.assertEqual([item["id"] for item in payload["results"]], ["notified-task", "notified-event"])
        self.assertTrue(payload["recovered"])
        self.assertEqual(len(self.requests), 2)

    def test_different_creation_arguments_do_not_claim_the_recovered_command_succeeded(self):
        status, timeout = self.run_cli(
            "add", "Prior task", answers=[subprocess.TimeoutExpired("open", timeout=90)],
        )
        self.assertEqual(status, 1)
        prior_task = self.requests[0]["operations"][0]["task_id"]
        self.late_result(timeout, [dict(op="upsert_task", id="native-prior",
                                       task_id=prior_task, status="created")])
        status, payload = self.run_cli("add", "Different task", answers=[])
        self.assertEqual(status, 1, payload)
        self.assertEqual(payload["error"], "previous_write_recovered")
        self.assertEqual(payload["previous_writes"][0]["command"], "add")
        self.assertEqual(payload["previous_writes"][0]["task_id"], prior_task)
        self.assertEqual(payload["previous_writes"][0]["response"]["results"][0]["id"], "native-prior")
        self.assertEqual(len(self.requests), 1)
