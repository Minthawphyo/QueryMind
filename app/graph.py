"""Wires the agent nodes into a LangGraph StateGraph.

Key design point: the graph is configured with
`interrupt_before=["execute_sql"]`. That means the graph runs schema
retrieval -> SQL generation -> validation, then PAUSES automatically right
before anything touches the real database. The FastAPI layer uses this
pause to show the user the proposed SQL and wait for explicit approval
before resuming. This is the human-in-the-loop approval gate from the
architecture doc, implemented natively via LangGraph's checkpointing.
"""
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import StateGraph, START, END

from app.agents import (
    retrieve_schema,
    generate_sql,
    validate_sql,
    route_after_validate,
    execute_sql,
    route_after_execute,
    synthesize_answer,
    give_up,
)
from app.state import AgentState

# A checkpointer persists state between the two API calls (/ask and /confirm)
# that make up one logical question. In production, swap MemorySaver for a
# Postgres/Redis-backed checkpointer so state survives a server restart.
_checkpointer = MemorySaver()


def build_graph():
    graph = StateGraph(AgentState)

    graph.add_node("retrieve_schema", retrieve_schema)
    graph.add_node("generate_sql", generate_sql)
    graph.add_node("validate_sql", validate_sql)
    graph.add_node("execute_sql", execute_sql)
    graph.add_node("synthesize_answer", synthesize_answer)
    graph.add_node("give_up", give_up)

    graph.add_edge(START, "retrieve_schema")
    graph.add_edge("retrieve_schema", "generate_sql")
    graph.add_edge("generate_sql", "validate_sql")

    graph.add_conditional_edges(
        "validate_sql",
        route_after_validate,
        {
            "retry": "generate_sql",
            "proceed": "execute_sql",
            "give_up": "give_up",
        },
    )

    graph.add_conditional_edges(
        "execute_sql",
        route_after_execute,
        {
            "retry": "generate_sql",
            "synthesize": "synthesize_answer",
            "give_up": "give_up",
        },
    )

    graph.add_edge("synthesize_answer", END)
    graph.add_edge("give_up", END)

    return graph.compile(
        checkpointer=_checkpointer,
        interrupt_before=["execute_sql"],
    )


# Built once at import time and reused across requests.
sql_agent_graph = build_graph()
