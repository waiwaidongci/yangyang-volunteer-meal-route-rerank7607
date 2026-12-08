"""Cross-crew joint dispatch: assign every building to exactly one volunteer crew.

A joint plan evaluates every building against every duty crew using the same
thermal, capacity and delivery-window engine as the single-route rerank. Crews
that cannot keep a building warm, carry its meals or meet its windows never
enter the result. Crew selection is workload-aware: the number of already
booked runs is the first ordering key so a name that sorts earlier does not win
forever; completion time and a stable per-(building, crew) hash follow.

Approval replays the whole list in one transaction and only then publishes the
active joint batch. Any failed recheck rolls the action back and leaves the
previously approved batch untouched.
"""
from hashlib import blake2b
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import feeds, handoffs, meal_routes as rules, operations, planning

COMMON = ("plan_id", "known_at", "start_at", "end_at")
JOINT_REQUIRED = ("pickups", "deliveries", "thermal_seconds")
MAX_BUILDINGS = 20
MAX_DELIVERIES = 40

STATES = {"review": {"approve": "approved", "reject": "declined", "cancel": "cancelled"},
          "approved": {"cancel": "cancelled"},
          "declined": {}, "cancelled": {}}


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS joint_dispatch_plans (
            plan_id TEXT PRIMARY KEY, version INTEGER NOT NULL REFERENCES feed_publications(version),
            digest TEXT NOT NULL, request TEXT NOT NULL, assignments TEXT NOT NULL, omissions TEXT NOT NULL,
            known_at INTEGER NOT NULL, start_at INTEGER NOT NULL, end_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS joint_reviews (
            id TEXT PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES joint_dispatch_plans(plan_id),
            opened_by TEXT NOT NULL, touched_at INTEGER NOT NULL, state TEXT NOT NULL, sequence INTEGER NOT NULL,
            UNIQUE(plan_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS joint_transitions (
            review TEXT NOT NULL REFERENCES joint_reviews(id), sequence INTEGER NOT NULL, action TEXT NOT NULL,
            actor TEXT NOT NULL, at INTEGER NOT NULL, note TEXT NOT NULL, to_state TEXT NOT NULL,
            PRIMARY KEY(review, sequence)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS joint_claims (
            review TEXT NOT NULL REFERENCES joint_reviews(id), subject TEXT NOT NULL,
            start_at INTEGER NOT NULL, end_at INTEGER NOT NULL,
            PRIMARY KEY(review, subject, start_at), CHECK(start_at < end_at)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS joint_active_batch (
            singleton INTEGER PRIMARY KEY DEFAULT 1 CHECK(singleton=1),
            plan_id TEXT NOT NULL, review_id TEXT NOT NULL, published_at INTEGER NOT NULL
        )
    """)


def parse_query(data):
    feeds.fields(data, (*COMMON, *JOINT_REQUIRED))
    pickups = rules.load_stops(data["pickups"], (), MAX_DELIVERIES)
    drops = rules.load_stops(data["deliveries"], ("pickup", "priority", "building"), MAX_DELIVERIES)
    if pickups.keys() & drops.keys():
        raise ValueError("Pickup and delivery stop codes must be distinct")
    buildings = {}
    for code, row in drops.items():
        row["pickup"] = feeds.token(row["pickup"], "pickup")
        if row["pickup"] not in pickups:
            raise ValueError("Every delivery needs a declared pickup")
        row["priority"] = feeds.number(row["priority"], "priority", 1, 6)
        row["building"] = feeds.token(row["building"], "building")
        buildings.setdefault(row["building"], []).append(code)
    if not 1 <= len(buildings) <= MAX_BUILDINGS:
        raise ValueError(f"A joint dispatch covers 1–{MAX_BUILDINGS} buildings")
    return {"pickups": pickups, "deliveries": drops, "buildings": buildings,
            "thermal_seconds": feeds.number(data["thermal_seconds"], "thermal_seconds", 120, 10800)}


def stable_tiebreak(building, subject):
    """Deterministic ordering that does not favour alphabetically earlier names."""
    digest = blake2b(f"{building}|{subject}".encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big")


def workloads(db, start, end):
    """Count committed runs per crew from both handoff and joint claim ledgers.

    Cancelled reviews released their resource, so only approved joint batches
    count; handoffs count both approved and completed actual usage.
    """
    load = {}
    ledgers = (
        """
        SELECT c.subject AS subject FROM work_claims c JOIN work_handoffs h ON c.handoff=h.id
        WHERE h.state IN ('approved','completed') AND c.start_at<? AND c.end_at>?
        """,
        """
        SELECT c.subject AS subject FROM joint_claims c JOIN joint_reviews r ON c.review=r.id
        WHERE r.state='approved' AND c.start_at<? AND c.end_at>?
        """,
    )
    for statement in ledgers:
        for row in db.execute(statement, (end, start)):
            load[row["subject"]] = load.get(row["subject"], 0) + 1
    return load


def occupied(db, start, end):
    """Live resource claims across both ledgers, so a later batch cannot double-book a crew."""
    claims = list(handoffs.occupied(db, start, end))
    for row in db.execute("""
        SELECT c.subject, c.start_at, c.end_at FROM joint_claims c
        JOIN joint_reviews r ON c.review=r.id
        WHERE r.state='approved' AND c.start_at<? AND c.end_at>?
    """, (end, start)):
        claims.append(dict(row))
    return claims


def crew_windows(rows, states, start, end):
    eligible = {}
    omissions = {}
    for row in rows:
        change = states.get(row["id"])
        capacity = min(row["capacity"], change.state["capacity"]) if change else row["capacity"]
        if capacity == 0 or (change and not change.state["on_duty"]):
            omissions[row["id"]] = "volunteer_unavailable"
            continue
        first, last = max(start, row["from_at"]), min(end, row["until_at"])
        if last <= first:
            omissions[row["id"]] = "shift_outside_delivery_window"
            continue
        eligible[row["id"]] = {"crew": row | {"capacity": capacity}, "first": first, "last": last}
    return eligible, omissions


def evaluate(db, query, known_at, start, end, booked):
    active = feeds.active(db)
    rows = feeds.rows(db, active["feed"])
    states = operations.snapshot(db, known_at, start)
    eligible, crew_omitted = crew_windows(rows, states, start, end)
    all_stops = list(query["pickups"].values()) + list(query["deliveries"].values())
    matrices = {subject: rules.distances(item["crew"]["edges"],
                {item["crew"]["base"], *(entry["location"] for entry in all_stops)})
                for subject, item in eligible.items()}
    load = workloads(db, start, end)
    assigned_load = dict(load)
    omissions = {}
    assignments = []
    booked_intervals = {subject: [planning.claim(subject, item["start_at"], item["end_at"])
                                  for item in booked if item["subject"] == subject]
                        for subject in eligible}
    ordered = sorted(query["buildings"],
                     key=lambda name: (-max(query["deliveries"][code]["priority"]
                                            for code in query["buildings"][name]), name))
    for building in ordered:
        codes = sorted(query["buildings"][building])
        sub_request = {"pickups": query["pickups"],
                       "deliveries": {code: query["deliveries"][code] for code in codes},
                       "minimum_served": len(codes),
                       "thermal_seconds": query["thermal_seconds"]}
        candidates = []
        reasons = {}
        for subject, item in eligible.items():
            crew, first, last = item["crew"], item["first"], item["last"]
            match = rules.find_route(crew, sub_request, first, last, matrices[subject])
            if match is None:
                reasons[subject] = "minimum_coverage_unreachable"
                continue
            key, stops, delivered = match
            # The claim spans the route itself (first pickup through last delivery),
            # not the whole shift, so one crew can run several non-overlapping trips.
            claim_start, claim_end = stops[0]["at"], key[3] + 1
            if not first <= claim_start < claim_end <= last:
                raise RuntimeError("Joint route claim falls outside the crew shift window")
            claims = [planning.claim(subject, claim_start, claim_end)]
            if planning.conflicts(claims, booked_intervals[subject]):
                reasons[subject] = "shift_already_assigned"
                continue
            rank = (assigned_load.get(subject, 0), key[3], stable_tiebreak(building, subject))
            candidates.append((rank, subject, stops, delivered, claims, key))
        if not candidates:
            omissions[building] = reasons or dict(crew_omitted)
            continue
        rank, subject, stops, delivered, claims, key = min(candidates, key=lambda item: item[0])
        for claim in claims:
            booked_intervals.setdefault(subject, []).append(claim)
        assigned_load[subject] = assigned_load.get(subject, 0) + 1
        assignments.append({
            "building": building, "crew": subject,
            "priority": max(query["deliveries"][code]["priority"] for code in codes),
            "served": sorted(delivered),
            "stop_times": stops, "completed_at": key[3],
            "claims": claims,
            "workload_before": load.get(subject, 0),
            "facts": {subject: states[subject].number} if subject in states and states[subject] else {},
        })
    # Excluded crews are reported even when every building found a carrier.
    for subject, reason in crew_omitted.items():
        omissions.setdefault(subject, reason)
    return active, assignments, omissions


def get_plan(db, plan_id):
    plan = db.execute("""
        SELECT p.*, s.label AS feed FROM joint_dispatch_plans p
        JOIN feed_publications s USING(version) WHERE p.plan_id=?
    """, (plan_id,)).fetchone()
    if not plan:
        raise ServiceError(404, "joint_plan_unknown", "No joint dispatch plan with this identifier")
    return plan


def present(plan):
    assignments = json.loads(plan["assignments"])
    return {"plan_id": plan["plan_id"], "version": plan["version"], "feed": plan["feed"],
            "known_at": plan["known_at"], "start_at": plan["start_at"], "end_at": plan["end_at"],
            "assignments": assignments, "omissions": json.loads(plan["omissions"]),
            "status": "joint_recommendations" if assignments else "no_match"}


def make(db, data):
    query = parse_query(data)
    identity = feeds.token(data["plan_id"], "plan_id")
    known = feeds.timestamp(data["known_at"], "known_at")
    start, end = feeds.interval(data)
    if known > start:
        raise ValueError("Plan timestamp cannot follow the start of the proposed window")
    checksum = payload_hash(data)
    previous = db.execute("SELECT digest FROM joint_dispatch_plans WHERE plan_id=?", (identity,)).fetchone()
    if previous:
        if previous["digest"] != checksum:
            raise ServiceError(409, "joint_plan_conflict", "Use a different identifier for a new request")
        return present(get_plan(db, identity))
    active, assignments, omissions = evaluate(db, query, known, start, end,
                                              occupied(db, start, end))
    db.execute("INSERT INTO joint_dispatch_plans VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (identity, active["version"], checksum, encode(query), encode(assignments),
                encode(omissions), known, start, end))
    return present(get_plan(db, identity))


def get_review(db, identity):
    row = db.execute("SELECT * FROM joint_reviews WHERE id=?", (identity,)).fetchone()
    if not row:
        raise ServiceError(404, "joint_review_unknown", "No joint review with this identifier")
    return row


def review_present(db, row):
    plan = get_plan(db, row["plan_id"])
    return dict(row) | {"version": plan["version"], "feed": plan["feed"],
                        "assignments": json.loads(plan["assignments"])}


def open_review(db, data):
    feeds.fields(data, ("review", "plan_id", "actor", "at"))
    identity = feeds.token(data["review"], "review")
    actor = feeds.token(data["actor"], "actor")
    at = feeds.timestamp(data["at"], "at")
    plan = get_plan(db, feeds.token(data["plan_id"], "plan_id"))
    if not plan["known_at"] <= at <= plan["start_at"]:
        raise ValueError("Open review between planning and the start of the service window")
    before = db.execute("SELECT * FROM joint_reviews WHERE id=?", (identity,)).fetchone()
    if before:
        initial = db.execute("SELECT * FROM joint_transitions WHERE review=? AND sequence=1",
                             (identity,)).fetchone()
        if (before["plan_id"], before["opened_by"], initial["at"]) != (plan["plan_id"], actor, at):
            raise ServiceError(409, "joint_review_conflict", "Review identifier already names a different request")
        return review_present(db, before)
    db.execute("INSERT INTO joint_reviews VALUES (?, ?, ?, ?, 'review', 1)",
               (identity, plan["plan_id"], actor, at))
    db.execute("INSERT INTO joint_transitions VALUES (?, 1, 'open', ?, ?, '', 'review')",
               (identity, actor, at))
    return review_present(db, get_review(db, identity))


def recheck(db, plan, at, booked):
    """Recompute the whole joint list; every assignment must survive unchanged."""
    if at < plan["known_at"]:
        raise ValueError("Review time cannot predate the recorded plan")
    if at > plan["start_at"]:
        return "window_started"
    if feeds.active(db)["version"] != plan["version"]:
        return "feed_changed"
    query = json.loads(plan["request"])
    active, assignments, omissions = evaluate(db, query, at, plan["start_at"], plan["end_at"], booked)
    if assignments != json.loads(plan["assignments"]):
        return "joint_assignment_changed"
    return "current"


def transition(db, data):
    feeds.fields(data, ("review", "expected_sequence", "action", "actor", "at", "note"))
    identity = feeds.token(data["review"], "review")
    actor = feeds.token(data["actor"], "actor")
    action = feeds.token(data["action"], "action")
    sequence = feeds.number(data["expected_sequence"], "expected_sequence", 1, 2**62)
    at = feeds.timestamp(data["at"], "at")
    note = feeds.text(data["note"], "note", 200)
    current = get_review(db, identity)
    if current["sequence"] != sequence:
        prior = db.execute("SELECT * FROM joint_transitions WHERE review=? AND sequence=?",
                           (identity, sequence + 1)).fetchone()
        if prior and (prior["actor"], prior["action"], prior["at"], prior["note"]) == (actor, action, at, note):
            return review_present(db, current)
        raise ServiceError(409, "joint_review_moved", "Review the most recent joint transition")
    following = STATES[current["state"]].get(action)
    if not following:
        raise ServiceError(409, "transition_denied", "Action is unavailable from the current joint review state")
    if at < current["touched_at"]:
        raise ServiceError(409, "clock_conflict", "Joint action predates the current review state")
    plan = get_plan(db, current["plan_id"])
    if action == "approve":
        if actor == current["opened_by"]:
            raise ServiceError(422, "second_review_required", "Approval must be performed by another operator")
        if not json.loads(plan["assignments"]):
            raise ServiceError(409, "no_joint_match", "A joint plan without assignments cannot be approved")
        booked = occupied(db, plan["start_at"], plan["end_at"])
        validity = recheck(db, plan, at, booked)
        if validity != "current":
            raise ServiceError(409, validity, "The joint list needs to be refreshed before approval")
        claims = [(identity, item["claims"][0]["subject"], item["claims"][0]["start_at"],
                   item["claims"][0]["end_at"]) for item in json.loads(plan["assignments"])]
        db.executemany("INSERT INTO joint_claims VALUES (?, ?, ?, ?)", claims)
        db.execute("""
            INSERT INTO joint_active_batch(plan_id, review_id, published_at) VALUES(?, ?, ?)
            ON CONFLICT(singleton) DO UPDATE SET plan_id=excluded.plan_id,
                review_id=excluded.review_id, published_at=excluded.published_at
        """, (plan["plan_id"], identity, at))
    db.execute("UPDATE joint_reviews SET state=?, sequence=?, touched_at=? WHERE id=?",
               (following, sequence + 1, at, identity))
    db.execute("INSERT INTO joint_transitions VALUES (?, ?, ?, ?, ?, ?, ?)",
               (identity, sequence + 1, action, actor, at, note, following))
    return review_present(db, get_review(db, identity))


def compare(db, data):
    feeds.fields(data, ("plan_id", "known_at"))
    plan = get_plan(db, feeds.token(data["plan_id"], "plan_id"))
    at = feeds.timestamp(data["known_at"], "known_at")
    validity = recheck(db, plan, at, occupied(db, plan["start_at"], plan["end_at"]))
    return {"plan_id": plan["plan_id"], "version": plan["version"], "validity": validity,
            "assignments": json.loads(plan["assignments"])}


def inspect(db, data):
    feeds.fields(data, ("plan_id",))
    plan = get_plan(db, feeds.token(data["plan_id"], "plan_id"))
    live = feeds.active(db)
    return present(plan) | {"request": json.loads(plan["request"]), "live_version": live["version"]}


def list_plans(db, data):
    feeds.fields(data, (), ("limit",))
    limit = feeds.number(data.get("limit", 20), "limit", 1, 100)
    rows = db.execute("""
        SELECT plan_id, version, known_at, start_at, end_at,
               CASE WHEN assignments='[]' THEN 0 ELSE 1 END AS has_assignments
        FROM joint_dispatch_plans ORDER BY start_at, plan_id LIMIT ?
    """, (limit,))
    return {"plans": [dict(row) | {"has_assignments": bool(row["has_assignments"])} for row in rows]}


def active_batch(db, data):
    feeds.fields(data, ())
    row = db.execute("SELECT * FROM joint_active_batch").fetchone()
    if not row:
        return {"active": False}
    plan = get_plan(db, row["plan_id"])
    return {"active": True, "plan_id": row["plan_id"], "review_id": row["review_id"],
            "published_at": row["published_at"], "assignments": json.loads(plan["assignments"])}


ACTIONS = {
    "rerank-joint-dispatch": make,
    "open-joint-review": open_review,
    "review-joint-dispatch": transition,
    "recheck-joint-dispatch": compare,
    "inspect-joint-dispatch": inspect,
    "list-joint-dispatch": list_plans,
    "active-joint-batch": active_batch,
}
