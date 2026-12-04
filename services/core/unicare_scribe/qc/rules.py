"""门诊病历 QC 规则（ARCHITECTURE §4.6）。

### 关于这里**没有**哪条规则

v0.3 曾有一条"诊断—处置一致性"：处方里的药与诊断对不上就告警。
仿真（``docs/OUTPATIENT-NOTE-EXAMPLES-v1.md`` §6）里它命中了
"阿托伐他汀 vs 糖尿病/高血压"这一例 —— 然后我们发现，
要判断这一条，系统必须知道**阿托伐他汀治什么**。
那是药品适应证知识，是临床判断，越过 SaMD 红线（§0.2）。

所以它被删了，且不打算以任何形式回来：
一条规则若需要"临床知识"才能判，它就不属于本产品。
本文件里每一条规则的判据都只来自三处 ——
**医生自己说过的话、医生自己点过的选项、模板自己写死的必填规则。**
"""

from __future__ import annotations

import re
from typing import Iterable

from ..composer_guard import scan_body
from ..evidence import normalize, value_text
from ..models import DocumentDraft, Source
from .engine import Finding, QCContext, Severity, rule

# 随访措辞标记：语言学线索，不是临床判断 —— 只问"正文里有没有安排下一步"，
# 不问"这个安排对不对"。
DEFAULT_FOLLOW_UP_MARKERS = ("复诊", "复查", "随诊", "门诊随访", "回报", "结果出来")
LOW_CONFIDENCE = 0.70


@rule("unsupported_clinical_statement")
def unsupported_clinical_statement(ctx: QCContext) -> Iterable[Finding]:
    """``source=transcribed`` 却没有 evidence —— 没有依据的临床陈述。

    这是全套设计里唯一一条"机械定义的编造"（§3.2）。
    它是 BLOCKING，因为一份带无依据陈述的病历一旦被签字，
    责任链（kernel §55）就断在签字那一刻，事后无法归因。
    """
    for key, f in ctx.draft.draft_state.items():
        if f.is_unsupported_clinical_statement():
            yield Finding(
                rule_id="unsupported_clinical_statement",
                severity=Severity.BLOCKING,
                field=key,
                message=f"字段 {key!r} 标记为口述来源，但没有任何转写片段支撑。",
                hint="请重新口述该项，或由医生手动填写（source 转为 doctor_edited）。",
            )


@rule("source_policy_violation")
def source_policy_violation(ctx: QCContext) -> Iterable[Finding]:
    """字段的 source 不在模板允许的取值内。

    例：模板规定"初诊/复诊"只能点选，若它变成 transcribed，
    说明抽取器越界去猜了一个本该由医生点的事实。
    """
    t = ctx.template
    if t is None:
        return
    for key, f in ctx.draft.draft_state.items():
        allowed = t.source_policy(key)
        if f.source.value not in allowed:
            yield Finding(
                rule_id="source_policy_violation",
                severity=Severity.BLOCKING,
                field=key,
                message=f"字段 {key!r} 的来源 {f.source.value!r} 不在模板允许集合 {sorted(allowed)} 内。",
            )


@rule("required_field_missing")
def required_field_missing(ctx: QCContext) -> Iterable[Finding]:
    """模板必填项为空。判据完全来自模板，不含任何临床推断。"""
    t = ctx.template
    if t is None:
        return
    for key in t.required_fields():
        f = ctx.draft.draft_state.get(key)
        if f is None or f.value in (None, "", [], {}) or (isinstance(f.value, str) and not f.value.strip()):
            label = t.fields.get(key, {}).get("label", key)
            yield Finding(
                rule_id="required_field_missing",
                severity=Severity.BLOCKING,
                field=key,
                message=f"必填项「{label}」为空。",
                hint="补说一句即可；若本次确实没有该项，请在模板 overlay 中调整必填口径。",
            )


@rule("diagnosis_primary_empty")
def diagnosis_primary_empty(ctx: QCContext) -> Iterable[Finding]:
    """主诊断为空 —— §9.3 第 4 条不可降级失败。

    门诊病历可以没有既往史、没有查体细节，但不能没有诊断：
    一份没有诊断的病历不是"不完整的病历"，是"不是病历"。
    """
    d = ctx.draft.draft_state.get("diagnosis")
    primary = None
    if d is not None and isinstance(d.value, dict):
        primary = d.value.get("primary")
    elif d is not None:
        primary = d.value
    if not primary or (isinstance(primary, str) and not primary.strip()):
        yield Finding(
            rule_id="diagnosis_primary_empty",
            severity=Severity.BLOCKING,
            field="diagnosis.primary",
            message="主诊断为空。",
            hint="ICD 编码留空是正常的（《规范》第二十四、二十五条：编码由编码员完成），"
                 "但诊断名称必须由医生给出。",
        )


@rule("fabrication")
def fabrication(ctx: QCContext) -> Iterable[Finding]:
    """正文出现 draft_state 之外的数值或药名（§4.4）。

    确定性渲染下这只会由渲染器/模板的 bug 造成 —— 所以它比模型成文时更该阻断。
    """
    body = ctx.body if ctx.body is not None else getattr(ctx.draft, "body_text", "")
    if not body:
        return
    for v in scan_body(body, ctx.draft,
                       template_numbers=ctx.config.get("template_numbers", ()),
                       allow_extra=ctx.config.get("allow_extra_numbers", ())):
        yield Finding(
            rule_id="fabrication",
            severity=Severity.BLOCKING,
            message=str(v),
            hint="正文只允许复述 draft_state 中已有的事实，不得新增。",
        )


@rule("drug_name_unnormalized")
def drug_name_unnormalized(ctx: QCContext) -> Iterable[Finding]:
    """药名只有口述原文、没有归一化名（§3.1.1 双槽）。

    WARNING 而非 BLOCKING：归一化失败通常是这个药不在本院字典里，
    医生手打一下就行，不值得把整份草稿拦住。
    """
    med = ctx.draft.draft_state.get("medications")
    if med is None or not isinstance(med.value, list):
        return
    for i, item in enumerate(med.value):
        if not isinstance(item, dict):
            continue
        if item.get("name_as_spoken") and not item.get("name_normalized"):
            yield Finding(
                rule_id="drug_name_unnormalized",
                severity=Severity.WARNING,
                field=f"medications[{i}].name_normalized",
                message=f"药名「{item['name_as_spoken']}」未能匹配到本院药品字典，保留口述原文。",
                hint="请医生确认写法；系统不会替你猜药名。",
            )


_NUM_TAIL = re.compile(r"\d(?:\.\d+)?$")


@rule("numeric_unit_missing")
def numeric_unit_missing(ctx: QCContext) -> Iterable[Finding]:
    """模板声明 ``unit_required`` 的字段，值以裸数字结尾。

    判据来自模板，不来自"这个数看起来像体温"。
    """
    t = ctx.template
    if t is None:
        return
    for key, spec in t.fields.items():
        if not spec.get("unit_required"):
            continue
        f = ctx.draft.draft_state.get(key)
        if f is None or not isinstance(f.value, str):
            continue
        if _NUM_TAIL.search(normalize(f.value)):
            yield Finding(
                rule_id="numeric_unit_missing",
                severity=Severity.WARNING,
                field=key,
                message=f"字段 {key!r} 的值「{f.value}」缺少单位。",
            )


@rule("low_confidence_unconfirmed")
def low_confidence_unconfirmed(ctx: QCContext) -> Iterable[Finding]:
    """低置信抽取项未被医生确认。"""
    threshold = float(ctx.config.get("low_confidence", LOW_CONFIDENCE))
    for key, f in ctx.draft.draft_state.items():
        if f.source is not Source.TRANSCRIBED:
            continue
        if f.confidence is not None and f.confidence < threshold and not f.confirmed:
            yield Finding(
                rule_id="low_confidence_unconfirmed",
                severity=Severity.WARNING,
                field=key,
                message=f"字段 {key!r} 置信度 {f.confidence:.2f} 低于 {threshold:.2f}，需要医生确认。",
            )


@rule("pending_results_without_followup")
def pending_results_without_followup(ctx: QCContext) -> Iterable[Finding]:
    """开了检查，但正文没有任何随访安排的措辞。

    这条不判断"应该怎么随访"（那是临床决策），
    只判断"有没有写"。缺的是记录，不是医嘱。

    v1.1：判据从顶层 ``pending_results`` bool 改为 ``draft_state["examinations"]``。
    那个 bool 没有 source、没有 evidence —— 它能说"有待回报检查"，
    却说不出这个判断是谁下的、依据哪句话，正是 §3.2 的支点要消灭的东西。
    现在依据是医生自己说出口的开单检查，天然带证据。
    """
    exams = ctx.draft.draft_state.get("examinations")
    has_exam = exams is not None and exams.value not in (None, "", [], {})
    # 医生在界面上显式勾选“有待回报结果”同样是医生自己的操作，可作依据。
    flagged = getattr(ctx.draft, "pending_results", False) is True
    if not (has_exam or flagged):
        return
    plan = ctx.draft.draft_state.get("plan")
    content = value_text(plan.value) if plan else ""
    markers = tuple(ctx.config.get("follow_up_markers", DEFAULT_FOLLOW_UP_MARKERS))
    # 仅检查本次处置，不能把“就诊类型：复诊”或历史记录当成安排。
    if not any(m in content for m in markers):
        yield Finding(
            rule_id="pending_results_without_followup",
            severity=Severity.WARNING,
            field="plan",
            message="本次有待回报的检查，但处置中未见随访/复诊安排的记载。",
        )


#: 临床断言词表。出现在**模板骨架**里即违规 —— 判据是"模板不得替医生断言"，
#: 不是"这些说法对不对"，所以不含临床知识，不越 §0.2 红线。
CLINICAL_ASSERTION_MARKERS = (
    "无特殊", "无异常", "未见异常", "未见明显异常", "无过敏", "否认",
    "精神饮食可", "精神可", "饮食可", "睡眠可", "二便正常", "无明显诱因",
)


@rule("template_clinical_default")
def template_clinical_default(ctx: QCContext) -> Iterable[Finding]:
    """模板提供了临床默认值（§4.1.1 / 对账 #2）。

    这条盯的是**我们自己**，不是医生。

    ``source=template_default`` 在 §3.2 里豁免 evidence —— 那是给"主诉："
    这类语法骨架用的。一旦模板里写进"既往史：无特殊。"，它就变成了一句
    **医生没说过、却带着模板豁免、永远不会被无支撑陈述断言抓到**的临床断言。
    模板于是成了 evidence 体系的后门。

    BLOCKING 是对的：这不是医生的失误，是模板的缺陷，
    放行一次就等于默认这个后门可以存在。
    """
    t = ctx.template
    if t is None:
        return
    for section, entries in (t.phrases or {}).items():
        if not isinstance(entries, dict):
            continue
        for key, text in entries.items():
            if not isinstance(text, str):
                continue
            for marker in CLINICAL_ASSERTION_MARKERS:
                if marker in text:
                    yield Finding(
                        rule_id="template_clinical_default",
                        severity=Severity.BLOCKING,
                        field=f"template.phrases.{section}.{key}",
                        message=f"模板骨架含临床断言「{marker}」：{text!r}",
                        hint="模板只提供语法骨架，不得替医生断言阴性结果。"
                             "该项医生没说就整段略去，要写必须他自己说。",
                    )
                    break


@rule("previous_plan_not_addressed")
def previous_plan_not_addressed(ctx: QCContext) -> Iterable[Finding]:
    """复诊：上次方案已载入本机（§1.0.4），但本次口述完全没提。

    只提示，不代劳：系统不知道上次的药该不该停。
    """
    d: DocumentDraft = ctx.draft
    if d.visit_type != "follow_up" or not d.previous_plan:
        return
    spoken = normalize("".join(s.text for s in d.segments))
    if not spoken:
        return
    touched = any(normalize(str(v))[:4] in spoken for v in d.previous_plan.values() if v)
    if not touched:
        yield Finding(
            rule_id="previous_plan_not_addressed",
            severity=Severity.WARNING,
            field="previous_plan",
            message="本次复诊未提及上次方案（继续/调整/停用）。",
            hint="上次方案已在本机备好，可直接点选沿用；系统不会替你判断是否该改。",
        )
