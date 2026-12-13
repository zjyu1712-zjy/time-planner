import copy
import sys
import unittest
from datetime import datetime
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "skill/scripts"
sys.path.insert(0, str(SCRIPTS))

from planner_core import PlannerError
from planner_patterns import suggest_patterns


NOW = datetime.fromisoformat("2030-06-24T20:00:00+08:00")
ZONE = "Asia/Shanghai"
IGNORED_SOURCES = ("planned", "accepted", "checked", "chat_timestamp", "calendar",
                   "inferred", "focus_timestamp")


def row(day, **fields):
    return {"at": f"2030-06-{day:02}T10:00:00+08:00",
            "activity": "检测灯光", "source": "actual", **fields}


class PatternTests(unittest.TestCase):
    def test_weekday_needs_two_distinct_dates_and_explicit_confirmation(self):
        self.assertEqual(suggest_patterns([row(3), row(3), row(4)], ZONE, NOW), [])
        self.assertEqual(suggest_patterns([row(3), row(10)], ZONE, NOW), [
            dict(activity="检测灯光", scope={"weekdays": [1]}, days=2,
                 source_counts={"actual": 2, "correction": 0}, needs_confirmation=True)
        ])

    def test_repeated_context_cannot_establish_a_pattern_even_with_one_actual(self):
        for source in IGNORED_SOURCES:
            with self.subTest(source=source):
                context = [row(day, source=source) for day in (10, 10, 17)]
                self.assertEqual(suggest_patterns(context, ZONE, NOW), [])
                self.assertEqual(suggest_patterns([row(3), *context], ZONE, NOW), [])

    def test_context_cannot_inflate_counts_or_change_a_corrected_slot(self):
        rows = [row(3), row(3, activity="检测音响", source="correction"),
                row(10, activity="检测音响")]
        for source in IGNORED_SOURCES:
            rows.extend([row(3, source=source, at="2030-06-03T02:00:00Z"),
                         row(10, source=source, scene="展厅甲"),
                         row(17, source=source, activity="检测音响")])
        for observations in (rows, rows[::-1]):
            self.assertEqual(suggest_patterns(observations, ZONE, NOW), [
                dict(activity="检测音响", scope={"weekdays": [1]}, days=2,
                     source_counts={"actual": 1, "correction": 1}, needs_confirmation=True)
            ])

    def test_corrections_win_once_per_local_day_regardless_of_input_order(self):
        rows = [row(3, at="2030-06-02T16:30:00Z", source="correction"),
                row(3), row(3), row(10), row(17, at="2030-06-16T17:00:00Z")]
        original = copy.deepcopy(rows)
        for observations in (rows, rows[::-1]):
            self.assertEqual(suggest_patterns(observations, ZONE, NOW), [
                dict(activity="检测灯光", scope={"weekdays": [1]}, days=3,
                     source_counts={"actual": 2, "correction": 1}, needs_confirmation=True)
            ])
        self.assertEqual(rows, original)
        self.assertEqual(suggest_patterns([], ZONE, NOW), [])

    def test_window_uses_instants_and_includes_both_endpoints(self):
        rows = [row(3, at="2030-05-27T12:00:00Z"), row(24, at="2030-06-24T12:00:00Z")]
        self.assertEqual(len(suggest_patterns(rows, ZONE, NOW)), 1)
        older = row(3, at="2030-05-27T11:59:59Z")
        future = row(24, at="2030-06-24T12:00:00.001Z")
        self.assertEqual(suggest_patterns([older, rows[1]], ZONE, NOW), [])
        self.assertEqual(suggest_patterns([rows[0], future], ZONE, NOW), [])

    def test_never_generalizes_between_scenes_or_to_days_without_a_scene(self):
        rows = [row(3, scene="展厅甲"), row(10, scene="展厅乙"), row(17)]
        self.assertEqual(suggest_patterns(rows, ZONE, NOW), [])
        rows.append(row(4, scene="展厅甲", source="correction"))
        self.assertEqual(suggest_patterns(rows, ZONE, NOW), [
            dict(activity="检测灯光", scope={"scene": "展厅甲"}, days=2,
                 source_counts={"actual": 1, "correction": 1}, needs_confirmation=True)
        ])

    def test_an_untagged_copy_of_the_same_observation_cannot_create_a_second_scope(self):
        rows = [row(3, scene="展厅甲"), row(10, scene="展厅甲"),
                row(3, at="2030-06-03T02:00:00Z"), row(10)]
        for observations in (rows, rows[::-1]):
            self.assertEqual(suggest_patterns(observations, ZONE, NOW), [
                dict(activity="检测灯光", scope={"scene": "展厅甲", "weekdays": [1]}, days=2,
                     source_counts={"actual": 2, "correction": 0}, needs_confirmation=True)
            ])

    def test_count_only_evidence_in_the_scene_and_weekday_intersection(self):
        rows = [row(day, scene="展厅甲") for day in (3, 4, 10)]
        self.assertEqual(suggest_patterns(rows, ZONE, NOW), [
            dict(activity="检测灯光", scope={"scene": "展厅甲", "weekdays": [1]}, days=2,
                 source_counts={"actual": 2, "correction": 0}, needs_confirmation=True)
        ])
        rows.append(row(11, scene="展厅甲", source="correction"))
        self.assertEqual(suggest_patterns(rows[::-1], ZONE, NOW), [
            dict(activity="检测灯光", scope={"scene": "展厅甲", "weekdays": [1, 2]}, days=4,
                 source_counts={"actual": 3, "correction": 1}, needs_confirmation=True)
        ])

    def test_weekdays_without_scene_each_need_independent_support(self):
        rows = [row(day) for day in (3, 10, 4, 11, 5)]
        self.assertEqual(suggest_patterns(rows, ZONE, NOW), [
            dict(activity="检测灯光", scope={"weekdays": [1]}, days=2,
                 source_counts={"actual": 2, "correction": 0}, needs_confirmation=True),
            dict(activity="检测灯光", scope={"weekdays": [2]}, days=2,
                 source_counts={"actual": 2, "correction": 0}, needs_confirmation=True)
        ])

    def test_equal_strength_conflicts_at_same_instant_contribute_no_evidence(self):
        for source in ("actual", "correction"):
            rows = [row(3, source=source), row(3, source=source),
                    row(3, at="2030-06-03T02:00:00Z", source=source, activity="检测音响"),
                    row(10), row(17, activity="检测音响")]
            for observations in (rows, rows[::-1]):
                with self.subTest(source=source):
                    self.assertEqual(suggest_patterns(observations, ZONE, NOW), [])

    def test_a_single_correction_resolves_a_slot_but_does_not_cancel_other_times(self):
        rows = [row(3), row(3, activity="检测音响", source="correction"),
                row(10, activity="检测音响"), row(17)]
        self.assertEqual(suggest_patterns(rows[::-1], ZONE, NOW), [
            dict(activity="检测音响", scope={"weekdays": [1]}, days=2,
                 source_counts={"actual": 1, "correction": 1}, needs_confirmation=True)
        ])
        rows.append(row(3, at="2030-06-03T11:00:00+08:00"))
        self.assertEqual({s["activity"] for s in suggest_patterns(rows, ZONE, NOW)},
                         {"检测灯光", "检测音响"})

    def test_corrected_scene_replaces_prior_evidence_even_if_activity_changes(self):
        rows = [row(3, scene="hall"), row(10, scene="hall"),
                row(10, scene="shop", activity="pack", source="correction"),
                row(17, scene="shop", activity="pack")]
        for observations in (rows, rows[::-1]):
            suggestions = suggest_patterns(observations, ZONE, NOW)
            self.assertEqual([(p["scope"]["scene"], p["days"]) for p in suggestions], [("shop", 2)])
        self.assertEqual(suggest_patterns(rows + [row(10, scene="hall", source="correction")],
                                          ZONE, NOW), [])

    def test_reject_malformed_observations_even_for_ignored_sources(self):
        bad_rows = [None, {}, [], row(3, at="2030-06-03T10:00:00"),
                    row(3, at="2030-06-03T10:00:00+08:60"), row(3, at=None),
                    row(3, at="0001-01-01T00:00:00+08:00"),
                    row(3, source="planned", note="unexpected"),
                    row(3, activity="a" * 81), row(3, activity="line\nbreak"),
                    row(3, source="other"), row(3, source=["actual"])]
        bad_rows.extend(row(3, source=source, at="invalid") for source in IGNORED_SOURCES)
        for field in ("activity", "scene"):
            for value in (None, 123, "", "  ", "a\x00b"):
                bad_rows.append(row(3, **{field: value}))
        for value in [None, {}, "observations", *([bad] for bad in bad_rows)]:
            with self.subTest(value=value):
                with self.assertRaises(PlannerError) as caught:
                    suggest_patterns(value, ZONE, NOW)
                self.assertEqual(caught.exception.response["error"], "invalid_pattern_input")

    def test_require_explicit_valid_timezone_and_aware_reference_time(self):
        for zone, now in ((None, NOW), ("", NOW), ("No/Such_Zone", NOW), ([], NOW),
                          (ZONE, NOW.replace(tzinfo=None)), (ZONE, "2030-06-24"), (ZONE, None)):
            with self.subTest(zone=zone, now=now):
                with self.assertRaises(PlannerError) as caught:
                    suggest_patterns([], zone, now)
                self.assertEqual(caught.exception.response["error"], "invalid_pattern_input")

    def test_match_trimmed_labels_without_combining_different_activities(self):
        rows = [row(3, activity="检测灯光 ", scene=" 展厅甲"), row(4, scene="展厅甲"),
                row(5, scene="展厅甲", activity="检测音响")]
        self.assertEqual(suggest_patterns(rows, ZONE, NOW), [
            dict(activity="检测灯光", scope={"scene": "展厅甲"}, days=2,
                 source_counts={"actual": 2, "correction": 0}, needs_confirmation=True)
        ])


if __name__ == "__main__":
    unittest.main()
