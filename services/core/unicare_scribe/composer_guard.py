"""Composer 防编造闸（ARCHITECTURE §4.4）。

Composer 的职责被刻意压到最小：**把 draft_state 里已有的事实，按模板骨架串成中文。**
它不许引入任何 draft_state 里没有的事实。

本模块做的是 **token 子集校验**，方向是单向的：

    正文中出现的每一个数值  ⊆  draft_state（+ 模板骨架 + 显式白名单）中的数值

为什么只查数值和药名？因为这两类是"编造了就会伤人"的部分 ——
剂量、频次、天数、体温、血压、药名。
形容词编错了是文风问题，剂量编错了是事故。

为什么不查"少说了什么"？漏写由模板必填项（QC ``required_field_missing``）兜，
不归本模块。两件事分开，失败原因才读得懂。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from .errors import FabricationDetected
from .evidence import _NUM, normalize, value_text
from .models import DocumentDraft


@dataclass(frozen=True)
class Violation:
    kind: str          # "number" | "drug" | "relation"
    token: str
    context: str

    def __str__(self) -> str:  # pragma: no cover - 仅用于报错可读性
        if self.kind == "relation":
            return f"[relation] {self.context}"
        return f"[{self.kind}] {self.token!r} 出现在正文但不在 draft_state：…{self.context}…"


def _context(body_norm: str, token: str, width: int = 12) -> str:
    i = body_norm.find(token)
    if i < 0:
        return ""
    return body_norm[max(0, i - width): i + len(token) + width]


# --- 关系校验（§4.4 / 对账 #3）-------------------------------------------

#: 单位同义归一。"0.5克" 与 "0.5g" 是同一件事，不该判成关系错。
_UNIT_ALIAS = {
    "克": "g", "毫克": "mg", "微克": "ug", "μg": "ug", "毫升": "ml", "升": "l",
    "片": "片", "粒": "粒", "次": "次", "天": "天", "日": "天", "周": "周", "月": "月",
}
_PAIR = re.compile(r"(\d+(?:\.\d+)?)\s*([a-zA-Z]{1,4}|[\u4e00-\u9fff]{1,2})")


def _norm_unit(u: str) -> str:
    return _UNIT_ALIAS.get(u, u.lower())


#: 每个槽位只认自己那类单位。
#: 没有这张表，频次"一天三次"会抽出 (1,天) —— 那个 1 不是量，是"每天"的一部分，
#: 拿它去正文里找必然找不到，于是干净的病历被判关系错。
#: 误报会让这条规则被当噪声关掉，而它是关系校验里唯一真正拦剂量错的东西。
_SLOT_UNITS = {
    "dose": {"g", "mg", "ug", "ml", "l", "iu", "片", "粒", "袋", "支", "滴", "喷", "单位"},
    "frequency": {"次"},
    "duration": {"天", "周", "月", "年"},
}


def slot_pairs(item: Mapping[str, Any], slot: str) -> set[tuple[str, str]]:
    """取某个槽位里**属于该槽位单位类**的数值-单位配对。"""
    allowed = _SLOT_UNITS[slot]
    return {(v, u) for v, u in value_unit_pairs(str(item.get(slot) or ""))
            if u in allowed}


def expected_pairs(item: Mapping[str, Any]) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for slot in _SLOT_UNITS:
        out |= slot_pairs(item, slot)
    return out


def value_unit_pairs(text: str) -> set[tuple[str, str]]:
    """抽出「数值 + 紧跟单位」的配对。

    **这是关系校验与 token 子集校验的全部差别。**
    集合校验只问"这个数出现过吗"，于是
    「阿莫西林 0.5g 每日3次 7天」被写成「7g 每日 0.5 次，3 天」时
    0.5 / 3 / 7 一个不少，**全部通过** —— 而那正是剂量错。
    绑上单位之后，(0.5,g) (3,次) (7,天) 与 (7,g) (0.5,次) (3,天) 无一相同。
    """
    return {(v, _norm_unit(u)) for v, u in _PAIR.findall(normalize(text))}


def _med_items(draft: DocumentDraft) -> list[dict[str, Any]]:
    f = draft.draft_state.get("medications")
    if f is None or not isinstance(f.value, list):
        return []
    return [x for x in f.value if isinstance(x, dict)]


def check_medication_relations(body: str, draft: DocumentDraft) -> list[Violation]:
    """每个药的剂量/频次/疗程，必须**绑在它自己名下**出现在正文里。

    做法：在正文中按药名切窗口（本药名 → 下一个药名），
    窗口内的数值-单位配对必须覆盖该药的全部配对，
    且不得出现**别的药独有**的配对（互换检测）。

    药名在正文里找不到时不报关系错 —— 那是漏写，归 QC 的覆盖检查，
    两件事分开，失败原因才读得懂。
    """
    meds = _med_items(draft)
    if not meds:
        return []
    body_n = normalize(body)

    located: list[tuple[int, dict[str, Any], set[tuple[str, str]]]] = []
    next_start: dict[str, int] = {}
    for i, it in enumerate(meds):
        names = [normalize(str(it.get(k) or "")) for k in ("name_normalized", "name_as_spoken")]
        pos = -1
        matched_name = ""
        for n in names:
            if not n:
                continue
            start = next_start.get(n, 0)
            found = body_n.find(n, start)
            if found >= 0:
                pos = found
                matched_name = n
                break
        if pos < 0:
            continue
        next_start[matched_name] = pos + len(matched_name)
        pairs = expected_pairs(it)
        located.append((pos, it, pairs))

    located.sort(key=lambda x: x[0])
    out: list[Violation] = []
    for n, (pos, it, expected) in enumerate(located):
        end = located[n + 1][0] if n + 1 < len(located) else len(body_n)
        window = body_n[pos:end]
        seen = value_unit_pairs(window)
        label = it.get("item_id") or it.get("name_as_spoken") or f"medications[{n}]"

        for v, u in sorted(expected - seen):
            out.append(Violation("relation", f"{v}{u}",
                                 f"{label}：{v}{u} 未出现在该药名下 —— …{window[:24]}…"))
        others: set[tuple[str, str]] = set()
        for m2, (_, _, p2) in enumerate(located):
            if m2 != n:
                others |= p2
        for v, u in sorted((seen & others) - expected):
            out.append(Violation("relation", f"{v}{u}",
                                 f"{label}：出现了另一药的 {v}{u} —— …{window[:24]}…"))
    return out


def allowed_numbers(draft: DocumentDraft, extra: Iterable[str] = ()) -> list[str]:
    """draft_state / previous_plan / 显式白名单中出现过的全部数值（可重复）。

    用列表而非集合：重复次数也是约束。
    draft_state 里只出现一次的 ``3``，正文里写三次 ``3 天``，
    多出来的两次不会被误判 —— 因为同一个事实允许在正文里被引用多次，
    所以本实现只做存在性检查。若日后要收紧为计数检查，改这里即可。
    """
    pool: list[str] = []
    for f in draft.draft_state.values():
        pool += _NUM.findall(normalize(value_text(f.value)))
    for e in extra:
        pool += _NUM.findall(normalize(str(e)))
    return pool


def drug_lexicon(draft: DocumentDraft) -> set[str]:
    """draft_state 中出现过的药名（口述原文 + 归一化名，§3.1.1 双槽）。

    注意方向：词表来自**这份草稿自己**，不来自任何药品知识库。
    本模块因此不含临床知识，不越 SaMD 红线（§0.2）。
    """
    names: set[str] = set()
    med = draft.draft_state.get("medications")
    if med is None:
        return names
    value = med.value
    items: list[Any] = value if isinstance(value, list) else [value]
    for it in items:
        if isinstance(it, dict):
            for key in ("name_as_spoken", "name_normalized"):
                n = it.get(key)
                if n:
                    names.add(normalize(str(n)))
        elif it:
            names.add(normalize(str(it)))
    return {n for n in names if n}


#: 剂量单位。药名的判据是"后面跟着剂量"，不是"后面跟着数字" ——
#: 早期版本用的是后者，于是"咳嗽 3 周"里的"咳嗽"被判成药名。
#: 这是纯语言学线索，不含任何药品知识，不越 SaMD 红线。
_DOSE_UNIT = r"(?:mg|g|ml|l|μg|ug|iu|毫克|克|毫升|微克|片|粒|袋|支|滴|喷|单位)"
_DRUGLIKE = re.compile(
    r"[\u4e00-\u9fff]{2,10}(?=\s*\d+(?:\.\d+)?\s*" + _DOSE_UNIT + r")"
)


def scan_body(
    body: str,
    draft: DocumentDraft,
    *,
    template_numbers: Iterable[str] = (),
    allow_extra: Iterable[str] = (),
) -> list[Violation]:
    """返回检测到的数值、单位和用药短语违规；空列表不证明语义等价。

    §4.1.1 选了确定性渲染之后，这一层的性质变了：正文不经过模型，
    **本来就不可能**出现 draft_state 之外的事实。所以它挡的是
    **渲染器或模板的 bug**，不是模型的编造。

    这不是"变得没用了"。恰恰相反 —— 代码错了比模型抖动更该阻断，
    因为它会稳定地错下去，而且没人会怀疑它。闸很便宜（纯正则 + 集合），
    留着它的成本近似为零。
    """
    body_n = normalize(body)
    pool = set(allowed_numbers(draft, extra=list(template_numbers) + list(allow_extra)))

    out: list[Violation] = []
    for n in dict.fromkeys(_NUM.findall(body_n)):
        if n not in pool:
            out.append(Violation("number", n, _context(body_n, n)))

    # 药名启发式覆盖剂量及给药动作；无 medications 时也不自动放行。
    # 它不是通用事实验证器，运行服务通过确定性字段渲染约束正文。
    lex = drug_lexicon(draft)
    facts = normalize("；".join(value_text(f.value) for f in draft.draft_state.values()))
    candidates = list(_DRUGLIKE.findall(body_n))
    candidates += re.findall(r"[\u4e00-\u9fff]{2,10}(?=口服|静滴|肌注)", body_n)
    for cand in dict.fromkeys(candidates):
        if cand in facts or any(cand in name or name in cand for name in lex):
            continue
        out.append(Violation("drug", cand, _context(body_n, cand)))

    # 数值-单位一致：同一数值在事实里带的单位与正文不同（如 3天→3周）即违规。
    units = r"(?:毫克|微克|毫升|分钟|小时|单位|mg|ml|ug|μg|iu|天|日|周|月|年|克|升|g|l|片|粒|次|度)"
    quantity = re.compile(r"(\d+(?:\.\d+)?)\s*(" + units + r")")
    aliases = {"mg": "毫克", "g": "克", "ml": "毫升", "l": "升", "ug": "微克", "μg": "微克", "iu": "单位", "日": "天"}
    known = {(n, aliases.get(u, u)) for n, u in quantity.findall(facts)}
    extra_numbers = {str(v) for v in list(template_numbers) + list(allow_extra)}
    for n, unit in quantity.findall(body_n):
        unit = aliases.get(unit, unit)
        if n not in extra_numbers and any(k[0] == n for k in known) and (n, unit) not in known:
            out.append(Violation("unit", n + unit, _context(body_n, n)))

    # 关系校验：数值-单位配对必须绑在各自药名下（§4.4 / 对账 #3）。
    # 集合校验答不了"0.5g 和 7天 是不是被互换了"，这一层才答得了。
    out += check_medication_relations(body, draft)
    return out


def assert_no_fabrication(body: str | None, draft: DocumentDraft, **kw: Any) -> None:
    """有违规即抛 :class:`FabricationDetected` —— §9.3 第 3 条不可降级失败。

    这里**不做**"删掉违规句子再交付"的自动修补。
    自动修补会让正文和医生说的话悄悄脱节，而医生签字时看不出来。
    正确的处置是整份草稿不出，退回重说。
    """
    v = scan_body(body, draft, **kw)
    if v:
        raise FabricationDetected("正文引入了 draft_state 之外的事实：\n" + "\n".join(str(x) for x in v))
