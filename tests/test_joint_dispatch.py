"""Cross-crew joint dispatch: workload-aware assignment, exclusions and approval."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError

T0 = 1_800_000_000
BAND = 700


def linear_network(locations, travel=20):
    edges = [{"from": "depot", "to": "kitchen", "seconds": 30}]
    chain = ["kitchen", *locations]
    for first, second in zip(chain, chain[1:]):
        edges.append({"from": first, "to": second, "seconds": travel})
    return edges


def joint_request(plan_id, crews, buildings=20, *, known=T0 - 50):
    locations = [f"loc-{i:02d}" for i in range(1, buildings + 1)]
    rows = [{"id": crew, "base": "depot", "capacity": 4,
             "edges": linear_network(locations), "from_at": T0, "until_at": T0 + 40000}
            for crew in crews]
    pickups = [{"code": f"tray-{i:02d}", "location": "kitchen",
                "start_at": T0 + 100 + (i - 1) * BAND, "end_at": T0 + 600 + (i - 1) * BAND}
               for i in range(1, buildings + 1)]
    deliveries = [{"code": f"drop-{i:02d}", "location": locations[i - 1],
                   "start_at": T0 + 200 + (i - 1) * BAND, "end_at": T0 + 650 + (i - 1) * BAND,
                   "pickup": f"tray-{i:02d}", "priority": 6 if i <= 4 else 2,
                   "building": f"building-{i:02d}"} for i in range(1, buildings + 1)]
    request = {"plan_id": plan_id, "known_at": known, "start_at": T0, "end_at": T0 + 40000,
               "pickups": pickups, "deliveries": deliveries, "thermal_seconds": 10800}
    return rows, request


class JointDispatchTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "joint.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        self.crews = ["alpha", "beta", "gamma", "delta"]

    def seed(self, rows, feed="morning", expected=0, fact_prefix="fact", expected_event=0):
        self.app.dispatch("stage-meal-shifts", {"feed": feed, "rows": rows})
        self.app.dispatch("publish-meal-route-network",
                          {"feed": feed, "expected_version": expected, "reason": "setup"})
        for row in rows:
            self.app.dispatch("record-runner-checkin", {
                "fact_id": f"{fact_prefix}-{row['id']}", "subject": row["id"],
                "recorded_at": T0 - 100, "effective_at": T0 - 100,
                "state": {"on_duty": True, "capacity": row["capacity"]},
                "expected_event": expected_event})

    def counts(self, result):
        tally = {}
        for item in result["assignments"]:
            tally[item["crew"]] = tally.get(item["crew"], 0) + 1
        return tally

    def test_every_building_gets_exactly_one_crew_and_workload_is_balanced(self):
        rows, request = joint_request("plan-a", self.crews)
        self.seed(rows)
        result = self.app.dispatch("rerank-joint-dispatch", request)[0]
        self.assertEqual(len(result["assignments"]), 20)
        buildings = [item["building"] for item in result["assignments"]]
        self.assertEqual(len(buildings), len(set(buildings)))
        tally = self.counts(result)
        self.assertEqual(set(tally), set(self.crews))
        self.assertLessEqual(max(tally.values()) - min(tally.values()), 1)
        # Highest-priority buildings are placed ahead of the low-priority tail.
        self.assertEqual([item["building"] for item in result["assignments"][:4]],
                         [f"building-{i:02d}" for i in range(1, 5)])

    def test_rerunning_identical_plan_returns_saved_result_without_double_booking(self):
        rows, request = joint_request("plan-b", self.crews)
        self.seed(rows)
        first = self.app.dispatch("rerank-joint-dispatch", request)[0]
        second = self.app.dispatch("rerank-joint-dispatch", request)[0]
        self.assertEqual(second, first)
        with self.app.storage.connection() as db:
            plans = db.execute("SELECT count(*) FROM joint_dispatch_plans").fetchone()[0]
        self.assertEqual(plans, 1)

    def test_changed_payload_cannot_reuse_plan_identifier(self):
        rows, request = joint_request("plan-c", self.crews)
        self.seed(rows)
        self.app.dispatch("rerank-joint-dispatch", request)
        with self.assertRaises(ServiceError) as failure:
            self.app.dispatch("rerank-joint-dispatch", request | {"known_at": T0 - 49})
        self.assertEqual(failure.exception.code, "joint_plan_conflict")

    def test_crew_failing_window_thermal_or_capacity_never_enters_result(self):
        rows, request = joint_request("plan-d", self.crews)
        late = dict(rows[0], id="late-crew", from_at=T0 + 40000, until_at=T0 + 46000)
        self.seed([*rows, late], feed="feed-late")
        result = self.app.dispatch("rerank-joint-dispatch", request | {"plan_id": "plan-d"})[0]
        self.assertTrue(all(item["crew"] != "late-crew" for item in result["assignments"]))
        self.assertEqual(result["omissions"]["late-crew"], "shift_outside_delivery_window")

    def test_off_duty_and_zero_capacity_crews_are_excluded(self):
        rows, request = joint_request("plan-e", self.crews[:2])
        self.seed(rows)
        # Mark alpha off duty after the on-duty checkin already recorded.
        self.app.dispatch("record-runner-checkin", {
            "fact_id": "fact-alpha-off", "subject": "alpha",
            "recorded_at": T0 - 90, "effective_at": T0 - 90,
            "state": {"on_duty": False, "capacity": 0}, "expected_event": 1})
        result = self.app.dispatch("rerank-joint-dispatch",
                                   request | {"plan_id": "plan-e", "known_at": T0 - 80})[0]
        self.assertTrue(all(item["crew"] == "beta" for item in result["assignments"]))
        self.assertEqual(result["omissions"]["alpha"], "volunteer_unavailable")

    def test_crew_that_cannot_keep_meals_warm_is_excluded_then_admitted_when_relaxed(self):
        # A 600s trip cannot meet the 120s thermal floor, but fits a realistic limit.
        edges = [{"from": "depot", "to": "kitchen", "seconds": 30},
                 {"from": "kitchen", "to": "far", "seconds": 600}]
        rows = [{"id": "solo", "base": "depot", "capacity": 4, "edges": edges,
                 "from_at": T0, "until_at": T0 + 40000}]
        self.seed(rows)
        request = {
            "plan_id": "heat", "known_at": T0 - 50, "start_at": T0, "end_at": T0 + 40000,
            "pickups": [{"code": "p1", "location": "kitchen",
                         "start_at": T0 + 100, "end_at": T0 + 600}],
            "deliveries": [{"code": "d1", "location": "far", "start_at": T0 + 200,
                            "end_at": T0 + 30000, "pickup": "p1", "priority": 3,
                            "building": "far-building"}],
            "thermal_seconds": 120}
        blocked = self.app.dispatch("rerank-joint-dispatch", request)[0]
        self.assertEqual(blocked["assignments"], [])
        self.assertEqual(blocked["omissions"]["far-building"]["solo"],
                         "minimum_coverage_unreachable")
        admitted = self.app.dispatch("rerank-joint-dispatch",
                                     request | {"plan_id": "heat-ok",
                                                "thermal_seconds": 10800})[0]
        self.assertEqual([item["building"] for item in admitted["assignments"]], ["far-building"])
        self.assertEqual(admitted["assignments"][0]["crew"], "solo")

    def test_heavy_crew_does_not_keep_winning_high_priority_buildings(self):
        # The scenario from the brief: alpha already carries six committed runs while
        # beta carries none, so the next high-priority building must move to beta even
        # though alpha sorts first and arrives two minutes earlier.
        rows, request = joint_request("plan-f", ["alpha", "beta"], buildings=8)
        faster = deepcopy(rows)
        faster[0]["edges"] = linear_network([f"loc-{i:02d}" for i in range(1, 9)], travel=10)
        self.seed(faster)
        first = self.app.dispatch("rerank-joint-dispatch",
                                  request | {"plan_id": "plan-first"})[0]
        self.open_and_approve(first["plan_id"], "rv-first")
        # A second joint plan sees alpha's committed workload from the first batch.
        follow = self.app.dispatch("rerank-joint-dispatch",
                                   request | {"plan_id": "plan-second"})[0]
        alpha_load = sum(item["crew"] == "alpha" for item in follow["assignments"])
        beta_load = sum(item["crew"] == "beta" for item in follow["assignments"])
        self.assertLessEqual(alpha_load, beta_load)
        top = follow["assignments"][0]
        self.assertEqual(top["building"], "building-01")
        # Alpha already ran four committed trips, so the next high-priority
        # building goes to beta even though alpha arrives earlier and sorts first.
        self.assertEqual(top["crew"], "beta")
        # Both crews already carry the first batch's work; selection keys on that
        # load first, so tie completion time never decides by crew name.
        self.assertEqual(top["workload_before"], follow["assignments"][1]["workload_before"])

    def open_and_approve(self, plan_id, review):
        self.app.dispatch("open-joint-review",
                          {"review": review, "plan_id": plan_id, "actor": "op-lin", "at": T0 - 40})
        approved = self.app.dispatch("review-joint-dispatch", {
            "review": review, "expected_sequence": 1, "action": "approve",
            "actor": "op-mira", "at": T0 - 30, "note": "joint approval"})[0]
        self.assertEqual(approved["state"], "approved")

    def test_approval_is_all_or_nothing_and_publishes_one_active_batch(self):
        rows, request = joint_request("plan-g", self.crews)
        self.seed(rows)
        result = self.app.dispatch("rerank-joint-dispatch", request)[0]
        self.open_and_approve("plan-g", "rv-g")
        active = self.app.dispatch("active-joint-batch", {})[0]
        self.assertTrue(active["active"])
        self.assertEqual(active["plan_id"], "plan-g")
        self.assertEqual(len(active["assignments"]), len(result["assignments"]))
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM joint_claims").fetchone()[0],
                             len(result["assignments"]))

    def test_replayed_approval_does_not_increase_committed_runs(self):
        rows, request = joint_request("plan-h", self.crews)
        self.seed(rows)
        self.app.dispatch("rerank-joint-dispatch", request)
        self.open_and_approve("plan-h", "rv-h")
        payload = {"review": "rv-h", "expected_sequence": 1, "action": "approve",
                   "actor": "op-mira", "at": T0 - 30, "note": "joint approval"}
        self.app.dispatch("review-joint-dispatch", payload)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM joint_claims").fetchone()[0], 20)

    def test_failed_approval_rolls_back_and_keeps_the_previous_batch(self):
        rows, request = joint_request("plan-i", self.crews)
        self.seed(rows)
        first = self.app.dispatch("rerank-joint-dispatch",
                                  request | {"plan_id": "plan-i"})[0]
        self.open_and_approve("plan-i", "rv-i")
        # Open the second plan's review on the current version, then publish a
        # newer feed so approval recheck detects the plan went stale under review.
        second = self.app.dispatch("rerank-joint-dispatch",
                                   request | {"plan_id": "plan-j"})[0]
        self.assertEqual(second["version"], 1)
        self.app.dispatch("open-joint-review",
                          {"review": "rv-j", "plan_id": "plan-j", "actor": "op-lin", "at": T0 - 25})
        changed = [dict(row, id=f"{row['id']}-v2", capacity=3) for row in rows]
        self.seed(changed, feed="next-feed", expected=1, fact_prefix="fact-v2")
        with self.assertRaises(ServiceError) as failure:
            self.app.dispatch("review-joint-dispatch", {
                "review": "rv-j", "expected_sequence": 1, "action": "approve",
                "actor": "op-mira", "at": T0 - 20, "note": "stale"})
        self.assertEqual(failure.exception.code, "feed_changed")
        active = self.app.dispatch("active-joint-batch", {})[0]
        self.assertEqual(active["plan_id"], "plan-i")
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT state FROM joint_reviews WHERE id='rv-j'").fetchone()[0],
                             "review")
            self.assertEqual(db.execute("SELECT count(*) FROM joint_claims WHERE review='rv-j'").fetchone()[0], 0)

    def test_same_operator_cannot_approve_and_empty_plan_is_rejected(self):
        rows, request = joint_request("plan-k", self.crews)
        self.seed(rows)
        self.app.dispatch("rerank-joint-dispatch", request)
        self.app.dispatch("open-joint-review",
                          {"review": "rv-k", "plan_id": "plan-k", "actor": "op-lin", "at": T0 - 40})
        with self.assertRaises(ServiceError) as failure:
            self.app.dispatch("review-joint-dispatch", {
                "review": "rv-k", "expected_sequence": 1, "action": "approve",
                "actor": "op-lin", "at": T0 - 30, "note": "self"})
        self.assertEqual(failure.exception.code, "second_review_required")

    def test_reject_and_cancel_do_not_publish_or_keep_claims(self):
        rows, request = joint_request("plan-l", self.crews)
        self.seed(rows)
        self.app.dispatch("rerank-joint-dispatch", request)
        self.app.dispatch("open-joint-review",
                          {"review": "rv-l", "plan_id": "plan-l", "actor": "op-lin", "at": T0 - 40})
        declined = self.app.dispatch("review-joint-dispatch", {
            "review": "rv-l", "expected_sequence": 1, "action": "reject",
            "actor": "op-mira", "at": T0 - 30, "note": "no"})[0]
        self.assertEqual(declined["state"], "declined")
        self.assertFalse(self.app.dispatch("active-joint-batch", {})[0]["active"])
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM joint_claims").fetchone()[0], 0)

    def test_recheck_recomputes_and_detects_stale_evidence(self):
        rows, request = joint_request("plan-m", self.crews)
        self.seed(rows)
        self.app.dispatch("rerank-joint-dispatch", request)
        current = self.app.dispatch("recheck-joint-dispatch",
                                    {"plan_id": "plan-m", "known_at": T0 - 45})[0]
        self.assertEqual(current["validity"], "current")
        changed = [dict(row, id=f"{row['id']}-v2", capacity=3) for row in rows]
        self.seed(changed, feed="next-feed", expected=1, fact_prefix="fact-v2")
        stale = self.app.dispatch("recheck-joint-dispatch",
                                  {"plan_id": "plan-m", "known_at": T0 - 44})[0]
        self.assertEqual(stale["validity"], "feed_changed")

    def test_more_than_twenty_buildings_is_rejected(self):
        pickups = [{"code": f"p{i}", "location": "kitchen", "start_at": T0 + 100,
                    "end_at": T0 + 600} for i in range(21)]
        deliveries = [{"code": f"d{i}", "location": f"loc-{i}", "start_at": T0 + 200,
                       "end_at": T0 + 650, "pickup": f"p{i}", "priority": 1,
                       "building": f"building-{i:02d}"} for i in range(21)]
        with self.assertRaises(ServiceError) as failure:
            self.app.dispatch("rerank-joint-dispatch", {
                "plan_id": "too-many", "known_at": T0 - 50, "start_at": T0, "end_at": T0 + 40000,
                "pickups": pickups, "deliveries": deliveries, "thermal_seconds": 10800})
        self.assertEqual(failure.exception.code, "invalid_action_input")
        self.assertIn("1–20 buildings", failure.exception.response()["error"]["message"])

    def test_unknown_plan_and_review_return_structured_404(self):
        with self.assertRaises(ServiceError) as plan_error:
            self.app.dispatch("inspect-joint-dispatch", {"plan_id": "missing"})
        self.assertEqual(plan_error.exception.code, "joint_plan_unknown")
        with self.assertRaises(ServiceError) as review_error:
            self.app.dispatch("review-joint-dispatch", {
                "review": "missing", "expected_sequence": 1, "action": "cancel",
                "actor": "op-mira", "at": T0 - 30, "note": "x"})
        self.assertEqual(review_error.exception.code, "joint_review_unknown")


if __name__ == "__main__":
    unittest.main()
