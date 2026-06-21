# SQL Database Agent — Frontend Redesign: General & Requirements

## 1. General Description

The SQL Database Agent is a multi-agent system that lets a user connect to a database (or upload a spreadsheet), ask a question in plain English, and get back a verified SQL query plus a natural-language answer with results. A LangGraph pipeline of five agents handles this end to end, with a human-approval checkpoint before any SQL actually runs against the database.

This document specifies what the frontend redesign must support so the new UI can be built (by an AI website builder or a developer) without breaking the existing FastAPI backend. **No backend changes are required or expected** — this is a frontend-only rebuild against the current API contract.

## 2. Goals

- Replace the current plain, single-column frontend with a polished, two-column, icon-rich UI.
- Make the agent's work visible in real time: a live "pipeline" animation showing which of the 5 agent stages is currently running.
- Preserve every existing feature and connect method — nothing is removed, only redesigned.
- Keep the frontend framework-light enough to drop into the existing FastAPI `static/` folder (plain HTML/CSS/JS preferred; React acceptable if a build step is added).

## 3. Functional Requirements

### 3.1 Connect to a data source (4 methods, tabbed UI)
| Method | Endpoint | Body | Notes |
|---|---|---|---|
| Saved profile | `POST /connect/profile` | `{name}` | Names listed via `GET /profiles` → `{profiles: string[]}` |
| DB login form | `POST /connect/structured` | `{db_type, host, username, password, database, port, save_as}` | `db_type` ∈ postgresql/mysql/mssql; `save_as` optional |
| File upload | `POST /connect/upload` | multipart, field `file` | CSV/Excel → auto-built SQLite |
| Raw connection string | `POST /connect` | `{connection_string}` | Advanced/developer path |

All four return on success:
```json
{
  "db_id": "string",
  "schema": "string (text schema preview)",
  "schema_graph": {
    "tables": [{"name": "string", "columns": ["string"], "pk": ["string"]}],
    "edges": [{"from": "table", "to": "table"}]
  }
}
```
Errors return HTTP 400 with `{"detail": "string"}` — must be shown inline, not as a console error.

### 3.2 Schema diagram
Render `schema_graph` as a node/edge diagram: tables as nodes (name + column preview), foreign keys as directed edges. Must update whenever a new connection succeeds.

### 3.3 Ask a question → pipeline animation → approval
- Text input + submit button, disabled until a `db_id` exists.
- Calls `POST /ask/stream` with `{db_id, question, thread_id}` (`thread_id` null on first ask).
- Response is an SSE stream (POST body, so must be consumed via `fetch()` + `ReadableStream`, not `EventSource`). Events:
  - `step` → `{node, thread_id}`, node ∈ `retrieve_schema, generate_sql, validate_sql, execute_sql, synthesize_answer` — drives the pipeline animation (mark previous done, current active).
  - `final` → `{thread_id, status, sql, explanation, answer, columns, rows, previous_error}`. `status` is `awaiting_approval` or `done`.
  - `error` → `{thread_id, detail}`.
- On `awaiting_approval`: show proposed SQL + explanation, with Approve/Cancel actions. If `previous_error` present, show it as a retry warning.
- On Approve: `POST /confirm/stream` with `{thread_id}`, same SSE handling. Result may again be `awaiting_approval` (agent retried after a failed execution) — must loop back to the approval card rather than treating it as an error.
- On `done`: render `answer` text, and if `columns`/`rows` present, render a results table.

### 3.4 Pipeline animation requirements
Exactly 5 stages, in this order, matching backend node names exactly: `retrieve_schema → generate_sql → validate_sql → execute_sql → synthesize_answer`. Each stage has 4 visual states: idle, active (animated/pulsing), done, error. A `give_up` signal from the backend (graph ends without reaching synthesis) should mark the current active stage as error.

## 4. Non-Functional / Design Requirements

- **Layout:** two columns. Left = connect panel + schema diagram. Right = question, pipeline, approval, answer.
- **Visual style:** modern SaaS look — rounded corners, soft shadows, consistent icon set, accent color, smooth transitions on state changes.
- **Responsiveness:** usable down to tablet width at minimum; columns may stack on narrow screens.
- **No build step preferred:** single `index.html` with inline CSS/JS, served by FastAPI's `StaticFiles`, calling all endpoints as same-origin relative paths.
- **No new client-side storage requirements** — `db_id`/`thread_id` can live in memory (JS variables); no localStorage needed.
- **Accessibility baseline:** sufficient color contrast, visible focus states, form labels.

## 5. Acceptance Criteria

- All 4 connect methods work end to end against the existing backend with no API changes.
- Schema diagram renders correctly for at least 2 tables with a foreign key.
- Asking a question shows each pipeline stage activating in real time (not just a single spinner) and ends in either an approval card or an answer.
- Approving SQL executes and displays results; a simulated execution failure correctly re-shows the approval card with `previous_error` rather than erroring out.
- Existing backend files (`app/main.py`, `app/db.py`, `app/graph.py`, etc.) require zero modification.
