"""End-to-end demo of the reservation ledger against the seeded roles.

Run inside the backend container after the demo seed:

    python -m scripts.reservation_demo

It opens a ledger from the deterministic fixture (the last few rows are left
open at handover so they enter as censored lower bounds), accepts a stable
order, back-fills one late stoppage, and prints the handover list.
"""
import json

from src.config import settings
from src.database import pool
from src.domain.fixture import sample_rows
from src.models import reservations as store, users
from src.schemas.reservations import AcceptInput, LedgerInput, StoppageInput
from src.services import reservations


OPEN_ROW_COUNT = 8


def _sample():
    """Fixture rows; a few near-cap orders are left open to become censored rows.

    Only rows whose true window is already close to the work-time cap are left
    open, so their worked lower bound nearly pins the reservation and the demo
    can sign a tier instead of deferring everything.
    """
    rows = sample_rows()
    candidates = [index for index, row in enumerate(rows) if 185 <= row["actual_minutes"] <= 219]
    open_indices = set(candidates[:OPEN_ROW_COUNT])
    sample = []
    for index, row in enumerate(rows):
        entry = {
            "ref": row["id"],
            "sleeper_count": row["sleeper_count"],
            "haul_distance_m": row["haul_distance_m"],
            "water_depth_cm": row["water_depth_cm"],
            "actual_minutes": row["actual_minutes"],
        }
        if index in open_indices:
            # Still open at handover: keep only the minutes already worked.
            entry["actual_minutes"] = None
            entry["worked_minutes"] = round(min(219.0, row["actual_minutes"] * 0.97), 2)
        sample.append(entry)
    return sample


def main():
    if len(settings.demo_password) < 12:
        raise RuntimeError("Set DEMO_PASSWORD before running the demo.")
    sample = _sample()
    # Two orders that stay stable under every completion in the fixture and one
    # whose reserve straddles a tier, to show a deferred order alongside signs.
    orders = [
        {"ref": "crew-a-101", "sleeper_count": 100, "haul_distance_m": 500.0, "water_depth_cm": 20.0},
        {"ref": "crew-b-204", "sleeper_count": 60, "haul_distance_m": 500.0, "water_depth_cm": 10.0},
        {"ref": "crew-c-307", "sleeper_count": 70, "haul_distance_m": 350.0, "water_depth_cm": 12.0},
    ]
    with pool.connection() as conn:
        analyst = users.by_username(conn, "analyst")
        existing = store.by_name(conn, "demo-reservations")
    if analyst is None:
        raise RuntimeError("Seed the demo accounts first.")

    if existing is not None:
        ledger = reservations.detail(str(existing["id"]))
    else:
        ledger = reservations.open_ledger(LedgerInput(name="demo-reservations", sample=sample, orders=orders),
                                          str(analyst["id"]), None)
    issued = next((order["ref"] for order in ledger["orders"] if order["status"] == "issued"), None)
    if issued:
        ledger = reservations.accept(str(ledger["id"]), issued, AcceptInput(note="crew takes the reserved window"),
                                     str(analyst["id"]), f"demo-accept-{issued}")
    open_ref = next(row["ref"] for row in sample if row["actual_minutes"] is None)
    try:
        ledger = reservations.record_stoppage(
            str(ledger["id"]), open_ref, StoppageInput(reported_minutes=280, misreported_minutes=20),
            str(analyst["id"]), f"demo-stoppage-{open_ref}",
        )
    except Exception as error:  # noqa: BLE001
        print(json.dumps({"note": f"stoppage demo skipped: {error}"}))
    print(json.dumps({
        "ledger_id": str(ledger["id"]),
        "orders": [{"ref": order["ref"], "status": order["status"],
                    "reserved_minutes": order["reserved_minutes"],
                    "accepted_tier": order["accepted_tier"]} for order in ledger["orders"]],
        "handover": ledger["handover"],
    }, indent=2))


if __name__ == "__main__":
    pool.open(wait=True)
    try:
        main()
    finally:
        pool.close()
