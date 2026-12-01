"""Test fixtures: run against a real PostgreSQL and a fake Redis.

Environment:
- DATABASE_URL  default postgresql://lab:lab@127.0.0.1:15432/lab
- REDIS_URL     any value; runtime Redis is replaced by a fakeredis double
- JWT_SECRET    at least 32 characters
"""
import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

os.environ.setdefault("DATABASE_URL", "postgresql://lab:lab@127.0.0.1:15432/lab")
os.environ.setdefault("REDIS_URL", "redis://localhost:6399/0")
os.environ.setdefault("JWT_SECRET", "0123456789abcdef0123456789abcdef0123456789abcdef")
os.environ.setdefault("TOKEN_SECONDS", "3600")
os.environ.setdefault("SEED_DEMO", "false")
os.environ.setdefault("DEMO_PASSWORD", "Local-track-2026!")

import fakeredis  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import src.cache as cache_mod  # noqa: E402
from src.app import app  # noqa: E402
from src.database import migrate, pool  # noqa: E402

_fake = fakeredis.FakeRedis.from_url(os.environ["REDIS_URL"], decode_responses=False)
cache_mod.client = _fake

_BASE_TABLES = (
    "audit_events", "reviews", "runs", "datasets", "users",
    "reservation_events", "reservation_orders", "reservation_samples", "reservation_ledgers",
)


@pytest.fixture(scope="session", autouse=True)
def _schema():
    pool.open(wait=True)
    migrate()
    yield
    pool.close()


@pytest.fixture()
def clean_db():
    with pool.connection() as conn:
        for table in _BASE_TABLES:
            conn.execute(f"TRUNCATE TABLE {table} RESTART IDENTITY CASCADE")
    _fake.flushall()
    yield


@pytest.fixture()
def client():
    return TestClient(app, raise_server_exceptions=True)


@pytest.fixture()
def make_user():
    from src.models import users
    from src.security import issue_token, password_digest

    created = {}

    def _make(username, role):
        if username in created:
            return created[username]
        with pool.connection() as conn:
            users.insert(conn, username, role, password_digest("Local-track-2026!"))
            user = users.by_username(conn, username)
        token = issue_token(str(user["id"]))
        created[username] = (user, {"Authorization": f"Bearer {token}"})
        return created[username]

    return _make
