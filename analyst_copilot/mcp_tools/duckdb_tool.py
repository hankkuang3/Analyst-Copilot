import re
from typing import Any

import duckdb
import pandas as pd


ALLOWED_TABLE = "account_performance"
_FORBIDDEN_SQL = re.compile(
    r"\b(attach|call|copy|create|delete|drop|export|import|install|"
    r"insert|load|pragma|read_blob|read_csv\w*|read_json\w*|read_parquet\w*|"
    r"read_text|replace|select\s+.*\binto\b|set|sqlite_scan|update|"
    r"writefile|postgres_scan|http_get|http_post)\b",
    re.IGNORECASE | re.DOTALL,
)
_SOURCE = re.compile(r"\b(?:from|join)\s+([a-zA-Z_][a-zA-Z0-9_]*)", re.IGNORECASE)


def build_demo_data(seed: int = 20261103, accounts: int = 300) -> pd.DataFrame:
    """Generate fictional repeat-observation data in memory; no production data is read."""
    if accounts < 30:
        raise ValueError("accounts must be at least 30 for a meaningful demo")

    import numpy as np

    rng = np.random.default_rng(seed)
    segments = rng.choice(["everyday", "online", "travel"], size=accounts, p=[0.5, 0.35, 0.15])
    channels = rng.choice(["branch", "digital"], size=accounts, p=[0.3, 0.7])
    base_scores = rng.normal(685, 58, size=accounts)
    base_balances = rng.uniform(300, 7000, size=accounts)
    rows: list[dict[str, Any]] = []

    periods = [("2026-09", 0, 0.050), ("2026-10", -8, 0.061), ("2026-11", -24, 0.105)]
    for period, score_shift, base_bad_rate in periods:
        for index in range(accounts):
            segment = str(segments[index])
            score = int(round(base_scores[index] + score_shift + rng.normal(0, 18)))
            segment_risk = {"everyday": 0.0, "online": 0.035, "travel": 0.012}[segment]
            low_score_risk = max(0, (650 - score) / 1000)
            bad_probability = min(0.65, base_bad_rate + segment_risk + low_score_risk)
            m1_bad = int(rng.random() < bad_probability)
            balance = float(round(base_balances[index], 2)) if m1_bad else 0.0
            recovery_fraction = float(rng.uniform(0.12, 0.62)) if m1_bad else 0.0
            rows.append(
                {
                    "account_id": f"SIM-{index + 1:04d}",
                    "period": period,
                    "segment": segment,
                    "channel": str(channels[index]),
                    "score": score,
                    "approved": int(score >= 600),
                    "m1_bad": m1_bad,
                    "bad_debt_amount": balance,
                    "recovered_amount": round(balance * recovery_fraction, 2),
                    "score_band": "low" if score < 600 else "mid" if score < 700 else "high",
                }
            )
    return pd.DataFrame(rows)


class DemoReadOnlyDatabase:
    def __init__(self, data: pd.DataFrame | None = None) -> None:
        self.data = data if data is not None else build_demo_data()
        self.connection = duckdb.connect(":memory:")
        self.connection.register(ALLOWED_TABLE, self.data)

    def execute_select(self, sql: str) -> tuple[list[str], list[tuple[Any, ...]]]:
        statement_text = sql.strip()
        if not statement_text:
            raise ValueError("SQL query must not be empty")
        if re.search(r"\b(?:from|join)\s*\(", statement_text, re.IGNORECASE):
            raise ValueError("Subqueries as table sources are not allowed")

        statements = duckdb.extract_statements(statement_text)
        if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
            raise ValueError("Only one read-only SELECT statement is allowed")
        if _FORBIDDEN_SQL.search(statement_text):
            raise ValueError("SQL contains a prohibited operation or file-access function")

        sources = _SOURCE.findall(statement_text)
        if not sources or any(name.lower() != ALLOWED_TABLE for name in sources):
            raise ValueError(f"Queries must read only from the {ALLOWED_TABLE} table")

        cursor = self.connection.execute(statement_text)
        return [column[0] for column in cursor.description], cursor.fetchall()

    def close(self) -> None:
        self.connection.close()
