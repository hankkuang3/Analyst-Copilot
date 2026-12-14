import pandas as pd

from analyst_copilot.mcp_tools.duckdb_tool import DemoReadOnlyDatabase
from analyst_copilot.tool_audit import audited_tool


@audited_tool("duckdb_query.execute_query")
def execute_query(
    sql: str,
    database: "DemoReadOnlyDatabase | None" = None,
) -> pd.DataFrame:
    """Execute one guarded, read-only SQL query and return its rows as a DataFrame.

    Args:
        sql: A single SELECT statement reading only the in-memory synthetic
            ``account_performance`` table.
        database: Optional existing demo database. When omitted, this function
            creates and closes an in-memory database populated with fictional
            Singapore credit-card observations.

    Returns:
        Query result as a DataFrame whose columns preserve SQL result order.

    Business boundary:
        The existing read-only database guard rejects DDL/DML, external file
        access, multiple statements, and sources other than the synthetic table.
        This tool never writes or mutates data.
    """
    owns_database = database is None
    active_database = database or DemoReadOnlyDatabase()
    try:
        columns, rows = active_database.execute_select(sql)
        return pd.DataFrame.from_records(rows, columns=columns)
    finally:
        if owns_database:
            active_database.close()
