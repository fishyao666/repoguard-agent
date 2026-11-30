"""RepoGuard local analysis API. Standard-library only; run with `python server.py`."""
from __future__ import annotations

from contextlib import contextmanager

import ast
import difflib
import hashlib
import json
import os
import math
import urllib.error
import urllib.request
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import tempfile
import tarfile
import time
import uuid
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
DATA = ROOT / ".repoguard"
DATA.mkdir(exist_ok=True)
DB = DATA / "history.sqlite3"
MAX_BODY = 1_000_000
MAX_FILE = 1_500_000
jobs: dict[str, dict] = {}
lock = threading.Lock()


def load_local_env():
    """Load D-drive project .env without overriding explicitly supplied process vars."""
    env_file = ROOT / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.lstrip("\ufeff").strip(), value.strip().strip('"').strip("'")
        if key and value and key not in os.environ:
            os.environ[key] = value


load_local_env()


def now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def db_session():
    """事务上下文：退出时提交/回滚并**关闭连接**。

    ``sqlite3.Connection`` 的原生 ``__exit__`` 只提交事务、不关闭连接；直接
    使用 ``with db() as conn`` 会泄漏文件句柄，在 Windows 上导致 history.sqlite3
    被长期锁定。本包装同时兼顾事务语义与资源释放。
    """
    conn = db()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE IF NOT EXISTS analyses (id TEXT PRIMARY KEY, created_at TEXT, repo TEXT, branch TEXT, base TEXT, head TEXT, status TEXT, risk TEXT, report TEXT)")
    return conn


def run_git(repo: Path, *args: str, timeout=20):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace")


def valid_repo(raw):
    p = Path(raw).expanduser().resolve()
    if not p.is_dir():
        raise ValueError("仓库路径不存在或不是目录")
    result = run_git(p, "rev-parse", "--show-toplevel")
    if result.returncode:
        raise ValueError("所选目录不是 Git 仓库")
    return Path(result.stdout.strip()).resolve()


def git_info(repo):
    branch = run_git(repo, "branch", "--show-current").stdout.strip() or "HEAD"
    head = run_git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
    remotes = run_git(repo, "remote", "-v").stdout.splitlines()
    return {"path": str(repo), "name": repo.name, "branch": branch, "head": head, "remote": remotes[0].split()[1] if remotes else "本地仓库", "docker": shutil.which("docker") is not None}


def safe_file(repo, rel):
    path = (repo / rel).resolve()
    if repo not in path.parents and path != repo:
        return None
    try:
        if not path.is_file() or path.stat().st_size > MAX_FILE:
            return None
        return path
    except OSError:
        return None


def python_symbols(repo, rel):
    path = safe_file(repo, rel)
    if not path or path.suffix != ".py":
        return {"symbols": [], "imports": [], "calls": [], "error": None}
    source = path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(source, filename=rel)
    except SyntaxError as exc:
        return {"symbols": [], "imports": [], "calls": [], "error": f"Python AST 解析失败：{exc.msg}（第 {exc.lineno} 行）"}
    symbols, imports, calls = [], [], []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            symbols.append({"name": node.name, "kind": "class" if isinstance(node, ast.ClassDef) else "function", "line": node.lineno, "end_line": getattr(node, "end_lineno", node.lineno)})
        elif isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
        elif isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr if isinstance(node.func, ast.Attribute) else ""
            if name:
                calls.append({"name": name, "line": node.lineno})
    return {"symbols": symbols, "imports": sorted(set(imports)), "calls": calls, "error": None}


LANG_EXT = {"py": "python", "js": "javascript", "jsx": "javascript", "mjs": "javascript", "cjs": "javascript", "ts": "typescript", "tsx": "tsx", "go": "go", "rs": "rust", "java": "java", "c": "c", "h": "c", "cpp": "cpp", "cc": "cpp", "hpp": "cpp", "cs": "c_sharp", "rb": "ruby", "php": "php", "swift": "swift", "kt": "kotlin"}
TREE_PARSERS = {}
GRAMMAR_MODULES = {
    "python": ("tree_sitter_python", "language"), "javascript": ("tree_sitter_javascript", "language"),
    "typescript": ("tree_sitter_typescript", "language_typescript"), "tsx": ("tree_sitter_typescript", "language_tsx"),
    "go": ("tree_sitter_go", "language"), "rust": ("tree_sitter_rust", "language"), "java": ("tree_sitter_java", "language"),
    "c": ("tree_sitter_c", "language"), "cpp": ("tree_sitter_cpp", "language"), "c_sharp": ("tree_sitter_c_sharp", "language"),
    "ruby": ("tree_sitter_ruby", "language"), "php": ("tree_sitter_php", "language_php"), "swift": ("tree_sitter_swift", "language"), "kotlin": ("tree_sitter_kotlin", "language"),
}


def tree_symbols(repo, rel):
    """Extract definitions and call sites with an installed Tree-sitter grammar."""
    ext = Path(rel).suffix.lstrip(".").lower()
    language = LANG_EXT.get(ext)
    if not language:
        return None
    parser = TREE_PARSERS.get(language)
    if parser is None:
        try:
            import importlib
            from tree_sitter import Language, Parser
            module_name, factory_name = GRAMMAR_MODULES[language]
            grammar = importlib.import_module(module_name)
            parser = Parser(Language(getattr(grammar, factory_name)()))
            TREE_PARSERS[language] = parser
        except Exception:
            try:
                from tree_sitter_language_pack import get_parser
                parser = get_parser(language)
                TREE_PARSERS[language] = parser
            except Exception:
                return None
    path = safe_file(repo, rel)
    if not path:
        return None
    raw = path.read_bytes()
    tree = parser.parse(raw)
    symbols, calls, imports, errors = [], [], [], []
    definition_types = {"function_definition", "function_declaration", "method_definition", "method_declaration", "class_definition", "class_declaration", "interface_declaration", "struct_item", "impl_item", "function_item", "method", "function", "arrow_function", "lexical_declaration"}
    call_types = {"call_expression", "call", "call_expression", "method_invocation", "function_call_expression", "macro_invocation"}
    import_types = {"import_statement", "import_declaration", "use_declaration", "namespace_use_declaration", "include_declaration"}
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        typ = node.type
        text = raw[node.start_byte:node.end_byte].decode("utf-8", "replace")
        if node.has_error and typ == "ERROR":
            errors.append({"line": node.start_point.row + 1, "message": text[:180]})
        if typ in definition_types:
            name_node = node.child_by_field_name("name")
            if name_node:
                name = raw[name_node.start_byte:name_node.end_byte].decode("utf-8", "replace")
                symbols.append({"name": name, "kind": typ, "line": node.start_point.row + 1, "end_line": node.end_point.row + 1})
        elif typ in call_types:
            fn = node.child_by_field_name("function") or node.child_by_field_name("name")
            if fn:
                calls.append({"name": raw[fn.start_byte:fn.end_byte].decode("utf-8", "replace"), "line": node.start_point.row + 1})
        elif typ in import_types:
            imports.append(text[:500])
        stack.extend(reversed(node.children))
    return {"symbols": symbols, "imports": imports, "calls": calls, "error": errors[0]["message"] if errors else None, "parse_errors": errors[:20], "language": language}


def analysis_symbols(repo, rel):
    parsed = tree_symbols(repo, rel)
    if parsed is not None:
        return parsed
    if Path(rel).suffix == ".py":
        return python_symbols(repo, rel)
    return {"symbols": [], "imports": [], "calls": [], "error": None, "language": None}


def build_call_graph(repo, files):
    parsed = {}
    symbols_by_name = {}
    for rel in files:
        item = analysis_symbols(repo, rel)
        parsed[rel] = item
        for symbol in item.get("symbols", []):
            full = f"{rel}::{symbol['name']}"
            symbols_by_name.setdefault(symbol["name"], []).append({"id": full, "file": rel, **symbol})
    edges = []
    for rel, item in parsed.items():
        for call in item.get("calls", []):
            name = call["name"].split(".")[-1].split("!")[0]
            candidates = [target for target in symbols_by_name.get(name, []) if target["file"] == rel]
            confidence = "same-file-symbol"
            if not candidates:
                import_text = " ".join(item.get("imports", []))
                candidates = [target for target in symbols_by_name.get(name, []) if target["file"] != rel and (Path(target["file"]).stem in import_text or Path(target["file"]).stem in call["name"])]
                confidence = "import-resolved" if len(candidates) == 1 else "ambiguous-import-name"
            for target in candidates:
                edges.append({"from": rel, "to": target["id"], "call": call["name"], "line": call["line"], "confidence": confidence})
    return parsed, symbols_by_name, edges


TS_EXTS = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}


def typescript_tree_sitter_fallback(repo):
    """TS/JS 跨文件调用边降级：仅用仓库自带的 Tree-sitter 语法，不要求目标仓库安装 TypeScript。

    当 TypeChecker 工具链不可用时，扫描目标仓库内全部 TS/JS 文件，复用
    ``build_call_graph`` 的 import 解析，把边转换为与 ``ts_semantic_graph.cjs``
    一致的 ``file::symbol`` 格式。边标为 ``tree-sitter-syntax``，可信度低于
    ``typescript-checker``，报告前端可直接区分。
    """
    files = []
    for path in repo.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in TS_EXTS:
            continue
        if any(part in {".git", ".venv", "venv", "node_modules", ".repoguard", "dist", "build"} for part in path.parts):
            continue
        try:
            rel = path.resolve().relative_to(repo).as_posix()
        except ValueError:
            continue
        if safe_file(repo, rel):
            files.append(rel)
    if not files:
        return {"status": "not_applicable", "tool": "tree-sitter", "edges": [], "diagnostics": []}
    _, symbols_by_name, syntax_edges = build_call_graph(repo, files)
    line_of = {}
    for full, entries in symbols_by_name.items():
        for entry in entries:
            line_of[full] = entry.get("line", 1)
    edges = []
    for edge in syntax_edges:
        source = edge["from"]
        caller = next((e.get("name", "<module>") for entries in symbols_by_name.values()
                       for e in entries if e.get("file") == source and e.get("line", 0) <= edge["line"]
                       and e.get("end_line", 0) >= edge["line"]), "<module>")
        edges.append({
            "from": f"{source}::{caller}",
            "to": edge["to"],
            "call": edge["call"],
            "line": edge["line"],
            "target_line": line_of.get(edge["to"], 1),
            "confidence": "tree-sitter-syntax",
        })
    return {
        "status": "tree_sitter_fallback", "tool": "tree-sitter",
        "edges": edges[:500], "diagnostics": [],
        "files_scanned": len(files),
        "note": "TypeScript 工具链不可用；使用 Tree-sitter 语法级跨文件边（无类型解析）。",
    }


def typescript_semantics(repo):
    node = shutil.which("node")
    tool = ROOT / "tools" / "ts_semantic_graph.cjs"
    fallback = None
    if node and tool.is_file():
        try:
            result = subprocess.run([node, str(tool), str(repo)], cwd=str(repo), capture_output=True, text=True, timeout=120, encoding="utf-8", errors="replace")
            payload = json.loads(result.stdout or "{}")
            payload["stderr"] = result.stderr[-4000:]
            if payload.get("status") == "completed":
                return payload
            fallback = payload
        except subprocess.TimeoutExpired:
            fallback = {"status": "timeout", "tool": "typescript"}
        except Exception as exc:
            fallback = {"status": "error", "tool": "typescript", "error": str(exc)}
    else:
        fallback = {"status": "toolchain_missing", "tool": "node"}
    result = typescript_tree_sitter_fallback(repo)
    result["type_checker_status"] = fallback.get("status")
    return result


def python_typecheck(repo, changed_paths):
    py_files = [p for p in changed_paths if p.endswith(".py")]
    if not py_files:
        return {"status": "not_applicable", "diagnostics": [], "tool": None}
    executable = ROOT / ".venv" / "Scripts" / "pyright.exe" if os.name == "nt" else ROOT / ".venv" / "bin" / "pyright"
    if not executable.exists():
        pyright_path = shutil.which("pyright")
        executable = Path(pyright_path) if pyright_path else None
    if not executable or not executable.exists():
        return {"status": "toolchain_missing", "tool": "pyright", "diagnostics": []}
    try:
        result = subprocess.run([str(executable), "--outputjson", *py_files], cwd=str(repo), capture_output=True, text=True, timeout=90, encoding="utf-8", errors="replace")
        payload = json.loads(result.stdout or "{}")
        diagnostics = []
        for item in payload.get("generalDiagnostics", []):
            file_path = Path(item.get("file", ""))
            try:
                relative = file_path.resolve().relative_to(repo).as_posix()
            except (ValueError, OSError):
                continue
            diagnostics.append({"file": relative, "line": item.get("range", {}).get("start", {}).get("line", 0) + 1, "severity": item.get("severity"), "code": item.get("rule"), "message": item.get("message", "")})
        return {"status": "completed", "tool": "pyright", "error_count": payload.get("summary", {}).get("errorCount", 0), "warning_count": payload.get("summary", {}).get("warningCount", 0), "diagnostics": diagnostics[:500], "returncode": result.returncode}
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "tool": "pyright", "diagnostics": []}
    except Exception as exc:
        return {"status": "error", "tool": "pyright", "error": str(exc), "diagnostics": []}


def install_runtime_trace(snapshot_root):
    trace_root = Path(snapshot_root) / "_repoguard_runtime"
    bootstrap = trace_root / "bootstrap"
    output = trace_root / "output"
    bootstrap.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    source = r'''import atexit, json, os, sys, threading
root = os.path.realpath(os.environ.get("REPOGUARD_TRACE_ROOT", ""))
out = os.path.realpath(os.environ.get("REPOGUARD_TRACE_DIR", ""))
edges = {}
def inside(filename):
    try: return os.path.commonpath([root, os.path.realpath(filename)]) == root
    except Exception: return False
def profile(frame, event, arg):
    if event != "call" or not root or not out: return
    callee = frame.f_code
    caller_frame = frame.f_back
    if caller_frame is None: return
    caller = caller_frame.f_code
    if not inside(caller.co_filename) or not inside(callee.co_filename): return
    key = (os.path.relpath(caller.co_filename, root).replace(os.sep, "/"), caller.co_qualname, caller.co_firstlineno,
           os.path.relpath(callee.co_filename, root).replace(os.sep, "/"), callee.co_qualname, callee.co_firstlineno)
    edges[key] = edges.get(key, 0) + 1
def flush():
    if not out: return
    try:
        os.makedirs(out, exist_ok=True)
        rows = [{"from": f"{a}::{b}", "line": c, "to": f"{d}::{e}", "target_line": f, "count": n, "confidence": "runtime-observed", "kind": "runtime"}
                for (a,b,c,d,e,f), n in edges.items()]
        with open(os.path.join(out, "trace-%s.json" % os.getpid()), "w", encoding="utf-8") as f: json.dump(rows, f)
    except Exception: pass
atexit.register(flush)
sys.setprofile(profile)
threading.setprofile(profile)
'''
    (bootstrap / "sitecustomize.py").write_text(source, encoding="utf-8")
    return bootstrap, output


def collect_runtime_edges(output_dir):
    edges = {}
    for file in Path(output_dir).glob("trace-*.json"):
        try:
            rows = json.loads(file.read_text(encoding="utf-8"))
        except Exception:
            continue
        for edge in rows:
            key = (edge["from"], edge["line"], edge["to"], edge["target_line"])
            if key not in edges:
                edges[key] = edge
            else:
                edges[key]["count"] += edge.get("count", 1)
    return list(edges.values())


def local_embedding(text):
    dims = 384
    vec = [0.0] * dims
    tokens = re.findall(r"[A-Za-z_$][\w$]*|[\u4e00-\u9fff]{2,}", text.lower())
    for token in tokens:
        digest = hashlib.blake2b(token.encode(), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % dims
        vec[idx] += 1 if digest[4] % 2 else -1
    norm = math.sqrt(sum(x*x for x in vec)) or 1
    return [x/norm for x in vec]


EMBED_CACHE = {}
EMBED_REMOTE_DISABLED = False


def embedding_batch(texts):
    """Use configured OpenAI-compatible embeddings; deterministically fall back offline."""
    global EMBED_REMOTE_DISABLED
    missing = [t for t in texts if hashlib.sha256(t.encode()).hexdigest() not in EMBED_CACHE]
    key = os.getenv("OPENAI_API_KEY")
    if missing and key and not EMBED_REMOTE_DISABLED:
        base = (os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        model = os.getenv("OPENAI_EMBEDDING_MODEL") or "text-embedding-3-small"
        for start in range(0, len(missing), 64):
            batch = missing[start:start+64]
            payload = {"model": model, "input": batch}
            request = urllib.request.Request(base + "/embeddings", data=json.dumps(payload).encode(), headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}, method="POST")
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    result = json.loads(response.read())
                for row in result.get("data", []):
                    text = batch[row["index"]]
                    EMBED_CACHE[hashlib.sha256(text.encode()).hexdigest()] = row["embedding"]
            except Exception:
                # A transient embeddings failure should not make analysis unavailable.
                EMBED_REMOTE_DISABLED = True
                break
    vectors = []
    for text in texts:
        digest = hashlib.sha256(text.encode()).hexdigest()
        if digest not in EMBED_CACHE:
            EMBED_CACHE[digest] = local_embedding(text)
        vectors.append(EMBED_CACHE[digest])
    return vectors


def embedding(text):
    return embedding_batch([text])[0]


def persist_index(repo, rels, parsed):
    with db_session() as conn:
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS code_fts USING fts5(repo UNINDEXED, path UNINDEXED, symbol, content, tokenize='unicode61')")
        conn.execute("CREATE TABLE IF NOT EXISTS code_vectors (repo TEXT, path TEXT, symbol TEXT, vector TEXT, PRIMARY KEY(repo,path,symbol))")
        conn.execute("CREATE TABLE IF NOT EXISTS code_index_state (repo TEXT, path TEXT, content_hash TEXT, PRIMARY KEY(repo,path))")
        indexed = set(rels)
        for row in conn.execute("SELECT path FROM code_index_state WHERE repo=?", (str(repo),)).fetchall():
            if row["path"] not in indexed:
                conn.execute("DELETE FROM code_fts WHERE repo=? AND path=?", (str(repo), row["path"]))
                conn.execute("DELETE FROM code_vectors WHERE repo=? AND path=?", (str(repo), row["path"]))
                conn.execute("DELETE FROM code_index_state WHERE repo=? AND path=?", (str(repo), row["path"]))
        docs = []
        for rel in rels:
            path = safe_file(repo, rel)
            if not path:
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="replace")[:MAX_FILE]
            except OSError:
                continue
            digest = hashlib.sha256(content.encode()).hexdigest()
            state = conn.execute("SELECT content_hash FROM code_index_state WHERE repo=? AND path=?", (str(repo), rel)).fetchone()
            if state and state["content_hash"] == digest:
                continue
            conn.execute("DELETE FROM code_fts WHERE repo=? AND path=?", (str(repo), rel))
            conn.execute("DELETE FROM code_vectors WHERE repo=? AND path=?", (str(repo), rel))
            conn.execute("INSERT OR REPLACE INTO code_index_state VALUES(?,?,?)", (str(repo), rel, digest))
            for sym in parsed.get(rel, {}).get("symbols", []) or [{"name": Path(rel).name}]:
                text = f"{sym['name']} {rel} {content[:12000]}"
                conn.execute("INSERT INTO code_fts(repo,path,symbol,content) VALUES(?,?,?,?)", (str(repo), rel, sym["name"], content))
                docs.append((rel, sym["name"], text))
        vectors = []
        for start in range(0, len(docs), 64):
            vectors.extend(embedding_batch([item[2] for item in docs[start:start+64]]))
        for (rel, symbol, _), vector in zip(docs, vectors):
            conn.execute("INSERT OR REPLACE INTO code_vectors VALUES(?,?,?,?)", (str(repo), rel, symbol, json.dumps(vector)))


def retrieve(repo, query, limit=12):
    qvec = embedding(query)
    with db_session() as conn:
        try:
            rows = conn.execute("SELECT path,symbol,vector FROM code_vectors WHERE repo=?", (str(repo),)).fetchall()
        except sqlite3.OperationalError:
            return []  # 尚未建立索引时，检索结果为空而不是抛 500
        try:
            words = [w for w in re.findall(r"[A-Za-z_$][\w$]{2,}", query.lower())]
            fts_rows = conn.execute("SELECT path,symbol,bm25(code_fts) AS rank FROM code_fts WHERE repo=? AND code_fts MATCH ? ORDER BY rank LIMIT ?", (str(repo), " OR ".join(words) if words else '""', limit)).fetchall()
        except sqlite3.OperationalError:
            fts_rows = []
    # FTS5 bm25() 返回负值，越相关越接近 0（更负）。原写法 1+rank 会让
    # 越相关的文档得分越低；这里用 1/(1+|rank|) 保证相关性单调正向。
    lexical = {row["path"]: 1.0 / (1.0 + abs(row["rank"])) for row in fts_rows}
    results = []
    for row in rows:
        v = json.loads(row["vector"])
        sim = sum(a*b for a,b in zip(qvec, v))
        score = sim + lexical.get(row["path"], 0) * .08
        if score > .015:
            results.append({"path": row["path"], "symbol": row["symbol"], "score": round(score, 4)})
    return sorted(results, key=lambda x: x["score"], reverse=True)[:limit]


def github_status(report):
    token = os.getenv("GITHUB_TOKEN")
    if not token:
        raise ValueError("未配置 GITHUB_TOKEN")
    remote = run_git(Path(report["repo"]), "remote", "get-url", "origin").stdout.strip()
    match = re.search(r"github\.com[:/]([^/]+)/([^/.]+)(?:\.git)?$", remote)
    if not match:
        raise ValueError("origin 不是 GitHub 仓库，无法发布 GitHub Commit Status")
    state = "failure" if report.get("gate", {}).get("blocked") else "success" if report.get("gate", {}).get("passed") else "pending"
    payload = {"state": state, "context": "RepoGuard / change-risk", "description": f"RepoGuard gate: {state}; risk {report['risk']['level']}", "target_url": os.getenv("REPOGUARD_PUBLIC_URL", "http://127.0.0.1:8000") + f"/api/report/{report['id']}"}
    url = f"https://api.github.com/repos/{match.group(1)}/{match.group(2)}/statuses/{report['head']}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json", "User-Agent": "RepoGuard"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise ValueError(f"GitHub 拒绝发布状态（HTTP {exc.code}）：{exc.read().decode('utf-8','replace')[:500]}")


def llm_review(report):
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        return {"status": "not_configured", "provider": None, "findings": [], "summary": "未配置 OPENAI_API_KEY，跳过 LLM 评审。"}
    base = (os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    model = os.getenv("OPENAI_MODEL") or "gpt-4.1-mini"
    content = json.dumps({"diff": report["patch"][:18000], "changed_files": report["files"], "static_findings": report["findings"]}, ensure_ascii=False)
    content = re.sub(r"sk-[A-Za-z0-9_-]{16,}", "[REDACTED_API_KEY]", content)
    content = re.sub(r"AKIA[0-9A-Z]{16}", "[REDACTED_AWS_KEY]", content)
    content = re.sub(r"-----BEGIN [^-]+PRIVATE KEY-----[\s\S]+?-----END [^-]+PRIVATE KEY-----", "[REDACTED_PRIVATE_KEY]", content)
    content = re.sub(r"(?im)(password|passwd|secret|token)\s*[:=]\s*(['\"]?)[^\s,;]+", r"\1=\2[REDACTED]", content)
    payload = {"model": model, "temperature": 0, "response_format": {"type": "json_object"}, "messages": [{"role": "system", "content": "你是代码变更风险审查器。仅依据提供的diff和证据，发现具体可复现问题。输出JSON对象，包含summary字符串和findings数组；每个finding含severity,category,title,file,line,evidence,confidence。没有证据时不要猜测。"}, {"role": "user", "content": content}]}
    req = urllib.request.Request(base + "/chat/completions", data=json.dumps(payload).encode(), headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=75) as response:
            result = json.loads(response.read())
        content = result["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        for item in parsed.get("findings", []):
            if not all(k in item for k in ("title", "evidence")):
                continue
            item["verified"] = False
            item["source"] = "llm"
        return {"status": "completed", "provider": base, "model": model, "summary": parsed.get("summary", ""), "findings": parsed.get("findings", [])}
    except Exception as exc:
        return {"status": "error", "provider": base, "model": model, "summary": f"LLM 请求失败：{exc}", "findings": []}


def git_diff(repo, base, head):
    # Resolve user input as git revisions while disabling external diff drivers.
    for revision in (base, head):
        check = run_git(repo, "rev-parse", "--verify", f"{revision}^{{commit}}")
        if check.returncode:
            raise ValueError(f"Git revision 无效：{revision}")
    stat = run_git(repo, "diff", "--stat", f"{base}...{head}")
    names = run_git(repo, "diff", "--name-status", "-M", f"{base}...{head}")
    patch = run_git(repo, "--no-pager", "diff", "--no-ext-diff", "--unified=3", "--no-color", f"{base}...{head}", timeout=40)
    if names.returncode or patch.returncode:
        raise ValueError("无法读取 Git diff；请检查分支名称和仓库状态")
    files = []
    for line in names.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            status, rel = parts[0], parts[-1]
            if rel.startswith(("../", "/")) or "\\" in rel and rel.startswith("..\\"):
                continue
            files.append({"status": status, "path": rel})
    return files, patch.stdout[:1_500_000], stat.stdout.strip()


def analyze(repo, base, head, run_tests=False, use_docker=False):
    started = time.monotonic()
    files, patch, diffstat = git_diff(repo, base, head)
    head_sha = run_git(repo, "rev-parse", head).stdout.strip()
    if not files:
        raise ValueError("两个版本之间没有文件差异")
    changed = [f["path"] for f in files]
    changed_symbols, imports, parse_errors = [], [], []
    changed_python = [f["path"] for f in files if Path(f["path"]).suffix.lstrip(".").lower() in LANG_EXT]
    parsed, symbol_index, call_edges = build_call_graph(repo, changed_python)
    ts_changed = any(Path(p).suffix.lower() in {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"} for p in changed)
    ts_semantics = typescript_semantics(repo) if ts_changed else {"status": "not_applicable", "edges": [], "diagnostics": []}
    if ts_semantics.get("status") in {"completed", "tree_sitter_fallback"}:
        # Compiler-resolved or Tree-sitter syntax edges replace weaker name-only guesses for TS/JS files.
        changed_set = set(changed)
        call_edges = [e for e in call_edges if Path(e["from"]).suffix.lower() not in {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}]
        call_edges.extend(e for e in ts_semantics.get("edges", []) if e["from"].split("::", 1)[0] in changed_set or e["to"].split("::", 1)[0] in changed_set)
    py_types = python_typecheck(repo, changed)
    for item in files:
        symbols = parsed.get(item["path"]) or analysis_symbols(repo, item["path"])
        changed_symbols += [{**s, "file": item["path"]} for s in symbols["symbols"]]
        imports += [{"file": item["path"], "module": x} for x in symbols["imports"]]
        if symbols["error"]:
            parse_errors.append({"file": item["path"], "message": symbols["error"]})
    # Incrementally update the local searchable code index and retrieve adjacent code.
    indexed_files = []
    for path in repo.rglob("*"):
        if path.is_file() and path.suffix.lstrip(".").lower() in LANG_EXT and not any(part in {".git", ".venv", "venv", "node_modules", ".repoguard", "dist", "build"} for part in path.parts):
            try:
                if path.stat().st_size <= MAX_FILE:
                    indexed_files.append(path.relative_to(repo).as_posix())
            except OSError:
                pass
    all_parsed, _, all_edges = build_call_graph(repo, indexed_files)
    persist_index(repo, indexed_files, all_parsed)
    retrieval = retrieve(repo, " ".join(Path(p).stem for p in changed))
    # Reverse dependency search: syntax-derived calls + import/module references.
    modules = {Path(p).stem for p in changed}
    dependents, test_candidates = [], set()
    for path in (p for p in repo.rglob("*") if p.is_file() and p.suffix.lstrip(".").lower() in LANG_EXT):
        if any(part in {".git", ".venv", "venv", "node_modules", ".repoguard"} for part in path.parts):
            continue
        try:
            rel = path.relative_to(repo).as_posix()
            if path.stat().st_size > MAX_FILE:
                continue
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if path.name.startswith("test_") or path.parent.name == "tests" or ".test." in path.name or path.name.endswith("_test.go"):
            if any(m in content for m in modules) or any(Path(p).stem in path.name for p in changed):
                test_candidates.add(rel)
        if rel not in changed and (any(edge["to"].startswith(tuple(changed)) for edge in all_edges if edge["from"] == rel) or any(re.search(rf"\b{re.escape(m)}\b", content) for m in modules)):
            dependents.append(rel)
    # Include tests adjacent by naming convention and explicit tests from the changed files.
    for p in changed:
        path = Path(p)
        for candidate in (path.with_name("test_" + path.name), path.parent / "tests" / ("test_" + path.name)):
            if safe_file(repo, candidate.as_posix()):
                test_candidates.add(candidate.as_posix())
    added = re.findall(r"^\+(?!\+\+\+).*$", patch, re.M)
    del_count = len(re.findall(r"^-(?!---).*$", patch, re.M))
    security_terms = re.compile(r"(eval\(|exec\(|pickle\.loads|shell=True|password\s*=|secret\s*=)", re.I)
    security_hits = [x[1:].strip() for x in added if security_terms.search(x)]
    risk_score = min(100, 12 + len(changed) * 5 + len(dependents) * 4 + len(security_hits) * 18 + (12 if del_count > 100 else 0))
    max_allowed_risk = int(os.environ.get("REPOGUARD_MAX_RISK_SCORE", "54"))
    level = "high" if risk_score > max_allowed_risk else "medium" if risk_score >= 30 else "low"
    # Build evidence-backed findings with source paths/lines, never claim runtime proof without tests.
    findings = []
    if dependents:
        findings.append({"severity": "medium", "category": "依赖影响", "title": f"检测到 {len(dependents)} 个潜在依赖模块", "evidence": dependents[:8], "verified": False})
    if test_candidates:
        findings.append({"severity": "info", "category": "测试覆盖", "title": f"找到 {len(test_candidates)} 个关联测试文件", "evidence": sorted(test_candidates)[:10], "verified": False})
    else:
        findings.append({"severity": "high", "category": "测试覆盖不足", "title": "未定位到与变更相关的测试文件", "evidence": changed, "verified": False})
    for entry in parse_errors:
        findings.append({"severity": "high", "category": "语法风险", "title": "修改后的 Python 文件无法解析", "evidence": [entry], "verified": False})
    for hit in security_hits[:5]:
        findings.append({"severity": "high", "category": "安全审查", "title": "新增代码命中高风险模式，需人工复核", "evidence": [hit[:240]], "verified": False})
    changed_set = set(changed)
    type_errors = [d for d in py_types.get("diagnostics", []) if d.get("severity") == "error" and d.get("file") in changed_set]
    type_errors += [d for d in ts_semantics.get("diagnostics", []) if d.get("category") == "Error" and d.get("file") in changed_set]
    if type_errors:
        findings.append({"severity": "high", "category": "类型检查", "title": f"项目级类型分析报告 {len(type_errors)} 个错误", "evidence": type_errors[:20], "verified": True})
    tests = {"requested": bool(run_tests), "executor": "未执行", "passed": None, "returncode": None, "duration_s": 0, "output": "", "runtime_trace": {"status": "not_requested", "edges": []}}
    if run_tests:
        test_path = next((str(repo / x) for x in ("pytest.ini", "pyproject.toml", "setup.cfg") if (repo / x).exists()), None)
        command = [os.environ.get("PYTHON", "python"), "-m", "pytest", "-q"] if test_path else [os.environ.get("PYTHON", "python"), "-m", "unittest", "discover", "-v"]
        snapshot = tempfile.TemporaryDirectory(prefix="repoguard-test-")
        archive = subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", head], capture_output=True, timeout=60)
        if archive.returncode:
            tests.update({"executor": "未启动", "passed": False, "returncode": -1, "output": "无法创建目标 commit 的只读测试快照"})
            cwd = snapshot.name
        else:
            archive_path = Path(snapshot.name) / "source.tar"
            archive_path.write_bytes(archive.stdout)
            with tarfile.open(archive_path) as tar:
                tar.extractall(snapshot.name, filter="data")
            archive_path.unlink(missing_ok=True)
            cwd = snapshot.name
        trace_bootstrap, trace_output = install_runtime_trace(cwd)
        if use_docker and shutil.which("docker") and archive.returncode == 0:
            # Docker is opt-in; read-only source mount and bounded resources.
            command = ["docker", "run", "--rm", "--network=none", "--memory=1g", "--cpus=1", "-v", f"{cwd}:/workspace:ro", "-v", f"{trace_bootstrap}:/trace-bootstrap:ro", "-v", f"{trace_output}:/trace-output:rw", "-e", "PYTHONPATH=/trace-bootstrap", "-e", "REPOGUARD_TRACE_ROOT=/workspace", "-e", "REPOGUARD_TRACE_DIR=/trace-output", "-w", "/workspace", "python:3.12-slim", "python", "-m", "unittest", "discover", "-v"]
            cwd = None
            tests["executor"] = "Docker（网络隔离、只读挂载、1 CPU / 1 GiB）"
        else:
            tests["executor"] = "目标 commit 临时快照子进程（120 秒超时；无容器隔离）"
        t0 = time.monotonic()
        try:
            test_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
            if not use_docker or archive.returncode != 0:
                test_env["PYTHONPATH"] = str(trace_bootstrap) + os.pathsep + test_env.get("PYTHONPATH", "")
                test_env["REPOGUARD_TRACE_ROOT"] = str(Path(snapshot.name).resolve())
                test_env["REPOGUARD_TRACE_DIR"] = str(trace_output)
            proc = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=120, encoding="utf-8", errors="replace", env=test_env)
            tests.update({"passed": proc.returncode == 0, "returncode": proc.returncode, "output": (proc.stdout + "\n" + proc.stderr)[-12000:]})
        except subprocess.TimeoutExpired as exc:
            tests.update({"passed": False, "returncode": -1, "output": ((exc.stdout or "") + "\n测试超过 120 秒，已终止")[-12000:]})
        except Exception as exc:
            tests.update({"passed": False, "returncode": -1, "output": f"测试启动失败：{exc}"})
        tests["duration_s"] = round(time.monotonic() - t0, 2)
        runtime_edges = collect_runtime_edges(trace_output)
        tests["runtime_trace"] = {"status": "captured" if runtime_edges else "no_edges_observed", "edges": runtime_edges[:2000], "edge_count": len(runtime_edges), "scope": "Python function calls observed while the selected tests ran"}
        snapshot.cleanup()
        if tests["passed"] is False:
            findings.append({"severity": "high", "category": "测试执行失败", "title": "自动化测试未通过", "evidence": [tests["output"][-2000:]], "verified": True})
    provisional = {"patch": patch, "files": files, "findings": findings}
    llm = llm_review(provisional)
    findings.extend(llm.get("findings", []))
    require_tests = os.environ.get("REPOGUARD_REQUIRE_TESTS", "0").lower() in {"1", "true", "yes"}
    test_gate = bool(tests["passed"]) if run_tests else (False if require_tests else None)
    gate_rules = [{"name": f"风险评分 ≤ {max_allowed_risk}", "passed": risk_score <= max_allowed_risk, "evidence": f"当前评分：{risk_score}（{level}）"}, {"name": "测试命令成功" if run_tests else "测试执行要求", "passed": test_gate, "evidence": "未执行测试" if not run_tests else ("测试命令全部通过" if tests["passed"] else "测试命令未通过") }]
    gate = {"passed": all(rule["passed"] is True for rule in gate_rules), "blocked": any(rule["passed"] is False for rule in gate_rules), "rules": gate_rules}
    return {"id": str(uuid.uuid4()), "created_at": now(), "repo": str(repo), "repo_name": repo.name, "branch": head, "base": base, "head": head_sha, "head_ref": head, "status": "completed", "risk": {"score": risk_score, "level": level}, "gate": gate, "summary": {"changed_files": len(changed), "changed_lines_added": len(added), "changed_lines_deleted": del_count, "dependent_files": len(dependents), "test_files": len(test_candidates), "symbols": len(changed_symbols), "duration_s": round(time.monotonic() - started, 2)}, "files": files, "symbols": changed_symbols[:100], "dependencies": dependents[:100], "call_graph": {"nodes": changed_symbols[:200], "edges": call_edges[:500], "repository_edges": len(all_edges), "typescript_semantics": ts_semantics.get("status"), "python_type_analysis": py_types.get("status"), "runtime_edges": tests.get("runtime_trace", {}).get("edges", [])[:2000]}, "type_analysis": {"typescript": ts_semantics, "python": py_types}, "retrieval": retrieval, "vector_backend": ("local-feature-hash" if EMBED_REMOTE_DISABLED or not os.getenv("OPENAI_API_KEY") else (os.getenv("OPENAI_EMBEDDING_MODEL") or "text-embedding-3-small")), "llm_review": llm, "test_candidates": sorted(test_candidates), "findings": findings, "tests": tests, "diffstat": diffstat, "patch": patch[:30000], "method": "Git diff + Tree-sitter + TypeScript TypeChecker（工具链可用时，否则 Tree-sitter 语法降级）+ Pyright 项目类型分析 + 语法调用图 + 测试期运行时 profile + FTS/向量检索", "limitations": ["TypeScript 跨文件边优先用目标仓库的 TypeChecker；不可用时自动降级为 Tree-sitter 语法边（无类型解析），不要求目标仓库安装 TypeScript。Python 类型诊断由 Pyright 提供。", "静态边无法覆盖未执行的动态派发；运行时边只表示选中测试实际走过的 Python 调用路径。", "运行时 profile 仅在显式执行 Python 测试时启用；未被测试覆盖的路径不会出现。", "优先使用 OPENAI_EMBEDDING_MODEL 生成语义向量；外部向量服务失败时回退到确定性本地特征哈希。", "LLM 判断未被运行时测试证明时标为未验证；模型输出需要人工审查。", "测试运行需显式启用；未使用 Docker 时本地超时进程不能替代容器隔离。"]}


def save_report(report):
    with db_session() as conn:
        conn.execute("INSERT INTO analyses VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (report["id"], report["created_at"], report["repo"], report["branch"], report["base"], report["head"], report["status"], report["risk"]["level"], json.dumps(report, ensure_ascii=False)))


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def log_message(self, fmt, *args):
        print(f"[RepoGuard] {self.address_string()} - {fmt % args}")

    def send_json(self, payload, status=200):
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/health":
            self.send_json({"ok": True, "docker": shutil.which("docker") is not None, "llm": bool(os.getenv("OPENAI_API_KEY")), "vector_model": os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small") if os.getenv("OPENAI_API_KEY") else "local-feature-hash", "version": "0.1.0"}); return
        if path == "/api/config":
            pyright_bin = ROOT / ".venv" / "Scripts" / "pyright.exe" if os.name == "nt" else ROOT / ".venv" / "bin" / "pyright"
            self.send_json({"llm_configured": bool(os.getenv("OPENAI_API_KEY")), "llm_model": os.getenv("OPENAI_MODEL", "gpt-4.1-mini"), "embedding_model": os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small"), "github_status_configured": bool(os.getenv("GITHUB_TOKEN")), "docker_available": shutil.which("docker") is not None, "pyright_available": pyright_bin.exists() or bool(shutil.which("pyright")), "node_available": bool(shutil.which("node")), "typescript_toolchain": "target-project dependency, required for compiler-resolved TS edges", "max_risk_score": int(os.getenv("REPOGUARD_MAX_RISK_SCORE", "54")), "require_tests": os.getenv("REPOGUARD_REQUIRE_TESTS", "0").lower() in {"1", "true", "yes"}, "tree_sitter_languages": sorted(set(LANG_EXT.values()))}); return
        if path == "/api/history":
            with db_session() as conn:
                rows = conn.execute("SELECT id,created_at,repo,branch,base,head,status,risk,report FROM analyses ORDER BY created_at DESC LIMIT 50").fetchall()
            history = []
            for row in rows:
                item = dict(row); report = json.loads(item.pop("report")); item["summary"] = report.get("summary", {}); item["gate"] = report.get("gate", {}); item["tests"] = report.get("tests", {}); item["risk_score"] = report.get("risk", {}).get("score", 0); history.append(item)
            self.send_json(history); return
        if path == "/api/metrics":
            with db_session() as conn:
                rows = conn.execute("SELECT created_at,risk,report FROM analyses ORDER BY created_at DESC LIMIT 1000").fetchall()
            week = [r for r in rows if r["created_at"][:10] >= datetime.now(timezone.utc).date().isoformat()]
            reports = [json.loads(r["report"]) for r in rows]
            high = sum(1 for r in reports if r.get("risk", {}).get("level") == "high")
            all_findings = [f for r in reports for f in r.get("findings", [])]
            counts = {}
            for f in all_findings:
                counts[f.get("category", "其他")] = counts.get(f.get("category", "其他"), 0) + 1
            self.send_json({"total": len(rows), "week": len(week), "high_risk": high, "avg_duration_s": round(sum(x.get("summary", {}).get("duration_s", 0) for x in reports) / max(1, len(reports)), 2), "gate_pass_rate": round(sum(bool(x.get("gate", {}).get("passed")) for x in reports) / max(1, len(reports)) * 100, 1), "risk_distribution": counts, "source": "local-analysis-history"}); return
        if path == "/api/search":
            self.send_json({"error": "请使用 POST"}, 405); return
        if path.startswith("/api/report/"):
            ident = path.rsplit("/", 1)[-1]
            with db_session() as conn:
                row = conn.execute("SELECT report FROM analyses WHERE id=?", (ident,)).fetchone()
            self.send_json(json.loads(row["report"]) if row else {"error": "报告不存在"}, 200 if row else 404); return
        if path.startswith("/api/job/"):
            ident = path.rsplit("/", 1)[-1]
            if ident in jobs:
                self.send_json(jobs[ident]); return
            self.send_json({"error": "任务不存在"}, 404); return
        return super().do_GET()

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size > MAX_BODY:
                self.send_json({"error": "请求过大"}, 413); return
            data = json.loads(self.rfile.read(size) or b"{}")
            if path == "/api/repo":
                repo = valid_repo(data.get("path", ""))
                self.send_json(git_info(repo)); return
            if path == "/api/analyze":
                repo = valid_repo(data.get("repo", ""))
                base = data.get("base", "").strip()
                head = data.get("head", "").strip()
                if not base or not head:
                    raise ValueError("请填写有效的 base 与 head Git revision")
                ident = str(uuid.uuid4())
                jobs[ident] = {"id": ident, "status": "running", "started_at": now()}
                def worker():
                    try:
                        report = analyze(repo, base, head, bool(data.get("run_tests")), bool(data.get("docker")))
                        report["id"] = ident
                        save_report(report)
                        jobs[ident] = {"id": ident, "status": "completed", "report": report}
                    except Exception as exc:
                        jobs[ident] = {"id": ident, "status": "failed", "error": str(exc)}
                threading.Thread(target=worker, daemon=True).start()
                self.send_json({"id": ident, "status": "running"}, 202); return
            if path == "/api/llm/test":
                result = llm_review({"patch": "diff --git a/example.py b/example.py\n+def add(a, b):\n+    return a + b\n", "files": [{"path": "example.py", "status": "A"}], "findings": []})
                self.send_json({"ok": result["status"] == "completed", **result}, 200 if result["status"] == "completed" else 503); return
            if path.startswith("/api/report/") and path.endswith("/publish"):
                ident = path.split("/")[-2]
                with db_session() as conn:
                    row = conn.execute("SELECT report FROM analyses WHERE id=?", (ident,)).fetchone()
                if not row:
                    self.send_json({"error": "报告不存在"}, 404); return
                result = github_status(json.loads(row["report"]))
                self.send_json({"ok": True, "status": result.get("state"), "url": result.get("url"), "context": result.get("context")}); return
            if path == "/api/search":
                repo = valid_repo(data.get("repo", ""))
                query = data.get("query", "").strip()
                if not query:
                    raise ValueError("搜索内容不能为空")
                self.send_json(retrieve(repo, query, min(50, max(1, int(data.get("limit", 12)))))); return
            self.send_json({"error": "未知 API 路径"}, 404)
        except (ValueError, json.JSONDecodeError) as exc:
            self.send_json({"error": str(exc)}, 400)
        except Exception as exc:
            self.send_json({"error": f"服务错误：{exc}"}, 500)


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 5 and sys.argv[1] == "--analyze":
        repository, base_ref, head_ref = sys.argv[2:5]
        execute = "--run-tests" in sys.argv[5:]
        repo = valid_repo(repository)
        report = analyze(repo, base_ref, head_ref, run_tests=execute, use_docker=os.getenv("REPOGUARD_DOCKER", "0") == "1")
        save_report(report)
        output = DATA / "latest-report.json"
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"id": report["id"], "risk": report["risk"], "gate": report["gate"], "report": str(output)}, ensure_ascii=False))
        raise SystemExit(1 if report["gate"]["blocked"] else 0)
    port = int(os.environ.get("REPOGUARD_PORT", "8000"))
    print(f"RepoGuard available at http://127.0.0.1:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
