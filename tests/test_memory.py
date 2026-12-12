import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skill/scripts"))
from planner_core import PlannerError, timestamp
from planner_memory import recall, validate_memory


NOW = timestamp("2030-06-03T08:00:00Z")  # Monday
EXPIRES = "2030-06-04T00:00:00Z"
EMPTY = dict(matches=[], busy=[], overridden_ids=[])


def entry(identifier, kind="preference", **fields):
    record = dict(id=identifier, kind=kind, text="Rule " + identifier, timezone="UTC",
                  created_at="2030-05-01T00:00:00Z", updated_at="2030-05-02T00:00:00Z")
    if kind == "preference":
        record.update(remember=True, instruction="Remember this test rule")
    else:
        record.update(expires_at=EXPIRES)
    record.update(fields)
    return record


def workspace(*contexts):
    return dict(schema="time-planner.workspace.v1", revision=1, contexts=list(contexts),
                drafts=[], suppressions=[], history=[], external_records=[])


class MemoryValidationTests(unittest.TestCase):
    def test_legacy_entries_and_limits(self):
        validate_memory(entry("old"))
        validate_memory(entry("old", "background"))
        validate_memory(entry("gap", topic="break", gap_minutes=0))
        validate_memory(entry("gap", "background", topic="break", gap_minutes=1440))
        validate_memory(entry("rule", scope=dict(weekdays=[7, 1], scene="review",
                                                  start_time="23:59", end_time="00:00",
                                                  from_date="2030-06-03", through_date="2030-06-03")))

    def test_invalid_memory_fields(self):
        invalid = [dict(topic=value) for value in (None, 1, [], "", "  ", "a\x00b")]
        invalid += [dict(topic="break", gap_minutes=value) for value in
                    (None, -1, 1441, True, False, "10", 1.0)]
        invalid += [dict(gap_minutes=10), dict(topic="other", gap_minutes=10)]
        invalid += [dict(kind="background", busy_start="2030-06-03T08:00:00Z",
                         busy_end="2030-06-03T09:00:00Z", **field)
                    for field in (dict(topic="room"), dict(scope=dict(scene="archive")),
                                  dict(topic="break", gap_minutes=1))]
        for fields in invalid:
            with self.subTest(fields=fields), self.assertRaises(PlannerError):
                validate_memory(entry("invalid", **fields))

    def test_scope_is_strict(self):
        invalid = [None, [], {}, dict(weekdays=[1], typo=True), dict(start_time="10:00"),
                   dict(end_time="00:00"), dict(from_date="2030-02-29"), dict(through_date=None),
                   dict(from_date="20300603"), dict(from_date="2030-06-04", through_date="2030-06-03")]
        invalid += [dict(weekdays=value) for value in
                    (1, "1", [], [True], [1.0], [1, 1], [0], [8], [None], [[]])]
        invalid += [dict(scene=value) for value in (None, 1, " ", "a\x00b")]
        invalid += [dict(start_time=value, end_time="09:00") for value in
                    (None, 8, "8:00", "09:00", "08:60", "24:00", "08:00:00", "08:00 ")]
        for scope in invalid:
            with self.subTest(scope=scope), self.assertRaises(PlannerError):
                validate_memory(entry("invalid", scope=scope))


class RecallTests(unittest.TestCase):
    def test_empty_and_invalid_queries(self):
        self.assertEqual(recall(workspace(), NOW, "UTC"), EMPTY)
        naive = NOW.replace(tzinfo=None)
        for options in (dict(at=naive), dict(now=naive), dict(at="08:00"), dict(now=0),
                        dict(timezone="Missing/Zone"), dict(timezone=None), dict(scene=" ")):
            with self.subTest(options=options), self.assertRaises(PlannerError):
                recall(workspace(), **(dict(at=NOW, timezone="UTC") | options))

    def test_invalid_context_cannot_supply_or_override_a_preference(self):
        missing_update = entry("a", topic="format")
        del missing_update["updated_at"]
        for record in (None, entry("a", remember=False), entry("a", topic="format", text=None),
                       entry("a", topic="format", id=""), missing_update):
            with self.subTest(record=record), self.assertRaises(PlannerError):
                recall(workspace(record), NOW, "UTC", now=NOW)

    def test_legacy_and_topicless_records_survive_with_only_public_fields(self):
        state = workspace(entry("old"), entry("temp", "background"),
                          entry("a", scope=dict(weekdays=[1])), entry("b", scope=dict(weekdays=[1])),
                          entry("other", scope=dict(scene="archive")))
        for key in ("history", "drafts", "external_records", "suppressions"):
            state[key].append(dict(secret=key))
        before = copy.deepcopy(state)
        result = recall(state, NOW, "UTC", now=NOW)
        self.assertEqual(result, dict(matches=[
            dict(id="old", kind="preference", text="Rule old"),
            dict(id="temp", kind="background", text="Rule temp"),
            dict(id="a", kind="preference", text="Rule a", scope=dict(weekdays=[1])),
            dict(id="b", kind="preference", text="Rule b", scope=dict(weekdays=[1])),
        ], busy=[], overridden_ids=[]))
        result["matches"][2]["scope"]["weekdays"].append(5)
        self.assertEqual(state, before)

    def test_overnight_uses_start_day_and_record_timezone(self):
        state = workspace(entry("night", timezone="Europe/Paris", scope=dict(
            scene="review", weekdays=[1], start_time="22:00", end_time="02:00",
            from_date="2030-06-03", through_date="2030-06-03")))
        for when, expected in (("2030-06-03T19:59:59Z", False), ("2030-06-03T20:00:00Z", True),
                               ("2030-06-03T23:59:59Z", True), ("2030-06-04T00:00:00Z", False),
                               ("2030-06-10T21:00:00Z", False)):
            with self.subTest(when=when):
                result = recall(state, timestamp(when), "UTC", scene="review", now=NOW)
                self.assertEqual(bool(result["matches"]), expected)
        at = timestamp("2030-06-03T22:00:00Z")
        for scene in (None, "archive"):
            self.assertEqual(recall(state, at, "UTC", scene, now=NOW), EMPTY)

    def test_inclusive_date_bounds_and_exclusive_time_end(self):
        state = workspace(entry("from", scope=dict(from_date="2030-06-03")),
                          entry("through", scope=dict(through_date="2030-06-03")),
                          entry("time", scope=dict(start_time="08:00", end_time="09:00")))
        for when, expected in (("2030-06-02T23:59:59Z", ["through"]),
                               ("2030-06-03T08:00:00Z", ["from", "through", "time"]),
                               ("2030-06-03T09:00:00Z", ["from", "through"]),
                               ("2030-06-04T00:00:00Z", ["from"])):
            result = recall(state, timestamp(when), "Europe/Paris", now=NOW)
            self.assertEqual([item["id"] for item in result["matches"]], expected)

    def test_repeated_local_hour_matches_both_instants(self):
        state = workspace(entry("repeat", timezone="Europe/Paris", scope=dict(
            start_time="02:00", end_time="03:00", weekdays=[7])))
        for utc in ("2030-10-27T00:30:00Z", "2030-10-27T01:30:00Z"):
            self.assertTrue(recall(state, timestamp(utc), "UTC", now=NOW)["matches"])

    def test_background_must_be_unexpired_at_both_times(self):
        state = workspace(entry("temp", "background"))
        expiry = timestamp(EXPIRES)
        self.assertEqual(recall(state, NOW, "UTC", now=expiry), EMPTY)
        self.assertEqual(recall(state, expiry, "UTC", now=NOW), EMPTY)

    def test_busy_is_independent_and_only_inside_matching_interval(self):
        span = dict(busy_start="2030-06-03T08:00:00Z", busy_end="2030-06-03T09:00:00Z")
        state = workspace(entry("a", "background", **span), entry("b", "background", **span))
        self.assertEqual(recall(state, NOW, "UTC", now=NOW), dict(matches=[], overridden_ids=[], busy=[
            dict(id=i, text="Rule " + i, kind="background", **span) for i in ("a", "b")]))
        for when in ("2030-06-03T07:59:59Z", span["busy_end"]):
            self.assertEqual(recall(state, timestamp(when), "UTC", now=NOW), EMPTY)

    def test_temporary_override_and_fallback_without_disclosing_nonmatches(self):
        state = workspace(entry("temp", "background", topic="break", gap_minutes=0),
                          entry("scoped", topic="break", gap_minutes=15, scope=dict(scene="review")),
                          entry("default", topic="break", gap_minutes=5),
                          entry("unrelated", topic="break", scope=dict(scene="other")))
        self.assertEqual(recall(state, NOW, "UTC", "review", now=NOW), dict(
            matches=[dict(id="temp", kind="background", text="Rule temp", topic="break", gap_minutes=0)],
            overridden_ids=["scoped", "default"], busy=[]))
        after = recall(state, timestamp(EXPIRES), "UTC", "review", now=NOW)
        self.assertEqual(after["matches"][0]["id"], "scoped")
        self.assertEqual(after["overridden_ids"], ["default"])

    def test_specificity_then_update_instant_then_insertion_order(self):
        for narrow, broad in ((dict(scene="review"), dict(weekdays=[1])),
                              (dict(from_date="2030-06-03"), dict(start_time="07:00", end_time="09:00")),
                              (dict(from_date="2030-06-03", through_date="2030-06-03"),
                               dict(from_date="2030-06-01", through_date="2030-06-04")),
                              (dict(start_time="07:00", end_time="09:00"), dict(weekdays=[1])),
                              (dict(start_time="07:00", end_time="09:00"), dict(start_time="22:00", end_time="10:00")),
                              (dict(weekdays=[1]), dict(weekdays=[1, 2]))):
            with self.subTest(narrow=narrow, broad=broad):
                state = workspace(entry("narrow", topic="format", scope=narrow),
                                  entry("broad", topic="format", scope=broad, updated_at="2030-05-03T00:00:00Z"))
                result = recall(state, NOW, "UTC", scene="review", now=NOW)
                self.assertEqual(result["overridden_ids"], ["broad"])
        state = workspace(entry("newer", topic="a", updated_at="2030-05-03T00:00:00Z"),
                          entry("older", topic="a", updated_at="2030-05-03T01:00:00+02:00"),
                          entry("first", topic="b"), entry("last", topic="b"))
        result = recall(state, NOW, "UTC", now=NOW)
        self.assertEqual([item["id"] for item in result["matches"]], ["newer", "last"])
        self.assertEqual(result["overridden_ids"], ["older", "first"])


if __name__ == "__main__":
    unittest.main()
