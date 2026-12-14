"""Deterministic metric/field glossary for cockpit caliber Q&A.

BM25 retrieval answers "哪份文档提到过…"; this module answers the far more
common analyst question "这个指标怎么算、要取哪些字段、这个字段怎么来的" with a
structured card built from the YAML catalog, the warehouse schema and the same
``metric_sql`` the report records. It never invents metrics or fields: both
resolvers only match entries already registered here or in the catalog.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from analyst_copilot.cockpit.analysis import metric_sql
from analyst_copilot.cockpit.catalog import DOMAIN_LABELS, Catalog, Metric
from analyst_copilot.cockpit.metrics import DIMENSION_LABELS
from analyst_copilot.cockpit.warehouse import month_add

#: Table labels shown in the card.
TABLE_LABELS = {
    "fact_application": "申请事实表（申请-审批-放款）",
    "fact_repayment": "还款事实表（按月账龄快照）",
    "fact_limit_price_event": "定额定价调整事件表",
    "dim_person": "客户维表",
    "dim_product": "产品维表",
    "dim_channel": "渠道维表",
    "dim_date": "日期维表",
}

#: Curated schema dictionary. ``generation`` records how the simulated value is
#: produced so "为什么是这个值" can be answered without opening the code.
FIELD_DICTIONARY: dict[str, dict[str, Any]] = {
    "application_id": {
        "label": "申请编号",
        "table": "fact_application",
        "column": "application_id",
        "type": "字符串主键",
        "meaning": "一笔进件（申请）的唯一编号，SIM-A 开头。",
        "generation": "按申请顺序生成，示例数据形如 SIM-A000123。",
    },
    "person_id": {
        "label": "客户编号",
        "table": "fact_application",
        "column": "person_id",
        "type": "字符串主键",
        "meaning": "去重到人的客户编号；人数类指标按它 COUNT(DISTINCT)。",
        "generation": "同一客户跨月多次申请复用同一 person_id。",
    },
    "apply_month": {
        "label": "申请月",
        "table": "fact_application",
        "column": "apply_month",
        "type": "YYYY-MM",
        "meaning": "进件归属月份，运营/结构类指标的时间轴。",
        "generation": "取自 apply_date 的月份。",
    },
    "apply_date": {
        "label": "申请日期",
        "table": "fact_application",
        "column": "apply_date",
        "type": "日期",
        "meaning": "进件发生的自然日。",
        "generation": "在申请月内按日均分布随机生成。",
    },
    "approved": {
        "label": "是否通过",
        "table": "fact_application",
        "column": "approved",
        "type": "0/1",
        "meaning": "审批通过标记；通过率 = SUM(approved) / COUNT(*)。",
        "generation": "由评分、渠道、客群等模拟策略决定的 0/1 标记。",
    },
    "disbursed": {
        "label": "是否放款",
        "table": "fact_application",
        "column": "disbursed",
        "type": "0/1",
        "meaning": "放款标记；只有通过且放款的进件才进入还款事实表。",
        "generation": "通过后再按放款策略模拟为 0/1。",
    },
    "apply_amount": {
        "label": "申请金额",
        "table": "fact_application",
        "column": "apply_amount",
        "type": "元",
        "meaning": "客户申请的金额。",
        "generation": "按产品额度区间随机生成。",
    },
    "loan_amount": {
        "label": "放款金额",
        "table": "fact_application",
        "column": "loan_amount",
        "type": "元",
        "meaning": "实际放款金额；disburse_amount = SUM(loan_amount)。",
        "generation": "不超过授信额度与申请金额。",
    },
    "credit_limit": {
        "label": "授信额度",
        "table": "fact_application",
        "column": "credit_limit",
        "type": "元",
        "meaning": "该笔申请的授信额度上限。",
        "generation": "由评分与收入等模拟规则决定。",
    },
    "term": {
        "label": "期限",
        "table": "fact_application",
        "column": "term",
        "type": "月",
        "meaning": "贷款期限（分期月数），期限维度 = tenor。",
        "generation": "在 3/6/9/12 等期限档中按权重抽取。",
    },
    "pricing": {
        "label": "定价",
        "table": "fact_application",
        "column": "pricing",
        "type": "年化利率（小数）",
        "meaning": "该笔贷款的定价利率，pricing_bucket 为其分档。",
        "generation": "由评分、渠道、产品基准利率叠加模拟噪声得到。",
    },
    "score": {
        "label": "申请评分",
        "table": "fact_application",
        "column": "score",
        "type": "分（300-900）",
        "meaning": "申请时点的主评分，score_band 为其分档。",
        "generation": "由收入、负债率等申请人特征加权得到。",
    },
    "score_band": {
        "label": "评分分档",
        "table": "fact_application",
        "column": "score_band",
        "type": "枚举",
        "meaning": "把 score 切成 <600/600-650/650-700/700-750/750-800/≥800。",
        "generation": "由 score 按固定边界分箱。",
    },
    "income": {
        "label": "月收入",
        "table": "fact_application",
        "column": "income",
        "type": "元",
        "meaning": "申请人月收入，变量稳定性 csi_income 的监控对象。",
        "generation": "按客群分布随机生成。",
    },
    "debt_ratio": {
        "label": "负债率",
        "table": "fact_application",
        "column": "debt_ratio",
        "type": "比率（0-1）",
        "meaning": "申请人负债率，csi_debt_ratio 的监控对象。",
        "generation": "按客群分布随机生成。",
    },
    "multi_head": {
        "label": "多头次数",
        "table": "fact_application",
        "column": "multi_head",
        "type": "次",
        "meaning": "近期多头查询次数，csi_multi_head 的监控对象。",
        "generation": "按离散分布随机生成。",
    },
    "consumption": {
        "label": "月均消费",
        "table": "fact_application",
        "column": "consumption",
        "type": "元",
        "meaning": "月均消费金额。",
        "generation": "按申请人画像随机生成。",
    },
    "occupation": {
        "label": "职业",
        "table": "fact_application",
        "column": "occupation",
        "type": "枚举",
        "meaning": "职业类别。",
        "generation": "按客群分布随机生成。",
    },
    "customer_type": {
        "label": "新老客（五档）",
        "table": "fact_application",
        "column": "customer_type",
        "type": "枚举",
        "meaning": "new/in_loan/settled_0_3/settled_3_6/settled_6p 五档。",
        "generation": "按申请月前的放款/结清状态判定（同月多笔用月前快照）。",
    },
    "new_vs_existing": {
        "label": "新老客（两档）",
        "table": "fact_application",
        "column": "new_vs_existing",
        "type": "枚举",
        "meaning": "new（新客）/ existing（老客）。",
        "generation": "由 customer_type 是否为 new 归并。",
    },
    "risk_grade": {
        "label": "风险分档（ABCD）",
        "table": "fact_application",
        "column": "risk_grade",
        "type": "枚举 A/B/C/D",
        "meaning": "定额定价域的 ABCD 风险分档，同时写入 fact_application 与 fact_repayment 供维度筛选。",
        "generation": "composite = 0.5*credit_score + 0.3*income_score - 120*debt_ratio；A≥447 / B 415-447 / C 381-415 / D<381（按模拟客群约 20/30/30/20 标定）。",
    },
    "bti": {
        "label": "负债收入比 BTI",
        "table": "fact_application",
        "column": "bti",
        "type": "倍",
        "meaning": "无担保余额 / 月收入（客户级属性，源自 dim_person）。",
        "generation": "按客户独立随机流对数正态生成（中位数约 4.5 倍，裁剪到 0.2~30），同客户跨月稳定。",
    },
    "bti_cap": {
        "label": "BTI 弹性上限",
        "table": "fact_application",
        "column": "bti_cap",
        "type": "倍",
        "meaning": "按收入档给出的 BTI 容忍上限（收入越高越宽松）。",
        "generation": "月收入 <6千→8；<1万→10；<1.8万→13；<3万→16；其余→20。",
    },
    "preapproval_flag": {
        "label": "预授信标记",
        "table": "fact_application",
        "column": "preapproval_flag",
        "type": "0/1",
        "meaning": "被动预授信客户标记，与主动申请构成双轨准入。",
        "generation": "老客 且 无历史拒绝 且 BTI≤bti_cap 且 非结清0-3月（账龄足够）→1。",
    },
    "limit_cap": {
        "label": "额度盖帽上限",
        "table": "fact_application",
        "column": "limit_cap",
        "type": "元",
        "meaning": "按风险分档的收入倍数上限，仅用于盖帽命中监控，不改写既有 credit_limit。",
        "generation": "min(月收入 × 分档倍数, 6 万)；倍数 A 4.0 / B 3.0 / C 2.0 / D 1.5。",
    },
    "cap_hit": {
        "label": "盖帽命中",
        "table": "fact_application",
        "column": "cap_hit",
        "type": "0/1",
        "meaning": "审批通过且授信额度超过盖帽上限的订单标记。",
        "generation": "approved=1 且 credit_limit > limit_cap → 1。",
    },
    "utilization_pre": {
        "label": "申请前额度使用率",
        "table": "fact_application",
        "column": "utilization_pre",
        "type": "比率（0-1）",
        "meaning": "存量客户本次申请前的额度使用率；新客记 0。",
        "generation": "客户级 Beta(2, 2.5) 随机值，新客置 0。",
    },

    "event_id": {
        "label": "调整事件编号",
        "table": "fact_limit_price_event",
        "column": "event_id",
        "type": "字符串主键",
        "meaning": "一次额度或定价调整事件的唯一编号，SIM-E 开头。",
        "generation": "按事件顺序生成，示例 SIM-E000001。",
    },
    "event_month": {
        "label": "事件月",
        "table": "fact_limit_price_event",
        "column": "event_month",
        "type": "YYYY-MM",
        "meaning": "调整事件发生月份（取放款月 +1）。",
        "generation": "由关联放款订单的 disburse_month 加 1 个月，仅保留观察窗口内月份。",
    },
    "event_type": {
        "label": "事件类型",
        "table": "fact_limit_price_event",
        "column": "event_type",
        "type": "枚举",
        "meaning": "limit_up（提额）/ limit_down（降额）/ price_up（提价）/ price_down（降价）。",
        "generation": "按风险分档抽样：A/B 档偏提额与降价，C/D 档偏降额与提价。",
    },
    "reason_code": {
        "label": "调整原因码",
        "table": "fact_limit_price_event",
        "column": "reason_code",
        "type": "枚举",
        "meaning": "utilization_high（额度使用率高）/ score_migration（评分迁徙）/ income_change（收入变化）/ risk_migration（风险迁徙）/ competition（竞争）。",
        "generation": "按 0.30/0.25/0.15/0.20/0.10 权重随机抽取。",
    },
    "before_value": {
        "label": "调整前值",
        "table": "fact_limit_price_event",
        "column": "before_value",
        "type": "元 或 年化利率",
        "meaning": "额度类事件为调整前授信额度（元），定价类事件为调整前定价（小数）。",
        "generation": "取自关联订单的 credit_limit（额度类）或 pricing（定价类）。",
    },
    "after_value": {
        "label": "调整后值",
        "table": "fact_limit_price_event",
        "column": "after_value",
        "type": "元 或 年化利率",
        "meaning": "额度类事件为调整后授信额度，定价类事件为调整后定价。",
        "generation": "额度调整幅度 10%~40%、定价调整幅度 5%~20%；定价裁剪到 [5.5%, 30%]。",
    },
    "delta_pct": {
        "label": "调整幅度",
        "table": "fact_limit_price_event",
        "column": "delta_pct",
        "type": "比率",
        "meaning": "(after_value - before_value) / before_value。",
        "generation": "由调整前后值直接计算。",
    },
    "outcome_bad": {
        "label": "事件后风险回溯",
        "table": "fact_limit_price_event",
        "column": "outcome_bad",
        "type": "0/1",
        "meaning": "关联贷款在 MOB1~3 是否曾逾期≥30 天，用于 L7 回溯。",
        "generation": "取 fact_repayment 中该 application_id 在 mob≤3 的最大 dpd 是否≥30。",
    },
    "outcome_draw": {
        "label": "事件后再借",
        "table": "fact_limit_price_event",
        "column": "outcome_draw",
        "type": "0/1",
        "meaning": "事件月之后该客户是否还有新的放款（再借/转化代理）。",
        "generation": "比较该客户最大 disburse_month 是否晚于 event_month。",
    },
    "ever_rejected": {
        "label": "是否曾被拒",
        "table": "fact_application",
        "column": "ever_rejected",
        "type": "0/1",
        "meaning": "该客户历史上是否被拒过。",
        "generation": "由 history_reject_cnt > 0 派生。",
    },
    "history_reject_cnt": {
        "label": "历史拒绝次数",
        "table": "fact_application",
        "column": "history_reject_cnt",
        "type": "次",
        "meaning": "该客户累计被拒次数。",
        "generation": "按客户生命周期累计。",
    },
    "prev_draw_gap_months": {
        "label": "距上次放款月数",
        "table": "fact_application",
        "column": "prev_draw_gap_months",
        "type": "月",
        "meaning": "距该客户上一次放款的月数（首借为空）。",
        "generation": "由客户上次放款月与申请月相减。",
    },
    "prev_settle_gap_months": {
        "label": "距上次结清月数",
        "table": "fact_application",
        "column": "prev_settle_gap_months",
        "type": "月",
        "meaning": "距该客户上一笔贷款结清的月数（未结清为空）。",
        "generation": "由上次结清月与申请月相减。",
    },
    "channel_name": {
        "label": "渠道",
        "table": "fact_application",
        "column": "channel_name",
        "type": "枚举",
        "meaning": "branch（线下网点）/ digital（线上直营）/ partner（合作渠道）。",
        "generation": "按渠道进件占比抽取。",
    },
    "segment": {
        "label": "客群",
        "table": "fact_application",
        "column": "segment",
        "type": "枚举",
        "meaning": "客群分层编码，segment_label 为中文名。",
        "generation": "按客群结构随机生成。",
    },
    "region": {
        "label": "区域",
        "table": "fact_application",
        "column": "region",
        "type": "枚举",
        "meaning": "客户所在区域编码，region_label 为中文名。",
        "generation": "按区域分布随机生成。",
    },
    "product_name": {
        "label": "产品",
        "table": "fact_application",
        "column": "product_name",
        "type": "枚举",
        "meaning": "cash_installment（现金分期）/ card_installment（账单分期）。",
        "generation": "按产品进件占比抽取。",
    },
    "ticket_bucket": {
        "label": "件均分档",
        "table": "fact_application",
        "column": "ticket_bucket",
        "type": "枚举",
        "meaning": "按放款金额分档（<5k/5-10k/10-20k/20-50k/≥50k/未放款）。",
        "generation": "由 loan_amount 分箱。",
    },
    "pricing_bucket": {
        "label": "定价分档",
        "table": "fact_application",
        "column": "pricing_bucket",
        "type": "枚举",
        "meaning": "按定价分档（<8%/8-12%/12-18%/18-24%/≥24%）。",
        "generation": "由 pricing 分箱。",
    },
    "cohort": {
        "label": "放款 cohort",
        "table": "fact_repayment",
        "column": "cohort",
        "type": "YYYY-MM",
        "meaning": "风险指标的分组月（放款月），风险序列的时间轴。",
        "generation": "等于放款所在月。",
    },
    "period": {
        "label": "账龄快照月",
        "table": "fact_repayment",
        "column": "period",
        "type": "YYYY-MM",
        "meaning": "还款快照归属月 = cohort + mob。",
        "generation": "由 cohort 与 mob 相加。",
    },
    "mob": {
        "label": "账龄（MOB）",
        "table": "fact_repayment",
        "column": "mob",
        "type": "月",
        "meaning": "放款后第几个月，风险分桶按固定 MOB 取快照。",
        "generation": "从 1 递增到期限或观察窗上限。",
    },
    "dpd": {
        "label": "逾期天数",
        "table": "fact_repayment",
        "column": "dpd",
        "type": "天",
        "meaning": "该快照月的当前逾期天数，风险分桶的判定字段（dpd ≥ 阈值）。",
        "generation": "按账龄与还款表现模拟得到。",
    },
    "dpd_band": {
        "label": "逾期区间",
        "table": "fact_repayment",
        "column": "dpd_band",
        "type": "枚举",
        "meaning": "0 / 1-30 / 31-60 / 61-90 / 90+ 区间。",
        "generation": "由 dpd 分箱。",
    },
    "principal": {
        "label": "放款本金",
        "table": "fact_repayment",
        "column": "principal",
        "type": "元",
        "meaning": "该笔贷款本金，金额率的分母。",
        "generation": "等于放款金额。",
    },
    "balance": {
        "label": "未还本金",
        "table": "fact_repayment",
        "column": "balance",
        "type": "元",
        "meaning": "快照月剩余未还本金，金额率的分子（dpd 达标部分）。",
        "generation": "本金 × (1 − 已还比例)。",
    },
    "bad_debt_amount": {
        "label": "核销未还本金",
        "table": "fact_repayment",
        "column": "bad_debt_amount",
        "type": "元",
        "meaning": "核销当月未还本金，回收率的分母。",
        "generation": "dpd_band=90+ 且 mob≥3 时按概率核销，取当月 balance。",
    },
    "recovered_amount": {
        "label": "核销回收金额",
        "table": "fact_repayment",
        "column": "recovered_amount",
        "type": "元",
        "meaning": "核销后回收的金额，回收率的分子。",
        "generation": "核销当月未还本金 × 10%~45% 的模拟回收比例。",
    },
    "written_off": {
        "label": "是否核销",
        "table": "fact_repayment",
        "column": "written_off",
        "type": "0/1",
        "meaning": "该笔贷款是否已核销（不冲销余额，仅打标）。",
        "generation": "核销触发后置 1。",
    },
}

#: Chinese surface terms -> field key. Longest match wins.
FIELD_ALIASES = {
    "申请编号": "application_id",
    "客户编号": "person_id",
    "申请月": "apply_month",
    "申请日期": "apply_date",
    "通过标记": "approved",
    "是否通过": "approved",
    "放款标记": "disbursed",
    "是否放款": "disbursed",
    "申请金额": "apply_amount",
    "放款金额": "loan_amount",
    "授信额度": "credit_limit",
    "期限": "term",
    "定价": "pricing",
    "评分": "score",
    "评分分档": "score_band",
    "收入": "income",
    "负债率": "debt_ratio",
    "多头": "multi_head",
    "月均消费": "consumption",
    "职业": "occupation",
    "新老客": "customer_type",
    "是否曾被拒": "ever_rejected",
    "历史拒绝": "history_reject_cnt",
    "距上次放款": "prev_draw_gap_months",
    "距上次结清": "prev_settle_gap_months",
    "渠道": "channel_name",
    "客群": "segment",
    "区域": "region",
    "地区": "region",
    "产品": "product_name",
    "件均": "ticket_bucket",
    "逾期天数": "dpd",
    "逾期区间": "dpd_band",
    "放款本金": "principal",
    "未还本金": "balance",
    "核销": "bad_debt_amount",
    "回收": "recovered_amount",
    "账龄": "mob",
    "放款月": "cohort",
}

_TABLES = re.compile(r"\b(?:from|join)\s+([a-zA-Z_][a-zA-Z0-9_]*)", re.IGNORECASE)



def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").strip().lower()


_COMPACT = re.compile(r"[\s+\-—_/()（）]+")

#: Filler words dropped before matching so "FPD 30+ 的笔数率是什么" still hits
#: the "FPD 30+ 笔数率" surface. Kept short on purpose: only words that never
#: appear inside a metric/field surface.
_FILLER = re.compile(
    r"请问|麻烦|帮我|告诉我|解释|介绍|一下|怎么|怎样|如何|什么|为什么|哪些|哪个"
    r"|多少|计算|口径|定义|含义|意思|指标|字段|具体|一般|通常|的|得|地|是|了|吗|呢|啊|吧"
)


def _compact(text: str) -> str:
    """Drop spacing/``+`` so ``FPD30 笔数率`` matches ``FPD 30+ 笔数率``."""

    return _COMPACT.sub("", _normalize(text))


def _squash(text: str) -> str:
    """Compact form with filler words removed (see :data:`_FILLER`)."""

    return _FILLER.sub("", _compact(text))



def resolve_field(query: str) -> str | None:
    """Return the field key implied by ``query`` (longest surface match wins)."""

    norm = _normalize(query)
    if not norm:
        return None
    if norm in FIELD_DICTIONARY:
        return norm
    candidates: list[tuple[int, str]] = []
    for key, item in FIELD_DICTIONARY.items():
        for surface in (key, str(item["column"]), str(item["label"])):
            if surface and surface.lower() in norm:
                candidates.append((len(surface), key))
    for surface, key in FIELD_ALIASES.items():
        if surface.lower() in norm:
            candidates.append((len(surface), key))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def resolve_metric(query: str, catalog: Catalog) -> Metric | None:
    """Return a catalog metric implied by ``query``; ``None`` when ambiguous."""

    norm = _normalize(query)
    compact_query = _compact(query)
    squashed_query = _squash(query)
    if not norm:
        return None
    if catalog.has_metric(norm):
        return catalog.metric(norm)
    scored: dict[str, int] = {}
    for metric in catalog.metrics.values():
        surfaces = [metric.code, metric.name]
        feature_label = metric.extra.get("feature_label")
        if feature_label:
            surfaces.append(str(feature_label))
        for surface in surfaces:
            text = surface.lower()
            if text and text in norm:
                scored[metric.code] = max(scored.get(metric.code, 0), len(text))
                continue
            compact_surface = _compact(surface)
            if compact_surface and (
                compact_surface in compact_query or compact_surface in squashed_query
            ):
                scored[metric.code] = max(
                    scored.get(metric.code, 0), len(compact_surface)
                )
    if not scored:
        return None
    best = max(scored.values())
    winners = [code for code, score in scored.items() if score == best]
    if len(winners) != 1:
        return None
    return catalog.metric(winners[0])


def _metric_sql(metric: Metric, catalog: Catalog, period: str) -> str:
    return metric_sql(
        catalog, metric.code, month_add(period, -11), period, None, None, None
    )


def _metric_sources(
    metric: Metric, catalog: Catalog, period: str
) -> list[dict[str, Any]]:
    sql = _metric_sql(metric, catalog, period)
    fields: list[dict[str, Any]] = []
    for key, item in FIELD_DICTIONARY.items():
        if re.search(rf"\b{re.escape(str(item['column']))}\b", sql):
            fields.append({"field": key, **item})
    return fields


def _metric_tables(metric: Metric, catalog: Catalog, period: str) -> list[str]:
    sql = _metric_sql(metric, catalog, period)
    tables: list[str] = []
    for name in _TABLES.findall(sql):
        if name not in tables:
            tables.append(name)
    return tables


def build_metric_card(
    metric: Metric, catalog: Catalog, period: str
) -> dict[str, Any]:
    sql = _metric_sql(metric, catalog, period)
    formula = (
        f"{metric.numerator} / {metric.denominator}"
        if metric.numerator and metric.denominator
        else metric.description or metric.name
    )
    card: dict[str, Any] = {
        "kind": "metric",
        "title": metric.name,
        "code": metric.code,
        "domain": metric.domain,
        "domain_label": DOMAIN_LABELS.get(metric.domain, metric.domain),
        "description": metric.description,
        "formula": formula,
        "numerator": metric.numerator,
        "denominator": metric.denominator,
        "unit": metric.unit,
        "higher_is_worse": metric.higher_is_worse,
        "dimensions": list(metric.dimensions),
        "tables": _metric_tables(metric, catalog, period),
        "sources": _metric_sources(metric, catalog, period),
        "sql": sql,
        "period": period,
    }
    if metric.domain == "variables":
        card["note"] = (
            "PSI/CSI 以基线月分布为期望、当期分布为实际，值越大漂移越明显；"
            "基线默认取当期往前 6 个月。该指标是分布稳定性指数，"
            "不能做组间 shift-share 归因。"
        )
        card["distribution"] = {
            "feature": metric.extra.get("feature"),
            "feature_label": metric.extra.get("feature_label"),
            "kind": metric.extra.get("kind", "numeric"),
        }
    return card


def build_field_card(
    field_key: str, catalog: Catalog, period: str
) -> dict[str, Any]:
    item = FIELD_DICTIONARY[field_key]
    used_by: list[dict[str, str]] = []
    for metric in catalog.metrics.values():
        try:
            sql = _metric_sql(metric, catalog, period)
        except Exception:  # noqa: BLE001 - one bad metric must not hide the card
            continue
        if re.search(rf"\b{re.escape(str(item['column']))}\b", sql):
            used_by.append({"code": metric.code, "name": metric.name})
    return {
        "kind": "field",
        "title": item["label"],
        "field": field_key,
        "table": item["table"],
        "table_label": TABLE_LABELS.get(str(item["table"]), item["table"]),
        "column": item["column"],
        "type": item["type"],
        "meaning": item["meaning"],
        "generation": item["generation"],
        "used_by": used_by,
        "period": period,
    }


def glossary_answer(
    query: str, catalog: Catalog, period: str
) -> dict[str, Any] | None:
    """Resolve ``query`` to a structured metric/field card, or ``None``."""

    field_key = resolve_field(query)
    metric = resolve_metric(query, catalog)
    if metric is not None:
        return build_metric_card(metric, catalog, period)
    if field_key:
        return build_field_card(field_key, catalog, period)
    return None


def render_card_markdown(card: dict[str, Any]) -> str:
    """Render a metric/field card as the Markdown answer used by the chat turn."""

    if card.get("kind") == "field":
        lines = [
            f"### 字段 {card['title']}（{card['field']}）",
            "",
            f"- 数据表：{card['table_label']} · `{card['table']}.{card['column']}`",
            f"- 类型：{card['type']}",
            f"- 含义：{card['meaning']}",
            f"- 生成方式：{card['generation']}",
        ]
        used_by = card.get("used_by") or []
        if used_by:
            shown = "、".join(
                f"{item['name']}（{item['code']}）" for item in used_by[:6]
            )
            if len(used_by) > 6:
                shown = f"{shown} 等 {len(used_by)} 个指标"
            lines.append(f"- 被以下指标使用：{shown}")
        else:
            lines.append("- 暂未发现引用该字段的目录指标。")
        return "\n".join(lines)

    direction = "越大越差" if card.get("higher_is_worse") else "越大越好"
    lines = [
        f"### {card['title']}（{card['code']}）",
        "",
        f"- 领域：{card.get('domain_label') or card.get('domain')} · 单位：{card.get('unit') or '无'} · {direction}",
        f"- 口径：{card.get('description') or '见公式'}",
    ]
    numerator, denominator = card.get("numerator"), card.get("denominator")
    if numerator and denominator:
        lines.append(f"- 公式：{numerator} / {denominator}")
    dimensions = card.get("dimensions") or []
    dimension_label = "、".join(
        DIMENSION_LABELS.get(item, item) for item in dimensions
    )
    lines.append(f"- 可拆解维度：{dimension_label if dimensions else '无'}")
    tables = [TABLE_LABELS.get(name, name) for name in card.get("tables") or []]
    lines.append(f"- 数据表：{'、'.join(tables) if tables else '—'}")
    sources = card.get("sources") or []
    if sources:
        fields = "、".join(f"{item['label']}（{item['column']}）" for item in sources)
        lines.append(f"- 涉及字段：{fields}")
    if card.get("note"):
        lines.extend(["", f"> {card['note']}"])
    return "\n".join(lines)


