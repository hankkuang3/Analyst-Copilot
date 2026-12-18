"""Rule-based natural-language slot extraction for the conversational entry.

Phase 0 is deliberately LLM-free: every slot is derived from deterministic
regex/dictionary rules over the metric catalog. The extractor never writes SQL
and never decides a caliber; it only maps analyst wording onto whitelisted
``Catalog`` metric codes. Anything ambiguous is surfaced as multiple candidates
so the orchestrator can ask a clarifying question instead of guessing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
import unicodedata
from typing import Any, Sequence

from analyst_copilot.cockpit.analysis import (
    DRILLDOWN_DIMENSIONS,
    MAX_LOOKBACK,
    MIN_LOOKBACK,
    SUPPORTED_SCENARIOS,
)
from analyst_copilot.cockpit.catalog import Catalog

DEFAULT_LOOKBACK = 12

#: Chinese/English surface forms mapped onto the catalog's dimension keys.
DIMENSION_ALIASES: dict[str, tuple[str, ...]] = {
    "channel": ("分渠道", "渠道", "channel"),
    "segment": ("分客群", "客群", "分群", "segment"),
    "product": ("分产品", "产品", "product"),
    "region": ("分地区", "分区域", "地区", "区域", "region"),
    "score_band": ("分数段", "评分档", "评分分档", "score band", "score_band"),
}

#: Ordered scenario cues; the first matching pattern wins.
SCENARIO_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "drilldown",
        re.compile(
            r"归因|贡献|拆解|源头|定位|哪个渠道|哪一块|哪一类|为什么|"
            r"分渠道|分客群|分数段"
        ),
    ),
    (
        "backtest",
        re.compile(r"回测|准入|score\s*(?:>=|≥|>)|规则评估|通过率.*(?:坏账|表现)"),
    ),
    (
        "trend",
        re.compile(r"趋势|走势|变化|环比|同比|近\s*\d+\s*个?\s*月|最近\s*\d+\s*个?\s*月"),
    ),
)

#: Risk bucket surface forms, keyed by ``RiskBucket.code``.
_BUCKET_ALIASES: dict[str, tuple[str, ...]] = {
    "fpd0": (r"fpd\s*0(?!\d)\+?", r"首期逾期(?!\s*\d)"),
    "fpd7": (r"fpd\s*7(?!\d)\+?", r"首期.*?7\s*\+"),
    "fpd30": (r"fpd\s*30(?!\d)\+?", r"首期.*?30\s*\+", r"首逾\s*30"),
    "mob3_30": (r"mob\s*3(?!\d)(?:-30)?\+?", r"账龄\s*3"),
    "mob6_60": (r"mob\s*6(?!\d)(?:-60)?\+?", r"账龄\s*6"),
    "mob12_90": (r"mob\s*12(?!\d)(?:-90)?\+?", r"账龄\s*12", r"12\s*期\s*90"),
}

#: Risk measure surface forms, keyed by ``measures[].code``.
_MEASURE_ALIASES: dict[str, tuple[str, ...]] = {
    "order_cnt": (r"(?:逾期)?(?:笔数|订单数)(?!\s*(?:率|逾期))",),
    "person_cnt": (r"(?:逾期)?人数(?!\s*(?:率|逾期))",),
    "amount": (r"(?:逾期)?金额(?:总数)?(?!\s*(?:率|逾期))",),
    "order_rate": (r"笔数率", r"订单逾期率", r"笔数逾期率"),
    "person_rate": (r"人数率", r"人数逾期率", r"客户逾期率"),
    "amount_rate": (r"金额率", r"金额逾期率", r"逾期金额率"),
}

#: Hand-curated aliases for wording that names a caliber family, not a metric.
#: Multi-valued entries are intentional: they force a clarifying question.
_EXPLICIT_ALIASES: dict[str, tuple[str, ...]] = {
    "通过率": ("order_pass_rate", "person_pass_rate"),
    "放款率": ("order_disburse_rate", "person_disburse_rate"),
    # Analyst shorthand for the operational metric: 放款笔数 / 通过笔数,
    # identical to order_disburse_rate (笔数放款率). Unambiguous, so no clarify.
    "放款成功率": ("order_disburse_rate",),
    "放款量": ("disburse_amount",),
    "放款金额": ("disburse_amount",),
    "件均": ("avg_ticket_order", "avg_ticket_person"),
    "psi": ("psi_score",),
}

_AS_OF_PATTERN = re.compile(r"(20\d{2})\s*[-/.年]\s*(\d{1,2})")
_LOOKBACK_PATTERN = re.compile(r"(?:最近|近|过去)\s*(\d{1,2})\s*个?\s*月")
_LATEST_CUES = re.compile(r"最新|本月|当期|上个月末|当前")
#: Relative period wording resolved against ``months`` (date-tool fallback).
_RELATIVE_MONTHS_PATTERN = re.compile(
    r"(\d{1,2}|[一二两三四五六七八九十]{1,3})\s*个?\s*月前"
)
_LAST_MONTH_PATTERN = re.compile(r"上个月(?!末)|上月(?!末)")
_LAST_YEAR_MONTH_PATTERN = re.compile(
    r"去年\s*(\d{1,2}|[一二两三四五六七八九十]{1,3})\s*月"
)
_CN_DIGITS = {
    "零": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_FILTER_PATTERN = re.compile(
    r"(渠道|客群|产品|地区|区域)\s*(?:=|:|为|是)\s*([\w\u4e00-\u9fff-]+)"
)


def _normalize(text: str) -> str:
    """NFKC + lowercase so full-width digits/letters and case do not matter."""

    return unicodedata.normalize("NFKC", text or "").strip().lower()


@dataclass(frozen=True)
class MetricCandidate:
    code: str
    name: str


@dataclass
class DialogueSlots:
    """Structured slots parsed from one analyst utterance."""

    raw_text: str
    scenario: str | None = None
    metric_codes: tuple[str, ...] = ()
    matched_terms: tuple[str, ...] = ()
    dimension: str | None = None
    dimension_value: str | None = None
    as_of: str | None = None
    lookback_months: int | None = None
    thresholds: tuple[int, ...] = ()
    filters: dict[str, Any] = field(default_factory=dict)

    @property
    def metric_code(self) -> str | None:
        """Return the single resolved code, or ``None`` when ambiguous/empty."""

        return self.metric_codes[0] if len(self.metric_codes) == 1 else None

    @property
    def ambiguous_metric(self) -> bool:
        return len(self.metric_codes) > 1

    def candidates(self, catalog: Catalog) -> list[MetricCandidate]:
        return [
            MetricCandidate(code=code, name=catalog.metric(code).name)
            for code in self.metric_codes
            if catalog.has_metric(code)
        ]

    def missing_slots(self) -> list[str]:
        """Slots that must be resolved (possibly via HITL) before analysis."""

        missing: list[str] = []
        if self.scenario is None:
            missing.append("scenario")
        if not self.metric_codes:
            missing.append("metric")
        elif self.ambiguous_metric:
            missing.append("metric_choice")
        if self.scenario == "drilldown" and self.dimension is None:
            missing.append("dimension")
        return missing

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario,
            "metric_codes": list(self.metric_codes),
            "matched_terms": list(self.matched_terms),
            "dimension": self.dimension,
            "dimension_value": self.dimension_value,
            "as_of": self.as_of,
            "lookback_months": self.lookback_months,
            "thresholds": list(self.thresholds),
            "filters": dict(self.filters),
            "missing": self.missing_slots(),
        }


@dataclass(frozen=True)
class AliasResolution:
    codes: tuple[str, ...]
    terms: tuple[str, ...]


@dataclass
class MetricAliasIndex:
    """Surface-string index over a ``Catalog``; never invents new codes."""

    catalog: Catalog

    def __post_init__(self) -> None:
        self._surface: dict[str, set[str]] = {}
        risk_metrics = [
            metric
            for metric in self.catalog.metrics.values()
            if metric.domain == "risk" and metric.extra.get("bucket")
        ]
        self._buckets: tuple[str, ...] = tuple(
            bucket.code for bucket in self.catalog.risk_buckets
        )
        measures: set[str] = set()
        for metric in risk_metrics:
            prefix = f"risk_{metric.extra['bucket']}_"
            measures.add(metric.code[len(prefix):])
        self._measures: tuple[str, ...] = tuple(sorted(measures))
        self._build()

    def _add(self, surface: str, code: str) -> None:
        key = _normalize(surface)
        if not key or not self.catalog.has_metric(code):
            return
        self._surface.setdefault(key, set()).add(code)

    def _build(self) -> None:
        for metric in self.catalog.metrics.values():
            self._add(metric.code, metric.code)
            self._add(metric.name, metric.code)
        for surface, codes in _EXPLICIT_ALIASES.items():
            for code in codes:
                self._add(surface, code)

    @staticmethod
    def _match_groups(norm: str, mapping: dict[str, tuple[str, ...]]) -> set[str]:
        return {
            code
            for code, patterns in mapping.items()
            if any(re.search(pattern, norm) for pattern in patterns)
        }

    def _match_surfaces(self, norm: str) -> tuple[set[str], list[str]]:
        matched = [
            (surface, mapped)
            for surface, mapped in self._surface.items()
            if surface in norm
        ]
        # Longest surface wins: "笔数通过率" shadows the generic "通过率".
        matched.sort(key=lambda item: len(item[0]), reverse=True)
        chosen: list[str] = []
        codes: set[str] = set()
        for surface, mapped in matched:
            if any(surface != longer and surface in longer for longer in chosen):
                continue
            chosen.append(surface)
            codes.update(mapped)
        return codes, chosen

    def resolve(self, text: str) -> AliasResolution:
        """Return whitelisted codes implied by ``text`` (possibly several)."""

        norm = _normalize(text)
        surface_codes, surface_terms = self._match_surfaces(norm)
        buckets = self._match_groups(norm, _BUCKET_ALIASES)
        measures = self._match_groups(norm, _MEASURE_ALIASES)

        codes: set[str] = set()
        terms: list[str] = []
        if buckets:
            # A named risk bucket always resolves across the chosen measures.
            for bucket in buckets:
                for measure in measures or set(self._measures):
                    code = f"risk_{bucket}_{measure}"
                    if self.catalog.has_metric(code):
                        codes.add(code)
            terms.append("bucket:" + ",".join(sorted(buckets)))
            if measures:
                terms.append("measure:" + ",".join(sorted(measures)))
        elif measures and not surface_codes:
            # A bare measure ("金额逾期率") is ambiguous across buckets; expand
            # only when no concrete metric name already matched (avoids noisy
            # matches like "放款笔数" -> every risk bucket's order_cnt).
            for bucket in self._buckets:
                for measure in measures:
                    code = f"risk_{bucket}_{measure}"
                    if self.catalog.has_metric(code):
                        codes.add(code)
            terms.append("measure:" + ",".join(sorted(measures)))

        codes.update(surface_codes)
        terms.extend(surface_terms)
        return AliasResolution(tuple(sorted(codes)), tuple(dict.fromkeys(terms)))


#: Dimensions accepted by the trend scenario's group-by (mirrors analysis.py).
_TREND_DIMENSIONS = ("product", "channel", "segment", "region")

_THRESHOLD_PATTERN = re.compile(r"(?:>=|≥|>|不低于|高于)\s*(\d{2,4})")

_FILTER_LABELS = {
    "渠道": "channel",
    "客群": "segment",
    "产品": "product",
    "地区": "region",
    "区域": "region",
}


def _detect_scenario(norm: str) -> str | None:
    for scenario, pattern in SCENARIO_PATTERNS:
        if pattern.search(norm):
            return scenario
    return None


def _detect_dimension(norm: str) -> str | None:
    for dimension, aliases in DIMENSION_ALIASES.items():
        if any(alias in norm for alias in aliases):
            return dimension
    return None


def _month_shift(month: str, delta: int) -> str:
    year, mon = int(month[:4]), int(month[5:7])
    index = year * 12 + (mon - 1) + delta
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def _cn_number(token: str) -> int | None:
    """Parse an Arabic or simple Chinese numeral (1-99) used for month counts."""

    text = (token or "").strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if text == "十":
        return 10
    if "十" in text:
        left, _, right = text.partition("十")
        if left and left not in _CN_DIGITS:
            return None
        if right and right not in _CN_DIGITS:
            return None
        tens = _CN_DIGITS[left] if left else 1
        ones = _CN_DIGITS[right] if right else 0
        return tens * 10 + ones
    if len(text) == 1 and text in _CN_DIGITS:
        return _CN_DIGITS[text]
    return None


def _detect_as_of(norm: str, months: Sequence[str]) -> str | None:
    match = _AS_OF_PATTERN.search(norm)
    if match:
        year, month = int(match.group(1)), int(match.group(2))
        if not 1 <= month <= 12:
            return None
        candidate = f"{year:04d}-{month:02d}"
        if months and candidate not in months:
            return None
        return candidate
    if not months:
        return None
    # Relative wording is resolved against the observed month axis (date-tool
    # fallback): the model can still fill ``as_of`` when it understands more.
    relative = _RELATIVE_MONTHS_PATTERN.search(norm)
    if relative:
        offset = _cn_number(relative.group(1))
        if offset and offset > 0:
            candidate = _month_shift(str(months[-1]), -offset)
            if candidate in months:
                return candidate
        return None
    last_year = _LAST_YEAR_MONTH_PATTERN.search(norm)
    if last_year:
        month = _cn_number(last_year.group(1))
        year = int(str(months[-1])[:4]) - 1
        if month and 1 <= month <= 12:
            candidate = f"{year:04d}-{month:02d}"
            if candidate in months:
                return candidate
        return None
    if _LAST_MONTH_PATTERN.search(norm):
        if len(months) >= 2:
            return str(months[-2])
        return None
    if _LATEST_CUES.search(norm):
        return str(months[-1])
    return None


def _detect_lookback(norm: str) -> int | None:
    match = _LOOKBACK_PATTERN.search(norm)
    if not match:
        return None
    value = int(match.group(1))
    return max(MIN_LOOKBACK, min(MAX_LOOKBACK, value))


def _detect_filters(norm: str) -> dict[str, Any]:
    filters: dict[str, Any] = {}
    for label, value in _FILTER_PATTERN.findall(norm):
        dimension = _FILTER_LABELS.get(label)
        if dimension:
            filters[dimension] = value
    return filters


def _parse_thresholds(text: str) -> list[int]:
    return sorted({int(value) for value in _THRESHOLD_PATTERN.findall(text)})


def extract_slots(
    text: str,
    *,
    catalog: Catalog,
    months: Sequence[str] = (),
    index: MetricAliasIndex | None = None,
) -> DialogueSlots:
    """Parse one utterance into whitelisted topic-analysis slots.

    ``months`` (usually ``warehouse.months``) is used to validate explicit
    ``YYYY-MM`` periods and to resolve "最新/本期" cues. Nothing is defaulted
    silently: unresolved slots are reported via ``DialogueSlots.missing_slots``.
    """

    norm = _normalize(text)
    alias_index = index or MetricAliasIndex(catalog)
    resolution = alias_index.resolve(norm)
    dimension = _detect_dimension(norm)
    filters = _detect_filters(norm)
    dimension_value = filters.get(dimension) if dimension else None
    return DialogueSlots(
        raw_text=text,
        scenario=_detect_scenario(norm),
        metric_codes=resolution.codes,
        matched_terms=resolution.terms,
        dimension=dimension,
        dimension_value=dimension_value,
        as_of=_detect_as_of(norm, months),
        lookback_months=_detect_lookback(norm),
        thresholds=tuple(_parse_thresholds(norm)),
        filters=filters,
    )


def to_analysis_request(
    slots: DialogueSlots,
    catalog: Catalog,
    *,
    alert: dict[str, Any] | None = None,
    thresholds: Sequence[int] | None = None,
) -> dict[str, Any]:
    """Translate resolved slots into a ``run_analysis`` payload.

    Raises ``ValueError`` for unresolved slots or scenario/metric combinations the
    cockpit engine cannot serve, so the orchestrator can ask rather than guess.
    A drill-down also needs a pre-computed ``alert`` (see ``detect_alerts``).
    """

    missing = slots.missing_slots()
    if missing:
        raise ValueError(f"unresolved slots: {', '.join(missing)}")
    metric_code = slots.metric_code
    if metric_code is None:
        raise ValueError("metric code must be uniquely resolved")
    metric = catalog.metric(metric_code)
    scenario = slots.scenario
    if scenario not in SUPPORTED_SCENARIOS:
        raise ValueError(f"unsupported scenario: {scenario!r}")
    if scenario == "drilldown" and (
        metric.domain == "variables" or metric.code == "recovery_rate"
    ):
        raise ValueError(f"metric {metric_code} 不支持下钻归因")
    if scenario == "trend" and metric.code == "migration_matrix":
        raise ValueError("migration_matrix 不能作为趋势指标分析")

    payload: dict[str, Any] = {"scenario": scenario, "metrics": [metric_code]}
    if slots.as_of:
        payload["as_of"] = slots.as_of
    if slots.lookback_months is not None:
        payload["lookback_months"] = slots.lookback_months
    if slots.filters:
        payload["filters"] = dict(slots.filters)

    if scenario == "trend":
        if slots.dimension in _TREND_DIMENSIONS:
            payload["dimensions"] = [slots.dimension]
    elif scenario == "backtest":
        resolved_thresholds = (
            list(thresholds)
            if thresholds
            else (list(slots.thresholds) or _parse_thresholds(slots.raw_text))
        )
        if resolved_thresholds:
            payload["thresholds"] = resolved_thresholds
    else:  # drilldown
        if not isinstance(alert, dict) or not alert.get("metric_code"):
            raise ValueError("drilldown 需要先由预警（alert）确定下钻口径")
        payload["alert"] = dict(alert)
        payload["as_of"] = slots.as_of or alert.get("current_period")
        if slots.dimension:
            if slots.dimension not in DRILLDOWN_DIMENSIONS:
                raise ValueError(f"unknown breakdown dimension: {slots.dimension}")
            payload["dimensions"] = [slots.dimension]
    return payload
