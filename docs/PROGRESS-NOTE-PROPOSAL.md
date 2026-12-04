# 日常病程记录 / 查房记录：接入方案（提案，未实施）

2026-09-25。急诊病历已作为候选模板落地（与门诊共用冻结的 F1 字段集）。日常病程记录不能照此处理：
它的段落与门诊不同，硬塞进现有 field_key（例如把“病情变化”当 `chief_complaint`）会让事实语义、QC 规则和
下游输出全部错位。因此需要先改契约，再加模板。

## 为什么适合口述
查房刚结束，病情变化、查体、检查结果解读、上级医师意见都在医生脑子里，与门诊“刚问完”同构；
不同于出院小结（瓶颈是翻病历整合信息，ARCHITECTURE §0.0 已排除）。

## 《病历书写基本规范》第二十二条要点（请以原文复核）
病程记录是继入院记录之后，对患者病情和诊疗过程所进行的连续性记录，内容包括患者病情变化情况、重要的辅助检查结果
及临床意义、上级医师查房意见、会诊意见、医师分析讨论意见、所采取的诊疗措施及效果、医嘱更改及理由、
向患者及其近亲属告知的重要事项等。（记录频次、签名等为元数据，不由口述生成。）

## 契约改动（facts.schema.json Fact.field_key，需走 unicare-contracts）
新增，不改动既有：
- `course.condition_change` 病情变化（患者诉、症状演变）
- `course.exam` 查体（可复用 `physical_exam`，建议复用以保持 QC 映射）
- `course.results` 重要检查结果及临床意义（可复用 `auxiliary`）
- `course.senior_opinion` 上级医师查房意见
- `course.analysis` 分析讨论意见
- `course.orders_change` 医嘱更改及理由
- `course.informed` 告知事项
诊断、用药、计划复用 `diagnosis.name`、`plan.*`。

## 连带改动
1. `rendering/policy.py`：DOC_TYPES 加 `progress_note`；SECTIONS 按文书类型区分（当前是全局常量）；
   `required_keys` 按文书类型区分（病程无主诉）。
2. `rendering/__init__.py` LABELS、`qc/f1.py` 规则、extractor prompt（extractor.v2.md）增加新字段说明。
3. 前端 `core/scribe/review.js` 字段标签、可归入字段列表。
4. 内涵质控：meddocqc 当前只执行 outpatient 规则包；`inpatient` 包仅为候选的 required_fields 检查，
   且字段名是住院文书级（入院记录/病程记录），不是病程段落级。需新增 progress_note 规则包或在 scribe 侧
   对病程先只跑 F1 基础检查、不调用 meddocqc。
5. 每日一篇、同一患者连续多篇：需要“患者/住院号”维度把多篇病程串起来（当前草稿 24 小时过期、无患者标识），
   这是产品决策：是否引入患者上下文（涉及 HIS 对接与隐私边界）。

## 建议顺序
先定第 5 点（是否引入住院患者上下文）→ 契约评审 → 模板与抽取 → 规则包。预计 1–2 周，不含临床评审。
