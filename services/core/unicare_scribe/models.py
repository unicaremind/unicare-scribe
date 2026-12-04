"""核心数据模型（ARCHITECTURE §3）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Source(str, Enum):
    """`source` 是整个设计的支点（§3.2）。

    把"哪些字是医生说的、点的、模板给的、医生改的"永久分开。
    于是"无支撑临床陈述"有了机械定义：
    ``source is TRANSCRIBED and not evidence``。
    """

    TRANSCRIBED = "transcribed"          # 从口述抽取 —— 必须有 evidence
    SELECTED = "selected"                # 界面点选（门诊仅初诊/复诊）
    PICKED_LOCAL = "picked_local"        # 复诊从本机最近记录挑（§1.0.4）
    TEMPLATE_DEFAULT = "template_default"
    DOCTOR_EDITED = "doctor_edited"

    @property
    def requires_evidence(self) -> bool:
        return self is Source.TRANSCRIBED


class DraftState(str, Enum):
    IDLE = "idle"
    BOUND = "bound"
    RECORDING = "recording"
    EXTRACTING = "extracting"
    COMPOSING = "composing"
    QC = "qc"
    REVIEW = "review"
    CONFIRMED = "confirmed"
    INJECTED = "injected"
    CLOSED = "closed"
    ABANDONED = "abandoned"


_ALLOWED: dict[DraftState, set[DraftState]] = {
    DraftState.IDLE: {DraftState.BOUND, DraftState.ABANDONED},
    DraftState.BOUND: {DraftState.RECORDING, DraftState.ABANDONED},
    DraftState.RECORDING: {DraftState.EXTRACTING, DraftState.RECORDING, DraftState.ABANDONED},
    DraftState.EXTRACTING: {DraftState.COMPOSING, DraftState.RECORDING, DraftState.ABANDONED},
    DraftState.COMPOSING: {DraftState.QC, DraftState.ABANDONED},
    DraftState.QC: {DraftState.REVIEW, DraftState.ABANDONED},
    DraftState.REVIEW: {DraftState.CONFIRMED, DraftState.INJECTED, DraftState.RECORDING, DraftState.ABANDONED},
    DraftState.CONFIRMED: {DraftState.REVIEW, DraftState.CLOSED, DraftState.ABANDONED},
    DraftState.INJECTED: {DraftState.CLOSED},
    DraftState.CLOSED: set(),
    DraftState.ABANDONED: set(),
}


def can_transition(src: DraftState, dst: DraftState) -> bool:
    return dst in _ALLOWED[src]


@dataclass(frozen=True)
class Segment:
    """一段转写。门诊为一次连续口述，无 section 维度。

    ``segment_id`` 在一次录音内唯一，**跨录音不唯一** —— 补录会产生新的 s01。
    所以引用一段转写必须用 :class:`EvidenceRef` 的复合身份，不能只凭 segment_id。
    """

    seq: int
    t0: float
    t1: float
    text: str
    confidence: float | None
    is_final: bool = True
    recording_id: str = "r1"
    transcript_revision: int = 1

    @property
    def segment_id(self) -> str:
        return f"s{self.seq:02d}"

    @property
    def key(self) -> tuple[str, int, str]:
        return (self.recording_id, self.transcript_revision, self.segment_id)


@dataclass(frozen=True)
class EvidenceRef:
    """一条证据的完整身份。

    只记 ``segment_id`` 是不够的：两次补录都会有 ``s01``，
    而转写修订（ASR 重跑、医生纠正）会让同一个 id 指向不同的文本。
    把旧的字符偏移套到新文本上，是一种**看起来一切正常**的错 ——
    引用还在、校验还过，指的却是别的话。

    ``start`` / ``end`` 是 **Unicode 码点**索引，左闭右开。
    不是 UTF-16 offset —— 小程序侧拿到的是 UTF-16，必须先换算再上报，
    否则任何一个 emoji 或生僻字都会让后面的偏移整体错位。
    """

    recording_id: str
    transcript_revision: int
    segment_id: str
    start: int | None = None      # None 表示引用整段
    end: int | None = None

    @property
    def key(self) -> tuple[str, int, str]:
        return (self.recording_id, self.transcript_revision, self.segment_id)

    def slice(self, text: str) -> str:
        if self.start is None or self.end is None:
            return text
        return text[self.start:self.end]

    def __str__(self) -> str:  # pragma: no cover - 仅用于报错可读性
        span = "" if self.start is None else f"[{self.start},{self.end})"
        return f"{self.recording_id}@r{self.transcript_revision}/{self.segment_id}{span}"


def as_evidence_ref(x: "EvidenceRef | str") -> EvidenceRef:
    """兼容裸 segment_id 的写法 —— 单录音场景下等价于 r1@rev1。

    保留它是为了让既有用例和单录音路径不必全量改写；
    **但多录音一旦出现，裸 id 就不再可靠**，届时这条兼容要收回。
    """
    if isinstance(x, EvidenceRef):
        return x
    return EvidenceRef(recording_id="r1", transcript_revision=1, segment_id=x)


@dataclass
class Field:
    """`draft_state` 的一个字段。"""

    value: Any
    source: Source
    evidence: list[Any] = field(default_factory=list)   # EvidenceRef（或裸 segment_id，见 as_evidence_ref）
    confidence: float | None = None
    needs_confirmation: bool = False
    confirmed: bool = False

    def is_unsupported_clinical_statement(self) -> bool:
        """§3.2 的机械定义。线上告警与 CI 断言都用它，不靠人工抽检。"""
        return self.source.requires_evidence and not self.evidence


@dataclass
class DocumentDraft:
    draft_id: str
    tenant_id: str                       # = hospital_id，空值 fail-closed
    doctor_id: str
    product_mode: str = "assistant"      # assistant（首版）| hospital（§0.3）
    local_subject_id: str | None = None  # assistant：本机随机 UUID，用于区分患者（§0.3.2）
                                         #   无语义、不可逆、跨医生与跨设备均不可对齐
    binding: dict | None = None          # 仅 hospital：{patient_ref, encounter_ref,
                                         #   binding_source, verified_at}
                                         #   assistant 恒为 None —— 不伪造随机 ID 满足旧校验，
                                         #   也不把 local_subject_id 提升为 patient_ref
    doc_type: str = "outpatient_note"
    visit_type: str = "first"            # first | follow_up
    base_template: str = ""
    overlay: str | None = None
    effective_hash: str = ""

    segments: list[Segment] = field(default_factory=list)
    draft_state: dict[str, Field] = field(default_factory=dict)
    previous_plan: dict[str, str] | None = None   # 复诊专用（§1.0.4）
    # v1.1：删除顶层 pending_results bool。
    # 一个没有 source、没有 evidence 的顶层 bool，正是 §3.2 的支点要消灭的东西 ——
    # 它能表达"有待回报检查"，却说不出这个判断是谁下的、依据哪句话。
    # 现在由 draft_state["examinations"]（有证据的字段）表达：开了检查即有待回报。

    body_text: str = ""
    qc_findings: list[dict] = field(default_factory=list)
    doctor_edits: list[dict] = field(default_factory=list)
    prompt_versions: dict[str, str] = field(default_factory=dict)
    state: DraftState = DraftState.IDLE

    def segment(self, ref: "EvidenceRef | str") -> Segment | None:
        """按复合身份解析一段转写。裸 segment_id 走 :func:`as_evidence_ref` 兼容。"""
        k = as_evidence_ref(ref).key
        return next((s for s in self.segments if s.key == k), None)

    def unsupported_fields(self) -> list[str]:
        return [k for k, f in self.draft_state.items()
                if f.is_unsupported_clinical_statement()]
