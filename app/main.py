"""FastAPI layer: connect to a DB, ask a question (proposes SQL), confirm
(executes + returns the answer). Two-step /ask + /confirm flow implements
the human-in-the-loop approval gate from the architecture doc.

Three ways to connect, aimed at different users:
  - /connect            raw SQLAlchemy connection string (developers)
  - /connect/structured friendly host/port/user/password form (any user who
                        knows their DB's login details, no string needed)
  - /connect/upload     CSV/Excel file -> auto-built SQLite DB (users with
                        no database at all, just spreadsheets)
  - /connect/profile    reconnect via a name an admin saved earlier
                        (end users who should never see credentials)
"""
import json as json_module
import os
import time
import uuid
from collections import defaultdict, deque
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# Load .env from the project root explicitly (parent of this app/ folder),
# instead of relying on the current working directory. This is what was
# breaking on Windows: load_dotenv() with no path silently does nothing if
# uvicorn's cwd isn't exactly the project root, leaving OPENAI_API_KEY unset.
ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(dotenv_path=ENV_PATH, override=True)

from app.db import (
    connect_database,
    get_schema_context,
    get_schema_graph,
    build_connection_string,
    create_sqlite_from_tabular,
)
from app.graph import sql_agent_graph
from app.profiles import save_profile, list_profile_names, get_profile_connection_string




if not os.getenv("OPENAI_API_KEY"):
    raise RuntimeError(
        f"OPENAI_API_KEY not found. Looked for it in: {ENV_PATH}\n"
        f"That file {'exists' if ENV_PATH.exists() else 'does NOT exist'}.\n"
        "Make sure it contains a line exactly like:\n"
        "OPENAI_API_KEY=sk-...\n"
        "with no quotes, no spaces around '=', and no trailing characters."
    )

app = FastAPI(title="Multi-Agent SQL Assistant")

# CORS: lets a frontend served from a different origin (e.g. a separately
# hosted website, or local file://) call this API. Not needed when the
# frontend is served from this same app (see bottom of file), but harmless
# to leave on, and necessary the moment you deploy frontend/backend separately.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Demo mode: set DEMO_MODE=true (env var) for any public-facing deploy.
#
# What it locks down:
#   - /connect, /connect/structured, /connect/upload, /connect/profile are
#     disabled (403). Without this, any anonymous visitor could type an
#     arbitrary SQLAlchemy connection string into the Advanced tab and make
#     this server open a connection to it — including internal/private
#     network addresses (SSRF), not just "their own database".
#   - The only way to connect is the new /connect/demo endpoint, which
#     always points at one fixed, server-configured database
#     (DEMO_DB_CONNECTION_STRING). Set that to a database you're comfortable
#     with strangers querying (the seed_complex_postgres.sql schema is a
#     reasonable choice).
#   - Rate limiting kicks in on /ask, /ask/stream, /confirm, /confirm/stream
#     to cap OpenAI cost exposure from anonymous traffic.
#
# Locally / in development, leave DEMO_MODE unset (or "false") and none of
# this applies — every connect method and unlimited questions work as before.
# ---------------------------------------------------------------------------
DEMO_MODE = os.getenv("DEMO_MODE", "false").strip().lower() in ("1", "true", "yes")
DEMO_DB_CONNECTION_STRING = os.getenv("DEMO_DB_CONNECTION_STRING", "")

RATE_LIMIT_PER_MINUTE = int(os.getenv("RATE_LIMIT_PER_MINUTE", "10"))
RATE_LIMIT_PER_DAY = int(os.getenv("RATE_LIMIT_PER_DAY", "100"))

# Per-IP request timestamps, used only when DEMO_MODE is on. In-memory by
# design (same single-process assumption as the rest of this app's state —
# see _ENGINES/_PROFILES/MemorySaver) — fine for a single-instance demo
# deploy, not a substitute for real auth/billing controls in production.
_RATE_BUCKETS: dict = defaultdict(deque)
_RATE_LIMITED_PATHS = {"/ask", "/ask/stream", "/confirm", "/confirm/stream"}


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _check_rate_limit(ip: str) -> str | None:
    """Returns an error message if the IP is over the limit, else None."""
    now = time.time()
    bucket = _RATE_BUCKETS[ip]
    while bucket and now - bucket[0] > 86400:
        bucket.popleft()
    minute_count = sum(1 for t in bucket if now - t <= 60)
    if minute_count >= RATE_LIMIT_PER_MINUTE:
        return f"Rate limit reached: max {RATE_LIMIT_PER_MINUTE} questions/minute on this demo. Try again shortly."
    if len(bucket) >= RATE_LIMIT_PER_DAY:
        return f"Daily limit reached: max {RATE_LIMIT_PER_DAY} questions/day on this demo. Try again tomorrow."
    bucket.append(now)
    return None


@app.middleware("http")
async def demo_rate_limit_middleware(request: Request, call_next):
    if DEMO_MODE and request.method == "POST" and request.url.path in _RATE_LIMITED_PATHS:
        error = _check_rate_limit(_client_ip(request))
        if error:
            return JSONResponse(status_code=429, content={"detail": error})
    return await call_next(request)


@app.get("/config")
def get_config():
    """Lets the frontend know whether it should hide the bring-your-own-
    database tabs and show only the demo-connect option."""
    return {"demo_mode": DEMO_MODE}


def _connect_and_describe(connection_string: str) -> dict:
    try:
        db_id = connect_database(connection_string)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not connect: {exc}")
    return {
        "db_id": db_id,
        "schema": get_schema_context(db_id),
        "schema_graph": get_schema_graph(db_id),
    }


class ConnectRequest(BaseModel):
    connection_string: str
    save_as: str | None = None  # optional friendly name to save this connection under


def _block_in_demo_mode():
    if DEMO_MODE:
        raise HTTPException(
            status_code=403,
            detail="This connect method is disabled in demo mode. Use the demo database (/connect/demo) instead.",
        )


@app.post("/connect/demo")
def connect_demo():
    """Demo-mode path: connects to one fixed, server-configured database.
    This is the only connect method enabled when DEMO_MODE=true — it takes
    no user input, so it carries none of the SSRF / arbitrary-connection-
    string risk that /connect, /connect/structured, etc. would on a public
    deploy."""
    if not DEMO_DB_CONNECTION_STRING:
        raise HTTPException(
            status_code=503,
            detail="Demo database is not configured on this server (set DEMO_DB_CONNECTION_STRING).",
        )
    return _connect_and_describe(DEMO_DB_CONNECTION_STRING)


@app.post("/connect")
def connect(req: ConnectRequest):
    """Advanced/developer path: raw SQLAlchemy connection string."""
    _block_in_demo_mode()
    result = _connect_and_describe(req.connection_string)
    if req.save_as:
        save_profile(req.save_as, req.connection_string)
    return result


class StructuredConnectRequest(BaseModel):
    db_type: str  # "postgresql" | "mysql" | "mssql"
    host: str
    username: str
    password: str = ""
    database: str
    port: int | None = None
    save_as: str | None = None  # optional friendly name to save this connection under


@app.post("/connect/structured")
def connect_structured(req: StructuredConnectRequest):
    """Friendly form path: host/port/username/password/database fields,
    no connection-string knowledge required."""
    try:
        connection_string = build_connection_string(
            db_type=req.db_type,
            host=req.host,
            username=req.username,
            password=req.password,
            database=req.database,
            port=req.port,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    result = _connect_and_describe(connection_string)

    if req.save_as:
        save_profile(req.save_as, connection_string)

    return result


@app.post("/connect/upload")
async def connect_upload(file: UploadFile = File(...)):
    """No-database path: upload a CSV/Excel file, it becomes a SQLite table."""
    contents = await file.read()
    try:
        connection_string = create_sqlite_from_tabular(contents, file.filename)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not read file: {exc}")
    return _connect_and_describe(connection_string)


@app.get("/profiles")
def get_profiles():
    """Lists saved connection profile names (never returns credentials)."""
    return {"profiles": list_profile_names()}


class ProfileConnectRequest(BaseModel):
    name: str


@app.post("/connect/profile")
def connect_profile(req: ProfileConnectRequest):
    """End-user path: reconnect using a profile an admin already saved."""
    try:
        connection_string = get_profile_connection_string(req.name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return _connect_and_describe(connection_string)


def _carry_forward_history(config: dict) -> list:
    """When a new question continues an existing thread, snapshot the
    just-finished turn (question/sql/answer/result sample) into a compact
    history entry. Without this, generate_sql sees only the literal new
    question text with no memory of what was just discussed, so follow-ups
    like "plot this" produce SQL against an unrelated column."""
    try:
        snapshot = sql_agent_graph.get_state(config)
    except Exception:
        return []
    values = snapshot.values or {}
    if not values.get("answer"):
        # Previous turn never completed (e.g. still awaiting approval) —
        # nothing finished to remember yet.
        return list(values.get("history") or [])

    history = list(values.get("history") or [])
    rows = values.get("result_rows") or []
    history.append({
        "question": values.get("question"),
        "sql": values.get("sql"),
        "answer": values.get("answer"),
        "columns": values.get("result_columns") or [],
        "row_count": len(rows),
        "sample_rows": rows[:5],
    })
    return history[-5:]  # bound prompt size to the last 5 completed turns


class AskRequest(BaseModel):
    db_id: str
    question: str
    thread_id: str | None = None  # omit to start a new conversation


@app.post("/ask")
def ask(req: AskRequest):
    """Runs the graph up to (but not including) execution, and returns the
    proposed SQL + explanation for the user to approve."""
    thread_id = req.thread_id or str(uuid.uuid4())
    config = {"configurable": {"thread_id": thread_id}}
    history = _carry_forward_history(config) if req.thread_id else []

    initial_state = {
        "thread_id": thread_id,
        "db_id": req.db_id,
        "question": req.question,
        "history": history,
        "retries": 0,
        "max_retries": 2,
        "approved": False,
    }

    sql_agent_graph.invoke(initial_state, config)
    snapshot = sql_agent_graph.get_state(config)

    if not snapshot.next:
        # Graph already finished (e.g. gave up before reaching execution).
        return {"thread_id": thread_id, "status": "done", "answer": snapshot.values.get("answer")}

    return {
        "thread_id": thread_id,
        "status": "awaiting_approval",
        "sql": snapshot.values.get("sql"),
        "explanation": snapshot.values.get("explanation"),
    }


class ConfirmRequest(BaseModel):
    thread_id: str


@app.post("/confirm")
def confirm(req: ConfirmRequest):
    """Resumes a paused graph (executes the approved SQL, then synthesizes
    the final natural-language answer)."""
    config = {"configurable": {"thread_id": req.thread_id}}

    # Passing None resumes from exactly where the graph was interrupted.
    sql_agent_graph.invoke(None, config)
    snapshot = sql_agent_graph.get_state(config)

    if snapshot.next:
        # Execution failed and the agent looped back to generate a new
        # query, which paused again at the same interrupt point. This is
        # NOT done yet — it needs another approval for the corrected query.
        return {
            "thread_id": req.thread_id,
            "status": "awaiting_approval",
            "sql": snapshot.values.get("sql"),
            "explanation": snapshot.values.get("explanation"),
            "previous_error": snapshot.values.get("execution_error"),
        }

    return {
        "thread_id": req.thread_id,
        "status": "done",
        "sql": snapshot.values.get("sql"),
        "answer": snapshot.values.get("answer"),
        "columns": snapshot.values.get("result_columns"),
        "rows": snapshot.values.get("result_rows"),
    }


@app.get("/schema/{db_id}")
def schema_graph(db_id: str):
    """Structured tables/edges shape for the frontend's schema diagram."""
    return get_schema_graph(db_id)


def _sse(event: str, data: dict) -> str:
    # default=str is a backstop for any driver-specific type (e.g. UUID)
    # that slips past the normalization already done in execute_sql.
    return f"event: {event}\ndata: {json_module.dumps(data, default=str)}\n\n"


def _stream_graph(graph_input, config: dict, thread_id: str):
    """Drives the graph one node at a time via LangGraph's `.stream(...,
    stream_mode='updates')`, emitting an SSE `step` event the instant each
    node finishes. This is what powers the live pipeline animation on the
    frontend — without it, the browser only finds out the whole run
    happened after the fact, with no way to show which agent is currently
    working."""
    try:
        for update in sql_agent_graph.stream(graph_input, config, stream_mode="updates"):
            for node_name in update.keys():
                yield _sse("step", {"node": node_name, "thread_id": thread_id})
    except Exception as exc:
        yield _sse("error", {"thread_id": thread_id, "detail": str(exc)})
        return

    snapshot = sql_agent_graph.get_state(config)

    if snapshot.next:
        # Paused again -- either the first-ever approval gate, or a retry
        # after a failed execution looped back for a corrected query.
        yield _sse("final", {
            "thread_id": thread_id,
            "status": "awaiting_approval",
            "sql": snapshot.values.get("sql"),
            "explanation": snapshot.values.get("explanation"),
            "previous_error": snapshot.values.get("execution_error"),
        })
        return

    yield _sse("final", {
        "thread_id": thread_id,
        "status": "done",
        "sql": snapshot.values.get("sql"),
        "answer": snapshot.values.get("answer"),
        "columns": snapshot.values.get("result_columns"),
        "rows": snapshot.values.get("result_rows"),
    })


@app.post("/ask/stream")
def ask_stream(req: AskRequest):
    """Same as /ask, but streams a `step` SSE event after each agent node
    finishes (schema retrieval, SQL generation, validation...), then a
    final `final` event with the same payload /ask would have returned."""
    thread_id = req.thread_id or str(uuid.uuid4())
    config = {"configurable": {"thread_id": thread_id}}
    history = _carry_forward_history(config) if req.thread_id else []

    initial_state = {
        "thread_id": thread_id,
        "db_id": req.db_id,
        "question": req.question,
        "history": history,
        "retries": 0,
        "max_retries": 2,
        "approved": False,
    }

    return StreamingResponse(
        _stream_graph(initial_state, config, thread_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/confirm/stream")
def confirm_stream(req: ConfirmRequest):
    """Same as /confirm, but streams a `step` SSE event for each node that
    runs after resuming (execution, then synthesis -- or another
    generate/validate round if execution failed and the graph retried)."""
    config = {"configurable": {"thread_id": req.thread_id}}

    return StreamingResponse(
        _stream_graph(None, config, req.thread_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/health")
def health():
    return {"status": "ok"}


# --- Serve the website ---
# The frontend is a single static HTML/JS file with no build step. Mounting
# it here means `uvicorn app.main:app` runs the ENTIRE product (API + site)
# with one command -- no separate frontend server needed.
@app.get("/")
def serve_index():
    return FileResponse("static/index.html")


app.mount("/static", StaticFiles(directory="static"), name="static")