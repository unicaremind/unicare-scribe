# 首版代码设计 v1.1

> **2026-09-20 · F1.1 补充**：新增客户端与手动专业 QC 设计见 [首版规格](MINIPROGRAM-V1-SPEC.md)。临床原始输入只启用口述，保留医生手改；短粘贴入口延期。Core 增设可选 ExternalQCProvider/持久任务/报告边界，MCP/HTTP adapter 无草稿写入或设备权限；不自动调用。现有 HTTP 审核与内嵌 worker 为局部增量，不能沿用下文早期“HTTP 全部未实现”的状态推断当前进度。

状态：[F1 冻结](BASELINE.md)，待实现；2026-09-12。产品边界见 [V1 规范](V1-IMPLEMENTATION.md)，外部调用见 [集成契约](INTEGRATION-CONTRACTS.md)，实现与验收见 [交付清单](IMPLEMENTATION-PLAN.md)。本文定义代码职责和事务，不把伪代码当已运行能力。

## 1. 范围与依赖

首版 assistant 模式：医生账号 + 独立 draft_id，无患者 ID；支持口述/短文字粘贴、局部修改、规则 QC、审核与单文本框 HID 输入。hospital 模式只预留身份/就诊适配，不在首版伪造绑定。多科室包和 SpeechProfile 正交组合。

依赖方向：HTTP/UI → application → domain/ports；adapters 实现 ports；composition root 注入依赖。domain 不导入 FastAPI、数据库、httpx、UnicareOS SDK。同应用代码通过两个入口启动 ASR gateway 与 Core，初期同机并设置资源限额；网络调用不持数据库事务。首版选 Python + FastAPI + PostgreSQL，数据库访问以 SQLAlchemy adapter 实现；当前已交付同步 psycopg2 短事务 adapter，异步入口须有界线程隔离（见 POSTGRES-IMPLEMENTATION）；FastAPI 仍为计划依赖；PostgreSQL adapter 依赖列入 pyproject 的 postgres extra。小程序使用 TypeScript，BLE 独立封装。

## 1.1 两进程交接与恢复

gateway 不写草稿/事实；Core 签发绑定 actor、draft、recording、base_revision 和期限的短授权。内部交接使用认证接口 POST /internal/v1/recordings/{recording_id}/final，不能由公网业务调用者直接提交可信 final。

请求包含 recording_id、base_revision、transcript_revision、完整音频摘要、final segments、transcript_digest 和稳定 request_id。Core 校验录音归属、输入完整性、权限/期限及幂等内容，事务内保存冻结来源和抽取 job 后返回持久化回执。同键同内容返回原回执，同键不同内容 409；迟到/已删除任务拒绝。内部身份和授权由部署注入，不以 body 自报 tenant 代替认证。

响应丢失重试 final 交接，不重跑已成功 ASR；gateway 在 TTL 内保留有限恢复状态，客户端完整音频作为识别重启兜底。数据库 job 持久化后 Core 可恢复抽取，不能只发内存事件。缺帧不得交付可确认 final。具体 Schema 已交付于 contracts/v1/handoff.schema.json；交接实现与事务测试仍待交付。

Core 模型调用有界并发，网络不持事务，CPU 密集/阻塞任务不阻塞 API；保留独立 worker 启动入口但首版不部署第三进程。两进程发布排空连接，不能保证整机故障无损。

## 2. 目标目录与职责

```text
services/core/unicare_scribe/
  domain/
    draft.py              Draft、RevisionSnapshot、OutputKind、ProductMode
    facts.py              Fact、Item、EvidenceRef、SourceCoverage
    review.py             QCRun、Finding、Confirmation、PreparedOutput
    injection.py          InjectionTask、Lease、状态转移
    errors.py             稳定业务错误码
  application/
    draft_service.py      创建、编辑、应用候选修改、切模板
    processing_service.py 完成录音、ASR、抽取、渲染、QC 编排
    review_service.py     确认事务；不能调用模型
    injection_service.py  设备授权、独占、租约与事件处理
    reference_service.py  独立知识查询与资料整理任务
  ports/
    providers.py          ASR、Extractor、Knowledge、Agent 接口
    repository.py         UnitOfWork、Repository、Clock
    identity.py           ActorContext、外部准入提供者
  adapters/
    http/api.py           请求校验、身份解析、响应/错误映射
    persistence/          PostgreSQL 仓储、迁移、任务租约
    asr/                  供应商协议转统一事件
    extractor/            云/院内模型输出转候选事实
    knowledge/vault.py    Vault REST 适配，版本/来源/权限检查
    agents/openclaw.py    OS invoke/cancel 适配及回执验证
  rendering/              确定性句式、最终字节、fact→位置映射
  qc/                     强制规则集与适用规则集
  composition.py          按环境配置绑定真实/模拟 provider
  entrypoints/             asr_gateway、core；worker 入口预留
miniprogram/src/          （已迁至 doctor-assistant-app 仓库 packages/miniprogram 与 packages/core）
  api/                    仅调用 scribe BFF
  recording/              权限、采集、传输与恢复
  review/                 原文/差异/确认 UI
  ble/                    帧重组、设备认证、租约、停止
contracts/v1/             已交付：事实/请求/内部交接/输出 schema；DTO 生成已接入
tests/contract|domain|integration|device/
```

以上均为目标路径，现有文件按第 9 节逐步迁移，不同时维护两套活动实现。

## 3. 数据契约

ID 为服务端签发的不透明 UUID。revision 为单调正整数，时间使用服务端 UTC；临床相对时间保留原词，不用手机时钟推断日期。业务 JSON 禁止未知属性，字符串/列表有界。Decimal 数值以规范十进制字符串传输，避免浮点改变剂量。

| 对象 | 必要字段与不变量 |
|---|---|
| ActorContext | doctor_id、workspace_id、membership/scopes；由认证产生，不来自业务 body |
| Draft | id、owner、mode、output_kind、current_revision、release_bundle_id、state、expires_at；assistant 无 binding |
| RevisionSnapshot | draft_id/revision、冻结的 facts/items/source refs、rendered body、body_hash；不可覆盖 |
| SourceDocument | draft_id、source_id、kind(audio/text)、source_revision、text、expires_at；audio 另含 recording_id/segments |
| EvidenceRef | source_id/revision、recording_id（音频时）、segment_id、start/end；必须属于同一任务 |
| Fact | fact_id、item_id、field_key、value、unit、polarity、certainty、temporal_context、source、evidence、review_status |
| SourceCoverage | 原文片段 → fact_ids / superseded / unassigned / doctor_excluded；未归类内容必须可见 |
| QCRun | qc_run_id、revision、body_hash、bundle、required_rules、executed_rules、status、findings；不能以空 findings 推断完成 |
| PreparedOutput | output_kind、选定字段范围、host_profile@version、final_utf8、output_hash；由服务端产生 |
| Confirmation | actor、revision、qc_run_id、prepared_output_hash、target_device、expires_at；不可变 |
| InjectionTask | confirmation_id、device_id、执行手机session、state、boot_id、lease、last_emitted_position |

正文 body_hash 与最终选定输出 output_hash 分开：字段选择/安全分隔符可能改变字节。QC 检查完整正文和输出转换的不改变事实约束；confirm 绑定两者，不能由前端自行切片后发送。无设备时可审核草稿；正式输入确认时必须已有兼容的设备/host_profile。

事实叶节点规则、完整字段结构随 DepartmentPack 的 schema 版本固定。重复对象用 item_id 定位，展示路径中的数组下标不是编辑主键。字段 source 由操作入口分配；模型不能选择 doctor_edited。FactDraft 是模型候选 DTO，不能与已验证 Fact 共用可写类型。

## 4. 服务接口形状

以下为目标 Python 签名；DTO 从 contracts 生成，示例不要求当前已有这些类：

```python
class ASRProvider(Protocol):
    async def transcribe(self, recording: RecordingInput, ctx: CallContext) -> FinalTranscript: ...

class ExtractorProvider(Protocol):
    async def extract(self, request: ExtractionInput, ctx: CallContext) -> CandidateBatch: ...

class KnowledgeProvider(Protocol):
    async def search(self, query: KnowledgeQuery, ctx: CallContext) -> SearchOutcome: ...
    async def get_source(self, ref: KnowledgeRef, ctx: CallContext) -> SourceExcerpt: ...

class AgentProvider(Protocol):
    async def invoke(self, task: AgentTask, ctx: CallContext) -> AgentOutcome: ...
    async def cancel(self, ref: ExecutionRef, ctx: CallContext) -> CancelOutcome: ...
```

CallContext 含 actor/workspace、trace_id、logical_execution_id、absolute deadline、cancel signal 和预算，永不含患者绑定前置要求。ASR adapter 可在内部转发 partial 预览事件，但 transcribe 只返回已验证完整输入对应的 final。每个 provider 返回明确 outcome（completed/partial/unavailable/rejected/unknown），不能用 [] 或空字典表示所有失败。

AgentOutcome 只允许 ProposedPatch、Summary、ReferenceAnswer、Clarification。ProposedPatch 仍需医生应用以及统一事实校验，不能直接改库。基础口述由 ExtractorProvider 完成，不必绕 OS Agent；需要复杂整理/参考解释时显式调用 AgentProvider。

## 5. HTTP 补充与错误语义

V1 规范 §3 的 API 继续有效。补充以下端点（proposals 与知识/Agent 能力按 F1 延期，首批不要求实现）；统一幂等键为认证 workspace + route + request_id，内容摘要不同返回 409。旧键返回结果前仍验证资源未过期/已删除，不能让幂等缓存复活正文。

| 接口 | 语义 |
|---|---|
| POST /v1/drafts/{id}/sources | 粘贴资料；冻结 source revision，大小上限；不自动合并其他任务 |
| POST /v1/drafts/{id}/proposals | edit/summarize 请求，返回 job_id，后台执行；不直接应用 |
| POST /v1/drafts/{id}/proposals/{proposal_id}/apply | base_revision + 明确选定修改；原子生成新 revision |
| POST /v1/drafts/{id}/review-facts | base_revision、fact_ids；显式事实复核，创建新 revision/复核事件（纯函数已实现，HTTP 待接入） |
| POST /v1/drafts/{id}/exclude-source | base_revision、evidence、reason；仅排除未整理范围，创建新 revision/事件（纯函数已实现） |
| POST /v1/drafts/{id}/prepare-output | revision、字段范围、device_id；服务端查 host_profile 并返回预览/hash |
| POST /v1/drafts/{id}/confirm | revision、body_hash、prepared_output_id、qc_run_id、finding 处置；原子确认 |
| POST /v1/jobs/{id}/cancel | 取消任务及子调用；取消不等于撤回已输出内容 |
| DELETE /v1/drafts/{id} | 撤销未执行授权、清理内容/资料；活跃输入先停止；保留无正文删除墓碑 |
| GET /v1/capabilities | 模式、模板、科室/语言、Agent/知识可用状态、协议版本；不泄漏凭证 |

HTTP：401 未认证；403 越权/上游准入拒绝；404 不可见资源；409 版本冲突/设备忙/输入中；410 已过期；422 业务或结构不通过；429 配额；503 依赖不可用。返回 {error:{code,message,trace_id,retryable,details}}，details 不包含模型原始输出、凭证或原文。等待中的正常任务返回 202/job_id，通过 GET 查询；不长期占用一个 HTTP 请求等待完整 Agent 链路。

## 6. 状态与原子操作

草稿新增 REVIEW_EMPTY 初始态（创建后未录音/未提交资料），随后 RECORDING/PROCESSING/REVIEW/CONFIRMED，终态 EXPIRED/ABANDONED。处理失败返回 REVIEW 并带明确错误/原文，不视为可确认。录音状态与注入状态独立；输入期间 draft 持有 active_input_session。

编辑事务：校验 owner、有效期、base_revision、无有效输入许可 → 验证 patch → 写不可变 revision → CAS 更新 current_revision → 撤销旧 confirmation/待启动 injection → 写待 QC job/审计事件 → commit。渲染/QC 若超出纯 CPU 小任务预算则由 worker 执行，完成前不可确认。

确认/编辑请求在已有确认时须携带 expected_confirmation_id，匹配当前确认状态；否则 409，详见 POSTGRES-IMPLEMENTATION。

确认事务：锁 draft 行 → 校验 revision、body/output hashes、QC 完成与覆盖、所选设备配置 → 校验 WARN 处置 → 写确认快照 → commit。并发编辑与确认至少一个失败，禁止 check-then-write 跨事务。

输入事务：锁 draft 与 device lease（统一锁序，先 draft 后 device）→ 校验确认及无活跃设备租约 → 创建执行会话 → commit；再通过手机 BLE 执行。发生传输失败保持 STOPPED/UNKNOWN，不回滚成“从未输入”。租约到期需结合最后许可及 watchdog 条件才能释放编辑限制。

任务 worker 用短事务领取数据库 lease，再执行外部请求；完成后 CAS 按输入 revision 写回。重启恢复先查记录状态；不确定的外部执行不自动重跑。写事务产生的审计/清理任务同事务入 outbox，派发可重试，消费者按 event_id 去重；不要求先部署独立消息系统。

## 7. PostgreSQL 设计

| 表 | 键与约束 |
|---|---|
| workspaces / memberships | workspace+doctor 唯一；医院成员身份独立于个人 workspace |
| drafts | PK id；workspace/owner 索引；current_revision、expiry、active_input_session |
| draft_revisions | PK(draft_id,revision)；JSONB facts/items；正文与 hash；关联 workspace |
| sources / recordings | PK id；FK draft；unique(recording_id,transcript_revision)；正文 TTL |
| qc_runs / confirmations | 不可变；FK draft_revision；状态与 hash 必填 |
| injection_tasks / device_leases | device_id 独占由单行 lease + 行锁控制；nonce/boot/许可过期 |
| jobs | unique(workspace,logical_execution_id,stage)；lease_owner/until、attempt、outcome |
| idempotency_records | unique(workspace,route,request_id)；request_digest、资源指针；不存正文副本 |
| audit_outbox / deletion_tombstones | 无正文，记录事件及清理进度，过期策略独立配置 |

所有仓储读取要求 ActorContext，禁止无 workspace 的 get(id) 产品入口；复合外键或事务检查禁止跨 workspace 关联。应用权限为首道防线，可加 PostgreSQL RLS，启用后测试连接池上下文清理。CAS/行锁集成测试必须使用 PostgreSQL，SQLite 不能证明并发语义。

## 8. 小程序与设备

小程序存三种状态：服务器草稿快照、本地未提交编辑、录音/设备会话。收到旧 revision 的事件只更新任务状态，不覆盖新界面。录音从 dictation/edit 明确入口开始；HID START 只能由界面动作产生。凭证和模型参数不经 UI 选择器传入后端权限字段。

BLE transport 只处理帧/认证/ACK，InjectionController 负责 watchdog、执行手机、短许可和停止。HubSimulator 实现同逻辑协议用于故障注入，但不能代替中文输入真机验收。现货协议映射须有 capability matrix；无停止/排他/进度能力时不伪造 ACK。

## 9. 现有代码迁移

| 当前文件 | 处理 |
|---|---|
| models.py | 迁到 domain DTO；沿用 assistant/hospital 局部模式支持，首版产品入口不要求患者绑定、不启用 local_subject_id；移除双正文/双 visit_type；验证唯一正文及逐事实编辑约束 |
| evidence.py | 保留有测试的归一化工具；新增复合 EvidenceRef、来源入口验证和语义关键属性检查；旧 overlap 只作辅助 |
| composer_guard.py | 数字/词汇粗筛保留纵深用途，不作为“无编造证明”；主保证来自事实关系/渲染覆盖 |
| template.py | 增严格字段 schema、版本/引用/撤回检查，禁止临床 none 默认句 |
| qc/engine.py、rules.py | QCRun 显式状态/必需规则集合；不接受任意禁用核心规则；检查唯一正文 |
| prompts/extractor.v1.md | 新版本输出 CandidateBatch，无可信 source；更新 manifest 和回归 |
| prompts/composer.v1.md | 标记非首版活动流程，不默认调用；不能保留 active 套话生成路径 |
| golden/ | 修复带新增事实的预期，新增失败反例；冻结时 68 条测试仅证明现有局部实现 |

迁移按单模块提交；不直接删除全部旧实现。兼容入口只能转发到一个新权威实现，注明迁移结束条件；测试通过后撤掉旧路径。四份 Schema、三条样例及生成 DTO 已交付，初始纯核心入口为 domain/processing.py 和 domain/editing.py，详见 CORE-IMPLEMENTATION。旧模型/QC 仅用于旧调用方；新 F1 入口不调用旧引擎。模板规则、显式复核及 PostgreSQL 事务增量已实现，见 CORE-IMPLEMENTATION 与 POSTGRES-IMPLEMENTATION；HTTP/登录、worker、模型与设备仍待实现，不能将整个设计视为已完成。
