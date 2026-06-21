"""Connection Agent: generic SQLAlchemy connector + schema introspection.

Lets the user point at ANY SQL database (Postgres, MySQL, SQLite, MSSQL, etc.)
via a standard SQLAlchemy connection string. Schema introspection happens once
per connection and is cached, so repeated questions don't re-scan the DB.

Also supports two non-developer-friendly ways to get a connection_string:
  - build_connection_string(): assembled from a host/port/user/password form
  - create_sqlite_from_tabular(): turns an uploaded CSV/Excel file into a
    throwaway SQLite database, so a user with no database at all can still
    use the app.
"""
import os
import tempfile
import uuid
from typing import Dict
from urllib.parse import quote_plus

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine

# In-memory registries. Swap for a real datastore (Redis/Postgres) in production.
_ENGINES: Dict[str, Engine] = {}
_SCHEMA_CACHE: Dict[str, str] = {}
_SCHEMA_GRAPH_CACHE: Dict[str, dict] = {}

SAMPLE_ROWS_PER_TABLE = 3
MAX_TABLES_INTROSPECTED = 50  # guardrail for very large schemas

# Drivers used for each friendly "database type" choice in the connect form.
DB_TYPE_DRIVERS = {
    "postgresql": "postgresql+psycopg2",
    "mysql": "mysql+pymysql",
    "mssql": "mssql+pyodbc",
}
DEFAULT_PORTS = {
    "postgresql": 5432,
    "mysql": 3306,
    "mssql": 1433,
}


def build_connection_string(
    db_type: str,
    host: str,
    username: str,
    password: str,
    database: str,
    port: int | None = None,
) -> str:
    """Assembles a SQLAlchemy connection string from plain form fields, so a
    non-developer never has to type or understand a connection string."""
    if db_type not in DB_TYPE_DRIVERS:
        raise ValueError(f"Unsupported database type: {db_type}")

    driver = DB_TYPE_DRIVERS[db_type]
    port = port or DEFAULT_PORTS[db_type]
    user_part = quote_plus(username)
    pass_part = f":{quote_plus(password)}" if password else ""
    return f"{driver}://{user_part}{pass_part}@{host}:{port}/{database}"


def create_sqlite_from_tabular(file_bytes: bytes, filename: str) -> str:
    """Loads an uploaded CSV/Excel file into a fresh local SQLite database
    and returns its connection string. Lets a user with spreadsheets but no
    real database still use the app — no SQL knowledge required upfront."""
    import pandas as pd

    if filename.lower().endswith((".xlsx", ".xls")):
        df = pd.read_excel(pd.io.common.BytesIO(file_bytes))
    else:
        df = pd.read_csv(pd.io.common.BytesIO(file_bytes))

    table_name = os.path.splitext(os.path.basename(filename))[0]
    table_name = "".join(c if c.isalnum() else "_" for c in table_name) or "data"

    tmp_path = os.path.join(tempfile.gettempdir(), f"upload_{uuid.uuid4().hex}.db")
    engine = create_engine(f"sqlite:///{tmp_path}")
    df.to_sql(table_name, engine, index=False, if_exists="replace")
    engine.dispose()

    return f"sqlite:///{tmp_path}"


def connect_database(connection_string: str) -> str:
    """Validates a connection and registers it under a new db_id."""
    engine = create_engine(connection_string, pool_pre_ping=True)
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))  # fail fast if creds/string are bad

    db_id = str(uuid.uuid4())
    _ENGINES[db_id] = engine
    _SCHEMA_CACHE[db_id] = _introspect_schema(engine)
    _SCHEMA_GRAPH_CACHE[db_id] = _build_schema_graph(engine)
    return db_id


def get_engine(db_id: str) -> Engine:
    if db_id not in _ENGINES:
        raise KeyError(f"Unknown db_id: {db_id}. Call /connect first.")
    return _ENGINES[db_id]


def get_schema_context(db_id: str) -> str:
    return _SCHEMA_CACHE[db_id]


def get_schema_graph(db_id: str) -> dict:
    """Structured {tables, edges} shape for the frontend's node-graph diagram
    (as opposed to get_schema_context's plain-text version for the LLM)."""
    return _SCHEMA_GRAPH_CACHE.get(db_id, {"tables": [], "edges": []})


def _build_schema_graph(engine: Engine) -> dict:
    """Lightweight pass (no row sampling) over the same inspector data used
    by _introspect_schema, shaped for rendering as a node/edge diagram:
    tables become nodes, foreign keys become directed edges."""
    inspector = inspect(engine)
    tables = inspector.get_table_names()[:MAX_TABLES_INTROSPECTED]

    nodes = []
    edges = []
    for table in tables:
        columns = inspector.get_columns(table)
        pk = inspector.get_pk_constraint(table).get("constrained_columns", [])
        fks = inspector.get_foreign_keys(table)

        nodes.append({
            "name": table,
            "columns": [c["name"] for c in columns],
            "pk": pk,
        })
        for fk in fks:
            referred = fk.get("referred_table")
            if referred:
                edges.append({"from": table, "to": referred})

    return {"tables": nodes, "edges": edges}


def _introspect_schema(engine: Engine) -> str:
    """Builds a plain-text schema description the LLM can read as context."""
    inspector = inspect(engine)
    tables = inspector.get_table_names()[:MAX_TABLES_INTROSPECTED]

    blocks = []
    with engine.connect() as conn:
        for table in tables:
            columns = inspector.get_columns(table)
            pk = inspector.get_pk_constraint(table).get("constrained_columns", [])
            fks = inspector.get_foreign_keys(table)

            col_lines = []
            for col in columns:
                marker = " [PK]" if col["name"] in pk else ""
                col_lines.append(f"    - {col['name']} ({col['type']}){marker}")

            fk_lines = [
                f"    - {fk['constrained_columns']} -> {fk['referred_table']}.{fk['referred_columns']}"
                for fk in fks
            ]

            sample = ""
            try:
                rows = conn.execute(
                    text(f'SELECT * FROM "{table}" LIMIT {SAMPLE_ROWS_PER_TABLE}')
                ).fetchall()
                if rows:
                    sample = "\n    sample rows: " + str([tuple(r) for r in rows])
            except Exception:
                pass  # sampling is best-effort; never fail introspection over it

            block = f"Table: {table}\n  columns:\n" + "\n".join(col_lines)
            if fk_lines:
                block += "\n  foreign keys:\n" + "\n".join(fk_lines)
            block += sample
            blocks.append(block)

    return "\n\n".join(blocks)
