"""Sleeper-replacement reservation ledger: open, back-fill, accept, hand over.

Every write runs in one transaction holding a per-ledger row lock, reloads the
whole ledger, applies the pure rules in :mod:`src.domain.reservations`, then
persists the result.  A late stoppage back-fill takes the next ledger sequence
inside that same lock, so a back-fill and an acceptance that race are decided in
the order they were recorded — whichever commits first fixes the sequence, and
the next request loads the already-updated state.
"""
from src.database import pool
from src.domain import reservations as rules
from src.errors import Problem
from src.models import audit, reservations as store


def _features(row):
    return {
        "sleeper_count": row["sleeper_count"],
        "haul_distance_m": float(row["haul_distance_m"]),
        "water_depth_cm": float(row["water_depth_cm"]),
    }


def _sample_rows(rows):
    return [
        {
            "ref": row["ref"],
            "features": _features(row),
            "worked_minutes": row["worked_minutes"],
            "actual_minutes": row["actual_minutes"],
        }
        for row in rows
    ]


def _state(rows, sample):
    state = {"sample": sample, "orders": {}}
    for row in rows:
        state["orders"][row["ref"]] = {
            "ref": row["ref"],
            "features": _features(row),
            "status": row["status"],
            "reserved_minutes": row["reserved_minutes"],
            "signed_tier": row["signed_tier"],
            "revision": row["revision"],
            "basis": row["basis"],
            "accepted_tier": row["accepted_tier"],
            "accepted_basis": row["accepted_basis"],
            "accepted_key": row["accepted_key"],
        }
    return state


def _lock(conn, ledger_id):
    ledger = store.retrieve_ledger(conn, ledger_id, lock=True)
    if ledger is None:
        raise Problem(404, "ledger_missing", "Reservation ledger was not found.")
    return ledger


def _view(conn, ledger, orders=None):
    orders = orders if orders is not None else store.orders(conn, ledger["id"])
    rows = [_order_view(row) for row in orders]
    handover = sorted(
        (
            {"ref": row["ref"], "reserved_minutes": row["accepted_tier"], "basis": row["accepted_basis"]}
            for row in rows if row["status"] == rules.ACCEPTED
        ),
        key=lambda item: item["ref"],
    )
    return {
        "id": ledger["id"],
        "name": ledger["name"],
        "target_quantile": float(ledger["target_quantile"]),
        "work_limit_minutes": ledger["work_limit_minutes"],
        "created_at": ledger["created_at"],
        "orders": rows,
        "handover": handover,
    }


def _order_view(row):
    return {
        "ref": row["ref"],
        "status": row["status"],
        "reserved_minutes": row["reserved_minutes"],
        "signed_tier": row["signed_tier"],
        "revision": row["revision"],
        "basis": row["basis"],
        "accepted_tier": row["accepted_tier"],
        "accepted_basis": row["accepted_basis"],
    }


def _record_events(conn, ledger_id, actor_id, events, request_key=None):
    """Append a batch of ledger events; only the first carries the request key.

    The per-ledger unique key must land on exactly one event so a retried write
    is recognised, while a single stoppage can still fan out into several
    ``pause``/``issue``/``resign``/``wait`` events under one sequence.
    """
    sequence = store.next_sequence(conn, ledger_id)
    for index, event in enumerate(events):
        store.record_event(
            conn, ledger_id, sequence, event["type"], actor_id, event["payload"],
            order_ref=event.get("order_ref"),
            request_key=request_key if index == 0 else None,
        )
        sequence += 1


def _event_audit(conn, actor_id, action, ledger_id, details):
    audit.record(conn, actor_id, action, str(ledger_id), details)


def _target_features(order):
    return {
        "sleeper_count": order.sleeper_count,
        "haul_distance_m": order.haul_distance_m,
        "water_depth_cm": order.water_depth_cm,
    }


def open_ledger(data, actor_id, request_key):
    sample = [row.model_dump() for row in data.sample]
    domain_sample = [
        {"ref": row["ref"], "features": {
            "sleeper_count": row["sleeper_count"], "haul_distance_m": row["haul_distance_m"],
            "water_depth_cm": row["water_depth_cm"],
        }, "worked_minutes": row["worked_minutes"], "actual_minutes": row["actual_minutes"]}
        for row in sample
    ]
    targets = [{"ref": order.ref, "features": _target_features(order)} for order in data.orders]
    try:
        # Fit once before persisting so a bad sample never leaves a half-open ledger.
        state, events = rules.open_ledger(
            domain_sample, targets, data.target_quantile, data.work_limit_minutes,
        )
    except rules.ReservationError as error:
        raise Problem(422, "ledger_invalid", str(error)) from None

    with pool.connection() as conn:
        existing = store.by_name(conn, data.name)
        if existing is not None:
            return _view(conn, existing)
        ledger = store.insert_ledger(conn, data.name, data.target_quantile, data.work_limit_minutes, actor_id)
        if ledger is None:
            return _view(conn, store.by_name(conn, data.name))

        store.insert_sample(conn, ledger["id"], sample)
        for order in state["orders"].values():
            store.insert_order(conn, ledger["id"], order["ref"], order["features"],
                               order["status"], order["basis"])
        _record_events(conn, ledger["id"], actor_id, events)
        _event_audit(conn, actor_id, "reservation.opened", ledger["id"],
                     {"orders": len(state["orders"]), "sample": len(sample)})
        return _view(conn, ledger)


def _keyed_event(conn, ledger_id, request_key, expected_type, expected_ref):
    """Resolve an idempotency key to its prior event.

    A key may only replay the operation that first claimed it.  Reusing a key for
    a different order or a different operation is a conflict, not a silent replay.
    """
    if request_key is None:
        return None
    prior = store.event_by_key(conn, ledger_id, request_key)
    if prior is None:
        return None
    if prior["event_type"] != expected_type or prior["order_ref"] != expected_ref:
        raise Problem(409, "request_key_conflict", "This idempotency key belongs to another operation.")
    return prior


def record_stoppage(ledger_id, ref, data, actor_id, request_key):
    with pool.connection() as conn:
        ledger = _lock(conn, ledger_id)
        if _keyed_event(conn, ledger_id, request_key, "stoppage", ref) is not None:
            return _view(conn, ledger)
        sample = _sample_rows(store.sample(conn, ledger_id, lock=True))
        if not any(row["ref"] == ref for row in sample):
            raise Problem(404, "sample_row_missing", "That order is not an open sample row.")
        state = _state(store.orders(conn, ledger_id, lock=True), sample)
        try:
            state, events = rules.record_stoppage(
                state, ref, data.reported_minutes, data.misreported_minutes,
                float(ledger["target_quantile"]), ledger["work_limit_minutes"],
            )
        except rules.ReservationError as error:
            raise Problem(409, "stoppage_rejected", str(error)) from None
        corrected = next(row for row in state["sample"] if row["ref"] == ref)["actual_minutes"]
        store.update_sample_actual(conn, ledger_id, ref, corrected)
        for order in state["orders"].values():
            store.save_order(conn, ledger_id, order)
        _record_events(conn, ledger_id, actor_id, events, request_key)
        _event_audit(conn, actor_id, "reservation.stoppage", ledger_id, {"ref": ref})
        return _view(conn, ledger)


def accept(ledger_id, ref, data, actor_id, request_key):
    with pool.connection() as conn:
        ledger = _lock(conn, ledger_id)
        if _keyed_event(conn, ledger_id, request_key, "accept", ref) is not None:
            return _view(conn, ledger)
        sample = _sample_rows(store.sample(conn, ledger_id))
        state = _state(store.orders(conn, ledger_id, lock=True), sample)
        try:
            state, event = rules.accept(state, ref, request_key)
        except rules.ReservationError as error:
            status = 404 if "was not found" in str(error) else 409
            raise Problem(status, "accept_rejected", str(error)) from None
        if event is None:
            # Same key retried: no second occupation, re-read the frozen order.
            return _view(conn, ledger)
        store.save_order(conn, ledger_id, state["orders"][ref])
        _record_events(conn, ledger_id, actor_id, [event], request_key)
        _event_audit(conn, actor_id, "reservation.accepted", ledger_id,
                     {"ref": ref, "tier": event["payload"]["tier"]})
        return _view(conn, ledger)


def detail(ledger_id):
    with pool.connection() as conn:
        ledger = store.retrieve_ledger(conn, ledger_id)
        if ledger is None:
            raise Problem(404, "ledger_missing", "Reservation ledger was not found.")
        return _view(conn, ledger)


def list_ledgers(limit, offset):
    with pool.connection() as conn:
        return store.latest_ledgers(conn, limit, offset)


def events(ledger_id, limit, offset):
    with pool.connection() as conn:
        ledger = store.retrieve_ledger(conn, ledger_id)
        if ledger is None:
            raise Problem(404, "ledger_missing", "Reservation ledger was not found.")
        total = store.next_sequence(conn, ledger_id) - 1
        return {"ledger_id": ledger_id, "total": total, "offset": offset,
                "items": store.events(conn, ledger_id, limit, offset)}
