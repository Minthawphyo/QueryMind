"""Shared state object that flows between every agent node in the graph."""
from typing import Optional, TypedDict, List, Any


class AgentState(TypedDict, total=False):
    # Identity / routing
    thread_id: str
    db_id: str

    # Input
    question: str

    # Schema context (filled by retrieve_schema node)
    schema_context: str

    # SQL generation
    sql: Optional[str]
    explanation: Optional[str]

    # Validation / execution feedback (used to drive retry loop)
    validation_error: Optional[str]
    execution_error: Optional[str]

    # Execution results
    result_columns: Optional[List[str]]
    result_rows: Optional[List[List[Any]]]

    # Final output
    answer: Optional[str]

    # Conversation memory: compact record of completed prior turns in this
    # thread (question/sql/answer/result sample), so a follow-up like
    # "plot this" or "what about last month" can be resolved instead of
    # being generated from the literal text alone with no context.
    history: Optional[List[dict]]

    # Retry bookkeeping
    retries: int
    max_retries: int

    # Human-in-the-loop approval gate
    approved: bool
