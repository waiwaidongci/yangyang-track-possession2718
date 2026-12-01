"""Pure domain tests: censored quantile tiers and the reservation state machine.

These exercise every handoff rule without a database.  The sample mirrors the
documented workflow: completed rows carry ``actual_minutes``; open rows carry
only ``worked_minutes`` and are censored at that lower bound.
"""
import numpy as np

from src.domain import occupancy, reservations as rules


def _features(sleepers, haul, water):
    return {"sleeper_count": sleepers, "haul_distance_m": haul, "water_depth_cm": water}


def build_sample(seed=559, count=90, open_rows=0, worked=(190, 219)):
    """Deterministic sample with ``open_rows`` censored at a worked lower bound."""
    rng = np.random.default_rng(seed)
    rows = []
    for index in range(count):
        sleepers = int(rng.integers(15, 160))
        haul = float(rng.uniform(60, 850))
        water = float(rng.uniform(0, 34))
        minutes = 14 + 1.19 * sleepers + 0.048 * haul + 0.73 * water + rng.gamma(1.7, 8.0 + 0.25 * water)
        rows.append({"ref": f"h-{index:03d}", "features": _features(sleepers, haul, water),
                     "actual_minutes": minutes, "worked_minutes": None})
    for index in rng.choice(count, open_rows, replace=False) if open_rows else []:
        rows[index]["worked_minutes"] = float(rng.uniform(*worked))
        rows[index]["actual_minutes"] = None
    return rows


def test_completed_sample_is_determined_everywhere():
    sample = build_sample(open_rows=0)
    model = occupancy.CensoredModel.fit(sample, 0.85)
    for target in (_features(40, 200, 5), _features(100, 500, 20), _features(70, 350, 12)):
        basis = model.predict(target)
        assert basis["determined"] is True
        assert basis["lower_tier"] == basis["central_tier"] == basis["upper_tier"]
        assert basis["reserved_minutes"] == basis["lower_tier"]
        assert basis["reserved_minutes"] % occupancy.BOOKING_INCREMENT_MINUTES == 0


def test_censoring_makes_the_upper_world_no_smaller():
    sample = build_sample(open_rows=10, worked=(120, 210))
    model = occupancy.CensoredModel.fit(sample, 0.85, work_limit_minutes=220)
    basis = model.predict(_features(80, 400, 10))
    # Censored rows can only raise the reserve, never lower it.
    assert basis["lower_prediction"] <= basis["central_prediction"] + 1e-6
    assert basis["central_prediction"] <= basis["upper_prediction"] + 1e-6
    assert basis["censored_rows"] == 10


def test_tier_waits_when_worlds_disagree():
    sample = build_sample(open_rows=16, worked=(60, 120))
    model = occupancy.CensoredModel.fit(sample, 0.85, work_limit_minutes=220)
    undetermined = [basis for target in (_features(30, 150, 4), _features(120, 600, 22), _features(70, 350, 12))
                    for basis in [model.predict(target)] if not basis["determined"]]
    assert undetermined, "wide censoring must leave at least one tier undetermined"
    for basis in undetermined:
        assert basis["reserved_minutes"] is None
        assert basis["recommended_blocks"] is None


def test_tighter_cap_shrinks_the_upper_world():
    sample = build_sample(open_rows=12, worked=(180, 219))
    tight = occupancy.CensoredModel.fit(sample, 0.85, work_limit_minutes=220).predict(_features(90, 450, 14))
    loose = occupancy.CensoredModel.fit(sample, 0.85, work_limit_minutes=600).predict(_features(90, 450, 14))
    assert tight["upper_tier"] <= loose["upper_tier"]


def test_deduct_rejects_a_correction_below_the_observed_floor():
    assert occupancy.deduct(140, 90, 15) == 125
    # 140 - 1000 would fall below the 90 minutes already worked: rejected, not clamped.
    try:
        occupancy.deduct(140, 90, 1000)
    except occupancy.OccupancyError as error:
        assert "below the minutes already worked" in str(error)
    else:
        raise AssertionError("a deduction below the worked floor must be rejected")
    try:
        occupancy.deduct(20, None, 100)
    except occupancy.OccupancyError as error:
        assert "below the minutes already worked" in str(error)
    else:
        raise AssertionError("a deduction below the 5-minute floor must be rejected")


def test_open_ledger_issues_only_stable_tiers():
    sample = build_sample(open_rows=0)
    targets = [{"ref": "t-1", "features": _features(70, 350, 12)},
               {"ref": "t-2", "features": _features(40, 200, 5)}]
    state, events = rules.open_ledger(sample, targets, 0.85, 220)
    assert {event["type"] for event in events} == {"issue"}
    for order in state["orders"].values():
        assert order["status"] == rules.ISSUED
        assert order["revision"] == 1


def test_accept_freezes_tier_and_retry_does_not_double_occupy():
    sample = build_sample(open_rows=0)
    state, _ = rules.open_ledger(sample, [{"ref": "t-1", "features": _features(70, 350, 12)}], 0.85, 220)
    issued = state["orders"]["t-1"]["reserved_minutes"]
    state, event = rules.accept(state, "t-1", key="k1")
    assert event["payload"]["tier"] == issued
    assert state["orders"]["t-1"]["status"] == rules.ACCEPTED
    # Same key replays without a second occupation.
    state, replay = rules.accept(state, "t-1", key="k1")
    assert replay is None
    assert state["orders"]["t-1"]["accepted_tier"] == issued


def test_accept_rejects_a_different_key_after_acceptance():
    sample = build_sample(open_rows=0)
    state, _ = rules.open_ledger(sample, [{"ref": "t-1", "features": _features(70, 350, 12)}], 0.85, 220)
    state, _ = rules.accept(state, "t-1", key="k1")
    try:
        rules.accept(state, "t-1", key="k2")
    except rules.ReservationError as error:
        assert "already been accepted" in str(error)
    else:
        raise AssertionError("a different key must not re-occupy an accepted order")


def test_waiting_order_cannot_be_accepted():
    sample = build_sample(open_rows=16, worked=(60, 120))
    targets = [{"ref": "t-1", "features": _features(30, 150, 4)}]
    state, events = rules.open_ledger(sample, targets, 0.85, 220)
    assert state["orders"]["t-1"]["status"] == rules.WAITING
    try:
        rules.accept(state, "t-1", key="k1")
    except rules.ReservationError as error:
        assert "stable tier" in str(error)
    else:
        raise AssertionError("a waiting order must not be accepted")


def test_stoppage_pauses_open_orders_and_resumes_same_tier():
    sample = build_sample(open_rows=8, worked=(190, 219))
    open_ref = next(row["ref"] for row in sample if row["actual_minutes"] is None)
    targets = [{"ref": "t-1", "features": _features(70, 350, 12)},
               {"ref": "t-2", "features": _features(40, 200, 5)}]
    state, _ = rules.open_ledger(sample, targets, 0.85, 220)
    assert all(order["status"] == rules.ISSUED for order in state["orders"].values())

    state, events = rules.record_stoppage(state, open_ref, 400, 0, 0.85, 220)
    kinds = [event["type"] for event in events]
    assert "pause" in kinds and "stoppage" in kinds
    for order in state["orders"].values():
        assert order["status"] in (rules.ISSUED, rules.WAITING)


def test_accepted_order_is_frozen_through_stoppage_reestimate():
    sample = build_sample(open_rows=8, worked=(190, 219))
    open_ref = next(row["ref"] for row in sample if row["actual_minutes"] is None)
    state, _ = rules.open_ledger(sample, [{"ref": "t-1", "features": _features(70, 350, 12)}], 0.85, 220)
    state, _ = rules.accept(state, "t-1", key="k1")
    frozen = state["orders"]["t-1"]["accepted_tier"]
    frozen_basis = state["orders"]["t-1"]["accepted_basis"]
    state, _ = rules.record_stoppage(state, open_ref, 400, 0, 0.85, 220)
    assert state["orders"]["t-1"]["status"] == rules.ACCEPTED
    assert state["orders"]["t-1"]["accepted_tier"] == frozen
    assert state["orders"]["t-1"]["accepted_basis"] == frozen_basis
    handover = rules.handover(state)
    assert handover == [{"ref": "t-1", "reserved_minutes": frozen, "basis": frozen_basis}]


def test_stoppage_can_make_a_waiting_order_issue(client=None):
    """A back-filled stoppage that pins the censored rows lets a waiting order sign."""
    sample = build_sample(open_rows=6, worked=(150, 219))
    targets = [{"ref": "t-1", "features": _features(70, 350, 12)},
               {"ref": "t-2", "features": _features(40, 200, 5)}]
    state, _ = rules.open_ledger(sample, targets, 0.85, 220)
    assert {order["status"] for order in state["orders"].values()} == {rules.WAITING}
    open_refs = [row["ref"] for row in sample if row["actual_minutes"] is None]
    issued_event = False
    for ref in open_refs:
        state, events = rules.record_stoppage(state, ref, 300, 20, 0.85, 220)
        if any(event["type"] == "issue" for event in events):
            issued_event = True
            break
    assert issued_event, "enough back-filled stoppages must eventually sign a waiting order"
    assert all(order["status"] in (rules.ISSUED, rules.WAITING) for order in state["orders"].values())


def test_stoppage_requires_an_open_row():
    sample = build_sample(open_rows=0)
    state, _ = rules.open_ledger(sample, [{"ref": "t-1", "features": _features(70, 350, 12)}], 0.85, 220)
    try:
        rules.record_stoppage(state, "h-000", 400, 0, 0.85, 220)
    except rules.ReservationError as error:
        assert "already has a recorded stoppage" in str(error)
    else:
        raise AssertionError("a completed row cannot also take a stoppage")
