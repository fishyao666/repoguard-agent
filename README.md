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

Python, FastAPI, SQLite, Tree-sitter, Pyright, Node.js/TypeScript tooling, and a browser-based JavaScript/CSS interface. Docker is optional for isolated execution.

## System Architecture

`server.py` hosts the local API and analysis orchestration. The browser UI (`index.html`, `app.js`, `styles.css`) submits repository analysis and renders reports. `tools/ts_semantic_graph.cjs` performs TypeScript semantic analysis. Local caches and generated state are excluded from source control.

## Project Structure

```text
server.py                 API and analysis orchestration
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

On Windows, start the local service with `./Start-RepoGuard.ps1`. The service is intended for local development; use the startup output for its address.

## API Documentation

Implemented routes are defined in `server.py`. The API covers repository analysis, quality gates, reports, and merge-gate workflows. Inspect the running service's OpenAPI page for exact request and response schemas.

## Testing

There is no root pytest test suite in the current source tree. Validation consists of the local analysis workflows and checks described by the project. A no-tests-collected result is not a passing test suite.

## Limitations

Analysis quality depends on language-tool availability, repository size, and configuration. Semantic review is optional and model-dependent. This prototype has not been independently validated as a security scanner; review quality gates before using them as required merge controls.
