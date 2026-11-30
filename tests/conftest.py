"""RepoGuard test fixtures.

Every test gets an isolated SQLite store and a real two-commit Git repository, so
analysis, history and retrieval are exercised against real data without touching
the developer's local ``.repoguard`` database or calling external model APIs.
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

import server


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    store = tmp_path / ".repoguard"
    store.mkdir()
    monkeypatch.setattr(server, "DATA", store)
    monkeypatch.setattr(server, "DB", store / "history.sqlite3")
    server.jobs.clear()
    return store


@pytest.fixture(autouse=True)
def offline_embeddings(monkeypatch):
    """Deterministic local vectors: retrieval tests never need a remote model."""
    def vec(text: str) -> list[float]:
        digest = hashlib.sha256(text.encode("utf-8")).digest()[:16]
        return [byte / 255.0 for byte in digest]

    monkeypatch.setattr(server, "embedding", vec)
    monkeypatch.setattr(server, "embedding_batch", lambda texts: [vec(t) for t in texts])


@pytest.fixture
def git_repo(tmp_path):
    repo = tmp_path / "sample"
    repo.mkdir()

    def git(*args: str, check: bool = True):
        result = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True
        )
        if check and result.returncode:
            raise AssertionError(f"git {args} failed: {result.stderr}")
        return result

    def commit(message: str):
        git("add", ".")
        git("-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-qm", message)

    git("init", "-q")
    (repo / "app.py").write_text(
        "import helper\n\n"
        "def add(a, b):\n    return a + b\n\n"
        "def calculate():\n    return helper.twice(add(1, 2))\n",
        encoding="utf-8",
    )
    (repo / "helper.py").write_text("def twice(x):\n    return x * 2\n", encoding="utf-8")
    (repo / "graph.ts").write_text(
        "export function sum(a: number, b: number) { return a + b; }\n"
        "export function total() { return sum(1, 2); }\n",
        encoding="utf-8",
    )
    commit("init")
    base = git("rev-parse", "HEAD").stdout.strip()

    (repo / "app.py").write_text(
        "import helper\n\n"
        "def add(a, b):\n    return eval(a + b)\n\n"
        "def calculate():\n    return helper.twice(add(1, 2))\n",
        encoding="utf-8",
    )
    commit("introduce eval")
    return {"path": repo, "base": base, "git": git}
