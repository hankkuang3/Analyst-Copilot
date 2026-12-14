"""Simulated multi-table warehouse (star schema) with a read-only SQL guard.

The warehouse is generated in memory from a fixed seed. All identifiers use the
``SIM-`` prefix so the data can never be mistaken for a real portfolio.

Schema
------
``dim_person`` / ``dim_product`` / ``dim_channel`` / ``dim_date`` plus three
facts: ``fact_application`` (申请-审批-放款), ``fact_repayment`` (按月账龄快照)
and ``fact_limit_price_event`` (定额/定价调整事件，仅虚构模拟).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Sequence

import duckdb
import numpy as np
import pandas as pd

DEFAULT_SEED = 20261103
DEFAULT_AS_OF = "2026-11"
DEFAULT_HISTORY_MONTHS = 16
DEFAULT_PERSON_POOL = 12000
TERM_MONTHS = 12
#: Loan terms offered by the simulated product (months).
TERM_CHOICES = (3, 6, 12, 24)
TERM_WEIGHTS = (0.12, 0.30, 0.46, 0.12)
#: Repayment snapshots are generated for the first ``TERM_MONTHS`` instalments
#: (the observation window never exceeds 16 months in the demo), longer loans
#: are therefore right-censored rather than fabricated.
MAX_REPAYMENT_MOB = 12

ALLOWED_TABLES = {
    "dim_person",
    "dim_product",
    "dim_channel",
    "dim_date",
    "fact_application",
    "fact_repayment",
    "fact_limit_price_event",
}

_FORBIDDEN_SQL = re.compile(
    r"\b(attach|call|copy|create|delete|drop|export|import|install|"
    r"insert|load|pragma|read_blob|read_csv\w*|read_json\w*|read_parquet\w*|"
    r"read_text|replace|select\s+.*\binto\b|set|sqlite_scan|update|"
    r"writefile|postgres_scan|http_get|http_post)\b",
    re.IGNORECASE | re.DOTALL,
)
_SOURCE = re.compile(r"\b(?:from|join)\s+([a-zA-Z_][a-zA-Z0-9_]*)", re.IGNORECASE)

CHANNEL_DEFS = (
    ("SIM-C01", "branch", "线下网点", 0.25, 0.25),
    ("SIM-C02", "digital", "线上直营", 0.60, 0.05),
    ("SIM-C03", "partner", "合作渠道", 0.15, -0.35),
)
PRODUCT_DEFS = (
    ("SIM-PD01", "cash_installment", "现金分期"),
    ("SIM-PD02", "card_installment", "账单分期"),
)
SEGMENTS = ("everyday", "online", "travel")
SEGMENT_LABELS = {"everyday": "日常消费", "online": "线上活跃", "travel": "商旅"}
REGIONS = ("north", "south", "east", "west")
REGION_LABELS = {"north": "华北", "south": "华南", "east": "华东", "west": "西部"}
OCCUPATIONS = ("salary", "self_employed", "merchant", "public", "other")
OCCUPATION_LABELS = {
    "salary": "工薪",
    "self_employed": "自雇",
    "merchant": "个体经营",
    "public": "公职",
    "other": "其他",
}
SEGMENT_RISK = {"everyday": 0.0, "online": 0.05, "travel": 0.12}

#: Five-tier customer lifecycle used by the 新老客 structure views.
CUSTOMER_TYPES = ("new", "in_loan", "settled_0_3", "settled_3_6", "settled_6p")
CUSTOMER_TYPE_LABELS = {
    "new": "新客",
    "in_loan": "在贷",
    "settled_0_3": "结清0-3月",
    "settled_3_6": "结清3-6月",
    "settled_6p": "结清6月以上",
}
NEW_VS_EXISTING_LABELS = {"new": "新客", "existing": "老客"}

#: Ticket-size buckets (放款金额), in yuan. ``未放款`` covers rejected/undrawn.
TICKET_BUCKETS = (
    ("<5k", 0.0, 5_000.0),
    ("5-10k", 5_000.0, 10_000.0),
    ("10-20k", 10_000.0, 20_000.0),
    ("20-50k", 20_000.0, 50_000.0),
    ("≥50k", 50_000.0, float("inf")),
)
TICKET_BUCKET_LABELS = {
    "<5k": "5千以下",
    "5-10k": "5千-1万",
    "10-20k": "1-2万",
    "20-50k": "2-5万",
    "≥50k": "5万以上",
    "未放款": "未放款",
}
#: Pricing (APR) buckets.
PRICING_BUCKETS = (
    ("<8%", 0.0, 0.08),
    ("8-12%", 0.08, 0.12),
    ("12-18%", 0.12, 0.18),
    ("18-24%", 0.18, 0.24),
    ("≥24%", 0.24, float("inf")),
)

#: ABCD 风险分档（定额/定价域）。
#: composite = 0.5*credit_score + 0.3*income_score - 120*debt_ratio；
#: 阈值按模拟客群 ~20/30/30/20 标定（A>=447 / B 415-447 / C 381-415 / D<381）。
RISK_GRADES = ("A", "B", "C", "D")
RISK_GRADE_LABELS = {
    "A": "A档（优）",
    "B": "B档（良）",
    "C": "C档（关注）",
    "D": "D档（高风险）",
}
GRADE_A_THRESHOLD = 447.0
GRADE_B_THRESHOLD = 415.0
GRADE_C_THRESHOLD = 381.0
#: 额度盖帽 = min(月收入 * 分档倍数, 6 万)；档位越差盖帽越紧。
GRADE_LIMIT_MULTIPLE = {"A": 4.0, "B": 3.0, "C": 2.0, "D": 1.5}
LIMIT_CAP_CEILING = 60_000.0
#: BTI 弹性上限（按收入档）：收入越高容忍度越高。
BTI_CAP_BANDS = (
    (6_000.0, 8.0),
    (10_000.0, 10.0),
    (18_000.0, 13.0),
    (30_000.0, 16.0),
)
BTI_CAP_DEFAULT = 20.0
#: 定额/定价调整事件（fact_limit_price_event）模拟参数。
LIMIT_PRICE_EVENT_TYPES = ("limit_up", "limit_down", "price_up", "price_down")
EVENT_REASON_CODES = (
    "utilization_high",
    "score_migration",
    "income_change",
    "risk_migration",
    "competition",
)
EVENT_SAMPLE_RATE = 0.18



def _sigmoid(value: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-value))


def month_range(as_of: str, history_months: int) -> list[str]:
    end = pd.Period(as_of, freq="M")
    start = end - (history_months - 1)
    return [str(period) for period in pd.period_range(start, end, freq="M")]


def month_add(month: str, offset: int) -> str:
    return str(pd.Period(month, freq="M") + offset)


def _score_band(score: float) -> str:
    if score < 600:
        return "low"
    if score < 700:
        return "mid"
    return "high"


def _band_from_dpd(dpd: int) -> str:
    if dpd <= 0:
        return "0"
    if dpd <= 30:
        return "1-30"
    if dpd <= 60:
        return "31-60"
    if dpd <= 90:
        return "61-90"
    return "90+"


DPD_BANDS = ("0", "1-30", "31-60", "61-90", "90+")

# Deliberate, documented anomalies so the monitoring page has something to show.
# Each entry is keyed by application month and only changes the fictional data.
SCENARIO_EFFECTS: dict[str, dict[str, float]] = {
    "2026-02": {"volume": 0.78},
    "2026-04": {"pricing_shift": 0.035},
    "2026-05": {"approval_logit": -0.55},
    "2026-06": {"ticket_shift": -0.22, "term_shift": -2.0},
    "2026-07": {"risk": 0.30},
    "2026-08": {"model_shift": -18.0},
    "2026-09": {"score_shift": 42.0},
    "2026-10": {"new_share": 0.18},
}


def _bucket_lookup(value: float, buckets: tuple[tuple[str, float, float], ...]) -> str:
    for label, low, high in buckets:
        if low <= value < high:
            return label
    return buckets[-1][0]


def pricing_bucket(rate: float) -> str:
    """Map an APR (0.10 = 10%) to its display bucket."""

    return _bucket_lookup(float(rate), PRICING_BUCKETS)


def ticket_bucket(amount: float, disbursed: bool) -> str:
    """Map a disbursed amount to its ticket-size bucket."""

    if not disbursed:
        return "未放款"
    return _bucket_lookup(max(float(amount), 0.0), TICKET_BUCKETS)




@dataclass
class CockpitWarehouse:
    """In-memory DuckDB warehouse exposing only guarded ``SELECT`` queries."""

    tables: dict[str, pd.DataFrame]
    connection: duckdb.DuckDBPyConnection
    as_of: str

    @classmethod
    def from_tables(
        cls, tables: dict[str, pd.DataFrame], as_of: str
    ) -> "CockpitWarehouse":
        connection = duckdb.connect(":memory:")
        for name, frame in tables.items():
            if name not in ALLOWED_TABLES:
                raise ValueError(f"unexpected table registered: {name}")
            connection.register(name, frame)
        return cls(tables=dict(tables), connection=connection, as_of=as_of)

    @classmethod
    def build(
        cls,
        seed: int = DEFAULT_SEED,
        as_of: str = DEFAULT_AS_OF,
        history_months: int = DEFAULT_HISTORY_MONTHS,
    ) -> "CockpitWarehouse":
        tables = build_simulated_warehouse(seed=seed, as_of=as_of, history_months=history_months)
        return cls.from_tables(tables, as_of=as_of)

    @property
    def months(self) -> list[str]:
        return sorted(self.tables["dim_date"]["year_month"].unique().tolist())

    def execute_select(
        self, sql: str, params: Sequence[Any] | None = None
    ) -> tuple[list[str], list[tuple[Any, ...]]]:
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
        if not sources:
            raise ValueError("Query must read from a whitelisted cockpit table")
        unknown = {name.lower() for name in sources} - ALLOWED_TABLES
        if unknown:
            raise ValueError(
                "Queries must read only from cockpit tables; rejected: "
                + ", ".join(sorted(unknown))
            )

        cursor = self.connection.execute(statement_text, list(params or ()))
        return [column[0] for column in cursor.description], cursor.fetchall()

    def query_df(self, sql: str, params: Sequence[Any] | None = None) -> pd.DataFrame:
        columns, rows = self.execute_select(sql, params)
        return pd.DataFrame(rows, columns=columns)

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "CockpitWarehouse":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()



def build_simulated_warehouse(
    seed: int = DEFAULT_SEED,
    as_of: str = DEFAULT_AS_OF,
    history_months: int = DEFAULT_HISTORY_MONTHS,
    person_pool: int = DEFAULT_PERSON_POOL,
) -> dict[str, pd.DataFrame]:
    """Generate the fictional star schema in memory (deterministic by seed)."""

    rng = np.random.default_rng(seed)
    #: Independent stream for the P0/P1 extension fields so the original
    #: application / repayment draws (and therefore existing metrics) stay
    #: byte-for-byte reproducible.
    rng_extra = np.random.default_rng(seed + 104_729)
    #: Third, fully independent stream for the 定额定价 extension fields and the
    #: adjustment-event table so neither ``rng`` nor ``rng_extra`` shifts.
    rng_pricing = np.random.default_rng(seed + 305_419)
    months = month_range(as_of, history_months)

    # ---- dimension: person -------------------------------------------------
    segment_values = rng.choice(list(SEGMENTS), person_pool, p=[0.55, 0.32, 0.13])
    region_values = rng.choice(list(REGIONS), person_pool, p=[0.30, 0.25, 0.25, 0.20])
    base_score = np.clip(rng.normal(690, 58, person_pool), 300, 900)
    income = np.round(np.exp(rng.normal(8.85, 0.45, person_pool)), -2)
    debt_ratio = np.clip(rng.beta(2.0, 5.0, person_pool), 0.0, 1.0)
    multi_head = rng.poisson(1.1, person_pool)
    consumption = np.round(np.exp(rng_extra.normal(8.15, 0.55, person_pool)), -1)
    occupation = rng_extra.choice(
        list(OCCUPATIONS), person_pool, p=[0.42, 0.20, 0.16, 0.10, 0.12]
    )
    person_ids = np.array([f"SIM-P{index + 1:05d}" for index in range(person_pool)])
    #: 定额/定价扩展：客户级负债收入比（BTI）与申请前额度使用率。
    person_bti = np.round(
        np.clip(rng_pricing.lognormal(1.5, 0.75, person_pool), 0.2, 30.0), 2
    )
    person_utilization = np.round(
        np.clip(rng_pricing.beta(2.0, 2.5, person_pool), 0.0, 1.0), 4
    )

    dim_person = pd.DataFrame(
        {
            "person_id": person_ids,
            "segment": segment_values,
            "region": region_values,
            "income": income,
            "debt_ratio": debt_ratio,
            "multi_head": multi_head,
            "base_score": base_score,
            "consumption": consumption,
            "occupation": occupation,
            "bti": person_bti,
            "utilization_pre": person_utilization,
        }
    )

    dim_product = pd.DataFrame(
        [
            {"product_id": pid, "product_name": name, "product_label": label, "term": TERM_MONTHS}
            for pid, name, label in PRODUCT_DEFS
        ]
    )
    dim_channel = pd.DataFrame(
        [
            {"channel_id": cid, "channel_name": name, "channel_label": label, "share": share}
            for cid, name, label, share, _adj in CHANNEL_DEFS
        ]
    )

    # ---- fact: application -------------------------------------------------
    channel_share = np.array([item[3] for item in CHANNEL_DEFS], dtype=float)
    channel_adj = np.array([item[4] for item in CHANNEL_DEFS], dtype=float)

    frames: list[pd.DataFrame] = []
    application_seq = 0

    #: Customer lifecycle memory (index, not person_id) used by the 新老客
    #: state machine. It is updated *after* each month so same-month
    #: applications all see the pre-month snapshot (no self-influence).
    last_draw_idx: dict[int, int] = {}
    last_term: dict[int, int] = {}
    last_settle_idx: dict[int, int] = {}
    reject_cnt: dict[int, int] = {}

    for month_index, month in enumerate(months):
        effects = SCENARIO_EFFECTS.get(month, {})
        seasonal = 1.0 + 0.08 * np.sin(2.0 * np.pi * month_index / 12.0)
        growth = 1.0 + 0.012 * month_index
        base_count = 1150 * seasonal * growth * effects.get("volume", 1.0)
        count = max(200, int(round(base_count + rng.normal(0, 45))))

        person_index = rng.integers(0, person_pool, count)
        channel_index = rng.choice(len(CHANNEL_DEFS), count, p=channel_share)
        product_index = rng.choice(len(PRODUCT_DEFS), count, p=[0.72, 0.28])

        score = np.clip(
            base_score[person_index] + rng.normal(0, 22, count) + effects.get("score_shift", 0.0),
            300,
            900,
        )
        segment = segment_values[person_index]
        region = region_values[person_index]
        seg_adj = np.array([SEGMENT_RISK[value] for value in segment])

        logit = (
            (score - 615) / 55.0
            + channel_adj[channel_index]
            - 2.0 * seg_adj
            - 1.05
            + effects.get("approval_logit", 0.0)
        )
        approved = rng.random(count) < _sigmoid(logit)
        disbursed = approved & (rng.random(count) < 0.88)


        # Keep the legacy draw so the main RNG sequence (and therefore the
        # disbursed amount distribution) is unchanged. ``request_amount`` is the
        # applied principal; only disbursed loans become ``loan_amount``.
        request_amount = income[person_index] * rng.uniform(0.45, 1.5, count) * (
            0.75 + score / 1600.0
        )
        request_amount = np.round(np.clip(request_amount, 3000, 60000) / 100.0) * 100.0
        request_amount = np.round(
            request_amount * (1.0 + effects.get("ticket_shift", 0.0)) / 100.0
        ) * 100.0

        month_start = pd.Period(month, freq="M").start_time
        days_in_month = pd.Period(month, freq="M").days_in_month
        apply_date = month_start + pd.to_timedelta(rng.integers(0, days_in_month, count), unit="D")


        # ---- P0/P1 extension fields (independent RNG stream) --------------
        # A demo acquisition push: a share of applicants is treated as first
        # time when the month carries the ``new_share`` scenario effect.
        if effects.get("new_share"):
            promo = rng_extra.random(count) < effects["new_share"]
            for person in person_index[promo]:
                key = int(person)
                last_draw_idx.pop(key, None)
                last_settle_idx.pop(key, None)
                last_term.pop(key, None)

        history_reject = np.array(
            [reject_cnt.get(int(person), 0) for person in person_index], dtype=int
        )
        is_first = np.array(
            [int(person) not in last_draw_idx for person in person_index], dtype=bool
        )
        prev_draw_gap = np.full(count, np.nan)
        prev_settle_gap = np.full(count, np.nan)
        customer_type = np.empty(count, dtype=object)
        for position, person in enumerate(person_index):
            key = int(person)
            if key not in last_draw_idx:
                customer_type[position] = "new"
                continue
            draw_gap = month_index - last_draw_idx[key]
            prev_draw_gap[position] = draw_gap
            if draw_gap < last_term[key]:
                customer_type[position] = "in_loan"
                continue
            settle_gap = month_index - last_settle_idx[key]
            prev_settle_gap[position] = settle_gap
            if settle_gap <= 3:
                customer_type[position] = "settled_0_3"
            elif settle_gap <= 6:
                customer_type[position] = "settled_3_6"
            else:
                customer_type[position] = "settled_6p"
        customer_type = customer_type.astype(str)
        new_vs_existing = np.where(customer_type == "new", "new", "existing")
        ever_rejected = (history_reject > 0).astype(int)

        term = rng_extra.choice(TERM_CHOICES, count, p=TERM_WEIGHTS).astype(int)
        if effects.get("term_shift"):
            shorter = rng_extra.random(count) < min(abs(effects["term_shift"]) / 4.0, 0.6)
            term = np.where(shorter, 3, term)

        base_pricing = 0.085 + 0.00022 * np.clip(700.0 - score, 0.0, 420.0)
        channel_pricing = np.array([0.0, -0.006, 0.028])[channel_index]
        product_pricing = np.where(product_index == 1, 0.018, 0.0)
        pricing = (
            base_pricing
            + channel_pricing
            + product_pricing
            + effects.get("pricing_shift", 0.0)
            + rng_extra.normal(0.0, 0.008, count)
        )
        pricing = np.round(np.clip(pricing, 0.055, 0.30), 4)

        limit_multiplier = rng_extra.uniform(1.05, 1.75, count)
        credit_limit = np.where(
            approved, np.round(request_amount * limit_multiplier / 100.0) * 100.0, 0.0
        )
        loan_amount = np.where(disbursed, request_amount, 0.0)
        loan_amount = np.minimum(loan_amount, credit_limit)

        income_score = np.clip(
            300.0 + 90.0 * (np.log(income[person_index]) - 8.4), 300, 900
        )
        credit_score = np.clip(
            score + rng_extra.normal(0.0, 12.0, count) + effects.get("model_shift", 0.0),
            300,
            900,
        )
        anti_fraud_score = np.clip(
            score
            + 45.0
            - 22.0 * multi_head[person_index]
            - 18.0 * history_reject
            + rng_extra.normal(0.0, 14.0, count),
            300,
            900,
        )
        limit_score = np.clip(
            0.55 * score
            + 0.45 * income_score
            - 120.0 * debt_ratio[person_index]
            + rng_extra.normal(0.0, 15.0, count),
            300,
            900,
        )
        pricing_score = np.clip(
            score - (pricing - 0.10) * 900.0 + rng_extra.normal(0.0, 10.0, count),
            300,
            900,
        )

        # ---- 定额/定价扩展字段（独立 RNG 流，不改动既有字段） --------------
        income_app = income[person_index]
        grade_composite = (
            0.5 * credit_score + 0.3 * income_score - 120.0 * debt_ratio[person_index]
        )
        risk_grade = np.select(
            [
                grade_composite >= GRADE_A_THRESHOLD,
                grade_composite >= GRADE_B_THRESHOLD,
                grade_composite >= GRADE_C_THRESHOLD,
            ],
            ["A", "B", "C"],
            default="D",
        )
        bti = person_bti[person_index]
        bti_cap = np.select(
            [income_app < threshold for threshold, _cap in BTI_CAP_BANDS],
            [cap for _threshold, cap in BTI_CAP_BANDS],
            default=BTI_CAP_DEFAULT,
        )
        preapproval_flag = (
            (new_vs_existing == "existing")
            & (history_reject == 0)
            & (bti <= bti_cap)
            & (customer_type != "settled_0_3")
        ).astype(int)
        grade_multiple = np.select(
            [risk_grade == "A", risk_grade == "B", risk_grade == "C"],
            [GRADE_LIMIT_MULTIPLE["A"], GRADE_LIMIT_MULTIPLE["B"], GRADE_LIMIT_MULTIPLE["C"]],
            default=GRADE_LIMIT_MULTIPLE["D"],
        )
        limit_cap = (
            np.round(np.minimum(income_app * grade_multiple, LIMIT_CAP_CEILING) / 100.0)
            * 100.0
        )
        cap_hit = (approved & (credit_limit > limit_cap)).astype(int)
        utilization_pre = np.round(
            np.where(new_vs_existing == "existing", person_utilization[person_index], 0.0), 4
        )
        customer_type_list = customer_type.tolist()
        pricing_bucket_list = [pricing_bucket(float(value)) for value in pricing]
        ticket_bucket_list = [
            ticket_bucket(float(value), bool(flag))
            for value, flag in zip(loan_amount, disbursed)
        ]


        frames.append(
            pd.DataFrame(
                {
                    "application_id": [f"SIM-A{application_seq + i:06d}" for i in range(count)],
                    "person_id": person_ids[person_index],
                    "product_id": [PRODUCT_DEFS[i][0] for i in product_index],
                    "product_name": [PRODUCT_DEFS[i][1] for i in product_index],
                    "product_label": [PRODUCT_DEFS[i][2] for i in product_index],
                    "channel_id": [CHANNEL_DEFS[i][0] for i in channel_index],
                    "channel_name": [CHANNEL_DEFS[i][1] for i in channel_index],
                    "channel_label": [CHANNEL_DEFS[i][2] for i in channel_index],
                    "segment": segment,
                    "segment_label": [SEGMENT_LABELS[value] for value in segment],
                    "region": region,
                    "region_label": [REGION_LABELS[value] for value in region],
                    "apply_date": apply_date,
                    "apply_month": month,
                    "score": score,
                    "score_band": [_score_band(value) for value in score],
                    "income": income[person_index],
                    "debt_ratio": debt_ratio[person_index],
                    "multi_head": multi_head[person_index],
                    "consumption": consumption[person_index],
                    "occupation": occupation[person_index],
                    "approved": approved.astype(int),
                    "disbursed": disbursed.astype(int),
                    "apply_amount": request_amount,
                    "loan_amount": loan_amount,
                    "credit_limit": credit_limit,
                    "term": term,
                    "pricing": pricing,
                    "is_first_borrow": is_first.astype(int),
                    "prev_draw_gap_months": prev_draw_gap,
                    "prev_settle_gap_months": prev_settle_gap,
                    "history_reject_cnt": history_reject,
                    "ever_rejected": ever_rejected,
                    "customer_type": customer_type_list,
                    "new_vs_existing": new_vs_existing,
                    "pricing_bucket": pricing_bucket_list,
                    "ticket_bucket": ticket_bucket_list,
                    "anti_fraud_score": np.round(anti_fraud_score, 2),
                    "credit_score": np.round(credit_score, 2),
                    "limit_score": np.round(limit_score, 2),
                    "pricing_score": np.round(pricing_score, 2),
                    "risk_grade": risk_grade,
                    "bti": bti,
                    "bti_cap": bti_cap,
                    "preapproval_flag": preapproval_flag,
                    "limit_cap": limit_cap,
                    "cap_hit": cap_hit,
                    "utilization_pre": utilization_pre,
                    "disburse_month": np.where(disbursed, month, ""),
                }
            )
        )

        # ---- advance the lifecycle state after the month is snapshotted ----
        for position, person in enumerate(person_index):
            key = int(person)
            if not approved[position]:
                reject_cnt[key] = reject_cnt.get(key, 0) + 1
            if disbursed[position]:
                last_draw_idx[key] = month_index
                last_term[key] = int(term[position])
                last_settle_idx[key] = month_index + int(term[position])
        application_seq += count


    fact_application = pd.concat(frames, ignore_index=True)


    # ---- fact: repayment (monthly MOB snapshots) ---------------------------
    disbursed_df = fact_application.loc[fact_application["disbursed"] == 1].reset_index(drop=True)
    loan_count = len(disbursed_df)
    loan_score = disbursed_df["score"].to_numpy(dtype=float)
    loan_principal = disbursed_df["loan_amount"].to_numpy(dtype=float)
    loan_cohort = disbursed_df["disburse_month"].astype(str).to_numpy()
    loan_term = disbursed_df["term"].to_numpy(dtype=int)

    channel_risk = {"branch": 0.10, "digital": 0.0, "partner": 0.35}
    loan_channel_risk = disbursed_df["channel_name"].map(channel_risk).fillna(0.1).to_numpy()
    loan_segment_risk = disbursed_df["segment"].map(SEGMENT_RISK).fillna(0.0).to_numpy()

    p_bad_base = (
        _sigmoid((628.0 - loan_score) / 58.0 + loan_channel_risk + loan_segment_risk) * 0.55
    )
    cohort_risk_shift = np.array(
        [SCENARIO_EFFECTS.get(month, {}).get("risk", 0.0) for month in loan_cohort]
    )
    p_bad_base = np.clip(p_bad_base + cohort_risk_shift, 0.0, 0.95)
    p_first = np.clip(p_bad_base * 0.55, 0.0, 0.35)
    p_severe = np.clip(p_bad_base * 0.06, 0.0, 0.06)
    first_draw = rng.random(loan_count)
    band = np.where(
        first_draw < p_severe, 2, np.where(first_draw < p_first + p_severe, 1, 0)
    ).astype(int)

    dpd_low = np.array([0, 1, 31, 61, 91])
    dpd_high = np.array([0, 30, 60, 90, 180])
    written = np.zeros(loan_count, dtype=bool)
    repayment_frames: list[pd.DataFrame] = []

    for mob in range(1, MAX_REPAYMENT_MOB + 1):
        if mob > 1:
            p_bad = np.clip(p_bad_base * (0.20 + 0.045 * mob), 0.0, 0.50)
            p_cure = np.where(band >= 2, 0.05, 0.09)
            draw = rng.random(loan_count)
            move_up = (draw < p_bad) & (band < 4)
            move_down = (draw > 1.0 - p_cure) & (band > 0) & ~move_up
            band = np.where(move_up, band + 1, np.where(move_down, band - 1, band))

        dpd = np.where(
            band == 0, 0, rng.integers(dpd_low[band], dpd_high[band] + 1)
        ).astype(int)
        amortise_months = np.minimum(loan_term, MAX_REPAYMENT_MOB)
        paid_fraction = np.clip(
            mob / amortise_months * (1.0 - 0.55 * band / 4.0), 0.0, 1.0
        )
        balance = np.round(loan_principal * (1.0 - paid_fraction), 2)
        write_off_now = (
            (band == 4) & (mob >= 3) & (~written) & (rng.random(loan_count) < 0.30)
        )
        bad_debt = np.where(write_off_now, balance, 0.0)
        recovered = np.where(
            write_off_now, np.round(balance * rng.uniform(0.10, 0.45, loan_count), 2), 0.0
        )
        written = written | write_off_now

        period = (pd.PeriodIndex(loan_cohort, freq="M") + mob).astype(str)
        active = (np.asarray(period) <= as_of) & (mob <= loan_term)
        if not active.any():
            continue

        repayment_frames.append(
            pd.DataFrame(
                {
                    "application_id": disbursed_df["application_id"].to_numpy(),
                    "person_id": disbursed_df["person_id"].to_numpy(),
                    "product_name": disbursed_df["product_name"].to_numpy(),
                    "channel_name": disbursed_df["channel_name"].to_numpy(),
                    "segment": disbursed_df["segment"].to_numpy(),
                    "region": disbursed_df["region"].to_numpy(),
                    "customer_type": disbursed_df["customer_type"].to_numpy(),
                    "new_vs_existing": disbursed_df["new_vs_existing"].to_numpy(),
                    "risk_grade": disbursed_df["risk_grade"].to_numpy(),
                    "term": loan_term,
                    "pricing": disbursed_df["pricing"].to_numpy(),
                    "pricing_bucket": disbursed_df["pricing_bucket"].to_numpy(),
                    "ticket_bucket": disbursed_df["ticket_bucket"].to_numpy(),
                    "credit_limit": disbursed_df["credit_limit"].to_numpy(),
                    "credit_score": disbursed_df["credit_score"].to_numpy(),
                    "anti_fraud_score": disbursed_df["anti_fraud_score"].to_numpy(),
                    "limit_score": disbursed_df["limit_score"].to_numpy(),
                    "pricing_score": disbursed_df["pricing_score"].to_numpy(),
                    "cohort": loan_cohort,
                    "period": np.asarray(period),
                    "mob": mob,
                    "dpd": dpd,
                    "dpd_band": pd.cut(
                        dpd, bins=[-1, 0, 30, 60, 90, 10000], labels=list(DPD_BANDS)
                    ).astype(str),
                    "principal": loan_principal,
                    "balance": balance,
                    "bad_debt_amount": bad_debt,
                    "recovered_amount": recovered,
                    "written_off": write_off_now.astype(int),
                }
            ).loc[active]
        )


    fact_repayment = pd.concat(repayment_frames, ignore_index=True)

    # ---- P1: 贷中 (MOB3) / 贷后 (MOB6) 行为分 ------------------------------
    # Demo coefficients (see docs/cockpit_structure_monitoring_design.md):
    #   inlife    = base + 60 - 25 * ordinal - 40 * (1 - paid_ratio) + noise
    #   postloan  = base + 40 - 20 * ordinal - 30 * (1 - paid_ratio) + noise
    # ``base`` is the application-time credit score; ``ordinal`` maps the DPD
    # band at that MOB; ``paid_ratio`` = 1 - balance / principal.
    ordinal_map = {"0": 0, "1-30": 1, "31-60": 2, "61-90": 3, "90+": 4}
    base_score_map = fact_application.set_index("application_id")["credit_score"]
    behaviour_scores: dict[int, str] = {3: "inlife_score", 6: "postloan_score"}
    coefficients = {3: (60.0, 25.0, 40.0), 6: (40.0, 20.0, 30.0)}
    for mob, column in behaviour_scores.items():
        snapshot = fact_repayment.loc[
            fact_repayment["mob"] == mob,
            ["application_id", "dpd_band", "balance", "principal"],
        ]
        score_by_app = pd.Series(dtype=float)
        if not snapshot.empty:
            ordinal = snapshot["dpd_band"].map(ordinal_map).fillna(0.0).to_numpy()
            principal = snapshot["principal"].replace(0, np.nan).to_numpy(dtype=float)
            paid_ratio = np.clip(
                1.0 - snapshot["balance"].to_numpy(dtype=float) / principal, 0.0, 1.0
            )
            paid_ratio = np.nan_to_num(paid_ratio, nan=0.0)
            offset, dpd_penalty, unpaid_penalty = coefficients[mob]
            raw = (
                base_score_map.reindex(snapshot["application_id"]).to_numpy(dtype=float)
                + offset
                - dpd_penalty * ordinal
                - unpaid_penalty * (1.0 - paid_ratio)
                + rng_extra.normal(0.0, 8.0, len(snapshot))
            )
            score_by_app = pd.Series(
                np.round(np.clip(raw, 300.0, 900.0), 2),
                index=snapshot["application_id"].to_numpy(),
            )
        fact_application[column] = fact_application["application_id"].map(score_by_app)
        fact_repayment[column] = fact_repayment["application_id"].map(score_by_app)



    # ---- fact: 定额/定价调整事件（L7 回溯用，独立 RNG 流） -----------------
    # 从放款样本抽取约 18% 构造一次提额/降额/调价事件；事件月 = 放款月 + 1，
    # 仅保留落在观察窗口内的事件。outcome_bad 取该笔贷款 MOB1~3 是否曾 dpd>=30，
    # outcome_draw 取事件月之后该客户是否还有新的放款（再借/转化代理）。
    event_pick = rng_pricing.random(len(disbursed_df)) < EVENT_SAMPLE_RATE
    event_sample = disbursed_df.loc[event_pick].reset_index(drop=True)
    event_months_all = [
        month_add(str(month), 1) for month in event_sample["disburse_month"].to_numpy()
    ]
    event_keep = [
        bool(month) and months[0] <= month <= as_of for month in event_months_all
    ]
    event_sample = event_sample.loc[event_keep].reset_index(drop=True)
    event_month = [month for month, keep in zip(event_months_all, event_keep) if keep]
    event_count = len(event_sample)

    event_grades = event_sample["risk_grade"].astype(str).to_numpy()
    high_grade = np.isin(event_grades, ["A", "B"])
    event_draw = rng_pricing.random(event_count)
    event_types = np.empty(event_count, dtype=object)
    event_types[high_grade & (event_draw < 0.45)] = "limit_up"
    event_types[high_grade & (event_draw >= 0.45) & (event_draw < 0.70)] = "price_down"
    event_types[high_grade & (event_draw >= 0.70) & (event_draw < 0.85)] = "limit_down"
    event_types[high_grade & (event_draw >= 0.85)] = "price_up"
    event_types[~high_grade & (event_draw < 0.35)] = "limit_down"
    event_types[~high_grade & (event_draw >= 0.35) & (event_draw < 0.65)] = "price_up"
    event_types[~high_grade & (event_draw >= 0.65) & (event_draw < 0.85)] = "limit_up"
    event_types[~high_grade & (event_draw >= 0.85)] = "price_down"

    event_reasons = rng_pricing.choice(
        np.array(EVENT_REASON_CODES),
        event_count,
        p=[0.30, 0.25, 0.15, 0.20, 0.10],
    )
    is_limit_event = np.isin(event_types, ["limit_up", "limit_down"])
    before_value = np.where(
        is_limit_event,
        event_sample["credit_limit"].to_numpy(dtype=float),
        event_sample["pricing"].to_numpy(dtype=float),
    )
    magnitude = np.where(
        is_limit_event,
        rng_pricing.uniform(0.10, 0.40, event_count),
        rng_pricing.uniform(0.05, 0.20, event_count),
    )
    direction = np.where(np.isin(event_types, ["limit_up", "price_up"]), 1.0, -1.0)
    after_raw = before_value * (1.0 + direction * magnitude)
    after_value = np.where(
        is_limit_event,
        np.round(after_raw / 100.0) * 100.0,
        np.round(np.clip(after_raw, 0.055, 0.30), 4),
    )
    delta_pct = np.where(
        before_value > 0, (after_value - before_value) / before_value, 0.0
    )
    bad_within_3 = (
        fact_repayment.loc[fact_repayment["mob"] <= 3]
        .groupby("application_id")["dpd"]
        .max()
        .ge(30)
    )
    outcome_bad = (
        event_sample["application_id"]
        .map(bad_within_3)
        .fillna(False)
        .astype(int)
        .to_numpy()
    )
    last_disburse_month = disbursed_df.groupby("person_id")["disburse_month"].max()
    outcome_draw = np.array(
        [
            1 if str(last_disburse_month.get(person, "")) > month else 0
            for person, month in zip(event_sample["person_id"], event_month)
        ],
        dtype=int,
    )
    fact_limit_price_event = pd.DataFrame(
        {
            "event_id": [f"SIM-E{index + 1:06d}" for index in range(event_count)],
            "event_month": event_month,
            "event_type": event_types.astype(str),
            "reason_code": event_reasons.astype(str),
            "application_id": event_sample["application_id"].to_numpy(),
            "person_id": event_sample["person_id"].to_numpy(),
            "risk_grade": event_grades,
            "cohort": event_sample["disburse_month"].to_numpy(),
            "before_value": np.round(before_value, 4),
            "after_value": np.round(after_value, 4),
            "delta_pct": np.round(delta_pct, 4),
            "outcome_bad": outcome_bad,
            "outcome_draw": outcome_draw,
        }
    )

    # ---- dimension: date ---------------------------------------------------
    date_index = pd.date_range(
        pd.Period(months[0], freq="M").start_time,
        pd.Period(as_of, freq="M").end_time.normalize(),
        freq="D",
    )
    dim_date = pd.DataFrame(
        {
            "date": date_index,
            "year_month": date_index.strftime("%Y-%m"),
            "year": date_index.year,
            "month": date_index.month,
            "day": date_index.day,
        }
    )

    return {
        "dim_person": dim_person,
        "dim_product": dim_product,
        "dim_channel": dim_channel,
        "dim_date": dim_date,
        "fact_application": fact_application,
        "fact_repayment": fact_repayment,
        "fact_limit_price_event": fact_limit_price_event,
    }

