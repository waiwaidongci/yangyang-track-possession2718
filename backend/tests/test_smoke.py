"""Baseline smoke test proving the existing end-to-end workflow still runs."""
from src.database import pool
from src.domain.fixture import sample_rows
from src.models import datasets, users
from src.schemas.datasets import DatasetInput
from src.security import issue_token, password_digest
from src.services.compute import process_one
from src.services.datasets import prepare


def _token(conn, username, role):
    users.insert(conn, username, role, password_digest("Local-track-2026!"))
    user = users.by_username(conn, username)
    return issue_token(str(user["id"])), user


def test_existing_workflow_end_to_end(client, clean_db):
    with pool.connection() as conn:
        analyst_token, analyst = _token(conn, "analyst", "analyst")
        reviewer_token, _ = _token(conn, "reviewer", "reviewer")
    headers = {"Authorization": f"Bearer {analyst_token}"}

    rows, checksum = prepare(DatasetInput(name="track-possession-w40.csv", rows=sample_rows()))
    with pool.connection() as conn:
        dataset, _ = datasets.insert(conn, "track-possession-w40.csv", checksum, rows, analyst["id"])

    resp = client.post("/api/runs", json={"dataset_id": str(dataset["id"])}, headers=headers)
    assert resp.status_code == 202, resp.text
    run_id = resp.json()["id"]

    assert process_one() is True
    body = client.get(f"/api/runs/{run_id}", headers=headers).json()
    assert body["state"] == "succeeded", body
    assert body["report"]["handoff"]["metric"] == "pinball_holdout"

    eligible = body["report"]["handoff"]["eligible"]
    verdict = "approve" if eligible else "reject"
    reviewed = client.put(f"/api/runs/{run_id}/review",
                          json={"verdict": verdict, "note": "baseline smoke review note"},
                          headers={"Authorization": f"Bearer {reviewer_token}"})
    assert reviewed.status_code == 200, reviewed.text

    if eligible:
        release = client.get(f"/api/runs/{run_id}/release", headers=headers)
        assert release.status_code == 200
        assert release.json()["dataset_sha256"] == checksum
