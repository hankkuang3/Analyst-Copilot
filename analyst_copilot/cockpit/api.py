"""FastAPI application for the read-only analyst cockpit.

Run locally with::

    conda activate risk-agent
    python -m uvicorn analyst_copilot.cockpit.api:app --reload --port 8123
"""

from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
import queue
import threading
from typing import Any, Iterator

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from analyst_copilot.cockpit import Catalog, load_catalog
from analyst_copilot.cockpit.alerts import detect_alerts
from analyst_copilot.cockpit.audit import get_run, list_runs, record_run
from analyst_copilot.cockpit.analysis import (
    AnalysisRequestError,
    SIMULATION_WARNING,
    build_attribution_view,
    metric_sql,
    run_analysis,
    summarize_series,
)
from analyst_copilot.cockpit.catalog import DOMAIN_LABELS
from analyst_copilot.cockpit.dialogue_orchestrator import DialogueOrchestrator
from analyst_copilot.cockpit.dialogue_llm import default_chat
from analyst_copilot.cockpit.glossary import glossary_answer
from analyst_copilot.cockpit.hitl import resolve_pending
from analyst_copilot.cockpit.knowledge import (
    SEARCH_MISS_NOTE,
    knowledge_block,
    references_for_queries,
    structured_context,
)
from analyst_copilot.cockpit.metrics import (
    DIMENSION_COLUMNS,
    PRICING_LAYERS,
    adjustment_snapshot,
    limit_price_matrix,
    metric_breakdowns,
    migration_snapshot,
    metric_series,
    pricing_series,
    pricing_snapshot,
    resolve_bucket,
    roll_rate_snapshot,
    vintage_snapshot,
)
from analyst_copilot.cockpit.structure import drawdown_matrix, structure_snapshot
from analyst_copilot.cockpit.overview import build_overview
from analyst_copilot.cockpit.reports import (
    ReportNotFoundError,
    get_report,
    search_reports,
)
from analyst_copilot.cockpit.warehouse import CockpitWarehouse, month_add
from analyst_copilot.config import LLMConfig
from analyst_copilot.tools.report_renderer import REPORT_WARNING
from analyst_copilot.session_memory import SessionMemory

SUPPORTED_LOOKBACK = (3, 24)
FRONTEND_DIR = Path(__file__).resolve().parents[2] / "dashboard"
KNOWLEDGE_DOCS_DIR = Path(__file__).resolve().parents[2] / "rag_knowledge" / "documents"

app = FastAPI(
    title="风控分析师驾驶舱 API",
    version="0.1.0",
    description="基于虚构模拟数仓的只读指标与专题分析接口。",
)
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"http://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


@lru_cache(maxsize=1)
def _base_warehouse() -> CockpitWarehouse:
    return CockpitWarehouse.build()


@lru_cache(maxsize=1)
def _catalog() -> Catalog:
    return load_catalog()


#: Process-local conversation memory so multi-turn slot filling survives requests.
_DIALOGUE_MEMORY = SessionMemory()


def get_warehouse() -> Iterator[CockpitWarehouse]:
    base = _base_warehouse()
    session = CockpitWarehouse.from_tables(base.tables, base.as_of)
    try:
        yield session
    finally:
        session.close()


def get_catalog() -> Catalog:
    return _catalog()


def get_llm_config() -> LLMConfig | None:
    """Read the optional LLM provider from env; never raises.

    Unset/invalid configuration degrades to ``None`` so every route keeps the
    fully deterministic behaviour of the cockpit.
    """

    try:
        return LLMConfig.from_env()
    except ValueError:
        return None


def _llm_meta(config: LLMConfig | None) -> dict[str, Any]:
    """Public, secret-free description of the LLM wiring for the UI."""

    enabled = bool(config and config.provider != "none" and config.api_key)
    return {
        "provider": config.provider if config else "none",
        "model": config.model if config else "",
        "enabled": enabled,
        "narrative": enabled,
        "slot_extraction": enabled,
    }


class AnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario: str = "trend"
    metrics: list[str] | None = None
    dimensions: list[str] | None = None
    as_of: str | None = None
    lookback_months: int = 12
    thresholds: list[int] | None = None
    filters: dict[str, Any] | None = None
    title: str | None = None
    alert: dict[str, Any] | None = None
    run_id: str | None = None


class HITLResolveRequest(BaseModel):
    """Browser round-trip of a pending HITL interaction (stateless)."""

    model_config = ConfigDict(extra="forbid")

    kind: str
    question: str = ""
    request: str = ""
    intent: str = ""
    references: list[dict[str, Any]] = Field(default_factory=list)
    detail: dict[str, Any] = Field(default_factory=dict)
    response: str
    run_id: str | None = None


class ChatRequest(BaseModel):
    """One turn of the conversational topic-analysis entry."""

    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=500)
    session_id: str | None = None


def _check_period(warehouse: CockpitWarehouse, as_of: str | None) -> str:
    months = warehouse.months
    if as_of in (None, ""):
        return months[-1]
    if as_of not in months:
        raise HTTPException(
            status_code=400,
            detail=f"未知期间 {as_of!r}，可用范围：{months[0]} ~ {months[-1]}",
        )
    return str(as_of)


def _check_lookback(lookback: int) -> int:
    if lookback < SUPPORTED_LOOKBACK[0] or lookback > SUPPORTED_LOOKBACK[1]:
        raise HTTPException(
            status_code=400,
            detail=f"lookback 需在 {SUPPORTED_LOOKBACK[0]} ~ {SUPPORTED_LOOKBACK[1]} 之间",
        )
    return lookback


def _check_filter(
    warehouse: CockpitWarehouse, dimension: str | None, value: Any
) -> tuple[str | None, Any]:
    if dimension in (None, ""):
        return None, None
    if dimension not in DIMENSION_COLUMNS:
        raise HTTPException(
            status_code=400,
            detail=f"未知维度 {dimension!r}，可用：{sorted(DIMENSION_COLUMNS)}",
        )
    if value in (None, ""):
        return dimension, None
    column = DIMENSION_COLUMNS[dimension]
    frame = warehouse.query_df(
        f"SELECT DISTINCT {column} AS candidate FROM fact_application WHERE {column} = ?",
        [value],
    )
    if frame.empty:
        raise HTTPException(
            status_code=400, detail=f"维度 {dimension} 下不存在取值 {value!r}"
        )
    return dimension, value


def _disclaimers() -> dict[str, str]:
    return {"ai": REPORT_WARNING, "simulation": SIMULATION_WARNING}


DIMENSION_LABELS = {
    "product": "产品",
    "channel": "渠道",
    "segment": "客群",
    "region": "区域",
    "customer_type": "新老客（五档）",
    "new_vs_existing": "新老客",
    "tenor": "期限",
    "pricing_bucket": "定价",
    "ticket_bucket": "件均",
    "risk_grade": "风险分档",
}


@app.get("/api/health")
def health(
    warehouse: CockpitWarehouse = Depends(get_warehouse),
    catalog: Catalog = Depends(get_catalog),
) -> dict[str, Any]:
    counts = {
        table: int(
            warehouse.query_df(f"SELECT COUNT(*) AS n FROM {table}")["n"].iloc[0]
        )
        for table in (
            "fact_application",
            "fact_repayment",
            "fact_limit_price_event",
            "dim_person",
        )
    }
    return {
        "status": "ok",
        "as_of": warehouse.months[-1],
        "months": len(warehouse.months),
        "applications": counts["fact_application"],
        "snapshots": counts["fact_repayment"],
        "customers": counts["dim_person"],
        "limit_price_events": counts["fact_limit_price_event"],
        "metrics": len(catalog.metrics),
        "disclaimers": _disclaimers(),
    }


@app.get("/api/meta")
def read_meta(
    warehouse: CockpitWarehouse = Depends(get_warehouse),
    catalog: Catalog = Depends(get_catalog),
    llm: LLMConfig | None = Depends(get_llm_config),
) -> dict[str, Any]:
    columns = sorted(set(DIMENSION_COLUMNS.values()))
    frame = warehouse.query_df(
        "SELECT DISTINCT " + ", ".join(columns) + " FROM fact_application"
    )
    values = {
        code: sorted(frame[column].dropna().astype(str).unique().tolist())
        for code, column in DIMENSION_COLUMNS.items()
    }
    return {
        **catalog.public(),
        "as_of": warehouse.months[-1],
        "periods": warehouse.months,
        "domain_labels": dict(DOMAIN_LABELS),
        "dimension_labels": dict(DIMENSION_LABELS),
        "dimension_values": values,
        "alerts": catalog.alert_config,
        "disclaimers": _disclaimers(),
        "limits": {"lookback": list(SUPPORTED_LOOKBACK)},
        "llm": _llm_meta(llm),
    }


@app.get("/api/overview")
def read_overview(
    as_of: str | None = Query(default=None, description="观察月末，YYYY-MM"),
    dimension: str | None = Query(default=None, description="筛选维度"),
    value: str | None = Query(default=None, description="维度取值"),
    lookback: int = Query(default=12, ge=3, le=24),
    warehouse: CockpitWarehouse = Depends(get_warehouse),
    catalog: Catalog = Depends(get_catalog),
) -> dict[str, Any]:
    period = _check_period(warehouse, as_of)
    _check_lookback(lookback)
    dimension, value = _check_filter(warehouse, dimension, value)
    payload = build_overview(warehouse, catalog, period, dimension, value, lookback)
    payload["disclaimers"] = _disclaimers()
    return payload


@app.get("/api/structure")
def read_structure(
    as_of: str | None = Query(default=None, description="观察月末，YYYY-MM"),
    dimension: str = Query(default="customer_type", description="结构拆分维度"),
    lookback: int = Query(default=1, ge=1, le=12),
    filter_dimension: str | None = Query(default=None, description="可选筛选维度"),
    filter_value: str | None = Query(default=None),
    row: str | None = Query(default=None, description="交叉矩阵行维度"),
    col: str | None = Query(default=None, description="交叉矩阵列维度"),
    warehouse: CockpitWarehouse = Depends(get_warehouse),
) -> dict[str, Any]:
    """Structure snapshot (客群结构) + optional drawdown cross-tab."""

    period = _check_period(warehouse, as_of)
    if dimension not in DIMENSION_COLUMNS:
        raise HTTPException(
            status_code=400,
            detail=f"未知维度 {dimension!r}，可用：{sorted(DIMENSION_COLUMNS)}",
        )
    filter_dimension, filter_value = _check_filter(
        warehouse, filter_dimension, filter_value
    )
    payload = structure_snapshot(
        warehouse, period, dimension, lookback, filter_dimension, filter_value
    )
    if row or col:
        for candidate in (row, col):
            if candidate and candidate not in DIMENSION_COLUMNS:
                raise HTTPException(
                    status_code=400,
                    detail=f"未知矩阵维度 {candidate!r}，可用：{sorted(DIMENSION_COLUMNS)}",
                )
        payload["matrix"] = drawdown_matrix(
            warehouse,
            period,
            row or "customer_type",
            col or "tenor",
            lookback,
            filter_dimension,
            filter_value,
        )
    payload["disclaimers"] = _disclaimers()
    return payload


@app.get("/api/metrics/{code}")
def read_metric(
    code: str,
    as_of: str | None = Query(default=None),
    lookback: int = Query(default=12, ge=3, le=24),
    dimension: str | None = Query(default=None),
    value: str | None = Query(default=None),
    group_by: str | None = Query(default=None, description="按维度拆分"),
    warehouse: CockpitWarehouse = Depends(get_warehouse),
    catalog: Catalog = Depends(get_catalog),
) -> dict[str, Any]:
    if not catalog.has_metric(code):
        raise HTTPException(status_code=404, detail=f"未知指标 {code!r}")
    metric = catalog.metric(code)
    period = _check_period(warehouse, as_of)
    _check_lookback(lookback)
    dimension, value = _check_filter(warehouse, dimension, value)
    start = month_add(period, -(lookback - 1))
    try:
        points = metric_series(
            warehouse, catalog, code, start, period, dimension, value, group_by
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "metric": metric.to_dict(),
        "window": {"start": start, "end": period},
        "filters": {"dimension": dimension, "value": value, "group_by": group_by},
        "summary": summarize_series(points, metric),
        "series": points,
        "sql": metric_sql(catalog, code, start, period, dimension, value, group_by),
        "disclaimers": _disclaimers(),
    }


@app.get("/api/metrics/{code}/breakdowns")
def read_metric_breakdowns(
    code: str,
    as_of: str | None = Query(default=None),
    lookback: int = Query(default=3, ge=1, le=12),
    dimensions: str | None = Query(
        default=None, description="逗号分隔，默认 customer_type,channel"
    ),
    warehouse: CockpitWarehouse = Depends(get_warehouse),
    catalog: Catalog = Depends(get_catalog),
) -> dict[str, Any]:
    """Metric detail "总-分": latest total, customer/channel split, drift context."""

    if not catalog.has_metric(code):
        raise HTTPException(status_code=404, detail=f"未知指标 {code!r}")
    period = _check_period(warehouse, as_of)
    selected = [item.strip() for item in (dimensions or "").split(",") if item.strip()]
    try:
        payload = metric_breakdowns(
            warehouse, catalog, code, period, lookback, selected or None
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    payload["filters"] = {"dimensions": payload.pop("dimensions", None) or None}
    payload["disclaimers"] = _disclaimers()
    return payload


@app.get("/api/pricing")
def read_pricing(
    as_of: str | None = Query(default=None, description="观察月末，YYYY-MM"),
    dimension: str | None = Query(default=None, description="筛选维度"),
    value: str | None = Query(default=None, description="维度取值"),
    lookback: int = Query(default=12, ge=3, le=24),
    matrix_lookback: int = Query(default=3, ge=1, le=12),
    adjustment_lookback: int = Query(default=6, ge=1, le=12),
    warehouse: CockpitWarehouse = Depends(get_warehouse),
    catalog: Catalog = Depends(get_catalog),
) -> dict[str, Any]:
    """定额定价（额度/定价）监控快照：指标、分档、矩阵与调整事件。"""

    period = _check_period(warehouse, as_of)
    _check_lookback(lookback)
    dimension, value = _check_filter(warehouse, dimension, value)
    start = month_add(period, -(lookback - 1))
    payload = pricing_snapshot(warehouse, period, dimension, value)
    payload["layers"] = [dict(layer) for layer in PRICING_LAYERS]
    payload["series"] = pricing_series(warehouse, start, period, dimension, value)
    payload["by_grade"] = pricing_series(
        warehouse, period, period, dimension, value, group_by="risk_grade"
    )
    payload["matrix"] = limit_price_matrix(
        warehouse, period, matrix_lookback, dimension, value
    )
    payload["adjustments"] = adjustment_snapshot(
        warehouse, period, adjustment_lookback, dimension, value
    )
    payload["window"] = {"start": start, "end": period}
    payload["filters"] = {"dimension": dimension, "value": value}
    payload["disclaimers"] = _disclaimers()
    return payload


@app.get("/api/limit-price-matrix")
def read_limit_price_matrix(
    as_of: str | None = Query(default=None, description="观察月末，YYYY-MM"),
    lookback: int = Query(default=3, ge=1, le=12),
    dimension: str | None = Query(default=None, description="筛选维度"),
    value: str | None = Query(default=None, description="维度取值"),
    warehouse: CockpitWarehouse = Depends(get_warehouse),
) -> dict[str, Any]:
    """风险分档 x 定价分档 的额度/定价矩阵（仅描述性）。"""

    period = _check_period(warehouse, as_of)
    dimension, value = _check_filter(warehouse, dimension, value)
    payload = limit_price_matrix(warehouse, period, lookback, dimension, value)
    payload["disclaimers"] = _disclaimers()
    return payload


@app.get("/api/alerts")
def read_alerts(
    as_of: str | None = Query(default=None),
    dimension: str | None = Query(default=None),
    value: str | None = Query(default=None),
    warehouse: CockpitWarehouse = Depends(get_warehouse),
    catalog: Catalog = Depends(get_catalog),
) -> dict[str, Any]:
    period = _check_period(warehouse, as_of)
    dimension, value = _check_filter(warehouse, dimension, value)
    payload = detect_alerts(warehouse, catalog, period, dimension, value)
    payload["disclaimers"] = _disclaimers()
    return payload


@app.get("/api/migration")
def read_migration(
    as_of: str | None = Query(default=None),
    period_from: str | None = Query(default=None, description="迁移前月末"),
    dimension: str | None = Query(default=None),
    value: str | None = Query(default=None),
    warehouse: CockpitWarehouse = Depends(get_warehouse),
) -> dict[str, Any]:
    period_to = _check_period(warehouse, as_of)
    start = _check_period(warehouse, period_from or month_add(period_to, -1))
    if start >= period_to:
        raise HTTPException(status_code=400, detail="period_from 必须早于 as_of")
    dimension, value = _check_filter(warehouse, dimension, value)
    payload = migration_snapshot(warehouse, start, period_to, dimension, value)
    payload["filters"] = {"dimension": dimension, "value": value}
    return payload


@app.get("/api/attribution")
def read_attribution(
    metric: str = Query(..., description="指标代码"),
    as_of: str | None = Query(default=None, description="观察月末，YYYY-MM"),
    current_period: str | None = Query(default=None, description="归因当期，默认等于 as_of"),
    breakdown: str = Query(default="channel", description="横向拆分维度"),
    dimension: str | None = Query(default=None),
    value: str | None = Query(default=None),
    warehouse: CockpitWarehouse = Depends(get_warehouse),
    catalog: Catalog = Depends(get_catalog),
) -> dict[str, Any]:
    """Shift-share attribution of one metric change across a dimension."""

    period = _check_period(warehouse, as_of)
    current = _check_period(warehouse, current_period or period)
    dimension, value = _check_filter(warehouse, dimension, value)
    try:
        payload = build_attribution_view(
            warehouse, catalog, metric, period, current, breakdown, dimension, value
        )
    except AnalysisRequestError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    payload["disclaimers"] = _disclaimers()
    return payload


@app.get("/api/vintage")
def read_vintage(
    bucket: str = Query(default="fpd30", description="风险档位代码"),
    as_of: str | None = Query(default=None, description="观察月末，YYYY-MM"),
    max_mob: int = Query(default=12, ge=1, le=24),
    min_base: int = Query(default=30, ge=0),
    dimension: str | None = Query(default=None),
    value: str | None = Query(default=None),
    warehouse: CockpitWarehouse = Depends(get_warehouse),
    catalog: Catalog = Depends(get_catalog),
) -> dict[str, Any]:
    """Cohort x MOB vintage curve for the bucket's DPD threshold."""

    period = _check_period(warehouse, as_of)
    dimension, value = _check_filter(warehouse, dimension, value)
    try:
        risk_bucket = resolve_bucket(catalog, bucket)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    payload = vintage_snapshot(
        warehouse,
        period,
        dpd_min=risk_bucket.dpd_min,
        max_mob=max_mob,
        dimension=dimension,
        value=value,
        min_base=min_base,
    )
    payload["bucket"] = risk_bucket.to_dict()
    payload["disclaimers"] = _disclaimers()
    return payload


@app.get("/api/rollrate")
def read_roll_rate(
    bucket: str = Query(default="mob3_30", description="风险档位代码"),
    as_of: str | None = Query(default=None, description="观察月末，YYYY-MM"),
    mob_from: int | None = Query(default=None, ge=1, le=24),
    mob_to: int | None = Query(default=None, ge=1, le=24),
    dimension: str | None = Query(default=None),
    value: str | None = Query(default=None),
    warehouse: CockpitWarehouse = Depends(get_warehouse),
    catalog: Catalog = Depends(get_catalog),
) -> dict[str, Any]:
    """Same-loan DPD band roll-rate between two adjacent MOBs."""

    period = _check_period(warehouse, as_of)
    dimension, value = _check_filter(warehouse, dimension, value)
    try:
        risk_bucket = resolve_bucket(catalog, bucket)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    start_mob = mob_from or risk_bucket.mob
    end_mob = mob_to or start_mob
    try:
        payload = roll_rate_snapshot(
            warehouse, period, start_mob, end_mob, dimension, value
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    payload["bucket"] = risk_bucket.to_dict()
    payload["disclaimers"] = _disclaimers()
    return payload

@app.post("/api/analysis")
def create_analysis(
    request: AnalysisRequest,
    warehouse: CockpitWarehouse = Depends(get_warehouse),
    catalog: Catalog = Depends(get_catalog),
    llm: LLMConfig | None = Depends(get_llm_config),
) -> dict[str, Any]:
    payload = request.model_dump()
    payload["as_of"] = _check_period(warehouse, payload.get("as_of"))
    _check_lookback(int(payload.get("lookback_months") or 12))
    filters = payload.get("filters") or {}
    if not isinstance(filters, dict):
        raise HTTPException(status_code=400, detail="filters 必须是对象")
    pairs = {key: value for key, value in filters.items() if value not in (None, "")}
    if len(pairs) > 1:
        raise HTTPException(status_code=400, detail="一次分析仅支持一个筛选维度")
    if pairs:
        dimension, value = next(iter(pairs.items()))
        dimension, value = _check_filter(warehouse, dimension, value)
        payload["filters"] = {dimension: value}
    try:
        payload = run_analysis(warehouse, catalog, payload, persist=True, config=llm)
    except AnalysisRequestError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    payload["llm"] = _llm_meta(llm)
    payload["ai_summary"] = bool(payload.get("llm_narrative"))
    return payload


def _chat_response(result: Any, llm: LLMConfig | None) -> dict[str, Any]:
    """Serialise one dialogue turn for both the JSON and SSE endpoints."""

    payload = result.payload or {}
    return {
        "status": result.status,
        "message": result.message,
        "session_id": result.session_id,
        "slots": result.slots,
        "request": result.request,
        "run_id": result.run_id,
        "hitl_status": result.hitl_status,
        "report_path": result.report_path,
        "pending": result.pending,
        "slot_source": result.slot_source,
        "history": result.history,
        "agent": result.agent,
        "tool": (result.agent or {}).get("tool"),
        "knowledge": payload.get("knowledge"),
        "glossary": payload.get("glossary"),
        "history_report": payload.get("history_report"),
        "sql": payload.get("sql"),
        "markdown": payload.get("markdown"),
        "report": payload.get("report"),
        "ai_summary": bool(payload.get("llm_narrative")),
        "llm": _llm_meta(llm),
    }


def _sse_event(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/api/chat")
def create_chat_turn(
    request: ChatRequest,
    raw_request: Request,
    warehouse: CockpitWarehouse = Depends(get_warehouse),
    catalog: Catalog = Depends(get_catalog),
    llm: LLMConfig | None = Depends(get_llm_config),
) -> Any:
    """对话式专题分析：自然语言 -> 白名单槽位/受控工具 -> 确定性引擎。

    ``Accept: text/event-stream`` streams ``start`` / ``step`` / ``done`` (or
    ``error``) SSE events so the UI can show step progress; any other Accept
    keeps the one-shot JSON contract.
    """

    message = request.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="message 不能为空")
    session_id = (request.session_id or "default").strip() or "default"
    agent_llm = (
        default_chat
        if (llm is not None and llm.provider != "none" and llm.api_key)
        else None
    )

    def build() -> DialogueOrchestrator:
        return DialogueOrchestrator(
            catalog=catalog,
            warehouse=warehouse,
            memory=_DIALOGUE_MEMORY,
            config=llm,
            agent_llm=agent_llm,
        )

    accepts = raw_request.headers.get("accept", "")
    if "text/event-stream" not in accepts:
        try:
            result = build().handle(message, session_id=session_id, persist=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _chat_response(result, llm)

    def stream() -> Iterator[str]:
        events: queue.Queue[dict[str, Any] | None] = queue.Queue()
        holder: dict[str, Any] = {}
        orchestrator = build()

        def on_step(step: dict[str, Any]) -> None:
            events.put({"type": "step", **step})

        def worker() -> None:
            try:
                holder["result"] = orchestrator.handle(
                    message,
                    session_id=session_id,
                    persist=True,
                    on_step=on_step,
                )
            except Exception as exc:  # noqa: BLE001 - surfaced as an SSE error event
                holder["error"] = str(exc)
            finally:
                events.put(None)

        thread = threading.Thread(target=worker, daemon=True, name="chat-stream")
        thread.start()
        yield _sse_event("start", {"session_id": session_id, "message": message})
        while True:
            item = events.get()
            if item is None:
                break
            yield _sse_event("step", item)
        thread.join(timeout=5)
        if "result" in holder:
            yield _sse_event("done", _chat_response(holder["result"], llm))
        else:
            yield _sse_event(
                "error", {"detail": holder.get("error", "对话处理失败")}
            )

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/reports")
def read_reports(
    q: str | None = Query(default=None, max_length=100, description="标题/场景/筛选关键词"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    payload = search_reports(q=q, page=page, page_size=page_size)
    payload["count"] = len(payload["reports"])
    return payload


@app.get("/api/reports/{report_id}")
def read_report(report_id: str) -> dict[str, Any]:
    try:
        return get_report(report_id)
    except ReportNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"报告 {report_id!r} 不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/reports/{report_id}/download", response_class=PlainTextResponse)
def download_report(report_id: str) -> PlainTextResponse:
    try:
        report = get_report(report_id)
    except ReportNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"报告 {report_id!r} 不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    filename = f"{report_id}.md"
    return PlainTextResponse(
        report["content"],
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _knowledge_answer(
    question: str,
    references: list[Any],
    structured: dict[str, Any] | None,
    llm: LLMConfig | None,
) -> str | None:
    """Best-effort grounded answer generated by the configured LLM."""

    if llm is None or llm.provider == "none" or not llm.api_key:
        return None
    if not references and not structured:
        return None
    from rag_knowledge.qa import generate_answer

    return generate_answer(
        question,
        references,
        extra_context=structured_context(structured),
        config=llm,
    )


@app.get("/api/knowledge/search")
def read_knowledge_search(
    q: str = Query(..., min_length=1, max_length=200),
    top_k: int = Query(default=4, ge=1, le=10),
    scenario: str | None = Query(default=None, description="限定归档报告场景"),
    metric: str | None = Query(default=None, description="限定归档报告指标 code"),
    report_id: str | None = Query(default=None, description="限定归档报告 id"),
    effective_date: str | None = Query(
        default=None, description="限定归档报告期间 YYYY-MM"
    ),
    warehouse: CockpitWarehouse = Depends(get_warehouse),
    catalog: Catalog = Depends(get_catalog),
    llm: LLMConfig | None = Depends(get_llm_config),
) -> dict[str, Any]:
    metadata_filter = {
        key: value
        for key, value in (
            ("scenario", scenario),
            ("metric", metric),
            ("report_id", report_id),
            ("effective_date", effective_date),
        )
        if value
    } or None
    references = references_for_queries(
        [q],
        top_k=top_k,
        include_reports=True,
        metadata_filter=metadata_filter,
    )
    payload = knowledge_block(references, query=q)
    # Structured caliber/field answers are deterministic and take precedence over
    # BM25 snippets; the citations remain as "read more" context underneath.
    period = warehouse.months[-1] if warehouse.months else None
    structured = glossary_answer(q, catalog, period) if period else None
    if structured:
        payload["structured"] = structured
    if not payload["hit"] and not structured:
        # Off-topic queries are gated out by BM25; explain that instead of implying a
        # relevant document exists but could not be opened.
        payload["note"] = SEARCH_MISS_NOTE
    payload["hit"] = bool(payload["hit"] or structured)
    payload["top_k"] = top_k
    payload["hits"] = payload["citations"]
    answer = _knowledge_answer(q, references, structured, llm)
    if answer:
        payload["answer"] = answer
        payload["answer_source"] = "llm"
    return payload


@app.get("/api/knowledge/documents/{source:path}", response_class=PlainTextResponse)
def read_knowledge_document(source: str) -> PlainTextResponse:
    """Serve a knowledge-base Markdown document so citations can be opened in full."""

    root = KNOWLEDGE_DOCS_DIR.resolve()
    try:
        target = (root / source).resolve()
    except (OSError, RuntimeError) as exc:  # pragma: no cover - defensive
        raise HTTPException(status_code=400, detail="非法的文档路径") from exc
    if target == root or root not in target.parents:
        raise HTTPException(status_code=400, detail="非法的文档路径")
    if target.suffix.lower() != ".md" or not target.is_file():
        raise HTTPException(status_code=404, detail=f"文档 {source!r} 不存在")
    return PlainTextResponse(
        target.read_text(encoding="utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'inline; filename="{target.name}"'},
    )


@app.get("/api/audit")
def read_audit(
    run_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    if run_id:
        entries = get_run(run_id)
        if not entries:
            raise HTTPException(status_code=404, detail=f"run {run_id!r} 不存在")
        return {"run_id": run_id, "count": len(entries), "runs": entries}
    entries = list_runs(limit=limit)
    return {"count": len(entries), "runs": entries}


@app.post("/api/hitl/resolve")
def resolve_hitl(request: HITLResolveRequest) -> dict[str, Any]:
    payload = request.model_dump()
    try:
        decision = resolve_pending(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if payload.get("run_id"):
        try:
            record_run(
                {
                    "run_id": payload["run_id"],
                    "event": "hitl_resolve",
                    "status": decision.get("status"),
                    "kind": payload.get("kind"),
                    "response": payload.get("response"),
                    "human_note": decision.get("human_note"),
                }
            )
        except Exception:  # noqa: BLE001 - audit must never break the response
            pass
    return decision


if FRONTEND_DIR.is_dir():
    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="dashboard")

