import copy
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "skill/scripts"
sys.path.insert(0, str(SCRIPTS))

from planner_core import PlannerError, local_timezone, timestamp
from planner_sequence import prepare_sequence, schedule_sequence


ZONE = local_timezone("Asia/Shanghai")
NOW = timestamp("2030-06-03T08:00:00+08:00")


def at(clock):
    return timestamp(f"2030-06-03T{clock}:00+08:00")


def task(key, minutes=None, budget=None, cutoff=None):
    return dict(task_key=f"project:{key}", title=f"源任务 {key}",
                remaining_minutes=minutes, budget_minutes=budget,
                _cutoff=at(cutoff) if cutoff else None)


def segment(key, minutes, **extra):
    return dict(task_key=f"project:{key}", minutes=minutes, **extra)


class SequenceTests(unittest.TestCase):
    def schedule(self, rows, tasks=None, windows=None, events=None, now=NOW, **options):
        tasks = tasks if tasks is not None else [task("A"), task("B")]
        windows = windows if windows is not None else [(at("09:00"), at("12:00"))]
        return schedule_sequence(prepare_sequence(rows, tasks), tasks, windows,
                                 now, ZONE, events or [], **options)

    def test_alternating_units_preserve_source_identity_title_and_labels(self):
        tasks = [task("A", 50), task("B", 20)]
        rows = [segment("A", 30, label="写作业"), segment("B", 20, label="第 3 章"),
                segment("A", 20, label="阅读并整理错题")]
        result = self.schedule(rows, tasks)
        blocks = result["suggested_blocks"]
        self.assertEqual([b["task_key"] for b in blocks], ["project:A", "project:B", "project:A"])
        self.assertEqual([b["title"] for b in blocks], ["源任务 A", "源任务 B", "源任务 A"])
        self.assertEqual([b["label"] for b in blocks], ["写作业", "第 3 章", "阅读并整理错题"])
        self.assertEqual([b["segment_number"] for b in blocks], [1, 2, 3])
        self.assertEqual([b["start"] for b in blocks], ["2030-06-03T09:00:00+08:00",
                         "2030-06-03T09:35:00+08:00", "2030-06-03T10:00:00+08:00"])
        self.assertEqual(result["scheduled_by_task"], {"project:A": 50, "project:B": 20})
        self.assertEqual([s["scheduled_minutes"] for s in result["work_sequence"]], [30, 20, 20])

    def test_unknown_effort_is_only_an_investment_budget_and_inputs_stay_unchanged(self):
        tasks = [task("A")]
        rows = [segment("A", 30, label="试做"), segment("A", 15)]
        original_tasks, original_rows = copy.deepcopy(tasks), copy.deepcopy(rows)
        result = self.schedule(rows, tasks)
        self.assertEqual([s["reason"] for s in result["work_sequence"]], ["timebox_only", "timebox_only"])
        self.assertEqual(result["scheduled_by_task"], {"project:A": 45})
        self.assertEqual(tasks, original_tasks)
        self.assertEqual(rows, original_rows)
        self.assertIsNone(tasks[0]["remaining_minutes"])
        self.assertNotIn("completed", result["work_sequence"][0])

    def test_segment_totals_cannot_exceed_remaining_or_budget(self):
        for minutes, budget, limit in ((40, None, 40), (None, 35, 35), (50, 30, 30), (25, 60, 25)):
            with self.subTest(minutes=minutes, budget=budget):
                tasks = [task("A", minutes, budget)]
                self.assertEqual(len(prepare_sequence([segment("A", 10), segment("A", limit - 10)], tasks)), 2)
                with self.assertRaises(PlannerError) as caught:
                    prepare_sequence([segment("A", 10), segment("A", limit - 9)], tasks)
                self.assertEqual(caught.exception.response["error"], "invalid_advice_input")
        with self.assertRaises(PlannerError):
            prepare_sequence([segment("A", 1)], [task("A", 0)])

    def test_invalid_rows_and_values_are_rejected(self):
        invalid = [None, {}, "project:A", [None], [[]], [{}],
                   [segment("missing", 10)], [dict(task_key=True, minutes=10)],
                   [dict(task_key=[], minutes=10)], [dict(task_key="", minutes=10)],
                   [dict(task_key="project:A")], [segment("A", 10, title="another source")],
                   [segment("A", 10, completed=True)]]
        invalid.extend([segment("A", value)] for value in (None, True, False, 0, -1, 1.5, "30"))
        invalid.extend([segment("A", 10, label=value)] for value in (None, "", "  ", "a\x00b", 1, []))
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(PlannerError) as caught:
                prepare_sequence(value, [task("A")])
            self.assertEqual(caught.exception.response["error"], "invalid_advice_input")

    def test_empty_sequence_does_not_implicitly_schedule_other_tasks(self):
        result = self.schedule([], [task("A", 60)])
        self.assertEqual(result["suggested_blocks"], [])
        self.assertEqual(result["work_sequence"], [])
        self.assertEqual(result["scheduled_by_task"], {"project:A": 0})
        self.assertEqual(result["capacity"]["consumed_minutes"], 0)

    def test_busy_event_buffers_are_kept_and_free_events_do_not_block(self):
        events = [dict(start="2030-06-03T09:30:00+08:00", end="2030-06-03T10:00:00+08:00",
                       busy=True, managed=False),
                  dict(start="2030-06-03T10:10:00+08:00", end="2030-06-03T11:00:00+08:00",
                       busy=False, managed=False)]
        result = self.schedule([segment("A", 20), segment("B", 20)], events=events,
                               windows=[(at("09:00"), at("11:00"))])
        self.assertEqual([b["start"] for b in result["suggested_blocks"]],
                         ["2030-06-03T09:00:00+08:00", "2030-06-03T10:10:00+08:00"])
        self.assertEqual(result["capacity"]["free_minutes"], 70)
        self.assertEqual(result["capacity"]["consumed_minutes"], 40)

    def test_windows_are_merged_deduplicated_and_clipped_to_now(self):
        windows = [(at("08:00"), at("09:30")), (at("09:00"), at("10:00")),
                   (at("09:00"), at("10:00")), (at("07:00"), at("08:00"))]
        result = self.schedule([segment("A", 60)], windows=windows, now=at("08:45"))
        self.assertEqual(result["suggested_blocks"][0]["start"], "2030-06-03T08:45:00+08:00")
        self.assertEqual(result["capacity"]["free_minutes"], 75)
        self.assertEqual(result["capacity"]["reserve_minutes"], 0)
        self.assertEqual(result["capacity"]["consumed_minutes"], 60)

    def test_first_segment_skips_small_hole_without_backfilling_later_segments(self):
        result = self.schedule([segment("A", 30), segment("B", 10)],
                               windows=[(at("09:00"), at("09:20")), (at("10:00"), at("11:00"))])
        self.assertEqual([b["start"] for b in result["suggested_blocks"]],
                         ["2030-06-03T10:00:00+08:00", "2030-06-03T10:35:00+08:00"])
        self.assertEqual(result["capacity"]["free_minutes"], 80)
        self.assertEqual(result["capacity"]["consumed_minutes"], 45)

    def test_segment_is_never_split_and_failure_blocks_later_units(self):
        result = self.schedule([segment("A", 45, label="练习"), segment("B", 10, label="订正")],
                               windows=[(at("09:00"), at("09:30")), (at("10:00"), at("10:30"))])
        self.assertEqual(result["suggested_blocks"], [])
        self.assertEqual([s["scheduled_minutes"] for s in result["work_sequence"]], [0, 0])
        self.assertEqual([s["reason"] for s in result["work_sequence"]],
                         ["insufficient_capacity", "previous_segment_unscheduled"])
        self.assertEqual(result["capacity"]["consumed_minutes"], 0)

    def test_failure_after_scheduled_segment_does_not_charge_a_final_gap(self):
        result = self.schedule([segment("A", 20), segment("B", 45), segment("A", 5)],
                               windows=[(at("09:00"), at("09:30"))])
        self.assertEqual(len(result["suggested_blocks"]), 1)
        self.assertEqual([s["reason"] for s in result["work_sequence"]],
                         ["timebox_only", "insufficient_capacity", "previous_segment_unscheduled"])
        self.assertEqual(result["capacity"]["consumed_minutes"], 20)

    def test_confirmed_deadline_accepts_exact_end_and_rejects_crossing_it(self):
        tasks = [task("A", 30, cutoff="09:30"), task("B", 10)]
        fit = self.schedule([segment("A", 30)], tasks)
        self.assertEqual(fit["suggested_blocks"][0]["end"], "2030-06-03T09:30:00+08:00")
        blocked = self.schedule([segment("B", 10), segment("A", 30), segment("B", 1)],
                                [task("A", 30, cutoff="09:30"), task("B", 11)])
        self.assertEqual(len(blocked["suggested_blocks"]), 1)
        self.assertEqual(blocked["work_sequence"][1]["reason"], "insufficient_capacity")
        self.assertEqual(blocked["work_sequence"][2]["reason"], "previous_segment_unscheduled")

    def test_passed_deadline_blocks_sequence_even_with_later_free_time(self):
        result = self.schedule([segment("A", 10), segment("B", 10)],
                               [task("A", cutoff="07:59"), task("B")])
        self.assertEqual(result["suggested_blocks"], [])
        self.assertEqual([s["reason"] for s in result["work_sequence"]],
                         ["deadline_passed", "previous_segment_unscheduled"])

    def test_capacity_contains_only_work_and_actual_available_intersegment_gap(self):
        result = self.schedule([segment("A", 20), segment("B", 20)],
                               windows=[(at("09:00"), at("09:45"))])
        self.assertEqual(result["capacity"], dict(free_minutes=45, reserve_minutes=0,
                         consumed_minutes=45, work_minutes=40, gap_minutes=5))
        self.assertEqual(result["suggested_blocks"][-1]["end"], "2030-06-03T09:45:00+08:00")
        separated = self.schedule([segment("A", 20), segment("B", 20)],
                                  windows=[(at("09:00"), at("09:20")), (at("10:00"), at("10:20"))])
        self.assertEqual(separated["capacity"]["consumed_minutes"], 40)
        self.assertEqual(separated["capacity"]["gap_minutes"], 0)

    def test_zero_gap_allows_explicit_adjacent_units(self):
        result = self.schedule([segment("A", 20), segment("B", 20)], gap_minutes=0,
                               windows=[(at("09:00"), at("09:40"))])
        self.assertEqual(len(result["suggested_blocks"]), 2)
        self.assertEqual(result["suggested_blocks"][1]["start"], "2030-06-03T09:20:00+08:00")
        self.assertEqual(result["capacity"]["consumed_minutes"], 40)
        self.assertEqual(result["capacity"]["gap_minutes"], 0)

    def test_invalid_gaps_are_rejected_even_with_empty_sequence(self):
        for gap in (None, True, False, -1, 0.5, "5"):
            with self.subTest(gap=gap), self.assertRaises(PlannerError) as caught:
                self.schedule([], gap_minutes=gap)
            self.assertEqual(caught.exception.response["error"], "invalid_advice_input")

    def test_large_positive_minutes_and_gap_do_not_overflow(self):
        oversized = self.schedule([segment("A", 10 ** 30)])
        self.assertEqual(oversized["work_sequence"][0]["reason"], "insufficient_capacity")
        separated = self.schedule([segment("A", 10), segment("B", 10)], gap_minutes=10 ** 30)
        self.assertEqual(len(separated["suggested_blocks"]), 1)
        self.assertEqual(separated["work_sequence"][1]["reason"], "insufficient_capacity")
        self.assertEqual(separated["capacity"]["consumed_minutes"], 10)

    def test_overlapping_busy_events_count_once_and_managed_events_stay_busy(self):
        events = [dict(start="2030-06-03T09:30:00+08:00", end="2030-06-03T09:40:00+08:00",
                       busy=True, managed=False),
                  dict(start="2030-06-03T09:35:00+08:00", end="2030-06-03T09:50:00+08:00",
                       busy=False, managed=True)]
        result = self.schedule([segment("A", 30)], events=events,
                               windows=[(at("09:00"), at("11:00"))])
        self.assertEqual(result["suggested_blocks"][0]["start"], "2030-06-03T10:00:00+08:00")
        self.assertEqual(result["capacity"]["free_minutes"], 80)

    def test_no_windows_keeps_all_units_as_needing_availability(self):
        result = self.schedule([segment("A", 20), segment("B", 10)], windows=[])
        self.assertIsNone(result["capacity"])
        self.assertEqual(result["suggested_blocks"], [])
        self.assertEqual([s["reason"] for s in result["work_sequence"]],
                         ["needs_availability", "needs_availability"])

    def test_past_windows_are_zero_capacity_rather_than_missing_availability(self):
        result = self.schedule([segment("A", 20)], windows=[(at("06:00"), at("07:00"))])
        self.assertEqual(result["capacity"]["free_minutes"], 0)
        self.assertEqual(result["work_sequence"][0]["reason"], "insufficient_capacity")

    def test_partial_minutes_round_forward_and_never_extend_beyond_the_window(self):
        result = self.schedule([segment("A", 20)], windows=[(
            timestamp("2030-06-03T09:00:01+08:00"), timestamp("2030-06-03T09:21:59+08:00"))])
        self.assertEqual(result["suggested_blocks"][0]["start"], "2030-06-03T09:01:00+08:00")
        self.assertEqual(result["suggested_blocks"][0]["end"], "2030-06-03T09:21:00+08:00")
        self.assertEqual(result["capacity"]["free_minutes"], 20)


if __name__ == "__main__":
    unittest.main()
