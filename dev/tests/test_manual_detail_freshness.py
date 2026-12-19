"""Issue #32: null interval details, structure-path detail retries and named stale resources.

Offline and synthetic. Reuses the actual-send SourceCase fixture: every request is
accounted by the real budget and answered by the fake transport.
"""
import contextlib
import io
import json
import unittest
from datetime import timedelta

import test_source_schedule as fixtures

MANUAL = {"id": "m1", "source": "MANUAL", "icu_intervals": None}
WORK = {"type": "WORK", "start_time": 0, "end_time": 60, "average_watts": 200}


class ManualDetailFreshness(unittest.TestCase):
    setUp = fixtures.SourceCase.setUp
    new_sync = fixtures.SourceCase.new_sync
    next_run = fixtures.SourceCase.next_run
    produce = fixtures.SourceCase.produce

    def activity(self, aid, kind, paired=None):
        day = self.Date.now() - timedelta(days=1)
        self.rows.append({"id": aid, "type": kind, "name": "Synthetic " + kind,
            "start_date_local": day.strftime("%Y-%m-%dT07:00:00"),
            "start_date": day.strftime("%Y-%m-%dT07:00:00Z"),
            "moving_time": 1800, "elapsed_time": 1800, "icu_training_load": 20})
        if paired is not None:
            self.rows[-1]["paired_event_id"] = paired
            self.events.append({"id": paired, "category": "WORKOUT", "type": kind,
                "name": "Planned " + kind, "start_date_local": day.strftime("%Y-%m-%dT06:00:00"),
                "paired_activity_id": aid, "workout_doc": {"duration": 1800, "steps": []}})

    def answer(self, answers):
        """Detail replies by activity id; anything else uses the fixture defaults."""
        def reply(prepared, path, query):
            aid = path.rsplit("/", 1)[-1]
            if path.endswith("/activity/" + aid) and aid in answers:
                return answers[aid]()
        self.reply = reply

    def detail_sends(self, aid):
        return sum(path.endswith("/activity/" + aid) for _, path, _ in self.sent)

    def structure(self, aid):
        cached = json.loads((self.data / "intervals.json").read_text())
        return next(e for e in cached["activities"] if str(e["activity_id"]) == aid)

    @staticmethod
    def stale(data):
        """data is latest.json or a bare source_freshness object."""
        freshness = data.get("source_freshness", data)
        return next((w for w in freshness["warnings"] if w["code"] == "source_stale"), None)

    def message(self, data):
        warning = self.stale(data)
        return warning["message"] if warning else ""

    # Classification ---------------------------------------------------------

    def test_null_intervals_are_no_data_for_every_source(self):
        bodies = {"manual": {"source": "MANUAL", "icu_intervals": None},
                  "upload": {"source": "GARMIN_CONNECT", "icu_intervals": None},
                  "missing": {"source": "MANUAL"}, "empty": {"icu_intervals": []},
                  "object": {"icu_intervals": {}}, "text": {"icu_intervals": "none"}, "list": [None]}
        expected = {"manual": ("no_data", []), "upload": ("no_data", []), "missing": ("no_data", []),
                    "empty": ("no_data", []), "object": ("transient", "unexpected_shape"),
                    "text": ("transient", "unexpected_shape"), "list": ("transient", "unexpected_shape")}
        self.reply = lambda prepared, path, query: fixtures.response(200, bodies[path.rsplit("/", 1)[-1]])
        self.assertTrue(self.sync.begin_tick())
        for aid, result in expected.items():
            with self.subTest(aid=aid):
                self.assertEqual(self.sync._fetch_activity_intervals(aid), result)
        self.assertEqual(len(self.sent), len(expected))
        row = self.sync._acquisition.source_status("activity_details")
        self.assertEqual(row["status"], "unavailable")
        self.assertEqual(sorted(i["resource"] for i in row["not_fresh_resources"]),
                         ["activity_details/list", "activity_details/object", "activity_details/text"])
        self.assertTrue(all((i["status"], i["reason"]) == ("unavailable", "refresh_failed")
                            for i in row["not_fresh_resources"]))

    # End to end ---------------------------------------------------------------

    def test_manual_null_intervals_are_fresh_and_settled(self):
        self.activity("r1", "VirtualRide")
        self.activity("m1", "WeightTraining", paired=77)
        self.answer({"m1": lambda: fixtures.response(200, MANUAL)})
        start = self.clock.now
        data = self.produce()
        self.assertEqual(self.detail_sends("m1"), 1)
        row = data["source_freshness"]["sources"]["activity_details"]
        self.assertEqual((row["status"], row["coverage"]), ("fresh", "complete"))
        self.assertNotIn("not_fresh_resources", row)
        self.assertNotIn("not_fresh_omitted", row)
        self.assertIsNone(self.stale(data))
        entry = self.structure("m1")
        self.assertEqual(entry["intervals"], [])
        self.assertFalse({"efforts_transient", "efforts_deferred"} & set(entry["session_structure"].get("issues", [])))
        for at in (start + 4000, start + 90000):
            with self.subTest(at=at):
                self.clock.now = at
                self.new_sync()
                later = self.produce()
                self.assertEqual(self.detail_sends("m1"), 0)
                self.assertEqual(later["source_freshness"]["sources"]["activity_details"]["status"], "fresh")
                self.assertNotIn("activity_details", self.message(later))

    def test_interval_family_null_is_fresh_and_stays_retryable(self):
        self.activity("r2", "Ride")
        self.answer({"r2": lambda: fixtures.response(200, dict(MANUAL, id="r2"))})
        start = self.clock.now
        data = self.produce()
        self.assertGreaterEqual(self.detail_sends("r2"), 1)
        self.assertEqual(data["source_freshness"]["sources"]["activity_details"]["status"], "fresh")
        state = json.loads((self.data / "intervals.json").read_text())["fetch_state"]["r2"]["intervals"]
        self.assertEqual((state["status"], state["reason"]), ("pending", "no_data"))
        self.assertIsNotNone(state["next_retry_at"])
        self.clock.now = start + 400
        self.new_sync()
        retried = self.produce()
        self.assertEqual(self.detail_sends("r2"), 1)
        self.assertEqual(retried["source_freshness"]["sources"]["activity_details"]["status"], "fresh")
        state = json.loads((self.data / "intervals.json").read_text())["fetch_state"]["r2"]["intervals"]
        self.assertEqual((state["status"], state["reason"], state["attempts"]), ("pending", "no_data", 2))

    def test_transient_failure_on_paired_non_interval_activity_retries_and_recovers(self):
        self.activity("r1", "VirtualRide")
        self.activity("m1", "WeightTraining", paired=77)
        outage = {"on": True}
        self.answer({"m1": lambda: fixtures.response(503) if outage["on"] else fixtures.response(200, MANUAL)})
        start = self.clock.now
        first = self.produce()
        self.assertEqual(self.detail_sends("m1"), 1)
        row = first["source_freshness"]["sources"]["activity_details"]
        named = [{"resource": "activity_details/m1", "status": "unavailable", "reason": "refresh_failed"}]
        self.assertEqual(row["not_fresh_resources"], named)
        self.assertNotIn("not_fresh_omitted", row)
        self.assertIn("activity_details (1 of 2)", self.message(first))
        self.assertIn("efforts_transient", self.structure("m1")["session_structure"]["issues"])
        # Inside the first ladder step: no new request, the item stays named.
        self.next_run(60)
        waiting = self.produce()
        self.assertEqual(self.detail_sends("m1"), 0)
        self.assertEqual(waiting["source_freshness"]["sources"]["activity_details"]["not_fresh_resources"], named)
        self.assertEqual(self.stale(waiting)["since"], self.stale(first)["since"])
        # Upstream recovers; the next ladder step (1 h) retries once and settles.
        outage["on"] = False
        self.clock.now = start + 4000
        self.new_sync()
        recovered = self.produce()
        self.assertEqual(self.detail_sends("m1"), 1)
        row = recovered["source_freshness"]["sources"]["activity_details"]
        self.assertEqual(row["status"], "fresh")
        self.assertNotIn("not_fresh_resources", row)
        self.assertNotIn("activity_details", self.message(recovered))
        block = self.structure("m1")["session_structure"]
        self.assertFalse({"efforts_transient", "efforts_deferred"} & set(block.get("issues", [])))
        # Settled: the next daily structure refresh does not ask again.
        self.clock.now = start + 4000 + 90000
        self.new_sync()
        later = self.produce()
        self.assertEqual(self.detail_sends("m1"), 0)
        self.assertEqual(later["source_freshness"]["sources"]["activity_details"]["status"], "fresh")

    def test_retry_also_settles_a_block_that_now_uses_plan_windows(self):
        # TrackRide is outside SPORT_FAMILIES, so only the structure path reads its details.
        self.activity("t1", "TrackRide")
        self.rows[-1].update(paired_event_id=88, moving_time=300, elapsed_time=300)
        day = self.rows[-1]["start_date_local"][:10]
        self.events.append({"id": 88, "category": "WORKOUT", "type": "TrackRide", "name": "Planned",
            "start_date_local": day + "T06:00:00", "updated": day + "T05:00:00Z", "paired_activity_id": "t1",
            "workout_doc": {"duration": 300, "steps": [{"duration": 100, "power": {"units": "w", "value": p}}
                                                      for p in (100, 200, 300)]}})
        watts = [p for p in (100, 200, 300) for _ in range(100)] + [0]
        streams = [{"type": "time", "data": list(range(len(watts)))}, {"type": "watts", "data": watts},
                   {"type": "heartrate", "data": [120] * len(watts)}, {"type": "cadence", "data": [90] * len(watts)}]
        outage = {"on": True}
        def reply(prepared, path, query):
            if path.endswith("/activity/t1/streams"):
                return fixtures.response(503) if outage["on"] else fixtures.response(200, streams)
            if path.endswith("/activity/t1"):
                return fixtures.response(503) if outage["on"] else fixtures.response(200, {"icu_intervals": []})
        self.reply = reply
        start = self.clock.now
        first = self.produce()
        self.assertEqual(self.detail_sends("t1"), 1)
        block = self.structure("t1")["session_structure"]
        self.assertEqual(block["status"], "unknown")
        self.assertIn("efforts_transient", block["issues"])
        self.assertIn("activity_details (1 of 1)", self.message(first))
        outage["on"] = False
        self.clock.now = start + 4000
        self.new_sync()
        recovered = self.produce()
        # Plan windows do not use efforts, but the failed detail fetch is still settled.
        self.assertEqual(self.detail_sends("t1"), 1)
        block = self.structure("t1")["session_structure"]
        self.assertEqual((block["method"], block["status"]), ("paired_plan_windows", "followed"))
        self.assertFalse({"efforts_transient", "efforts_deferred"} & set(block.get("issues", [])))
        self.assertEqual(recovered["source_freshness"]["sources"]["activity_details"]["status"], "fresh")
        self.assertNotIn("activity_details", self.message(recovered))

    def test_interval_loop_keeps_ownership_of_its_retries(self):
        self.activity("v1", "VirtualRide")
        outage = {"on": True}
        self.answer({"v1": lambda: fixtures.response(503) if outage["on"] else fixtures.response(200, {"icu_intervals": []})})
        start = self.clock.now
        self.produce()
        # Existing behaviour: the interval loop and the structure path each ask once.
        self.assertEqual(self.detail_sends("v1"), 2)
        self.assertIn("efforts_transient", self.structure("v1")["session_structure"]["issues"])
        self.assertEqual(json.loads((self.data / "intervals.json").read_text())
                         ["fetch_state"]["v1"]["intervals"]["status"], "pending")
        outage["on"] = False
        self.clock.now = start + 4000
        self.new_sync()
        data = self.produce()
        # The structure block is due too, but fetch_state owns the retry: one request.
        self.assertEqual(self.detail_sends("v1"), 1)
        self.assertEqual(data["source_freshness"]["sources"]["activity_details"]["status"], "fresh")

    # Named resources ------------------------------------------------------------

    def evaluate(self, ids, untracked=()):
        data = {"recent_activities": [{"id": a, "has_intervals": True} for a in list(ids) + list(untracked)]}
        with contextlib.redirect_stdout(io.StringIO()):
            return self.sync._source_freshness(data)

    def test_not_fresh_resources_are_named_in_severity_order(self):
        queue = {"ok1": [fixtures.response(200, {"icu_intervals": []})],
                 "s1": [fixtures.response(200, {"icu_intervals": [WORK]}), fixtures.response(503)],
                 "u1": [fixtures.response(503)]}
        self.reply = lambda prepared, path, query: queue[path.rsplit("/", 1)[-1]].pop(0)
        self.assertTrue(self.sync.begin_tick())
        for aid in ("ok1", "s1", "s1", "u1"):
            self.sync._fetch_activity_intervals(aid)
        fresh = self.evaluate(["ok1", "s1", "u1"], untracked=["legacy"])
        row = fresh["sources"]["activity_details"]
        self.assertEqual(row["status"], "unavailable")
        self.assertEqual(row["not_fresh_resources"], [
            {"resource": "activity_details/u1", "status": "unavailable", "reason": "refresh_failed"},
            {"resource": "activity_details/legacy", "status": "stale", "reason": "acquisition_age_unknown"},
            {"resource": "activity_details/s1", "status": "stale", "reason": "refresh_failed"}])
        self.assertNotIn("not_fresh_omitted", row)
        self.assertEqual(row["scope"]["untracked_resources"], ["legacy"])
        self.assertEqual(len(row["scope"]["resources"]), 3)
        self.assertIn("activity_details (3 of 4)", self.message(fresh))
        # Groups without per-resource attribution keep the bare name.
        self.assertIn(" calendar,", self.message(fresh))
        self.assertNotIn("not_fresh_resources", fresh["sources"]["calendar"])

    def test_not_fresh_resources_are_bounded_and_counted(self):
        failing = ["f%02d" % i for i in range(12)]
        outage = {"on": True}
        self.reply = lambda prepared, path, query: (fixtures.response(503)
            if outage["on"] and path.rsplit("/", 1)[-1].startswith("f")
            else fixtures.response(200, {"icu_intervals": None}))
        self.assertTrue(self.sync.begin_tick())
        for aid in failing + ["ok1"]:
            self.sync._fetch_activity_intervals(aid)
        first = self.evaluate(failing + ["ok1"])
        row = first["sources"]["activity_details"]
        self.assertEqual([i["resource"] for i in row["not_fresh_resources"]],
                         ["activity_details/" + a for a in failing[:10]])
        self.assertEqual(row["not_fresh_omitted"], 2)
        self.assertEqual(len(row["scope"]["resources"]), 13)
        self.assertLess(len(json.dumps(row["not_fresh_resources"], separators=(",", ":"))), 1000)
        warning = self.stale(first)
        self.assertIn("activity_details (12 of 13)", warning["message"])
        # A changed count alone keeps the warning's start time.
        self.clock.now += 120
        self.sync._fetch_activity_intervals("ok2")
        second = self.stale(self.evaluate(failing + ["ok1", "ok2"]))
        self.assertIn("activity_details (12 of 14)", second["message"])
        self.assertEqual(second["since"], warning["since"])
        # Recovery removes the list, the count and the group from the warning.
        outage["on"] = False
        for aid in failing:
            self.sync._fetch_activity_intervals(aid)
        third = self.evaluate(failing + ["ok1", "ok2"])
        row = third["sources"]["activity_details"]
        self.assertEqual(row["status"], "fresh")
        self.assertNotIn("not_fresh_resources", row)
        self.assertNotIn("not_fresh_omitted", row)
        self.assertNotIn("activity_details", self.message(third))


if __name__ == "__main__":
    unittest.main()
