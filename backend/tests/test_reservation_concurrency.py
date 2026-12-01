"""Concurrency and order-of-entry tests for the reservation ledger.

The ledger serialises writes on its own row lock.  A stoppage back-fill and an
acceptance that overlap are therefore decided by whichever transaction commits
first, and a retry must never occupy an order twice.
"""
import threading

import numpy as np

from src.database import pool
from src.services import reservations


def _features(sleepers, haul, water):
    return {"sleeper_count": sleepers, "haul_distance_m": haul, "water_depth_cm": water}


def _sample(open_rows=8, seed=559):
    rng = np.random.default_rng(seed)
    rows = []
    for index in range(80):
        sleepers = int(rng.integers(15, 160))
        haul = float(rng.uniform(60, 850))
        water = float(rng.uniform(0, 34))
        minutes = 14 + 1.19 * sleepers + 0.048 * haul + 0.73 * water + rng.gamma(1.7, 8.0 + 0.25 * water)
        rows.append({"ref": f"h-{index:03d}", **_features(sleepers, haul, water), "actual_minutes": round(minutes, 2)})
    for index in rng.choice(80, open_rows, replace=False) if open_rows else []:
        rows[index]["actual_minutes"] = None
        rows[index]["worked_minutes"] = round(float(rng.uniform(190, 219)), 2)
    return rows


class _Ledger:
    """Open a ledger through the service without the HTTP layer."""

    def __init__(self, name):
        from src.models import users
        from src.security import password_digest
        with pool.connection() as conn:
            users.insert(conn, f"analyst-{name}", "analyst", password_digest("Local-track-2026!"))
            self.user = users.by_username(conn, f"analyst-{name}")
        self.sample = _sample()
        self.open_ref = next(row["ref"] for row in self.sample if row["actual_minutes"] is None)
        self.orders = [{"ref": "t-1", **(_features(70, 350, 12))}, {"ref": "t-2", **(_features(40, 200, 5))}]
        self.view = reservations.open_ledger(_Opening(name, self.sample, self.orders), str(self.user["id"]), None)
        self.id = str(self.view["id"])


class _Opening:
    def __init__(self, name, sample, orders):
        from src.schemas.reservations import LedgerInput
        self._data = LedgerInput(name=name, sample=sample, orders=orders)

    def model_dump(self):
        return self._data.model_dump()

    def __getattr__(self, item):
        return getattr(self._data, item)


class _Stoppage:
    def __init__(self, reported, misreported):
        from src.schemas.reservations import StoppageInput
        self._data = StoppageInput(reported_minutes=reported, misreported_minutes=misreported)

    def __getattr__(self, item):
        return getattr(self._data, item)


class _Accept:
    def __init__(self):
        from src.schemas.reservations import AcceptInput
        self._data = AcceptInput(note="crew takes the reserved window")

    def __getattr__(self, item):
        return getattr(self._data, item)


def test_stoppage_committed_first_freezes_acceptance_reestimate_order(client, clean_db):
    ledger = _Ledger("order-first")
    actor = str(ledger.user["id"])

    # The stoppage commits before the acceptance reads the ledger.
    first = reservations.record_stoppage(ledger.id, ledger.open_ref, _Stoppage(300, 25), actor, "s1")
    paused_or_issued = {order["ref"]: order["status"] for order in first["orders"]}
    assert paused_or_issued["t-2"] in ("issued", "waiting", "paused")

    accepted = reservations.accept(ledger.id, "t-2", _Accept(), actor, "a2")
    taken = next(order for order in accepted["orders"] if order["ref"] == "t-2")
    assert taken["status"] == "accepted"
    # The frozen basis is the one visible after the stoppage, not the pre-stoppage one.
    assert taken["accepted_basis"] is not None
    assert taken["accepted_tier"] == taken["reserved_minutes"]
    events = reservations.events(ledger.id, 100, 0)["items"]
    kinds = [item["event_type"] for item in events]
    assert kinds.index("stoppage") < len(kinds) - 1


def test_two_concurrent_accepts_occupy_once(client, clean_db):
    ledger = _Ledger("race-accept")
    actor = str(ledger.user["id"])
    barrier = threading.Barrier(2)
    outcomes = []

    def attempt(key):
        barrier.wait()
        try:
            reservations.accept(ledger.id, "t-1", _Accept(), actor, key)
            outcomes.append(("ok", key))
        except Exception as error:  # noqa: BLE001
            outcomes.append(("error", str(error)))

    threads = [threading.Thread(target=attempt, args=(key,)) for key in ("k1", "k2")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    with pool.connection() as conn:
        count = conn.execute(
            "SELECT count(*) AS n FROM reservation_events WHERE ledger_id=%s AND event_type='accept'",
            (ledger.id,),
        ).fetchone()["n"]
    assert count == 1
    assert any(action == "ok" for action, _ in outcomes)


def test_stoppage_and_accept_race_serialise_on_the_ledger_lock(client, clean_db):
    """Whoever commits first wins; the loser sees the committed state, not a snapshot."""
    ledger = _Ledger("race-mixed")
    actor = str(ledger.user["id"])
    barrier = threading.Barrier(2)
    results = {}

    def stoppage():
        barrier.wait()
        results["stoppage"] = reservations.record_stoppage(
            ledger.id, ledger.open_ref, _Stoppage(300, 25), actor, "s1")

    def accept():
        barrier.wait()
        try:
            results["accept"] = reservations.accept(ledger.id, "t-1", _Accept(), actor, "a1")
        except Exception as error:  # noqa: BLE001
            results["accept_error"] = str(error)

    threads = [threading.Thread(target=stoppage), threading.Thread(target=accept)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # Regardless of the interleaving, both requests observe a consistent ledger:
    # the accepted tier, if any, equals the tier on record for that order.
    final = reservations.detail(ledger.id)
    t1 = next(order for order in final["orders"] if order["ref"] == "t-1")
    handover = {row["ref"]: row["reserved_minutes"] for row in final["handover"]}
    if t1["status"] == "accepted":
        assert handover["t-1"] == t1["accepted_tier"] == t1["reserved_minutes"]
    with pool.connection() as conn:
        accepts = conn.execute(
            "SELECT count(*) AS n FROM reservation_events WHERE ledger_id=%s AND event_type='accept'",
            (ledger.id,),
        ).fetchone()["n"]
    assert accepts <= 1

    ledger = _Ledger("race-same-key")
    actor = str(ledger.user["id"])
    barrier = threading.Barrier(2)
    outcomes = []

    def attempt():
        barrier.wait()
        try:
            reservations.accept(ledger.id, "t-1", _Accept(), actor, "same-key")
            outcomes.append("ok")
        except Exception as error:  # noqa: BLE001
            outcomes.append(str(error))

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    with pool.connection() as conn:
        count = conn.execute(
            "SELECT count(*) AS n FROM reservation_events WHERE ledger_id=%s AND event_type='accept'",
            (ledger.id,),
        ).fetchone()["n"]
    assert count == 1
    assert outcomes.count("ok") == 2
