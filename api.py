"""RepoGuard FastAPI application.

The analysis engine still lives in ``server.py`` (git diff, Tree-sitter, retrieval,
gates, reports).  This module exposes the same capabilities as a documented REST
API with automatic OpenAPI pages at ``/docs`` and ``/redoc``.  The original
``python server.py`` stdlib entry point is kept as a fallback; the recommended
launcher is ``uvicorn api:app`` (see README).
"""
from __future__ import annotations

import json
import shutil
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import server as core

ROOT = Path(__file__).resolve().parent
jobs = core.jobs  # single shared job registry with the stdlib entry point

app = FastAPI(
    title="RepoGuard API",
    version="0.2.0",
    description=(
        "Local-first Git change analysis: diff + Tree-sitter call graph, Python type "
        "diagnostics, TypeScript semantic edges (when a toolchain is available), "
        "FTS/semantic retrieval, tests and quality gates. All reports are stored "
        "locally in SQLite."
    ),
)


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    """Match the browser client's ``{error: ...}`` contract (stdlib handler used detail)."""
    return JSONResponse(status_code=exc.status_code, content={"error": exc.detail})


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    first = exc.errors()[0] if exc.errors() else {}
    location = ".".join(str(x) for x in first.get("loc", []))
    return JSONResponse(status_code=422, content={"error": f"参数错误：{location} {first.get('msg', '')}"})


class RepoIn(BaseModel):
    path: str = Field(min_length=1, description="本机 Git 仓库路径")


class AnalyzeIn(BaseModel):
    repo: str = Field(min_length=1, description="本机 Git 仓库路径")
    base: str = Field(min_length=1, description="base Git revision")
    head: str = Field(default="HEAD", description="head Git revision")
    run_tests: bool = False
    docker: bool = False


class SearchIn(BaseModel):
    repo: str = Field(min_length=1)
    query: str = Field(min_length=1)
    limit: int = Field(default=12, ge=1, le=50)


def _repo(raw: str) -> Path:
    try:
        return core.valid_repo(raw)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/health", tags=["meta"])
def health():
    return {
        "ok": True,
        "docker": shutil.which("docker") is not None,
        "llm": bool(__import__("os").getenv("OPENAI_API_KEY")),
        "vector_model": (_env("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")
                         if __import__("os").getenv("OPENAI_API_KEY") else "local-feature-hash"),
        "version": app.version,
    }


def _env(key: str, default: str) -> str:
    import os
    return os.getenv(key, default)


@app.get("/api/config", tags=["meta"])
def config():
    import os
    pyright = ROOT / ".venv" / ("Scripts/pyright.exe" if os.name == "nt" else "bin/pyright")
    return {
        "llm_configured": bool(os.getenv("OPENAI_API_KEY")),
        "llm_model": os.getenv("OPENAI_MODEL", "gpt-4.1-mini"),
        "embedding_model": os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small"),
        "github_status_configured": bool(os.getenv("GITHUB_TOKEN")),
        "docker_available": shutil.which("docker") is not None,
        "pyright_available": pyright.exists() or bool(shutil.which("pyright")),
        "node_available": bool(shutil.which("node")),
        "typescript_toolchain": "target-project or bundled dependency; falls back to Tree-sitter edges",
        "max_risk_score": int(os.getenv("REPOGUARD_MAX_RISK_SCORE", "54")),
        "require_tests": os.getenv("REPOGUARD_REQUIRE_TESTS", "0").lower() in {"1", "true", "yes"},
        "tree_sitter_languages": sorted(set(core.LANG_EXT.values())),
    }


@app.get("/api/history", tags=["reports"])
def history():
    with core.db_session() as conn:
        rows = conn.execute(
            "SELECT id,created_at,repo,branch,base,head,status,risk,report "
            "FROM analyses ORDER BY created_at DESC LIMIT 50"
        ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        report = json.loads(item.pop("report"))
        item["summary"] = report.get("summary", {})
        item["gate"] = report.get("gate", {})
        item["tests"] = report.get("tests", {})
        item["risk_score"] = report.get("risk", {}).get("score", 0)
        items.append(item)
    return items


@app.get("/api/metrics", tags=["reports"])
def metrics():
    with core.db_session() as conn:
        rows = conn.execute(
            "SELECT created_at,risk,report FROM analyses ORDER BY created_at DESC LIMIT 1000"
        ).fetchall()
    today = datetime.now(timezone.utc).date().isoformat()
    week = [r for r in rows if r["created_at"][:10] >= today]
    reports = [json.loads(r["report"]) for r in rows]
    high = sum(1 for r in reports if r.get("risk", {}).get("level") == "high")
    counts: dict[str, int] = {}
    for report in reports:
        for finding in report.get("findings", []):
            category = finding.get("category", "其他")
            counts[category] = counts.get(category, 0) + 1
    return {
        "total": len(rows),
        "week": len(week),
        "high_risk": high,
        "avg_duration_s": round(sum(r.get("summary", {}).get("duration_s", 0) for r in reports) / max(1, len(reports)), 2),
        "gate_pass_rate": round(sum(bool(r.get("gate", {}).get("passed")) for r in reports) / max(1, len(reports)) * 100, 1),
        "risk_distribution": counts,
        "source": "local-analysis-history",
    }


@app.post("/api/repo", tags=["analysis"])
def repo_info(inp: RepoIn):
    return core.git_info(_repo(inp.path))


@app.post("/api/analyze", status_code=202, tags=["analysis"])
def analyze_start(inp: AnalyzeIn):
    repo = _repo(inp.repo)
    base, head = inp.base.strip(), inp.head.strip()
    if not base or not head:
        raise HTTPException(400, "请填写有效的 base 与 head Git revision")
    ident = str(uuid.uuid4())
    jobs[ident] = {"id": ident, "status": "running", "started_at": core.now()}

    def worker():
        try:
            report = core.analyze(repo, base, head, inp.run_tests, inp.docker)
            report["id"] = ident
            core.save_report(report)
            jobs[ident] = {"id": ident, "status": "completed", "report": report}
        except Exception as exc:  # keep the failure observable via /api/job/{id}
            jobs[ident] = {"id": ident, "status": "failed", "error": str(exc)}

    threading.Thread(target=worker, daemon=True, name=f"repoguard-{ident[:8]}").start()
    return {"id": ident, "status": "running"}


@app.get("/api/job/{job_id}", tags=["analysis"])
def job_status(job_id: str):
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "任务不存在")
    return job


@app.get("/api/report/{report_id}", tags=["reports"])
def get_report(report_id: str):
    with core.db_session() as conn:
        row = conn.execute("SELECT report FROM analyses WHERE id=?", (report_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "报告不存在")
    return JSONResponse(json.loads(row["report"]))


@app.post("/api/report/{report_id}/publish", tags=["reports"])
def publish_report(report_id: str):
    with core.db_session() as conn:
        row = conn.execute("SELECT report FROM analyses WHERE id=?", (report_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "报告不存在")
    try:
        result = core.github_status(json.loads(row["report"]))
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})
    return {"ok": True, "status": result.get("state"), "url": result.get("url"), "context": result.get("context")}


@app.post("/api/search", tags=["analysis"])
def search(inp: SearchIn):
    repo = _repo(inp.repo)
    return core.retrieve(repo, inp.query, inp.limit)


@app.post("/api/llm/test", tags=["meta"])
def llm_test():
    patch = (
        "diff --git a/example.py b/example.py\n"
        "+def add(a, b):\n+    return a + b\n"
    )
    result = core.llm_review({"patch": patch, "files": [{"path": "example.py", "status": "A"}], "findings": []})
    if result.get("status") != "completed":
        return JSONResponse({"ok": False, **result}, status_code=503)
    return {"ok": True, **result}


# Browser UI is served by the same process; must be mounted last so API routes win.
app.mount("/", StaticFiles(directory=str(ROOT), html=True), name="ui")
