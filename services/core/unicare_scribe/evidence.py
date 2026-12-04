"""Evidence 锚定校验（ARCHITECTURE §4.3）。

设计前提：**让模型自己声明证据，等于没有证据。**
Extractor 交回的每个 patch 都带 ``evidence=[segment_id...]``，
但这串 id 只是模型的"声称"。本模块用代码去转写文本里核对：

1. ``source`` 与 evidence 的存在性必须自洽；
2. 声称的 segment_id 必须真的存在于本次口述；
3. value 里的**每个数字**必须在被引用的转写文本中出现（硬锚）；
4. value 的字面与被引用文本的重合度必须达标（软锚）。

任何一条不过 —— patch 被拒，不写进 draft_state。
被拒不是降级：它意味着这个字段就是没有依据，宁可空着让医生说第二遍。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from .errors import EvidenceRejected
from .models import DocumentDraft, Source, as_evidence_ref

# --- 归一化 -----------------------------------------------------------------

_CN_DIGIT = {
    "零": 0, "〇": 0, "一": 1, "壹": 1, "二": 2, "两": 2, "贰": 2, "三": 3, "叁": 3,
    "四": 4, "肆": 4, "五": 5, "伍": 5, "六": 6, "陆": 6, "七": 7, "柒": 7,
    "八": 8, "捌": 8, "九": 9, "玖": 9,
}
_CN_UNIT = {"十": 10, "拾": 10, "百": 100, "佰": 100}
_CN_RUN = re.compile("[" + "".join(list(_CN_DIGIT) + list(_CN_UNIT)) + "]+")
_SPACE = re.compile(r"\s+")


def _cn_run_to_int(run: str) -> int | None:
    """把一串中文数字转成整数。支持到 999（门诊场景足够：天数、次数、年龄、剂量）。"""
    if run and all(ch in _CN_DIGIT for ch in run):
        return int("".join(str(_CN_DIGIT[ch]) for ch in run))
    total = 0
    current = 0
    seen = False
    for ch in run:
        if ch in _CN_DIGIT:
            current = _CN_DIGIT[ch]
            seen = True
        elif ch in _CN_UNIT:
            unit = _CN_UNIT[ch]
            total += (current or 1) * unit
            current = 0
            seen = True
        else:  # pragma: no cover - _CN_RUN 保证不会到这里
            return None
    if not seen:
        return None
    return total + current


_CN_CHARS = "".join(list(_CN_DIGIT) + list(_CN_UNIT))
#: 「零点五克」「一点二」—— 医生口述剂量最常见的说法。
#: 不处理它，数字硬锚会把完全合法的抽取判成编造（本条由 golden case02 逼出来）。
_CN_DECIMAL = re.compile(f"([{_CN_CHARS}]+)点([{''.join(_CN_DIGIT)}]+)")


def _expand_cn_decimals(text: str) -> str:
    def repl(m: re.Match[str]) -> str:
        whole = _cn_run_to_int(m.group(1))
        if whole is None:
            return m.group(0)
        frac = "".join(str(_CN_DIGIT[c]) for c in m.group(2))
        return f"{whole}.{frac}"

    return _CN_DECIMAL.sub(repl, text)


def _expand_cn_numerals(text: str) -> str:
    def repl(m: re.Match[str]) -> str:
        v = _cn_run_to_int(m.group(0))
        return m.group(0) if v is None else str(v)

    return _CN_RUN.sub(repl, _expand_cn_decimals(text))


def normalize(text: str) -> str:
    """全角→半角、去空白、小写、中文数字→阿拉伯数字。

    归一化只服务于比对，不改写落库的原文 —— 病历正文永远保留医生说的样子。
    """
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text)
    t = _SPACE.sub("", t)
    t = t.lower()
    return _expand_cn_numerals(t)


# --- token 抽取 --------------------------------------------------------------

_NUM = re.compile(r"\d+(?:\.\d+)?")


def numeric_tokens(text: str) -> list[str]:
    """抽出归一化文本中的全部数值（不带单位）。

    数值是最不能编的东西：剂量、天数、体温、血压。
    单位交给 QC 的 ``numeric_unit_missing`` 规则，这里只管数本身。
    """
    return _NUM.findall(normalize(text))


def _bigrams(text: str) -> list[str]:
    t = normalize(text)
    if len(t) <= 1:
        return [t] if t else []
    return [t[i:i + 2] for i in range(len(t) - 1)]


_CJK = re.compile(r"[\u4e00-\u9fff]")


def _bigram_ratio(val: str, ev: str) -> float:
    grams = _bigrams(val)
    if not grams:
        return 0.0
    return sum(1 for g in grams if g in ev) / len(grams)


def _cjk_coverage(val: str, ev: str) -> float:
    """value 里的中文字，有多少比例出现在转写中。数字与拉丁字母交给硬锚，不重复计。"""
    chars = _CJK.findall(val)
    if not chars:
        return 0.0      # 英文也必须有字面依据，不能自动放行
    return sum(1 for c in chars if c in ev) / len(chars)


def _flatten(value: Any) -> Iterable[str]:
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, (str, int, float)):
        yield str(value)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            if k in SYSTEM_FILLED_KEYS:
                continue
            yield from _flatten(v)
    elif isinstance(value, (list, tuple, set)):
        for v in value:
            yield from _flatten(v)
    else:
        yield str(value)


def value_text(value: Any) -> str:
    return "".join(_flatten(value))


# --- 校验 -------------------------------------------------------------------

#: 由系统（而非口述）填充的子字段，不参与 evidence 锚定。
#: 典型是 ``medications[].name_normalized`` —— 它来自本院药品字典，
#: 转写里当然没有"胶囊"二字。把它算进锚定，就会把合法抽取判成编造。
SYSTEM_FILLED_KEYS = frozenset({"name_normalized"})


@dataclass(frozen=True)
class Patch:
    """Extractor 交回的一条待写入。"""

    field: str
    value: Any
    source: Source
    evidence: tuple[str, ...] = ()
    confidence: float | None = None


DEFAULT_MIN_OVERLAP = 0.6
#: 归一化后短于此长度的 value 不做软锚 —— "男"、"37.5" 这类没有 bigram 可比。
_SHORT_VALUE = 3


def check_patch(
    patch: Patch,
    draft: DocumentDraft,
    *,
    min_overlap: float = DEFAULT_MIN_OVERLAP,
    allowed_sources: Iterable[str] | None = None,
    literal: bool = False,
) -> list[str]:
    """返回拒绝理由列表；空列表表示通过。不抛异常，便于批量体检。

    ``allowed_sources`` 来自模板的 ``source_policy``。**它先于字面锚定被检查**，
    因为两者都会拒同一个 patch，但只有前者给得出有用的错因：
    抽取器去猜了 ``visit_type=first``，真正的问题是"初诊/复诊只能点选"，
    而不是"字面重合度不足" —— 后者会把人引向调阈值，那是错的方向。
    """
    reasons: list[str] = []

    if allowed_sources is not None and patch.source.value not in set(allowed_sources):
        reasons.append(
            f"source={patch.source.value} 不在模板允许集合 {sorted(set(allowed_sources))} 内"
        )
        return reasons

    if not patch.source.requires_evidence:
        # 点选 / 本机挑取 / 模板默认 / 医生手改 —— 这些本来就不来自口述。
        # 若带了 evidence，说明有人想拿转写给一个非口述值背书，直接拒。
        if patch.evidence:
            reasons.append(
                f"source={patch.source.value} 不应携带 evidence，"
                f"却声称 {list(patch.evidence)}"
            )
        return reasons

    if not patch.evidence:
        reasons.append("source=transcribed 但没有 evidence")
        return reasons

    missing = [sid for sid in patch.evidence if draft.segment(sid) is None]
    if missing:
        reasons.append(f"evidence 指向不存在的 segment: {missing}")
        return reasons

    # 有 [start,end) 就只取那一段 —— 锚定范围越窄，"引用存在"离"引用相关"越近
    parts = []
    for sid in patch.evidence:
        seg = draft.segment(sid)
        parts.append(as_evidence_ref(sid).slice(seg.text))  # type: ignore[union-attr]
    ev_raw = "".join(parts)
    ev = normalize(ev_raw)
    val_raw = value_text(patch.value)
    val = normalize(val_raw)

    if not val:
        reasons.append("value 为空却声称有 evidence")
        return reasons

    if literal:
        # 服务入口仅接受原文片段；不以字符重合率证明语义等价。
        for leaf in _flatten(patch.value):
            for clause in re.split(r"[，。；！？,;!?\n]+", leaf):
                part = normalize(clause)
                if not part:
                    continue
                starts = [m.start() for m in re.finditer(re.escape(part), ev)]
                if not starts:
                    reasons.append("抽取值必须沿用证据原文；请手动修正或重新口述")
                    break
                negated = re.compile(r"(?:无|没|没有|否认|未见|未诉|未闻及|不伴|未发现)$")
                if all(negated.search(ev[max(0, pos - 6):pos]) for pos in starts):
                    reasons.append("抽取片段省略了证据中的否定词")
                    break

    # 明确的肯定/否定翻转不可用字符覆盖率放行。
    for match in re.finditer(r"(?<!没)(?:有|存在)([^，。；,;]{2,12})", val):
        if any(prefix + match[1] in ev for prefix in ("无", "没有", "否认", "未见")):
            reasons.append("抽取值与证据的否定表述冲突")

    # 硬锚：数字必须逐个出现在转写里。
    ev_nums = _NUM.findall(ev)
    for n in _NUM.findall(val):
        if n in ev_nums:
            ev_nums.remove(n)
        else:
            reasons.append(f"数值 {n!r} 未出现在 evidence 转写中")

    # 软锚：字面重合度。抗住 ASR 小错和轻度归一化，拦住整句编造。
    #
    # 取 bigram 与「中文单字覆盖」的较大者：
    # bigram 在抽取器忠实沿用原词时更锐利；单字覆盖则容忍
    # 「吃七天 → 口服 7 天」这类不改变事实的措辞归一化。
    # 两者都低，才说明这句话与医生说的没关系。
    if len(val) >= _SHORT_VALUE:
        ratio = max(_bigram_ratio(val, ev), _cjk_coverage(val, ev))
        if ratio < min_overlap:
            reasons.append(
                f"字面重合度 {ratio:.2f} < {min_overlap:.2f}（value 与转写差距过大）"
            )
    elif val not in ev:
        reasons.append(f"短值 {val_raw!r} 未出现在 evidence 转写中")

    return reasons


def verify_patch(patch: Patch, draft: DocumentDraft, **kw: Any) -> None:
    """校验不过即抛 :class:`EvidenceRejected`。"""
    reasons = check_patch(patch, draft, **kw)
    if reasons:
        raise EvidenceRejected(f"{patch.field}: " + "；".join(reasons))
