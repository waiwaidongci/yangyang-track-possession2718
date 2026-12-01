from uuid import uuid4

from psycopg.types.json import Jsonb


LEDGER_SUMMARY = "id, name, target_quantile, work_limit_minutes, created_by, created_at"
ORDER_COLUMNS = (
    "ledger_id, ref, sleeper_count, haul_distance_m, water_depth_cm, status, "
    "reserved_minutes, signed_tier, revision, basis, accepted_tier, accepted_basis, accepted_key"
)


def insert_ledger(conn, name, target_quantile, work_limit_minutes, actor_id):
    return conn.execute(
        f"""INSERT INTO reservation_ledgers(id,name,target_quantile,work_limit_minutes,created_by)
        VALUES (%s,%s,%s,%s,%s) ON CONFLICT(name) DO NOTHING RETURNING {LEDGER_SUMMARY}""",
        (uuid4(), name, target_quantile, work_limit_minutes, actor_id),
    ).fetchone()


def retrieve_ledger(conn, ledger_id, lock=False):
    statement = "SELECT * FROM reservation_ledgers WHERE id=%s"
    if lock:
        statement += " FOR UPDATE"
    return conn.execute(statement, (ledger_id,)).fetchone()


def by_name(conn, name):
    return conn.execute(f"SELECT {LEDGER_SUMMARY} FROM reservation_ledgers WHERE name=%s", (name,)).fetchone()


def latest_ledgers(conn, limit, offset):
    return conn.execute(
        f"SELECT {LEDGER_SUMMARY} FROM reservation_ledgers ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()


def insert_sample(conn, ledger_id, rows):
    with conn.cursor() as cursor:
        cursor.executemany(
            """INSERT INTO reservation_samples(ledger_id,ref,sleeper_count,haul_distance_m,
            water_depth_cm,worked_minutes,actual_minutes) VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            [
                (ledger_id, row["ref"], row["sleeper_count"], row["haul_distance_m"],
                 row["water_depth_cm"], row.get("worked_minutes"), row.get("actual_minutes"))
                for row in rows
            ],
        )


def sample(conn, ledger_id, lock=False):
    statement = (
        "SELECT ref, sleeper_count, haul_distance_m, water_depth_cm, worked_minutes, actual_minutes "
        "FROM reservation_samples WHERE ledger_id=%s ORDER BY ref"
    )
    if lock:
        statement += " FOR UPDATE"
    return conn.execute(statement, (ledger_id,)).fetchall()


def update_sample_actual(conn, ledger_id, ref, actual):
    return conn.execute(
        "UPDATE reservation_samples SET actual_minutes=%s WHERE ledger_id=%s AND ref=%s", (actual, ledger_id, ref),
    ).rowcount


def insert_order(conn, ledger_id, ref, features, status, basis):
    conn.execute(
        """INSERT INTO reservation_orders(ledger_id,ref,sleeper_count,haul_distance_m,water_depth_cm,
        status,reserved_minutes,signed_tier,revision,basis)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (ledger_id, ref, features["sleeper_count"], features["haul_distance_m"],
         features["water_depth_cm"], status, basis.get("reserved_minutes"),
         basis.get("reserved_minutes"), 1 if basis.get("reserved_minutes") is not None else 0, Jsonb(basis)),
    )


def orders(conn, ledger_id, lock=False):
    statement = f"SELECT {ORDER_COLUMNS} FROM reservation_orders WHERE ledger_id=%s ORDER BY ref"
    if lock:
        statement += " FOR UPDATE"
    return conn.execute(statement, (ledger_id,)).fetchall()


def order(conn, ledger_id, ref, lock=False):
    statement = f"SELECT {ORDER_COLUMNS} FROM reservation_orders WHERE ledger_id=%s AND ref=%s"
    if lock:
        statement += " FOR UPDATE"
    return conn.execute(statement, (ledger_id, ref)).fetchone()


def save_order(conn, ledger_id, order):
    conn.execute(
        """UPDATE reservation_orders SET status=%s, reserved_minutes=%s, signed_tier=%s, revision=%s,
        basis=%s, accepted_tier=%s, accepted_basis=%s, accepted_key=%s,
        accepted_at=CASE WHEN %s::integer IS NULL THEN NULL ELSE COALESCE(accepted_at, now()) END
        WHERE ledger_id=%s AND ref=%s""",
        (order["status"], order["reserved_minutes"], order["signed_tier"], order["revision"],
         Jsonb(order["basis"]) if order["basis"] is not None else None,
         order["accepted_tier"], Jsonb(order["accepted_basis"]) if order["accepted_basis"] is not None else None,
         order["accepted_key"], order["accepted_tier"], ledger_id, order["ref"]),
    )


def next_sequence(conn, ledger_id):
    row = conn.execute(
        "SELECT COALESCE(MAX(sequence), 0) + 1 AS seq FROM reservation_events WHERE ledger_id=%s", (ledger_id,),
    ).fetchone()
    return int(row["seq"])


def record_event(conn, ledger_id, sequence, event_type, actor_id, payload, order_ref=None, request_key=None):
    conn.execute(
        """INSERT INTO reservation_events(ledger_id,sequence,event_type,order_ref,request_key,actor_id,payload)
        VALUES (%s,%s,%s,%s,%s,%s,%s)""",
        (ledger_id, sequence, event_type, order_ref, request_key, actor_id, Jsonb(payload)),
    )


def event_by_key(conn, ledger_id, request_key):
    if request_key is None:
        return None
    return conn.execute(
        "SELECT * FROM reservation_events WHERE ledger_id=%s AND request_key=%s", (ledger_id, request_key),
    ).fetchone()


def events(conn, ledger_id, limit, offset):
    return conn.execute(
        """SELECT e.sequence, e.event_type, e.order_ref, e.request_key, e.payload, e.created_at,
        u.username AS actor FROM reservation_events e LEFT JOIN users u ON u.id=e.actor_id
        WHERE e.ledger_id=%s ORDER BY e.sequence LIMIT %s OFFSET %s""",
        (ledger_id, limit, offset),
    ).fetchall()
