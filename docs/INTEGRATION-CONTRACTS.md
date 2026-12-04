# UnicareOS / Vault 调用契约 v1.0

> **2026-09-20 · F1.1 补充**：本文件原 OS/Vault 知识与 Agent 接口仍为延期范围。新增可选 ExternalQCProvider 见 [首版规格 §6](MINIPROGRAM-V1-SPEC.md#6-两类-qc)，只由医生点击触发；不能用现有 Agent/检索接口冒充专业 QC。具体 QC 服务、工具、Schema、权限与数据清理能力待提供和联调。

适用范围：[F1](BASELINE.md) 中延期的在线知识/Agent 能力；不是首版闭环交付前置。

2026-09-12，静态代码核对，尚未在线联调。引用的是可见实现，不承诺其生产注册、权限签发或数据覆盖已就绪。相关仓库只读，本次不修改 UnicareOS/Vault。

## 1. 复用边界

scribe 核心保持独立：普通出稿不依赖 OS 在线。可选 Agent 从后端调用 OS 网关，参考知识从后端经获准的 Vault 接口调用；小程序不拿上游凭证。知识用于参考和字段候选，不提供患者事实。不得为了复用 SDK 引入整个 kernel 依赖闭包。

参考路径（相对同级仓库根）：

| 源码 | 已核实内容 |
|---|---|
| unicare-os/shared/sdk/unicare_sdk/intelligence/schemas/openclaw_invoke.py | 请求/结果、期限、幂等键和 JSON hash |
| unicare-os/shared/sdk/unicare_sdk/intelligence/openclaw_gateway_adapter.py | HTTP、mTLS、凭证/准入注入及响应绑定 |
| unicare-os/services/platform/agent/openclaw_gateway_service/app.py | POST /v1/openclaw/invoke、/cancel |
| unicare-os/shared/sdk/unicare_sdk/intelligence/schemas/agent_run_result.py | canonical_output 的 AgentRunResultSchema |
| unicare-os/shared/sdk/unicare_sdk/infra/clients/vault_retrieval_client.py | Vault REST /api/v1/search、/answer transport leaf |
| unicare-os/services/domain/clinical/knowledge-service/app/clients/vault_client.py | 另一路术语/crosswalk 客户端，含 fake seed，不能当医学热词生产数据 |
| unicare-vault/services/retrieval/api/search.py | 查询、租户 context、tags 后过滤、partial 诊断 |
| unicare-vault/services/retrieval/mcp_server.py | 工具定义、admission 包装、底层 HTTP 派发 |

## 2. Agent 请求映射

ScribeAgentAdapter 将内部 AgentTask 转成网关 body：invoke_request、agent_spec、prompt、session_name、structured=true、sandbox_spec、admission_token。agent_spec 来自已注册且获准的服务配置，不接受小程序自传。新增 scribe 整理/修改 Agent 是否注册是接入前置，不复用编码/用药 Agent 冒充相同任务。

| OpenClawInvokeRequest 字段 | scribe 来源 |
|---|---|
| tenant_id | 服务端 ExternalTenantBinding，经上游签发主体授权；不是客户端任意 workspace 字符串 |
| request_id | 一次逻辑调用 ID；传输重试稳定 |
| session_id | 当前 draft 专属 Agent 会话，不用 doctor_id 作为跨草稿记忆会话 |
| plan_id | scribe 当前 revision 的处理计划 ID |
| task_id / attempt_id | 持久化 job / 执行尝试；纯 HTTP 重发不制造新逻辑任务 |
| idempotency_key | 按上游 stable_idempotency_key(tenant,plan,task,logical_execution_id) 算法 |
| policy_decision_ref / policy_snapshot_hash | 真实 Policy/Harness 结果，hash 为小写裸 SHA-256 |
| permission_envelope_ref / capability_snapshot_ref | 权限与能力系统已签发的引用，不填随机占位符 |
| trace_id | 当前调用链；不包含临床正文 |
| deadline | 带时区绝对时间，UTC；不得向每个下游重新发完整时间预算 |
| cancellation_ref | 持久化取消引用，同一逻辑执行稳定 |
| data_residency_tag | local_only / governed_export，由部署与准入决定，不能把云端调用标成 local_only |

上游幂等算法为四字段以 `|` 拼接，UTF-8 SHA-256，前缀 `oc:sha256:`。本服务控制生成的 ID 必须排除 `|`，以免拼接歧义。对已开始的执行不通过换 idempotency_key 绕过 unknown/取消状态。

生产连接：HTTPS + 验证服务器证书的 mTLS；Bearer assertion audience 为 openclaw-runtime；headers 包含 x-unicare-tenant-id、x-unicare-audience。同时提供 admission_token，且 sandbox_spec.max_memory_mb 必须为正数并经准入认可。mTLS 材料和签发器由部署注入，前端不参与。

**接入缺口**：当前只核实了所需引用/凭证及验证端，未核实一条可供 scribe 使用的 Policy/Harness 签发入口。实现 AdmissionProvider 前须由 OS 部署确定签发流程、权限、Agent 注册和 tenant 映射；不能自行造 token、硬编码 leaf token 或绕过验证。缺失时只禁用可选 Agent 能力，基础出稿可继续。

## 3. Agent 响应与取消

按上游 adapter 验证 authenticated_tenant_id、audience、tenant_claim_verified，以及 request_id、idempotency_key、cancellation_ref；随后检查 result.status、provider_run_id、provider/adapter version、trace_ref/audit_ref 和 enforced_memory_mb。

canonical_output hash 使用 UTF-8 JSON：ensure_ascii=false、sort_keys=true、separators=(",",":"), allow_nan=false，裸小写 SHA-256。它与正文 UTF-8 hash 是两种契约，不能混用。

canonical_output 应符合 AgentRunResultSchema（content、parsed、agent_id、session_name 等，未知字段禁止），还需核对返回 agent/session 与本次注册期望。scribe 只消费通过任务 schema 校验的 parsed；parsed 缺失返回无结构化结果，不从 content 自行提取命令。不得执行返回的任意工具名。

取消 POST /v1/openclaw/cancel，body 为 tenant_id 对应的 execution_id、cancellation_ref、reason（租户通过认证 headers）；验证回执 execution_id/cancellation_ref 绑定及 cancelled。超时或未确认取消为 unknown，不作成功取消。执行引用来源于持久记录与网关约定，不猜测 provider_run_id 与 gateway execution_id 相同。

## 4. 知识库调用

首版使用搜索/原文检索，避免默认调用 /answer 增加模型成本并生成超范围建议。OS 的 VaultRetrievalRESTClient 是 leaf-only transport，不能把 guard 常量当鉴权。独立 scribe 的部署须明确获准的服务入口与凭证；如果部署要求走 OS capability gateway，adapter 走该入口，不能绕过直连。

REST 基础路径 /api/v1；GET /search 参数 q、top_k、min_quality，必要时经授权的 tags。X-Tenant-Id、traceparent/X-Trace-Id/X-Correlation-Id 由后端映射；Bearer/服务凭证按实际 Vault middleware 验证方式注入。headers 中声明 tenant 本身不证明鉴权，契约测试必须包含伪造/跨租户拒绝。

结果映射：chunk_id→KnowledgeRef；text→excerpt；media_locator→来源位置元数据；related_entities→实体候选；diagnostics.partial/sources_failed 原样进入 SearchOutcome。score 只是检索排序分数，不是医学正确率。

响应不保证顶层 doc_id/version，adapter 从经过验证的 locator/片段详情解析；缺版本/原文不能补造引用或把它转换成强制 QC 依据，返回 needs_source_verification。引用仅在参考面板展示，不能自动填成病历事实。

科室 scope 是服务端权限与相关性约束：当前 tags 在全局 top_k 后过滤，可能丢失本科室召回；先用小型已审核科室术语包缓存，在线科室精确检索等待过滤下推或明确接口。不得把无结果当成该科室没有知识。

现有 MCP 工具名可参考 search_knowledge/get_segment/get_segment_context，但底层 call_tool 的可见实现只派发 GET，未显式传递鉴权/tenant headers，且直接 resp.json。不能仅因有 admission 包装就认定 HTTP 下游租户传播已完成。若采用 MCP，先补/验证身份传播、HTTP 错误处理、scope 和输出 schema；首版 adapter 不直接照抄该包装。

OS 另一个 knowledge-service 客户端的 fake seed 用于编码映射测试，不作为生产术语。热词导出需要独立版本化数据包，复用 Vault canonical_name/aliases 数据并审核，不借 ICD→MDC 接口代替。

## 5. 成本、数据与失败

缓存键含获准租户/科室/知识包版本/query hash/权限范围；不跨权限命中。固定术语查询配置严格词表路径，避免每次检索额外触发 LLM query planner。知识查询只发送必要术语/规范问题，不发送整段临床资料；资料摘要才在已授权任务内处理原文。

上游客户端可有默认多次重试，接入时将重试归一到剩余预算，避免外层再重试形成乘法。401/403、协议不一致、缺来源、hash 不匹配不自动重试。基础流程的 ASR/抽取失败与可选知识/Agent 故障分别显示。

上线证据：真实 tenant 拒绝/允许对照；真实准入成功/失败；取消未知；回执篡改；科室过滤负例；Vault outage 基础出稿正常；禁出网部署没有外部回退。仅用 fake runner 通过测试不标记 live。
