# 外部质控返回边界

实现记录：2026-09-30，对应 D06。当前完成请求返回时的权限复查和快照绑定；持久 ExternalQCRun 生命周期仍未完成。此增量不改变功能准入范围，不部署或自动启用外部服务。

## 当前接口与绑定

| POST 接口（前缀 `/api/drafts/{id}`） | 返回所绑定的输入 |
|---|---|
| `/connotation-qc` | 发起检查时的已保存快照 |
| `/medication-check` | 发起检查时的已保存快照；无药物时不调用供应商 |
| `/connotation-qc/field` | 已保存快照及未保存字段输入摘要 |
| `/connotation-qc/disposition` | 原报告的快照；处置回执不代表当前草稿通过 |

请求格式不变。成功返回统一增加服务端权威字段：`draft_id`、`revision`、`body_hash`、`template_hash`、原始 `expires_at`、`freshness`（current/stale）、`current_revision`、`advisory_only:true`。定义见 contracts/v1/output.schema.json 的 QCSnapshotBinding 和 AdvisoryResultBinding；这里只验证公共元数据，不代表供应商报告正文已通过完整 Schema 或规则审核。供应商同名字段不能覆盖服务端绑定。

current 表示返回前最后一次授权读取与原绑定全部一致；任何 revision 变化都令结果 stale，即使正文 hash 相同。它不是执行状态、完整性或事实正确性证明，也不是随后客户端继续编辑时的保证。结果不修改事实、本地 QC 或确认资格，不持久化报告正文。

字段检查另带 `working_copy_hash`：取请求的 base_revision、field_key、fact_id、text 四个键（缺失 fact_id 为 null），以 UTF-8、保留非 ASCII、键排序、无空白分隔的 JSON 编码，再取 SHA-256。已保存正文 hash 不能区分后续输入，客户端必须比较这份输入摘要。

## 返回时序与权限

先读取并复制快照、检查输入版本，冻结绑定；释放数据库事务后调用供应商；供应商返回后重新验证当前凭证并读取草稿，复查医生/工作区权限、删除和 TTL。授权仍有效时返回 current/stale；草稿删除、到期、成员撤销或凭证失效时返回安全错误，不重新暴露报告内容。外部等待不占用草稿事务锁。

常见错误包括 unauthorized（401）、forbidden（403）、not_found（404）、draft_expired（410）、qc_unavailable/medcheck_unavailable（503）。供应商异常内容不直接返回客户端。

处置接口缓存原报告绑定及规则标识，不缓存临床正文。历史报告处置可返回 stale 回执，不能据此解决当前本地质控。供应商处置可能在最终权限复查前已成功；复查拒绝不保证撤回该外部副作用。

内涵质控 trace 缓存最多 5000 条、保留两小时、重启丢失。同一仍有效 trace 若被绑定到另一医生、草稿、快照或规则集合，拒绝 qc_trace_conflict（503）；重复相同绑定不延长保留期。这是进程内保护，不是跨实例持久任务身份或执行去重。

## 客户端接入要求

仅由明确操作触发检查；bootstrap 和读取草稿不触发供应商调用。旧版本报告应显示对应版本和 stale，禁止作为当前结果应用，不自动重新调用供应商。客户端接收时还须与自己最新草稿版本、正文及模板 hash 比较，字段检查还须比较最新输入摘要。服务端 freshness 仅描述最后一次读取，不能消除响应传输期间的并发编辑。

本仓调试审核台没有外部 QC 界面；独立 doctor-assistant-app 和网关未检查或更新，跨端接入尚待验收。此次为公共响应元数据的增量契约，DTO 与客户端应协调升级；无 SQL 迁移，Core schema 保持 v6。

## 验证与未完成项

合成数据测试覆盖公共绑定、语义修改但正文不变、未保存输入摘要、供应商覆盖元数据、等待期间删除/到期/凭证或成员撤销、历史处置绑定、trace 冲突、失败不影响确认。真实临时 PostgreSQL 测试用独立连接在供应商回调中修改草稿，验证没有跨外部调用持有草稿锁。未连接业务库、真实供应商或手机。

D06 仍待完成：持久 request_id/任务与报告生命周期、跨实例去重、每草稿单活跃任务、unknown/取消、供应商及 profile 版本绑定、覆盖范围与引用锚点校验、留存与删除传播、迟到回调和外部清理，以及独立医生端验收。当前返回门控不能替代上述能力。

## 引用锚点校验增量（2026-09-30）

内涵质控仅接受提交的九段字段中可精确验证的 evidence：字段合法，start/end 为整数（不接受布尔或浮点），按 Python Unicode 码点计数，满足 0 ≤ start < end ≤ 字段长度，且字段切片与 quote 完全一致。供应商若使用 UTF-16、字节或其他坐标约定，须协调转换后再接入，不能猜测偏移。

整篇 finding 的 anchor_status 为 verified/unavailable。无有效引用时仍保留建议，但 field、quote、fact_id 均为空，不转发错误原文或供应商自行指定的事实 ID。verified 只证明引用文字来自提交输入；区间完整落在唯一事实正文中时才赋予 fact_id。跨事实、前缀或分隔符引用仅保留字段级定位，不能默认选中第一个相交事实。检查时效仍由前述快照绑定决定，verified 不证明规则正确。

字段检查仅返回所请求字段的有效引用提示，并返回 evidence_unavailable_count，记录无法验证/定位到请求字段的候选提示数量。其他字段的有效提示不计入此数。没有 hints 不等于通过；该计数不代表完整检查覆盖率，也不代替供应商失败处理。客户端须显示无法验证提示的状态，不能据此给出无问题结论。

新增五项合成回归覆盖 Unicode、错误坐标类型、越界、伪造原文、跨事实引用及未保存字段提示。规则覆盖、供应商版本、建议选项合法性与完整响应结构校验仍未完成，D06 保持开放。

## 消费结构校验增量（2026-10-01）

内涵质控在归一化报告和登记 trace 前验证实际消费的结构。整篇响应需要非空、至多256字符的 trace_id 和至少一个 t0/t1 对象；层级 findings 为数组（最多1024项），每项为对象并带非空 constraint_id；显式 tier 必须与层级一致。增量响应必须含 findings 数组，不能将缺失数组解释为零提示。显式计数须为非负整数（不接受布尔、字符串、浮点），上限一百万；limitations 必须为有界字符串数组。消费的文字与 suggestion 结构也校验类型和长度。结构异常统一返回 qc_unavailable（503），不登记本地 trace、不泄露异常原文。错误 evidence 仍按前述 unavailable 策略处理。

整篇返回增加 coverage_counts_reported：仅当 t0/t1 都显式提供 constraints_evaluated，且 t1 显式提供 constraints_skipped_missing_premise 时为 true。缺失计数仍保留兼容数值0，但标记为 false；客户端不能将缺失计数或零 finding 显示为检查通过。true 只说明三个计数已提供且类型有效，不证明规则覆盖完整或供应商计数真实。

未知顶层元数据保持兼容并不转发；当前未冻结供应商全协议、severity/clinical_status/建议 kind 的完整枚举，也未验证规则版本和覆盖集合。这是本地消费结构保护，不是完整报告语义验证。新增四项回归覆盖畸形结构、错层级、错误建议、缺失增量数组及兼容扩展字段；未使用真实供应商。

## 用药报告边界增量（2026-10-01）

输入仍仅含过敏文本/肯否与药名。单项去除首尾空白后最多200字符，过敏和药名各最多64项；超限在调用前返回 medcheck_input_too_long（422），不再静默截断文本或遗漏后续条目。其他叙述不受此发送限制影响，因为不会发送。

报告 findings 必须为数组且最多64项；显式 reviewed 必须为布尔，显式 rulesetVersion 必须为非空字符串且最多64字符。异常结构安全返回 medcheck_unavailable（503），不将大量结果静默裁成64项。缺少 reviewed 仍保守视为 false；缺少规则版本不证明规则已审核或完整。

每条提示校验已支持的 code/severity、实际发送的药名，以及 message/related/classLabel 的类型与长度。不能识别或无法消费的提示不返回，但新增 discarded_findings_count 和 normalization_complete 明示丢弃；normalization_complete 仅表示收到的提示都可按当前格式消费，不证明供应商规则覆盖、计数或临床正确性。checked 仍只表示有药物且执行了检查，零 findings 不等于用药安全。

同名药物或相同过敏文本对应多条事实时，不能默认选择第一条；提示仍可显示名称，但相关 fact_id/item_id/allergy_fact_id 留空。供应商 fact_id 不作为本地定位依据。快照 freshness 与授权返回门控继续适用。独立客户端须接入新增状态和错误；此仓未更新该客户端。

新增五项合成回归覆盖未发送药名、畸形提示/报告、输入和结果超限、重复文本定位、空报告边界。本增量没有核实真实供应商规则范围、药学审核或产品准入，D08 和 D06 仍开放。

后续持久协调设计见 [外部质控持久任务与恢复设计](EXTERNAL-QC-LIFECYCLE-DESIGN.md)。该文是目标细化，不能据此声称当前接口已有任务去重或取消。
