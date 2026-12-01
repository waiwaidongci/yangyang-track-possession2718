-- Reservation ledger for sleeper-replacement orders (换枕单).
--
-- A ledger samples completed rows (actual_minutes known) together with rows that
-- were still open at handover (worked_minutes is the lower bound).  Every write
-- goes through a single serialising advisory lock, and each admitted stoppage
-- takes the next ledger sequence, so back-fills and acceptances are adjudicated
-- strictly in the order they were recorded.
CREATE TABLE reservation_ledgers (
    id uuid PRIMARY KEY,
    name text NOT NULL UNIQUE,
    target_quantile numeric(6,4) NOT NULL CHECK (target_quantile BETWEEN 0.55 AND 0.95),
    work_limit_minutes integer NOT NULL CHECK (work_limit_minutes BETWEEN 5 AND 600),
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE reservation_samples (
    ledger_id uuid NOT NULL REFERENCES reservation_ledgers(id) ON DELETE CASCADE,
    ref text NOT NULL CHECK (char_length(ref) BETWEEN 1 AND 48),
    sleeper_count integer NOT NULL CHECK (sleeper_count BETWEEN 5 AND 250),
    haul_distance_m double precision NOT NULL CHECK (haul_distance_m BETWEEN 0 AND 1200),
    water_depth_cm double precision NOT NULL CHECK (water_depth_cm BETWEEN 0 AND 60),
    worked_minutes double precision CHECK (worked_minutes BETWEEN 5 AND 600),
    actual_minutes double precision CHECK (actual_minutes BETWEEN 5 AND 600),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (ledger_id, ref),
    CHECK (actual_minutes IS NOT NULL OR worked_minutes IS NOT NULL),
    CHECK (worked_minutes IS NULL OR actual_minutes IS NULL OR worked_minutes <= actual_minutes)
);
CREATE TABLE reservation_orders (
    ledger_id uuid NOT NULL REFERENCES reservation_ledgers(id) ON DELETE CASCADE,
    ref text NOT NULL CHECK (char_length(ref) BETWEEN 1 AND 48),
    sleeper_count integer NOT NULL CHECK (sleeper_count BETWEEN 5 AND 250),
    haul_distance_m double precision NOT NULL CHECK (haul_distance_m BETWEEN 0 AND 1200),
    water_depth_cm double precision NOT NULL CHECK (water_depth_cm BETWEEN 0 AND 60),
    status text NOT NULL CHECK (status IN ('waiting','issued','paused','accepted')),
    reserved_minutes integer CHECK (reserved_minutes IS NULL OR reserved_minutes BETWEEN 5 AND 600),
    signed_tier integer CHECK (signed_tier IS NULL OR signed_tier BETWEEN 5 AND 600),
    revision integer NOT NULL DEFAULT 0 CHECK (revision >= 0),
    basis jsonb,
    accepted_tier integer CHECK (accepted_tier IS NULL OR accepted_tier BETWEEN 5 AND 600),
    accepted_basis jsonb,
    accepted_key text,
    accepted_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (ledger_id, ref),
    CHECK ((status = 'accepted') = (accepted_tier IS NOT NULL AND accepted_at IS NOT NULL)),
    CHECK ((status IN ('issued','accepted')) = (reserved_minutes IS NOT NULL))
);
CREATE TABLE reservation_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ledger_id uuid NOT NULL REFERENCES reservation_ledgers(id) ON DELETE CASCADE,
    sequence bigint NOT NULL,
    event_type text NOT NULL,
    order_ref text,
    request_key text,
    actor_id uuid REFERENCES users(id),
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT reservation_events_seq_key UNIQUE (ledger_id, sequence),
    CONSTRAINT reservation_events_key_key UNIQUE (ledger_id, request_key)
);
CREATE INDEX reservation_ledgers_recent ON reservation_ledgers (created_at DESC, id DESC);
CREATE INDEX reservation_orders_status ON reservation_orders (ledger_id, status);
CREATE INDEX reservation_events_ledger ON reservation_events (ledger_id, sequence);
