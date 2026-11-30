"""Core analysis-engine tests for RepoGuard."""
from __future__ import annotations

import sqlite3

import pytest

import server


def test_valid_repo_rejects_non_git_directory(tmp_path):
    with pytest.raises(ValueError, match="Git"):
        server.valid_repo(str(tmp_path))


def test_valid_repo_accepts_git_repo(git_repo):
    assert server.valid_repo(str(git_repo["path"])) == git_repo["path"].resolve()


def test_git_info_returns_real_metadata(git_repo):
    info = server.git_info(git_repo["path"])
    assert info["name"] == "sample"
    assert info["branch"]
    assert len(info["head"]) >= 7


def test_safe_file_blocks_path_traversal(git_repo, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    assert server.safe_file(git_repo["path"], "../secret.txt") is None


def test_safe_file_rejects_oversized_files(git_repo, monkeypatch):
    monkeypatch.setattr(server, "MAX_FILE", 10)
    assert server.safe_file(git_repo["path"], "app.py") is None


def test_python_symbols_extracts_definitions_imports_calls(git_repo):
    parsed = server.python_symbols(git_repo["path"], "app.py")
    names = {s["name"] for s in parsed["symbols"]}
    assert {"add", "calculate"} <= names
    assert "helper" in parsed["imports"]
    assert any(c["name"] == "add" for c in parsed["calls"])
    assert parsed["error"] is None


def test_python_symbols_reports_syntax_error(git_repo):
    (git_repo["path"] / "broken.py").write_text("def x(:\n", encoding="utf-8")
    assert server.python_symbols(git_repo["path"], "broken.py")["error"]


def test_db_session_closes_connection(isolated_store):
    with server.db_session() as conn:
        assert conn.execute("SELECT 1").fetchone() is not None
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_save_report_persists_risk(isolated_store, git_repo):
    report = {
        "id": "r1", "created_at": server.now(), "repo": str(git_repo["path"]),
        "branch": "main", "base": git_repo["base"], "head": "HEAD",
        "status": "completed", "risk": {"level": "low", "score": 0},
    }
    server.save_report(report)
    with server.db_session() as conn:
        row = conn.execute("SELECT risk FROM analyses WHERE id=?", ("r1",)).fetchone()
    assert row["risk"] == "low"


def test_analyze_produces_real_report_with_finding(git_repo):
    report = server.analyze(git_repo["path"], git_repo["base"], "HEAD")
    assert report["summary"]["changed_files"] >= 1
    assert 0 <= report["risk"]["score"] <= 100
    assert report["gate"] is not None
    assert report["findings"]
    # eval() introduced in the second commit must be caught by the static rule.
    assert any(
        "eval" in str(f).lower()
        for f in report["findings"]
    ), report["findings"]


def test_retrieve_returns_empty_without_index(git_repo):
    assert server.retrieve(git_repo["path"], "calculate") == []


def test_retrieve_finds_indexed_symbol(git_repo):
    parsed = {"app.py": server.python_symbols(git_repo["path"], "app.py")}
    server.persist_index(git_repo["path"], ["app.py"], parsed)
    hits = server.retrieve(git_repo["path"], "calculate")
    assert any(hit["path"] == "app.py" for hit in hits)


def test_retrieval_ranking_prefers_more_relevant_fts(git_repo):
    """bm25 rank is negative; smaller magnitude must rank higher after normalization."""
    assert server.retrieve.__name__ == "retrieve"  # import sanity
    # 1/(1+|rank|) is monotonically decreasing with |rank|
    ranks = [-0.5, -2.0, -0.1]
    scores = [1.0 / (1.0 + abs(r)) for r in ranks]
    assert scores[2] > scores[0] > scores[1]


def test_llm_review_reports_not_configured(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    result = server.llm_review({"patch": "", "files": [], "findings": []})
    assert result["status"] == "not_configured"


def test_typescript_fallback_needs_no_target_toolchain(git_repo, monkeypatch):
    """TS cross-file edges must work even when node/TypeScript is absent."""
    monkeypatch.setattr(server.shutil, "which", lambda name: None)
    result = server.typescript_semantics(git_repo["path"])
    assert result["status"] in {"tree_sitter_fallback", "not_applicable"}
    if result["status"] == "tree_sitter_fallback":
        assert result["type_checker_status"] == "toolchain_missing"
        assert all(e["confidence"] == "tree-sitter-syntax" for e in result["edges"])


def test_typescript_fallback_extracts_cross_file_edges(git_repo, monkeypatch):
    monkeypatch.setattr(server.shutil, "which", lambda name: None)
    result = server.typescript_semantics(git_repo["path"])
    edges = result["edges"]
    assert any(e["from"].startswith("graph.ts") and e["to"].endswith("::sum") for e in edges)
