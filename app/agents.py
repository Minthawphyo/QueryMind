"""The actual agents: SQL Generator, Validator, Executor, Synthesizer.

Each function takes the shared AgentState dict and returns a partial update
(LangGraph merges it into state). This is the standard LangGraph node shape.
"""
import datetime
import json
import re
from decimal import Decimal
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from sqlalchemy import text

from app.db import get_engine, get_schema_context
from app.state import AgentState

# Two model tiers: a stronger model for reasoning, a cheap one for the
# validator pass where the task is narrow (classification, not generation).
GENERATOR_LLM = ChatOpenAI(
    model="gpt-4o",
    temperature=0,
    model_kwargs={"response_format": {"type": "json_object"}},
)
SYNTHESIS_LLM = ChatOpenAI(model="gpt-4o", temperature=0.2)

FORBIDDEN_KEYWORDS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|GRANT|REVOKE|CREATE)\b",
    re.IGNORECASE,
)
DEFAULT_ROW_LIMIT = 200
QUERY_TIMEOUT_SECONDS = 10


# ---------------------------------------------------------------------------
# Node: retrieve_schema
# ---------------------------------------------------------------------------
def retrieve_schema(state: AgentState) -> dict:
    """Pulls the cached schema for this db_id into state.

    For very large databases you'd swap this for a vector-search retriever
    that only pulls the tables relevant to the question. Kept simple here.
    """
    schema = get_schema_context(state["db_id"])
    return {"schema_context": schema}


# ---------------------------------------------------------------------------
# Node: generate_sql
# ---------------------------------------------------------------------------
def _format_history(history: list) -> str:
    """Renders prior completed turns in this thread as compact context so
    the model can resolve follow-up references ("this", "that", "plot it")
    instead of generating SQL from the literal new question text alone,
    with zero memory of what was just discussed."""
    if not history:
        return ""
    lines = [
        "Conversation so far in this thread (most recent last). Use it to "
        "resolve words like 'this', 'that', 'it', 'the above', or 'the "
        "previous result' in the new question below:"
    ]
    for i, turn in enumerate(history, 1):
        lines.append(
            f"{i}. Q: {turn.get('question')}\n"
            f"   SQL used: {turn.get('sql')}\n"
            f"   Answer given: {turn.get('answer')}\n"
            f"   Result columns: {turn.get('columns')} "
            f"({turn.get('row_count')} row(s) total; sample: {turn.get('sample_rows')})"
        )
    return "\n".join(lines) + "\n\n"


def generate_sql(state: AgentState) -> dict:
    """Asks the LLM for a SQL query + explanation.

    If this is a retry (validation_error or execution_error is set), the
    error is included so the model can self-correct instead of repeating
    the same mistake.
    """
    feedback = state.get("validation_error") or state.get("execution_error")
    retry_note = (
        f"\n\nYour previous attempt failed with this error, fix it:\n{feedback}"
        if feedback
        else ""
    )
    history_block = _format_history(state.get("history") or [])

    system = SystemMessage(content=(
        "You are a SQL generation agent. Given a database schema and a "
        "natural-language question, write a single READ-ONLY SQL query "
        "(SELECT only) that answers it. Respond with strict JSON only, "
        f'in the form: {{"sql": "...", "explanation": "..."}}. '
        f"Always include a LIMIT clause (max {DEFAULT_ROW_LIMIT} rows) if "
        "the query is not already aggregated to a small result.\n\n"
        "If the new question refers back to earlier conversation — words "
        "like 'this', 'that', 'it', 'the above', or a request to "
        "plot/chart/visualize/graph/breakdown the previous result without "
        "stating new filters or grouping — do NOT invent an unrelated "
        "query against some other column. Re-run the most recent previous "
        "query's data (same SELECT, same filters) unless the new question "
        "explicitly asks for a different grouping/dimension (e.g. 'plot "
        "this by month' or 'broken down by country'), in which case adapt "
        "the previous query to add that grouping while keeping the same "
        "underlying subject matter."
    ))
    human = HumanMessage(content=(
        f"Schema:\n{state['schema_context']}\n\n"
        f"{history_block}"
        f"Question: {state['question']}{retry_note}"
    ))

    response = GENERATOR_LLM.invoke([system, human])
    raw = (response.content or "").strip()

    # Defensive cleanup: even with response_format=json_object this guards
    # against an occasional ```json ... ``` wrapper or stray whitespace.
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw).strip()

    try:
        parsed = json.loads(raw)
        sql = parsed["sql"]
        explanation = parsed.get("explanation", "")
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        # Don't crash the request — feed the bad output back in as a retry,
        # same as a validation/execution error, and count it as an attempt.
        return {
            "sql": "",
            "explanation": "",
            "validation_error": f"Model did not return valid JSON ({exc}). Raw output: {raw[:300]}",
            "execution_error": None,
            "retries": state.get("retries", 0) + 1,
        }

    return {
        "sql": sql,
        "explanation": explanation,
        "validation_error": None,
        "execution_error": None,
    }


# ---------------------------------------------------------------------------
# Node: validate_sql
# ---------------------------------------------------------------------------
def validate_sql(state: AgentState) -> dict:
    """Static safety check before anything touches the real database."""
    # generate_sql may have already set a validation_error (e.g. bad JSON
    # from the model) and an empty sql string — pass that straight through
    # rather than crashing on an empty/missing query here.
    if state.get("validation_error"):
        return {"validation_error": state["validation_error"]}

    sql = (state.get("sql") or "").strip().rstrip(";")
    if not sql:
        return {
            "validation_error": "Model returned an empty query.",
            "retries": state.get("retries", 0) + 1,
        }

    if not re.match(r"^\s*SELECT\b", sql, re.IGNORECASE):
        return {
            "validation_error": "Only SELECT statements are permitted.",
            "retries": state.get("retries", 0) + 1,
        }

    if FORBIDDEN_KEYWORDS.search(sql):
        return {
            "validation_error": "Query contains a forbidden write/DDL keyword.",
            "retries": state.get("retries", 0) + 1,
        }

    if "limit" not in sql.lower():
        sql = f"{sql} LIMIT {DEFAULT_ROW_LIMIT}"

    return {"sql": sql, "validation_error": None}


def route_after_validate(state: AgentState) -> Literal["retry", "proceed", "give_up"]:
    if not state.get("validation_error"):
        return "proceed"
    if state.get("retries", 0) < state.get("max_retries", 2):
        return "retry"
    return "give_up"


# ---------------------------------------------------------------------------
# Node: execute_sql  (graph is configured to pause for human approval
# immediately before this node runs — see app/graph.py)
# ---------------------------------------------------------------------------
def _json_safe(value):
    """Real databases return driver-specific Python types (date/datetime,
    Decimal, bytes, UUID, ...) that json.dumps can't serialize on its own —
    SQLite mostly avoids this by storing everything as text/int/float, which
    is why this only shows up against Postgres/MySQL/MSSQL. Normalize here,
    once, so every downstream consumer (the SSE stream, the JSON response,
    and the LLM prompt in synthesize_answer) gets plain JSON-safe values."""
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value.isoformat()
    if isinstance(value, datetime.timedelta):
        return str(value)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    return value


def execute_sql(state: AgentState) -> dict:
    engine = get_engine(state["db_id"])
    try:
        with engine.connect() as conn:
            conn = conn.execution_options(timeout=QUERY_TIMEOUT_SECONDS)
            result = conn.execute(text(state["sql"]))
            columns = list(result.keys())
            rows = [[_json_safe(v) for v in r] for r in result.fetchall()]
        return {
            "result_columns": columns,
            "result_rows": rows,
            "execution_error": None,
        }
    except Exception as exc:
        return {"execution_error": str(exc), "retries": state.get("retries", 0) + 1}


def route_after_execute(state: AgentState) -> Literal["retry", "synthesize", "give_up"]:
    if not state.get("execution_error"):
        return "synthesize"
    if state.get("retries", 0) < state.get("max_retries", 2):
        return "retry"
    return "give_up"


# ---------------------------------------------------------------------------
# Node: synthesize_answer
# ---------------------------------------------------------------------------
def synthesize_answer(state: AgentState) -> dict:
    system = SystemMessage(content=(
        "You answer the user's question in plain English using the provided "
        "SQL result. Be concise and concrete — cite actual numbers/values "
        "from the result, don't restate the query."
    ))
    human = HumanMessage(content=(
        f"Question: {state['question']}\n"
        f"SQL used: {state['sql']}\n"
        f"Columns: {state.get('result_columns')}\n"
        f"Rows: {state.get('result_rows')}"
    ))
    response = SYNTHESIS_LLM.invoke([system, human])
    return {"answer": response.content}


def give_up(state: AgentState) -> dict:
    reason = state.get("validation_error") or state.get("execution_error")
    return {"answer": f"I couldn't produce a safe, working query: {reason}"}
