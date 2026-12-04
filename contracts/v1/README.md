# F1 executable contracts

状态：契约制品已交付；DTO 已由 Schema 生成；纯核心提供机械 QC/渲染，见 CORE-IMPLEMENTATION。鉴权、数据库事务、医院模板准入与设备固件尚未实现。基线见 [BASELINE](../../docs/BASELINE.md)。采用 [JSON Schema 2020-12](https://json-schema.org/draft/2020-12/schema)。校验启用 format checker，拒绝未知属性；所有引用在文件内，离线校验不访问 schema ID（`.invalid` 域名仅作标识）。

## 文件与入口

| 文件 | `$defs` 入口 | 使用位置 |
|---|---|---|
| facts.schema.json | Snapshot / Source / Fact / FieldState / ReviewEvent / CandidateBatch / EvidenceRef | Core 快照、冻结来源、受信事实及不受信模型候选 |
| requests.schema.json | CreateDraft / StartRecording / AddSource / EditFields / PrepareOutput / Confirm / CreateInjection / ReviewFacts / ExcludeSource | 对应 V1 的 HTTP body；路由选择定义，不从 body 推导权限 |
| handoff.schema.json | Final / Receipt | gateway → Core final 交接与持久化回执 |
| output.schema.json | QCRun / PreparedOutput / Confirmation / Prepare / InjectionEvent | Core 权威记录与设备逻辑清单/事件 |

文件根入口分别是 Snapshot、CreateDraft、Final、PreparedOutput。其他消息必须按具体 `$defs` 校验，不能将 CreateDraft 当作通用请求验证器。没有完整 OpenAPI；音频二进制帧、文件上传、鉴权 token、BLE AUTH/DATA/START/短许可、取消与查询响应 DTO 属于后续对应阶段，不因本目录存在而视为已交付。

## 事实与信任边界

- source_id + source_revision 在 draft 内唯一标识冻结来源；音频 Source 另外绑定 recording_id，source_revision 等于其 transcript_revision。EvidenceRef 经 Source 解析录音身份，不再重复存可互相矛盾的 recording_id。segment 的 start/end 是 Unicode 码点左闭右开，跨任务、失效版本或越界必须拒绝。
- Candidate 没有可信 source、fact_id、doctor_id 或 review_status。candidate_item_key 仅是本批分组提示，服务端验证后分配稳定 item_id/fact_id；候选不得凭旧数组下标覆盖已有事实。
- Fact 只表示实际声明：未提及的字段不生成伪事实，FieldState 区分 present/not_mentioned/explicitly_denied/pending/unclear；明确否认和待检查必须关联有证据的事实，不用空值冒充正常。原文未整理部分进入 source_coverage；当前片段清单必须覆盖全部非空原文。
- 诊断/药物/检查/操作必须有 item_id；药物各槽使用同一 item_id 绑定。值可为短文本或十进制字符串+单位，原词“半片/隔天”等未验证前保留 text。规范十进制去掉无意义尾零，不使用二进制浮点。
- 临床事实来源只允许 transcribed/pasted/doctor_edited。visit_type 是认证操作的独立元数据；模板不通过 Fact 写入临床默认值。doctor_edited 必须关联服务端医生操作记录；结构校验本身不证明操作者身份。
- PATCH 用 fact_id+item_id+base_revision，replacement 必须与目标身份/字段一致，不能借 replace 移动药物条目；这些跨记录约束由服务事务验证。首次抽取/增量接受负责新事实，当前 EditFields 覆盖 replace/remove，不代表所有领域编辑入口已完成。
- field_key 为首批共同词汇，医院必填、字数及临床关系仍须 DepartmentPack/QC 限制。此契约未直接替换旧模板或旧 Python 模型。

## 哈希与两进程交接

POST /internal/v1/recordings/{recording_id}/final：内部身份认证 + Core 签发的录音授权；验证 URL/body/授权中 recording、draft、source、base_revision 一致。认证主体和租户从认证上下文获取，不能信任 body 或只因接口名 internal 就放行。

transcript_digest = SHA-256(UTF-8(JSON(segments)))：键排序、ensure_ascii=false、紧凑 separators、禁止 NaN/Infinity，不做 Unicode 归一化；只摘要冻结 segments，segments 不含浮点时间。audio_sha256 摘要完整实际音频字节，与接收记录的字节数/末帧序号对比；complete=true 只是结构门槛，不证明帧齐全。

幂等键作用域为认证 workspace + recording_id + request_id；Core 还对 (recording_id, transcript_revision) 唯一约束，换 request_id 不能重复抽取。同键异内容返回 409，内容比较涵盖全部请求字段而非仅 transcript_digest。事务内保存 Source + 抽取 job + 幂等回执后返回 persisted；回执丢失重发原请求得到同回执/job。已删除/到期任务在回放前仍须拒绝，不返回缓存正文。新版本或 base_revision 冲突按 409 处理，不能覆盖新草稿。首次缺帧、摘要不符返回 422；权限/范围失败返回 403/404；依赖不可用为 503。

body_hash 摘要完整渲染正文；output_hash 摘要选定字段并完成 host_profile 转换的 final_utf8。字节数按 UTF-8，不按汉字数。确认、PREPARE 和数据重组均验证 output_hash。准备不授权 START，在线短许可、nonce、boot_id 与看门狗另由设备阶段实现。EMITTED 只表示发出按键，不证明 HIS 保存。

## 三条样例

全部虚构，时间固定、UUID 固定、音频摘要为占位测试值，未包含可播放音频。fixture-only 规则和渲染仅用于验证制品关联，不构成医院模板/QC 准入。

1. [正常出稿](examples/01-normal.json)：final → 回执 → 事实/证据/覆盖 → 正文/QC → 选定字段输出 → 确认/PREPARE → EMITTED。保留“考虑”，输出采用分号，故 output_hash 与 body_hash 不同。
2. [医生修正](examples/02-doctor-correction.json)：医生将主诉及现病史的“三天”修正为“五天”，冻结原文不改，两个字段记录医生操作，revision 2→3；旧确认失效，新正文/QC/输出重新绑定。修改请求与前后差异可校验。
3. [中断恢复](examples/03-interrupted.json)：final 回执丢失后相同请求/回执重放；随后 HID 进度未知，终态 UNKNOWN，停止自动输出并人工核对。没有编造可安全续打的位置，也没有重发完整正文。

这些是预期消息轨迹。检查器验证一致性和禁止的轨迹，不启动数据库或设备，也不能证明并发锁、取消传播、短许可或幂等事务已实现。

## 执行

使用 unicare_env（或已安装项目 dev 依赖的环境）：

```bash
conda run -n unicare_env make contracts
conda run -n unicare_env make all
```

`check_contracts.py` 验证 Schema 自身、三份样例结构及证据/哈希/QC/版本关联；tests/test_contracts.py 运行伪造、遗漏、旧确认和 UNKNOWN 重放等反例。jsonschema 同时用于 F1 运行时 DTO 验证；`make generate-contracts` 更新生成代码，`make contracts` 检查生成制品没有漂移。TypedDict 仅提供静态类型，匿名嵌套对象的具体约束与条件约束仍由运行时 Schema 校验。

## 模板与复核契约补充

Snapshot 可携带 template_hash 与 review_events，QCRun 绑定同一 template_hash。采用模板的 F1 入口必须提供对应的服务端编译策略；缺失/错误策略不能降级成无模板校验。ReviewEvent 由服务端生成，包含 actor、revision、事实指纹或明确排除范围；相关字段/模板变化后不能复用旧事实复核。

ReviewFacts/ExcludeSource 使用 request_id+base_revision，前者显式列 fact_ids，后者提供复合 evidence 与 reason；请求禁止自行声明 actor、reviewed 或 QC 状态。临床事实增加 smoking_history/temperature/blood_pressure 以映射现有模板。Finding 可含 code、field_keys 供缺项提示定位。生成 DTO 与反例已同步；HTTP 路由和数据库操作仍待实现。

## PostgreSQL 状态前提补充

EditFields/ReviewFacts/ExcludeSource/Confirm 支持 expected_confirmation_id；存在确认时必须匹配服务端当前 pointer，无确认则省略，409 后刷新并由医生重新发起操作。用于解决确认不改正文 revision 的竞态，不是身份凭证。Schema、生成 DTO 与真实并发测试已同步。

PostgreSQL 交接与确认事务已实现，见 [事务说明](../../docs/POSTGRES-IMPLEMENTATION.md)；现有三份消息样例仍是离线轨迹，不是新数据库实现的端到端实例。真实登录、HTTP、模型/worker、BLE 输入仍待接入。

## 空草稿与医生补录

Snapshot.body 允许空字符串，空事实的必需 QC 必须阻断；PreparedOutput 仍要求非空输出。Snapshot 可保存 rejected_candidates（候选 ID 与拒绝代码），供刷新后定位提取失败。来源和 coverage 保留，不能因空提取而丢失。

新增 AddFacts：request_id、base_revision、facts，及可选 expected_confirmation_id。每项仅接受 field_key、item_id、value、polarity、certainty、temporal_context；客户端不能声明 fact_id、source、actor 或审核状态。服务端生成事实 ID、doctor_edited 来源及医生审核事件。非重复字段的 item_id 必须为 null；新增诊断/药名/检查/操作也传 null，由服务端分配重复项 ID。添加药物属性必须引用当前草稿已有药名的 item_id；先补药名，使用返回 ID 再补其属性。重复字段槽位拒绝，已有值使用 EditFields。

补录不会把未整理原文自动标成已提取：仍须医生明确处理 coverage，所有必需 QC 通过后才能确认。空草稿从来源开始补录；尚未有处理结果的 revision 1 不支持绕过初始化直接添加事实。

## 首次抽取失败的手工恢复增量

当前 HTTP 实现增加 POST `/api/drafts/{id}/recover-initial`，请求使用 `RecoverInitial`（request_id、固定 base_revision=1），禁止上传来源或可信 snapshot。未形成初次快照的 GET 草稿响应增加 `initial_recovery: {available, sources}`；来源来自已持久化 final，按草稿所有权、成员权限及草稿 TTL 读取，不暴露模型调用凭证或租约。

恢复仅在 revision 1、至少一项明确失败、全部任务为 failed/cancelled、没有活跃未提交录音时允许。事务持有草稿锁，构造零候选的来源保留快照，取消旧作业并清除租约，关闭旧录音登记，再原子写 revision 2、本地 QC、幂等记录和审计。相同请求重放原恢复版本，不覆盖后续修订；失败回滚不留下半恢复状态。此操作不运行 ASR/模型，不续期，不自动排除来源或通过审核。手工补充仍按现有 AddFacts 规则，未归属原文仍需显式处理；尚无一键将整段原文映射为医生修复事实的能力。

## 将未归属原文整理为事实（2026-09-21）

POST `/api/drafts/{id}/assign-source` 使用新增 `AssignSource`：request_id、base_revision、可选 expected_confirmation_id、evidence、field_key、polarity、certainty、temporal_context。请求不接受 text/value、actor_id 或客户端分配的事实/item 身份。医生在页面查看原文、选择字段及语义属性，明确核对后提交。

服务端从冻结来源解析逐字文本，仅接受与当前完整 unassigned 区间完全一致的引用，不接受切割后的小范围、已归属或已排除片段。分配事实/重复条目身份，记录认证医生的精确事实复核事件，在同一版本事务中重建 coverage、正文与本地 QC。已占用的非重复字段拒绝覆盖；本次入口不支持附加药物剂量/频次等属性，也不支持数值归一化。写入仍受确认前置条件、TTL、身份隔离及幂等约束。

此入口是整段原文归类，不是模型语义抽取或自由改写。一个片段混有多个字段时不应整体归入某一字段；分段选择、同一片段用于多个字段、已有字段合并仍待独立设计。医生改写正文继续走已有编辑入口；不为了减少操作而自动排除剩余原文。

## 已有药物条目的整组操作（2026-09-21）

POST `/api/drafts/{id}/edit-medication` 使用 EditMedicationGroup：request_id、base_revision、可选 expected_confirmation_id、item_id、fields。fields 是医生明确提交的该药物完整目标字段集合（药名、剂量、途径、频次、疗程；最多 5 项），必须保留药名、字段不得重复，不接受客户端 fact_id 或字段级 item_id。未包含的已有属性会删除，因此此接口不能作为局部 PATCH 使用。现有 UI 完整收集条目，已有属性需显式取消“保留”才会遗漏；新属性留空不新增。

服务端确认 item_id 属于当前草稿的现有药物，保留未改字段及其复核信息，改动字段保留原证据并记录医生修订，新属性分配身份且不伪造来源。所有变化一次写 revision、coverage、正文、本地 QC 和审计。无变更提交当前仍生成版本，未实现语义 no-op 优化。

POST `/api/drafts/{id}/delete-medication` 使用 DeleteMedicationGroup，仅接收版本、幂等键、可选确认前置条件及 item_id；由服务器解析并删除该药物全部字段。两条同名药物以 item_id 区分。删除不等于停药医嘱，也不自动排除原文；原有证据可能重新成为未归属片段，继续按现有规则处理。仍受身份、TTL、活动输入、确认失效及版本校验约束。本次不新增撤销或创建整组药物接口。

## 新建整组用药（2026-09-21）

POST `/api/drafts/{id}/create-medication` 使用 CreateMedicationGroup：request_id、base_revision、可选 expected_confirmation_id、fields。fields 包含药名及医生明确填写的属性，最多五个不同字段；不接收 item_id、fact_id、actor_id 或任意来源。药名必需，省略的属性不新增，不推断剂量、频次或疗程。服务器在同一事务内分配一个新 item_id 和各事实身份，记录 doctor_edited 与医生复核事件，重建正文及本地 QC。

同名药物不会自动合并；重复原 request_id 返回原版本，异内容同键拒绝，过时 base_revision 拒绝。所有权、TTL、活动输入及确认前置条件与其他修改一致。新建后不会凭空标记已有原文为已覆盖；原文仍按 evidence/coverage 规则处理。此增量补齐此前必须先建药名再补属性的界面限制，不提供药物推荐或自动剂量计算。

## 撤销整条用药删除（2026-09-21）

POST `/api/drafts/{id}/undo-medication-delete` 使用 UndoMedicationDelete：request_id、base_revision、可选 expected_confirmation_id、delete_request_id。历史事实、item_id 和来源不从客户端接收；服务器根据该草稿中的 delete-medication 幂等记录读取删除前后快照，恢复原药物身份和事实。删除记录新增 metadata-only item_id；撤销成功记录 undone_by，不把临床文本写入幂等记录。

GET 草稿可附带 medication_delete_undo（最近一次删除的请求 ID、删除版本、原事实），供当前授权医生查看并明确撤销；没有候选则省略。不列出通用历史，不支持缺少 item_id 元数据的旧删除记录。此提示不保证后续写入一定可恢复，服务端仍验证当前版本和依赖。

撤销保留当前其他事实，在原条目后方仍存在的邻近事实前插回该组；生成新版本并重跑本地 QC，旧确认撤销，不回退整篇快照。原事实/证据/审核记录保持，原本未审核的事实不自动变为已审核。来源版本/内容或相关覆盖归属改变、条目重新出现、模板/就诊类型/期限绑定改变时拒绝直接恢复，并返回可读的依赖冲突提示。

原删除只能成功撤销一次，状态标记、恢复版本、审计和新幂等回执在同一事务写入；重复原撤销请求返回原恢复版本，不能把内容重复插入。同草稿所有权、成员权限、TTL、活动输入和确认前置条件照常检查；到期或删除后即使重放也不能读取历史内容。本接口仅撤销整条药物删除，不撤销任意编辑、新建或部分属性删除。

#### 基础 QC 原因码补齐（2026-09-21）

`Finding.code` 沿用可选字段，新增 `source_unassigned`（未归属原文）、`facts_unreviewed`（待核实事实）、`draft_empty`（空稿阻断）、`qc_rule_failed`（规则执行异常）。空稿检查正常执行并返回 BLOCK；异常仍使 QCRun.status 为 failed。模板原因码不变，确认门禁不放宽。客户端不得仅凭 findings 为空认定 QC 完成，也不得把跳转处理入口当作审核事件。旧版记录不迁移，未知原因码按不可自动解释处理。

#### 有效草稿列表（2026-09-21）

`GET /api/drafts?offset=0`：医生认证，实时成员资格及 `draft:read` 校验；仅本人本工作区、未删除且未到期的任务。返回 `{items:[{draft_id,revision,expires_at,visit_type,template_ref,preview}],next_offset}`；`template_ref` 为创建时的文书模板（如 `emergency_note.western_medicine@1.0.0`），本进程未加载该模板时为 null；`preview` 为当前版本首条主诉文本前 20 个字符（超出加“…”），无主诉或尚无正文时为 null，仅用于医生辨认病人，每页最多50条；offset 为0至100000的非负十进制整数。按 expires_at/id 倒序，非固定快照分页；打开任务仍调用原 GET 并重新鉴权。除 preview 外不返回临床正文，不表示处理完成、审核通过或 HIS 已保存。

#### 首次录音授权预留（2026-09-21）

`POST /api/drafts/{id}/recording-grants` 接收且只接收 `{request_id,base_revision:1}`；医生身份来自认证，服务端校验成员资格、写权限、草稿期限/版本、未在设备输入且无确认、无其他来源处理或录音预留。返回服务端生成的 grant_id/recording_id/source_id、draft_id/base_revision、state、expires_at（不超过120秒）及 recording_expires_at（从授权创建起不超过30分钟且不超过任务期限）。这不是可独立使用的 bearer token，也不表示麦克风已启动或音频已上传。

同 request_id 重试不生成新身份、不延长期限；过期/取消返回410。不同请求并发只允许一个有效预留。`POST /api/drafts/{id}/cancel-recording-grant` 仅接收 `{grant_id}`，授权所有者可幂等取消；已完成预留不能用此接口撤销来源。取消不删除已有临床事实。

预留元数据复用 scoped idempotency_records，无新数据库迁移。可信适配器的 complete_capture_grant 在同一事务中登记完整音频元数据并将预留标为 completed；重复完成必须匹配同一音频摘要/字节数/末块序号。不存在客户端提交完成元数据的公开接口。未来适配器须独立验证字节、编码、时长、权限及存储生命周期后调用；本次不提供 ASR 或音频存储。有效预留计入 processing_pending，取消/到期即解除该预留阻断；完成后由现有 recording/final/job 状态决定后续阻断。

目前只支持全新 revision 1 且从未登记 recording 的草稿，不支持 append/replace_selection；失败后的既有来源继续沿用原恢复流程。recording_upload 仍为 false，客户端不得把授权端点存在当作已具备录音上传能力。

#### 受控 WAV 整文件上传（2026-09-22）

显式启用 Core 的 `--upload-wav` 后可调用 `PUT /api/drafts/{id}/recording-grants/{grant_id}/audio`。请求必须携带医生 Bearer 凭证、`Content-Type: audio/wav`、`X-Audio-Sha256`（完整文件小写SHA-256），body为原始WAV字节，不是JSON或multipart。仍需先调用 recording-grants；grant_id不是独立访问凭证。此路径为整文件兜底，逻辑last_chunk_seq固定0，不接受客户端声明可信音频元数据。

上传前校验所有权/成员资格/授权状态，上传后再次校验凭证与数据库状态；请求最多16MiB、读取超时60秒，每进程最多2个接收任务。服务端调用AudioBuffer验证实际摘要，再调用inspect_wav验证受限PCM编码/帧数/60秒时长。初次完成时，在一个数据库事务内写capture_audio、recordings和授权完成状态；相同文件重放不重复写入，不同文件拒绝。失败不会留下半份成功记录。网络接收期间不持有数据库事务。

成功返回 `{recording_id,source_id,status:"audio_stored",transcription:"not_started"}`，不创建抽取job、不调用ASR、不代表来源转写持久化。bootstrap新增 `wav_upload` 表示该联调接口是否启用；`recording_upload` 仍false，表示医生端完整录音链路未具备。

#### 医生 JWT 认证（2026-09-25）

Core 可同时接受两类凭证：运维签发的不透明令牌（`--auth-file`，试点医生与网关服务身份），以及 OIDC 签发的医生 JWT（`--jwt-issuer/--jwt-audience/--jwt-jwks-uri` 或 `SCRIBE_JWT_*`，如 Zitadel）。按令牌形态分派，不互相兜底。JWT 由引擎自行校验：RS256/ES256 签名（JWKS 按 kid 缓存，未知 kid 每分钟至多刷新一次，拉取失败即拒绝）、iss、aud、exp/iat/nbf（30 秒容差）及签发时长不超过 1 小时。身份只取令牌内 `unicare:workspace_id`、`unicare:doctor_id`（UUID）；权限由 `scope` 映射 `scribe:read→draft:read`、`scribe:write→draft:write`，无可用权限返回 403。网关或客户端送来的 `X-Tenant-ID`、`X-Subject-ID` 等身份头一律忽略。JWT 只产生医生主体，不能充当网关/服务身份。经 unicare-gateway 的公网入口为 `/assistant/scribe`。

#### Core 内置转写（2026-09-25）

Core 以 `--upload-wav --asr` 启动时，在进程内串行运行 TranscriptionWorker：取最早一条已存音频且尚无 final 的录音（草稿未删除、未到期），经 OpenAI 兼容 chat 接口以内联 base64 WAV 调用 ASR（`SCRIBE_ASR_BASE_URL`/`SCRIBE_ASR_MODEL`/`SCRIBE_ASR_API_KEY`，如 DashScope `qwen3-asr-flash`，`enable_itn=false`），不落盘、不生成公开 URL。转写原样按句末标点切分为 segments（拼接回原文，最多256段），transcript_revision=1，request_id 由 recording_id 派生；以受信网关身份 `core-asr` 在进程内调用 accept_final，与 `/internal/final` 同一校验和事务。成功后音频按原规则删除、抽取 job 入队。可重试错误最多3次，其余错误不自动重试（不产生额外计费调用），音频到期后按原规则清理。每个数据库只运行一个 ASR worker。此时上传返回 `transcription:"queued"`，bootstrap 新增 `asr_status`；`recording_upload` 仍为 false（分段/续录未实现）。

音频仅保留至授权创建起30分钟和任务期限的较早者，重传不续期。取消recording、删除草稿、接受可信final时删除对应音频；到期记录由启用上传的Core每15秒清理一批100条，停止服务期间由外部调度的purge_expired.py清理。逻辑过期不等于数据库备份/WAL/物理介质立即擦除；部署须另行配置留存及备份策略。当前没有ASR消费接口或公开音频下载接口。

## v1 附加：文书类型与内涵质控（2026-09-25，候选）

- `GET /api/bootstrap.templates` 可含多个模板引用；当前候选：`outpatient_note.western_medicine@1.0.0`、`emergency_note.western_medicine@1.0.0`。急诊模板与门诊共用冻结的 F1 事实字段集，差异仅为标签与必填（体温、血压必填；处置标签“处置及去向”）。需要新 field_key 的文书（病程记录等）须先改本契约，不能只加模板。
- `bootstrap.connotation_qc: bool`：是否接入 meddocqc。
- `POST /api/drafts/{id}/connotation-qc {base_revision}`：医生认证 + 草稿读权限；对当前快照事实文本映射到 meddocqc 九段字段后执行 T0/T1。返回 `{trace_id,revision,findings:[{constraint_id,tier,severity,defect,message,field,quote,fact_id,suggestion}],constraints_evaluated,constraints_skipped,clinical_status,limitations,advisory_only:true}`。版本不符 409 `stale_revision`；无正文 409 `draft_empty`；质控不可用 503 `qc_unavailable`（绝不返回“通过”）；未配置 404 `qc_not_configured`。结果仅为建议，不修改事实、不阻断审核或确认。scribe 不持久化结果与原文。
- `POST /api/drafts/{id}/connotation-qc/disposition {request_id,trace_id,constraint_id,tier,decision,reason_code}`：`decision` ∈ accepted/overridden，`reason_code` ∈ confirmed/false_positive/not_applicable/insufficient_evidence（不收自由文本）。仅限发起该次检查的医生、同一草稿、该次结果中存在的规则；`request_id` 作为 meddocqc 幂等键。进程重启或 2 小时后返回 410 `qc_run_expired`，需重新检查。
- `POST /api/drafts/{id}/connotation-qc/field {base_revision,field_key,text,fact_id?}`：医生编辑某条事实（或补充新事实）时的即时 T0 检查。服务端在内存中用输入文本替换（或追加）该事实，重建九段字段后调 meddocqc `/v1/qc/incremental`，只返回该字段的提示 `{field,hints:[{constraint_id,severity,message,quote,suggestion,options,target_field}],advisory_only:true}`。不保存、不修改草稿；文本上限 2000 字符。
- `suggestion`/`options`：只转发 meddocqc 的确定性建议（`backfill_slot` 的选项为病历中已有的时间片段；`move_to_field` 只给目标字段）。前端“带入”只改编辑器内本地文本，仍需医生保存并核对语义属性。
- 补录（追加录音，2026-09-25 候选）：`POST /api/drafts/{id}/recording-grants {request_id,base_revision}` 的 `base_revision` 可为当前版本（>1）。上传、转写与首录相同。转写期间医生可继续编辑；终稿只要求草稿版本不低于授权时版本。Worker 仅对新录音抽取候选，并**追加**到发布时的最新快照：已有事实（文本、语义、审核状态、证据）与医生排除记录均不变；新事实为待审核；单值字段（如主诉）已有内容时，新录音中的对应文字保持“未整理原文”，不合并、不覆盖；重复字段（诊断、用药、检查、处置）新增条目。抽取失败时仍发布该原文（全部未整理），不丢口述。同一时间只允许一段录音在途。

## 个人习惯记忆（可选，`--doctor-memory` / `SCRIBE_DOCTOR_MEMORY=1`）

只服务医生本人，独立 schema `<schema>_memory`，不属于版本化 Core schema，不改变任何草稿。

- 学什么：医生**已核实**的诊断名/药名/检查/操作文本（术语）；医生对**ASR 转写**事实在名称类、剂量途径频次、过敏、辅助检查、查体、既往史字段中的**替换**片段（纠错对）。主诉、现病史、医嘱等叙述字段永不学习。纠错对在 ≥2 份不同草稿出现后才生效。180 天未再出现自动清除。
- 怎么用：ASR 转写时把术语与生效纠错的正确写法作为 system 上下文（≤600 字、≤80 词）传给 qwen3-asr，只偏置识别写法；`bootstrap.doctor_memory` 为 true 时前端可在编辑时给出“替换 A 为 B”的一键建议（仅本地改文本，仍需医生保存）。
- 医生控制：`GET /api/me/memory` → `{enabled,terms[{term,drafts}],corrections[{from,to,drafts,active}]}`；`PUT /api/me/memory {enabled:bool}`（关闭即停止学习与使用）；`POST /api/me/memory/forget` `{kind:'term',term}` / `{kind:'correction',term,from}` / `{all:true}`。
- 学习在临床写入提交之后尽力执行，失败不影响该次修改；记忆读取失败时 ASR 照常无上下文转写。

## 接续录音（单段 60 秒之后继续说）

- `POST /api/drafts/{id}/recording-grants` 可带 `continuation: <上一段 recording_id>`（与 `request_id`、`base_revision` 同级；此时 `base_revision` 不做 CAS）。不等上一段转写、不等首稿发布即可授权；同一时刻只允许一个未完成授权；一次口述最多 10 段（`too_many_segments`）；上一段不存在或已过期 `continuation_unavailable`。
- 返回的授权 `base_revision` 为 `max(2, 当前版本)`，即按补录追加：首稿未发布时，该段的整理任务排队等待首稿；首稿整理失败时，该段随之释放，手工“从原文整理”会包含全部段落原文（按口述顺序）。
- 上传、完成、转写与普通录音相同。

## 先出原文

`GET /api/drafts/{id}/jobs` 的每项在 `pending`/`running` 时额外带 `transcript`（该段逐字转写）与 `kind`（`initial`/`append`），按口述顺序排列；完成后不再返回（内容已在快照中）。

## 语音改稿

`POST /api/drafts/{id}/field-dictation`，`Content-Type: audio/wav`（16 位单声道，≤20 秒），需 `draft:write` 且草稿已有内容。返回 `{text}`：按医生习惯上下文转写的文字，仅供编辑框使用。服务端不保存音频或文字、不新增来源；医生保存修改后按普通编辑记录为 `doctor_edited`。错误：`audio_duration_exceeded`、`empty_transcript`、`asr_unavailable`(503)、`transcription_failed`、`asr_not_configured`(404)。

## 常用语（随 `--doctor-memory` 启用）

医生自己保存、一键插入编辑框的短语；不从病历学习，关闭习惯学习或清空习惯记录都不影响，医生删除前一直保留。
`GET /api/me/phrases` → `{phrases:[{id,field_key|null,text,uses}]}`（常用在前）；`POST /api/me/phrases {text, field_key?}`（≤200 字，同文同字段去重，每人最多 100 条，超出 `too_many_phrases`；`field_key` 限自由文本字段）；`DELETE /api/me/phrases/{id}`；`POST /api/me/phrases/{id}/used`（只用于排序，不记录用在哪份草稿）。插入只改编辑框文字，仍需医生保存。

## 过渡输出（复制到病历系统，`--clipboard-output` / `SCRIBE_CLIPBOARD_OUTPUT=1`）

BLE Hub 上线前，医生把**已确认**的病历复制后自行粘贴进 HIS。`bootstrap.clipboard_output` 为 `{device_id}`（有写权限时自动建立该医生专属的虚拟输出设备，`host_profile=plain_lines`、`profile_version=clipboard-1`）或 `null`。流程与 Hub 相同：`prepare`（`device_id` 为该设备，`field_keys` 取草稿中有内容的字段）→ `confirm`（机械质控、正文哈希、输出哈希绑定、审计）→ 客户端复制 `final_utf8`。`plain_lines` 保留每个字段一行（Hub 的 `single_field_semicolon` 以“；”连接）。确认后任何修改都会产生新版本，旧的确认随之失效，需重新确认再复制。

## 用药安全核对（`--medication-check-url` / `SCRIBE_MEDCHECK_URL` + `SCRIBE_MEDCHECK_KEY[_FILE]`）

`POST /api/drafts/{id}/medication-check {base_revision}` → `{revision, checked, ruleset_version, reviewed, findings[]}`；`findings[]`：`code`（`allergy_conflict` / `allergy_cross_caution` / `duplicate_drug` / `duplicate_class`）、`severity`（`block` / `warn`）、`message`、`drug`、`related`、`class_label`、`fact_id` / `item_id`（药名事实与用药条目，便于“去修改”）、`allergy_fact_id`。`bootstrap.medication_check`。

scribe 服务端调用 unicare-studio `POST /api/v1/medication-check`（`X-Service-Key`），只发送过敏史文本（含肯否）与药名，不含身份与其他叙述；确定性规则，不经大模型。只作提示，不修改草稿、不阻断核实与确认；结果不保存。`reviewed=false` 表示规则仍为种子规则、尚未经药学审核，界面须如实提示。错误：`medcheck_unavailable`(503)、`medcheck_not_configured`(404)、`stale_revision`、`draft_empty`。

## 整文件 ASR 恢复增量（2026-09-29）

handoff.schema.json 新增 `ASRTaskStatus`，生成 DTO 同步。鉴权 `GET /api/drafts/{id}/asr-tasks` 返回此 DTO 数组：recording_id、state、attempts（可能已派发次数）、固定 error_code 或 null、can_retry/can_cancel；不含租约、临床上下文或结果正文。沿用草稿所有权、membership/scopes 与 TTL 检查。

Core/worker 要求 PostgreSQL schema v5。WAV 入库同事务建立本地 ASR task，结果暂存与实际 final 交接分阶段持久化；final、抽取 job、ASR completed 和音频清理在同一交接事务。未持久结果的未知外部调用不自动重做。已消费上传重放返回原 recording/source，HTTP 使用 source_accepted / completed，不把它当新识别。受信 gateway 无本地 ASR task 的既有 final 入口保留；有本地任务的录音必须通过其租约交接，不能绕过任务直接提交 final。

`POST /api/drafts/{id}/resolve-asr` 使用 `ResolveASR`：request_id、base_revision（初始无快照也可用）、recording_id、expected_state、expected_attempts、action（retry/cancel）、acknowledged=true，以及已确认草稿的 expected_confirmation_id。响应为 recording_id/action/status=accepted，仅证明该操作已接收。相同请求重放原回执，不再次改变状态；不同请求须重新匹配任务状态和次数。重试仅允许 unknown、有已知剩余预算及有效原音频，不更换配置、上下文或延长期限。放弃清理音频及暂存结果，拒绝迟到回写。读取草稿在存在任务时附带 asr_tasks 数组。当前仍未提供供应商结果查询。v4→v5 迁移将旧未确定音频保守标 unknown。详见 [ASR 设计与实现](../../docs/ASR-RECOVERY-DESIGN.md)及[运行说明](../../docs/CORE-RUNNING.md)。


撤回增量：`ResolveASR.without_memory` 为可选布尔值。failed/asr_context_revoked 只有明确传 true 才可重试；unknown 也可显式选择 true。无记忆重试不更改预算、录音身份和期限。现行 Core 要求 schema v6，启用记忆要求独立 memory v2。旧消费者须停机迁移，详见运行说明。


## 明确来源修订（2026-09-30）

`POST /api/drafts/{id}/revise-source` 使用 `ReviseSource`，包含 request_id、base_revision、可选 expected_confirmation_id、来源 evidence 或 evidences、fact_id、文本 value 和三项语义属性。单区间使用 evidence，多区间使用 evidences（1至16个唯一 EvidenceRef），二者互斥且必选。仅允许当前完整 unassigned 区间修订一个已有非药物文本事实；不接受 actor_id、item_id 或 field_key。保留目标身份与原证据，以 `revise_source` ReviewEvent 记录操作者、纠正来源和新值指纹；对应 coverage 为 `doctor_revised`，必须引用一个 fact_id 及 doctor_event_id。删除目标后来源重新未归属；后续编辑保留历史关系，审核资格仍绑定当前指纹。

事务同时更新快照、QC、旧确认撤销、审计和幂等回执。支持多个精确区间关联到一个完整的新值，仍不支持药物或多目标；整次修订撤销见下节。无需 SQL 迁移，但新增枚举要求服务端、生成 DTO、快照校验器和客户端配套升级；旧校验器不保证兼容。详见[纠正设计与实现边界](../../docs/DICTATION-CORRECTION-DESIGN.md)。


## 原文修订撤销（2026-09-30）

`POST /api/drafts/{id}/undo-source-revision` 使用 `UndoSourceRevision`：request_id、base_revision、revise_request_id、可选 expected_confirmation_id。历史值由当前所有者草稿的已保存版本解析；请求不接受事实或历史快照。只恢复一个仍与原修订指纹相同的目标，原证据与纠正来源也必须未变化；保留其他事实的后续修改。新增 ReviewEvent kind=`undo_source_revision`，必须有 target_event_id 和恰好一个 fact_review，禁止 evidence/evidences/reason；其他事件不能携带 target_event_id。目标必须引用同草稿、同模板、更早的 revise_source 事件及同一 fact_id，不能重复撤销。

原事件保留，恢复值由新撤销事件记录医生审核指纹。纠正 coverage 重新 unassigned；新 QC 阻断确认直至明确处置。版本、审计、QC、旧确认撤销和幂等回执同事务；相同请求重放原结果，不回退后续修改或恢复旧授权。后续编辑、删除或再次修订目标返回 source_revision_dependency_changed；不可用和已撤销分别返回 source_revision_undo_unavailable/source_revision_already_undone（409）。权限、TTL、活动输入与当前确认前置条件继续生效。

草稿读取可附 source_revision_undos（最多32个近期候选），每项含 revise_request_id、revised_revision、fact_id、before_fact，供医生核对恢复内容；提交时仍重新验证。内容从 draft_revisions 读取，幂等记录只保存版本引用。无 SQL 迁移，服务端、生成 DTO、快照校验器和客户端需配套升级。当前不支持自动逐层撤销同一事实的修订链；独立医生客户端未同步。


## 多区间来源修订补充（2026-09-30）

ReviseSource 和 ReviewEvent(kind=revise_source) 的 evidence/evidences 两种形式必须且只能选择一种；数组不得重复、最多16段，每段须匹配当前完整未归属覆盖区间。其他事件禁止 evidences。服务端逐段记录 doctor_revised 关系，保留目标原证据与片段之间的其他事实；医生填写完整新值与一套语义标签，不自动拼接或推断关系。一次请求只写一个版本与一个审核事件，任一区间失效全部拒绝；revise-source/assign-source 的 source_span_changed 映射为409，非法契约仍为422。

UndoSourceRevision 仍引用原 revise_request_id，整次撤销全部来源关联并恢复一个事实；不能只撤销其中一段。任一来源或目标依赖变化全部拒绝。新增 evidences 属性需要消费者及生成 DTO 配套升级；无需 SQL 迁移，旧单区间请求继续有效，但旧校验器不保证读取新事件。

## 外部建议结果绑定增量（2026-09-30）

四个检查/处置接口的成功响应统一包含 output.schema.json 的 AdvisoryResultBinding：draft_id、revision、body_hash、template_hash、expires_at、freshness（current/stale）、current_revision、advisory_only:true；字段检查另含 working_copy_hash。元数据由服务端冻结输入并在供应商返回后重新授权读取生成，供应商不能覆盖。revision 改变即 stale，即使正文相同。处置绑定原报告，不改本地确认资格。Schema 仅校验公共元数据，不校验整个供应商报告。输入格式不变，无 SQL 迁移；客户端/DTO 应协调升级并再次比较最新草稿及未保存输入。时序、摘要算法、错误和未完成生命周期见 [返回边界](../../docs/EXTERNAL-QC-RETURN-BOUNDARY.md)。

内涵质控引用增量：整篇 finding 增加 anchor_status（verified/unavailable），无有效原文引用时 field/quote/fact_id 为空；仅完全落在唯一事实正文内的引用获得 fact_id。字段 hints 仅返回已验证引用并增加 anchor_status:verified，响应增加 evidence_unavailable_count；零提示不等于通过。坐标为 Unicode 码点，区间与 quote 须精确一致，详见返回边界文档。

2026-10-01 内涵质控增量：归一化和 trace 登记前校验消费结构；异常返回 qc_unavailable（503）。增量 findings 缺失不再视为零提示。整篇响应增加 coverage_counts_reported，区分显式提供的检查计数与兼容默认0；该标记不证明覆盖完整。详见返回边界文档的消费结构校验记录。

2026-10-01 用药检查增量：输入药名/过敏文本单项最多200字符，各最多64项，超限在外部调用前返回 medcheck_input_too_long（422）；不再静默截断。报告最多64项，异常 envelope 返回 medcheck_unavailable。响应新增 discarded_findings_count、normalization_complete，明确异常/未知提示被丢弃；该标记不表示用药安全或规则覆盖。提示药名必须来自发送输入，同名多事实时不返回单一事实定位。详情见返回边界文档。
