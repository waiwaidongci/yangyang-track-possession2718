"""In-memory ledger for sleeper-replacement reservations (换枕单).

The service loads the ledger from PostgreSQL, applies the rules below and writes
the result back inside one transaction guarded by a row lock.  Keeping the state
machine pure lets every handoff rule be exercised without a database.

Lifecycle of one replacement order::

    waiting --(tier stable)--> issued --(accepted)--> accepted
       ^                         |  ^
       |                         |  |
       +----(undetermined)-------+  +--(same tier)---- paused
                                    +--(new tier)----- issued (re-signed)

* ``issued``   the reserved tier is stable and the order may be taken.
* ``waiting``  some possible completion still lands on a different tier.
* ``paused``   a late stoppage was back-filled; the order is suspended until the
               re-estimate decides whether it resumes, re-signs or keeps waiting.
* ``accepted`` the crew took the order; its tier is frozen for handover.
"""
from src.domain import occupancy


WAITING = "waiting"
ISSUED = "issued"
PAUSED = "paused"
ACCEPTED = "accepted"

STATUSES = (WAITING, ISSUED, PAUSED, ACCEPTED)


class ReservationError(ValueError):
    """A ledger operation is not valid for the current state."""


def _order(ref, features):
    return {
        "ref": ref,
        "features": dict(features),
        "status": WAITING,
        "reserved_minutes": None,
        "basis": None,
        "signed_tier": None,
        "revision": 0,
        "accepted_tier": None,
        "accepted_basis": None,
        "accepted_key": None,
    }


def _event(kind, ref, **payload):
    return {"type": kind, "order_ref": ref, "payload": payload}


def _model(sample, target_quantile, work_limit_minutes):
    try:
        return occupancy.CensoredModel.fit(sample, target_quantile, work_limit_minutes)
    except occupancy.OccupancyError as error:
        raise ReservationError(str(error)) from None


def _settle(order, basis):
    """Apply one estimate to a not-yet-accepted order and return the event kind."""
    order["basis"] = basis
    tier = basis["reserved_minutes"]
    if not basis["determined"]:
        order["status"] = WAITING
        order["reserved_minutes"] = None
        return "wait"
    if order["signed_tier"] is None:
        order["status"] = ISSUED
        order["reserved_minutes"] = tier
        order["signed_tier"] = tier
        order["revision"] += 1
        return "issue"
    if tier == order["signed_tier"]:
        order["status"] = ISSUED
        order["reserved_minutes"] = tier
        return "resume"
    previous = order["signed_tier"]
    order["status"] = ISSUED
    order["reserved_minutes"] = tier
    order["signed_tier"] = tier
    order["revision"] += 1
    return "resign", previous


def open_ledger(sample, orders, target_quantile, work_limit_minutes):
    """Fit the first estimate and issue or defer each replacement order."""
    if not orders:
        raise ReservationError("A ledger needs at least one replacement order.")
    if len({order["ref"] for order in orders}) != len(orders):
        raise ReservationError("Replacement order references must be unique.")
    model = _model(sample, target_quantile, work_limit_minutes)
    state = {"orders": {}, "sample": [dict(row) for row in sample]}
    events = []
    for item in orders:
        order = _order(item["ref"], item["features"])
        basis = model.predict(order["features"])
        outcome = _settle(order, basis)
        if isinstance(outcome, tuple):
            kind, previous = outcome
            events.append(_event("resign", order["ref"], previous_tier=previous,
                                 tier=order["signed_tier"], revision=order["revision"]))
        elif outcome == "issue":
            events.append(_event("issue", order["ref"], tier=order["signed_tier"],
                                 revision=order["revision"]))
        else:
            events.append(_event("wait", order["ref"], basis=basis))
        state["orders"][order["ref"]] = order
    return state, events


def _open_row(state, ref):
    for row in state["sample"]:
        if row["ref"] == ref:
            return row
    return None


def record_stoppage(state, ref, reported_actual, misreported_minutes, target_quantile, work_limit_minutes):
    """Back-fill a late stoppage, then pause and re-estimate every open order.

    The corrected actual replaces the open row, all not-yet-accepted orders are
    paused (suspended from acceptance), and the sample is re-estimated: a stable
    tier resumes, a changed tier re-signs, an undetermined tier keeps waiting.
    Accepted orders are frozen and never touched.
    """
    row = _open_row(state, ref)
    if row is None:
        raise ReservationError(f"Open order {ref} is not part of this sample.")
    if row["actual_minutes"] is not None:
        raise ReservationError(f"Open order {ref} already has a recorded stoppage.")
    try:
        corrected = occupancy.deduct(reported_actual, row["worked_minutes"], misreported_minutes)
    except occupancy.OccupancyError as error:
        raise ReservationError(str(error)) from None
    row["actual_minutes"] = corrected
    if corrected < float(row["worked_minutes"]):
        # A stoppage cannot certify less work than the shift already saw.
        raise ReservationError("Corrected actual minutes fall below the minutes already worked.")

    events = [_event("stoppage", ref, reported_actual=round(float(reported_actual), 6),
                     misreported_minutes=round(float(misreported_minutes), 6),
                     corrected_minutes=round(corrected, 6))]

    for order in state["orders"].values():
        if order["status"] == ISSUED:
            order["status"] = PAUSED
            events.append(_event("pause", order["ref"], tier=order["reserved_minutes"]))

    model = _model(state["sample"], target_quantile, work_limit_minutes)
    for order in state["orders"].values():
        if order["status"] == ACCEPTED:
            continue
        basis = model.predict(order["features"])
        outcome = _settle(order, basis)
        if isinstance(outcome, tuple):
            kind, previous = outcome
            events.append(_event("resign", order["ref"], previous_tier=previous,
                                 tier=order["signed_tier"], revision=order["revision"]))
        elif outcome == "issue":
            events.append(_event("issue", order["ref"], tier=order["signed_tier"],
                                 revision=order["revision"]))
        elif outcome == "resume":
            events.append(_event("resume", order["ref"], tier=order["reserved_minutes"]))
        else:
            events.append(_event("wait", order["ref"], basis=basis))
    return state, events


def accept(state, ref, key=None):
    """Take a replacement order; the accepted tier and basis are frozen.

    Only an ``issued`` order can be taken.  A retry that reuses the accepted key
    returns the frozen order and its basis without occupying it twice.
    """
    order = state["orders"].get(ref)
    if order is None:
        raise ReservationError(f"Replacement order {ref} was not found.")
    if order["status"] == ACCEPTED:
        if key is not None and key == order["accepted_key"]:
            return state, None
        raise ReservationError(f"Replacement order {ref} has already been accepted.")
    if order["status"] == WAITING:
        raise ReservationError(f"Replacement order {ref} has no stable tier yet.")
    if order["status"] == PAUSED:
        raise ReservationError(f"Replacement order {ref} is paused while the sample is re-estimated.")
    if order["reserved_minutes"] is None:
        raise ReservationError(f"Replacement order {ref} has no stable tier yet.")
    order["status"] = ACCEPTED
    order["accepted_tier"] = order["reserved_minutes"]
    order["accepted_basis"] = order["basis"]
    order["accepted_key"] = key
    return state, _event("accept", ref, tier=order["accepted_tier"], key=key)


def handover(state):
    """Accepted orders hand over at the tier frozen when they were taken."""
    rows = []
    for order in state["orders"].values():
        if order["status"] != ACCEPTED:
            continue
        rows.append({
            "ref": order["ref"],
            "reserved_minutes": order["accepted_tier"],
            "basis": order["accepted_basis"],
        })
    rows.sort(key=lambda row: row["ref"])
    return rows
