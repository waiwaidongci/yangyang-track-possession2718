"""End-to-end reservation ledger through the HTTP API and PostgreSQL.

Covers opening a ledger from a censored sample, accepting a stable order with
retry safety, a late stoppage back-fill that pauses and re-estimates the open
orders, and handover reading the frozen accepted tier.
"""
import numpy as np
import pytest

from src.database import pool


def _features(sleepers, haul, water):
    return {"sleeper_count": sleepers, "haul_distance_m": haul, "water_depth_cm": water}


def _sample(open_rows=8, worked=(190, 219), seed=559):
    rng = np.random.default_rng(seed)
    rows = []
    for index in range(80):
        sleepers = int(rng.integers(15, 160))
        haul = float(rng.uniform(60, 850))
        water = float(rng.uniform(0, 34))
        minutes = 14 + 1.19 * sleepers + 0.048 * haul + 0.73 * water + rng.gamma(1.7, 8.0 + 0.25 * water)
        rows.append({"ref": f"h-{index:03d}", **_features(sleepers, haul, water),
                     "actual_minutes": round(minutes, 2)})
    for index in rng.choice(80, open_rows, replace=False) if open_rows else []:
        rows[index]["actual_minutes"] = None
        rows[index]["worked_minutes"] = round(float(rng.uniform(*worked)), 2)
    return rows


def _payload(orders, sample=None):
    return {"name": "night-shift-reservations", "sample": sample or _sample(),
            "orders": [{"ref": ref, **feat} for ref, feat in orders]}


@pytest.fixture()
def analyst(make_user):
    return make_user("analyst", "analyst")[1]


def _open(client, headers, payload):
    resp = client.post("/api/sleeper-work-orders/reservations", json=payload, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_open_and_hand_over_a_stable_order(client, clean_db, analyst):
    body = _open(client, analyst, _payload([("t-1", _features(70, 350, 12)),
                                            ("t-2", _features(40, 200, 5))]))
    issued = {order["ref"]: order for order in body["orders"]}
    assert issued["t-1"]["status"] == "issued"
    assert issued["t-1"]["reserved_minutes"] % 5 == 0
    assert body["handover"] == []

    resp = client.post(f"/api/sleeper-work-orders/reservations/{body['id']}/orders/t-1/accept",
                       json={"note": "crew takes the reserved window"},
                       headers={**analyst, "Idempotency-Key": "k1"})
    assert resp.status_code == 200, resp.text
    accepted = {order["ref"]: order for order in resp.json()["orders"]}
    assert accepted["t-1"]["status"] == "accepted"
    assert accepted["t-1"]["accepted_tier"] == issued["t-1"]["reserved_minutes"]
    assert resp.json()["handover"][0]["reserved_minutes"] == accepted["t-1"]["accepted_tier"]

    # Retrying with the same key returns the same frozen tier without a second occupation.
    retry = client.post(f"/api/sleeper-work-orders/reservations/{body['id']}/orders/t-1/accept",
                        json={"note": "crew takes the reserved window"},
                        headers={**analyst, "Idempotency-Key": "k1"})
    assert retry.status_code == 200
    assert retry.json()["handover"][0]["reserved_minutes"] == accepted["t-1"]["accepted_tier"]
    with pool.connection() as conn:
        count = conn.execute(
            "SELECT count(*) AS n FROM reservation_events WHERE ledger_id=%s AND event_type='accept'",
            (body["id"],),
        ).fetchone()
    assert count["n"] == 1


def test_accept_with_a_new_key_after_acceptance_is_conflict(client, clean_db, analyst):
    body = _open(client, analyst, _payload([("t-1", _features(70, 350, 12))]))
    url = f"/api/sleeper-work-orders/reservations/{body['id']}/orders/t-1/accept"
    assert client.post(url, json={"note": "first crew takes it"}, headers={**analyst, "Idempotency-Key": "k1"}).status_code == 200
    conflict = client.post(url, json={"note": "second crew tries too"}, headers={**analyst, "Idempotency-Key": "k2"})
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "accept_rejected"


def test_late_stoppage_backfill_pauses_and_reestimates(client, clean_db, analyst):
    payload = _payload([("t-1", _features(70, 350, 12)), ("t-2", _features(40, 200, 5))])
    open_ref = next(row["ref"] for row in payload["sample"] if row["actual_minutes"] is None)
    body = _open(client, analyst, payload)
    # Accept one order so we can prove it is frozen through the re-estimate.
    frozen = client.post(f"/api/sleeper-work-orders/reservations/{body['id']}/orders/t-1/accept",
                         json={"note": "take before the stoppage lands"},
                         headers={**analyst, "Idempotency-Key": "k1"}).json()
    frozen_tier = next(o for o in frozen["orders"] if o["ref"] == "t-1")["accepted_tier"]

    resp = client.post(
        f"/api/sleeper-work-orders/reservations/{body['id']}/stoppages/{open_ref}",
        json={"reported_minutes": 300, "misreported_minutes": 25},
        headers={**analyst, "Idempotency-Key": "s1"},
    )
    assert resp.status_code == 200, resp.text
    after = resp.json()
    t1 = next(o for o in after["orders"] if o["ref"] == "t-1")
    assert t1["status"] == "accepted"
    assert t1["accepted_tier"] == frozen_tier
    assert after["handover"][0]["reserved_minutes"] == frozen_tier
    # The other order was re-estimated: it must be issued or waiting, never paused or accepted.
    t2 = next(o for o in after["orders"] if o["ref"] == "t-2")
    assert t2["status"] in ("issued", "waiting")

    ledger = client.get(f"/api/sleeper-work-orders/reservations/{body['id']}/events", headers=analyst).json()
    kinds = [item["event_type"] for item in ledger["items"]]
    assert "stoppage" in kinds and "pause" in kinds


def test_backfill_retry_by_key_is_idempotent(client, clean_db, analyst):
    payload = _payload([("t-1", _features(70, 350, 12))])
    open_ref = next(row["ref"] for row in payload["sample"] if row["actual_minutes"] is None)
    body = _open(client, analyst, payload)
    url = f"/api/sleeper-work-orders/reservations/{body['id']}/stoppages/{open_ref}"
    first = client.post(url, json={"reported_minutes": 300, "misreported_minutes": 25},
                        headers={**analyst, "Idempotency-Key": "s1"})
    assert first.status_code == 200
    second = client.post(url, json={"reported_minutes": 300, "misreported_minutes": 25},
                         headers={**analyst, "Idempotency-Key": "s1"})
    assert second.status_code == 200
    with pool.connection() as conn:
        count = conn.execute(
            "SELECT count(*) AS n FROM reservation_events WHERE ledger_id=%s AND event_type='stoppage'",
            (body["id"],),
        ).fetchone()
    assert count["n"] == 1


def test_reader_cannot_open_a_ledger(client, clean_db, make_user):
    reader = make_user("reader", "reader")[1]
    resp = client.post("/api/sleeper-work-orders/reservations",
                       json=_payload([("t-1", _features(70, 350, 12))]), headers=reader)
    assert resp.status_code == 403


def test_reused_key_across_operations_is_conflict(client, clean_db, analyst):
    payload = _payload([("t-1", _features(70, 350, 12))])
    open_ref = next(row["ref"] for row in payload["sample"] if row["actual_minutes"] is None)
    body = _open(client, analyst, payload)
    headers = {**analyst, "Idempotency-Key": "shared"}
    first = client.post(f"/api/sleeper-work-orders/reservations/{body['id']}/stoppages/{open_ref}",
                        json={"reported_minutes": 300, "misreported_minutes": 25}, headers=headers)
    assert first.status_code == 200
    # The same key on an accept for another order must not silently replay the stoppage.
    conflict = client.post(f"/api/sleeper-work-orders/reservations/{body['id']}/orders/t-1/accept",
                           json={"note": "takes the same idempotency key"}, headers=headers)
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "request_key_conflict"


def test_reopening_the_same_name_returns_the_same_ledger(client, clean_db, analyst):
    payload = _payload([("t-1", _features(70, 350, 12))])
    first = _open(client, analyst, payload)
    second = client.post("/api/sleeper-work-orders/reservations", json=payload, headers=analyst).json()
    assert second["id"] == first["id"]
    assert len(second["orders"]) == 1


def test_accepted_at_is_frozen_through_a_later_stoppage(client, clean_db, analyst):
    payload = _payload([("t-1", _features(70, 350, 12))])
    open_ref = next(row["ref"] for row in payload["sample"] if row["actual_minutes"] is None)
    body = _open(client, analyst, payload)
    accept_url = f"/api/sleeper-work-orders/reservations/{body['id']}/orders/t-1/accept"
    accepted = client.post(accept_url, json={"note": "take it early enough"},
                           headers={**analyst, "Idempotency-Key": "k1"}).json()
    with pool.connection() as conn:
        first = conn.execute(
            "SELECT accepted_at FROM reservation_orders WHERE ledger_id=%s AND ref='t-1'", (body["id"],),
        ).fetchone()["accepted_at"]
    assert first is not None
    client.post(f"/api/sleeper-work-orders/reservations/{body['id']}/stoppages/{open_ref}",
                json={"reported_minutes": 300, "misreported_minutes": 25},
                headers={**analyst, "Idempotency-Key": "s1"})
    with pool.connection() as conn:
        second = conn.execute(
            "SELECT accepted_at FROM reservation_orders WHERE ledger_id=%s AND ref='t-1'", (body["id"],),
        ).fetchone()["accepted_at"]
    assert second == first


def test_list_and_detail_read_back(client, clean_db, analyst):
    body = _open(client, analyst, _payload([("t-1", _features(70, 350, 12))]))
    listed = client.get("/api/sleeper-work-orders/reservations", headers=analyst).json()
    assert any(item["id"] == body["id"] for item in listed)
    detail = client.get(f"/api/sleeper-work-orders/reservations/{body['id']}", headers=analyst).json()
    assert detail["name"] == "night-shift-reservations"
    assert detail["orders"][0]["basis"]["booking_increment_minutes"] == 5
