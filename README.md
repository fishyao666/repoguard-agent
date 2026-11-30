# RepoGuard

Intelligent code repository analysis agent.

## Project Overview

RepoGuard is a local-first tool for analyzing Git changes, tracing affected code, running targeted checks, and producing risk reports. Its implementation combines static analysis, search, optional model review, and quality gates.

## Core Features

- Git diff and changed-file analysis.
- Multi-language syntax analysis with Tree-sitter.
- Python type diagnostics and TypeScript cross-file symbol/call analysis.
- Python test-time function-call tracing.
- SQLite full-text and optional OpenAI-compatible semantic retrieval.
- Optional LLM review, report history, and configurable quality gates.

## Tech Stack

Python, FastAPI (with automatic OpenAPI docs), SQLite, Tree-sitter, Pyright, optional Node.js/TypeScript tooling, and a browser-based JavaScript/CSS interface. Docker is optional for isolated execution. `python server.py` remains available as a standard-library-only fallback.

## System Architecture

`api.py` serves the FastAPI REST API and OpenAPI pages (`/docs`, `/redoc`); `server.py` contains the analysis engine (git diff, Tree-sitter call graph, retrieval, gates, reports) and a stdlib HTTP fallback. The browser UI (`index.html`, `app.js`, `styles.css`) submits repository analysis and renders reports. `tools/ts_semantic_graph.cjs` performs TypeScript TypeChecker analysis when the target repository (or `REPOGUARD_TYPESCRIPT_PATH`) provides a TypeScript toolchain; otherwise analysis automatically falls back to Tree-sitter syntax-level cross-file edges and never requires installing TypeScript in the target project. Local caches and generated state are excluded from source control.

## Project Structure

```text
api.py                    FastAPI REST API + OpenAPI docs
server.py                 Analysis engine + stdlib HTTP fallback
tests/                    pytest suite (core engine + API endpoints)
app.js, index.html        Browser client
styles.css                UI styles
tools/                    Language-analysis helpers
Start-RepoGuard.ps1       Windows local launcher
Dockerfile                Optional container image
docker-compose.yml        Optional local services
requirements.txt          Python dependencies
```

## Installation

Use Python 3.11 or newer and Node.js for TypeScript analysis. Install Python dependencies in a virtual environment:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

## Configuration

Copy `.env.example` to `.env`. Configure optional model endpoint settings there. Keep real credentials in the ignored `.env` file or process environment; do not commit them.

## Quick Start

Start the FastAPI service (recommended, includes `/docs`):

```powershell
.venv\Scripts\python.exe -m uvicorn api:app --host 127.0.0.1 --port 8000
```

On Windows the bundled `./Start-RepoGuard.ps1` also starts the same service. The stdlib-only fallback remains available with `python server.py`. The service is intended for local development.

## API Documentation

The API covers repository analysis, quality gates, reports, and merge-gate workflows. Interactive OpenAPI docs are served at `/docs` (ReDoc at `/redoc`); the machine-readable schema is at `/openapi.json`. Key routes: `POST /api/analyze` (async job), `GET /api/job/{id}`, `GET /api/report/{id}`, `GET /api/history`, `GET /api/metrics`, `POST /api/search`, `POST /api/repo`, `POST /api/report/{id}/publish`.

## Testing

Run the full pytest suite (engine + API, no external network or credentials needed):

```powershell
.venv\Scripts\python.exe -m pytest -q
```

Tests use isolated temporary Git repositories and a temporary SQLite store, so no local analysis history is modified.

## Limitations

Analysis quality depends on language-tool availability, repository size, and configuration. Semantic review is optional and model-dependent. This prototype has not been independently validated as a security scanner; review quality gates before using them as required merge controls.
