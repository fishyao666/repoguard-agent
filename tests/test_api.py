"""FastAPI endpoint tests for RepoGuard."""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

import api
import server


@pytest.fixture
def client():
    with TestClient(api.app) as c:
        yield c


def wait_for_job(client, job_id, timeout_s=30):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        job = client.get(f"/api/job/{job_id}").json()
        if job["status"] != "running":
            return job
        time.sleep(0.1)
    raise AssertionError(f"job {job_id} did not finish")


def test_health_docs_and_openapi(client):
    assert client.get("/api/health").json()["ok"] is True
    assert client.get("/docs").status_code == 200
    paths = client.get("/openapi.json").json()["paths"]
    assert {"/api/analyze", "/api/health", "/api/report/{report_id}"} <= set(paths)


def test_config_reports_toolchain(client):
    body = client.get("/api/config").json()
    assert "tree_sitter_languages" in body
    assert isinstance(body["max_risk_score"], int)
    assert "typescript_toolchain" in body


def test_repo_endpoint_returns_git_info(client, git_repo):
    response = client.post("/api/repo", json={"path": str(git_repo["path"])})
    assert response.status_code == 200
    assert response.json()["name"] == "sample"


def test_repo_endpoint_rejects_bad_path(client, tmp_path):
    assert client.post("/api/repo", json={"path": str(tmp_path)}).status_code == 400


def test_history_and_metrics_on_empty_store(client):
    assert client.get("/api/history").json() == []
    metrics = client.get("/api/metrics").json()
    assert metrics["total"] == 0
    assert metrics["source"] == "local-analysis-history"


def test_analyze_job_report_flow(client, git_repo):
    launched = client.post(
        "/api/analyze",
        json={"repo": str(git_repo["path"]), "base": git_repo["base"], "head": "HEAD"},
    )
    assert launched.status_code == 202
    job_id = launched.json()["id"]
    job = wait_for_job(client, job_id)
    assert job["status"] == "completed", job

    report = client.get(f"/api/report/{job_id}").json()
    assert report["id"] == job_id
    assert client.get("/api/history").json()[0]["id"] == job_id

    metrics = client.get("/api/metrics").json()
    assert metrics["total"] == 1
    assert metrics["gate_pass_rate"] >= 0


def test_analyze_validates_inputs(client, git_repo):
    assert client.post(
        "/api/analyze", json={"repo": str(git_repo["path"]), "base": ""}
    ).status_code == 422  # Pydantic min_length
    assert client.post(
        "/api/analyze", json={"repo": str(git_repo["path"]), "base": "x", "head": ""}
    ).status_code == 400  # explicit revision check


def test_search_endpoint(client, git_repo):
    response = client.post(
        "/api/search",
        json={"repo": str(git_repo["path"]), "query": "calculate", "limit": 5},
    )
    assert response.status_code == 200
    assert isinstance(response.json(), list)


def test_search_validates_limit(client, git_repo):
    response = client.post(
        "/api/search",
        json={"repo": str(git_repo["path"]), "query": "x", "limit": 999},
    )
    assert response.status_code == 422


def test_missing_resources_return_404(client):
    assert client.get("/api/job/nope").status_code == 404
    assert client.get("/api/report/nope").status_code == 404
    assert client.post("/api/report/nope/publish", json={}).status_code == 404


def test_publish_without_token_is_not_a_500(client, git_repo, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    report = {
        "id": "pub1", "created_at": server.now(), "repo": str(git_repo["path"]),
        "branch": "main", "base": git_repo["base"], "head": "HEAD",
        "status": "completed", "risk": {"level": "low", "score": 0}, "gate": {},
    }
    server.save_report(report)
    response = client.post("/api/report/pub1/publish", json={})
    assert 400 <= response.status_code < 500
    assert "error" in response.json()


def test_static_ui_is_served(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "app.js" in response.text
