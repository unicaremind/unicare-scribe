# F1 PostgreSQL transaction increment

> 2026-09-29：当前 schema 已升为 v5，新增整文件 ASR 持久任务与尝试记录。迁移和运行以 [CORE-RUNNING](CORE-RUNNING.md) 为准；以下 v2–v4 段落保留为历史批次。

2026-09-12。状态：应用端口与 PostgreSQL 事务增量已实现并通过隔离数据库测试；微信/医院登录、HTTP 接口、后台执行器及设备输入仍待接入。

## Boundaries and entry points

- `ports.identity.ActorContext` 由可信认证适配器提供 workspace、doctor、scopes，业务 body 不含可信身份。每次读写事务还检查数据库 membership.active；跨医生、跨 workspace 的草稿与设备不可见。
- `GatewayContext` 限定获准 gateway service + workspace；final 还校验已注册 recording 的 draft/source/base_revision 与上传完成记录的音频摘要/字节数/末帧。上下文类本身不验证 JWT/mTLS，不能从请求 JSON 直接构造可信上下文。
- `application.DraftService` 依赖 TransactionalWorkflow 端口，不导入数据库。`adapters.persistence.PostgresWorkflow` 实现持久化协调；纯核心仍负责渲染、编辑、复核和规则。
- `PostgresRepository.create` 创建空任务与创建幂等记录；`publish_initial` 只供可信处理适配器发布纯核心结果，不是客户端提交任意 snapshot/QC 的接口。当前 worker 尚未把 final jobs 自动执行到该入口。
- `DraftService.change/prepare/confirm` 执行事务写操作。`read`、`register_recording`、`accept_final`、`delete_draft` 由 repository 提供对应授权/原子边界。录音注册目前对应首次录音上传完成，未实现流授权签发或补录会话管理。

## Transaction invariants

1. 锁顺序：membership → draft → device；只读草稿使用共享锁，写操作锁 draft 行。模板由服务端登记的 hash 选取，不能从用户 body 提供任意 policy。
2. 修改检查 base_revision 和确认状态，写不可变 revision/QCRun，同时撤销旧 confirmation、保存幂等结果指针和无正文 outbox 事件。任何步骤失败全部回滚。网络/模型调用不在此事务内。
3. 确认在同一事务校验当前 revision、body_hash、qc_run_id、完整必需规则及模板 hash，并重新执行纯规则。核对服务端 PreparedOutput、实际字节/hash、设备配置版本与长度。设备锁等待后重新读取数据库时间，拒绝过期任务/输出。
4. final 的 source 内容、持久回执、唯一抽取 job 和幂等记录同事务提交；回执丢失可重放。同 (recording_id, transcript_revision) 换 request_id 不重复建 job；同键异内容拒绝。已成功接收后的回执可在任务有效期内读取，不重新调用 ASR。
5. 所有幂等重放先查资源权限/删除/任务期限；缓存仅存结果指针或无正文回执。旧确认被撤销后不能通过重放重新有效；设备配置变更后也不能复用确认。
6. 删除清理正文版本、QC、prepared payload、confirmation、录音/final 和 jobs，保留 owner-scoped 删除墓碑与无正文元数据。活跃输入时拒绝直接删除，须先停止。到期资源立即不可读写，但已提供到期批量清理入口；真实输入停止协调、备份恢复墓碑应用仍未实现。

## Confirmation state fence

仅检查 base_revision 和行锁不足以保证确认/编辑竞态只有一个成功：确认不改变正文 revision，后获得锁的编辑仍可能看到相同 revision。

因此 EditFields/ReviewFacts/ExcludeSource/Confirm 增加可选 `expected_confirmation_id`。无确认时不提交；已有确认后，用户明确发起修改或重新确认，客户端提交最近读取的 confirmation_id。服务器必须与当前 pointer 相等：先确认的竞态会使此前无此字段的编辑返回 `confirmation_changed`；先编辑则旧确认请求返回 `stale_revision`。重新确认会撤销原确认，过期或撤销的确认不能通过旧幂等键复活。

这属于写前提校验，不把 confirmation_id 当身份凭证。客户端看到 409 后必须刷新草稿及确认状态，不能无提示补填新 ID 自动覆盖。

## Database and deployment

`schema.initialize(engine, schema)` 是显式初始建表入口，记录 schema_versions=2；应用启动不自动创建表。不接受非 PostgreSQL。调用方预先创建专用 schema；已有未知或不完整 schema 拒绝初始化，不自动破坏或覆盖现有表。

本批 adapter 使用 SQLAlchemy 2 + psycopg2，同步短事务，依赖列入 `postgres` extra；unicare_env 已具备这些依赖。以后接入 async HTTP 时必须用有界线程执行同步事务或明确迁移异步 adapter，不能把同步数据库调用直接放进事件循环。

持久内容 TTL 继承任务期限；生产部署仍需补访问凭证/密钥管理、加密/备份策略、清理调度和监控。示例 host_profile `single_field_semicolon` 是软件转换标识，不证明任何设备或 HIS 已通过现场准入。

## Verification

本次使用独立 PostgreSQL 16.13 临时实例，仅通过临时目录下的 Unix socket 连接，不监听 TCP；测试每次创建随机 `scribe_test_*` schema 并清理，从未访问业务数据库。

```bash
# DSN 由环境注入，不写入仓库；目标需具有创建/删除测试 schema 权限。
conda run -n unicare_env make integration
conda run -n unicare_env make all
```

`make integration` 要求 SCRIBE_TEST_DATABASE_URL；未配置直接失败，不以 skipped 宣称通过。测试包括真实并发确认/编辑、并发编辑 CAS、final 重放去重、修改/交接回滚、跨医生/租户、停用 membership、设备配置/hash 篡改、输出过期、待处理录音、确认替换和删除后重放。

14 条 PostgreSQL 集成测试，以及 114 条现有测试、三道闸和契约/生成代码检查通过。数据库并发已验证；不是登录、模型、worker 或设备端到端验收。

## 状态与生命周期修复

本节更新前文的阶段性实现边界：

- `processing_pending` 按整个 draft 检查未结束 jobs，不因正文 revision 变化而忽略旧任务。`pending`、`running`、失败或未知状态均阻断确认，仅 `completed` / `cancelled` 视为结束。未 final 的有效录音也阻断确认。
- `cancel_recording` 由已鉴权医生显式调用，检查 owner、workspace、当前 revision 和 confirmation pointer；取消未消费任务并关闭录音接收窗口。已收到 final 的重试仍只回放原回执，不重新排队。此入口不控制真实音频流/设备停止。
- `publish_initial(..., job_id=...)` 核对 job 所属 draft、录音、source、转写版本和完整 segments；任务完成与 snapshot/QC 发布同事务回滚。无 job_id 的可信纯结果发布仅允许没有待处理输入的草稿。后台 worker 调度仍待接入。
- `delete_draft` 保留 owner/workspace 校验，允许删除已过期正文。`purge_expired(batch_size=100)` 是受信维护入口，不依赖医生 membership 仍有效；按到期时间批量锁定，`SKIP LOCKED` 避免清理实例相互等待，清理过期内容并保留墓碑。即使过期记录遗留 active_input 标志也会清理，迟到回调仍被墓碑阻断。
- 初诊/复诊在 drafts.visit_type 保存，发布初始结果必须匹配。schema 版本升为 **2**，增加清理及任务查询索引。初始化明确拒绝版本 1；本次未提供历史数据库自动升级，因为版本 1 的未处理草稿没有保存可恢复的 visit_type，不能猜测回填。未改动任何业务数据库。
- 空提取结果保存带空正文的 snapshot、原始来源、coverage 和 rejected_candidates；空事实会被必需 QC 阻断。`DraftService.change(..., 'add', ...)` 支持医生补充事实，沿用 revision CAS、确认失效、权限和请求幂等。新增事实不会自动覆盖或排除旧原文。

部署时可用现有进程调度器/cron 定时执行单批清理，无需新增常驻服务：

```bash
# SCRIBE_DATABASE_URL 由部署环境注入，禁止写入仓库或日志。
conda run -n unicare_env python scripts/purge_expired.py --schema scribe --batch-size 100
```

一次最多处理指定批量，部署方应按到期速率配置运行间隔/批量并监控积压；本次没有在本机或服务器安装定时任务。24 小时到期立即禁止访问，物理删除延迟取决于清理调度。外部音频文件、数据库备份及恢复流程的清理不由该脚本覆盖。

本轮验证：`unicare_env` 下 `make all` 通过 **118 项普通测试**与契约/生成一致性检查；独立临时 PostgreSQL 下通过 **21 项集成测试**。新增覆盖旧版本录音/任务继续阻断、显式取消、来源绑定与任务完成回滚、过期删除授权、停用成员及遗留 active_input 的到期清理、就诊类型不匹配拒绝、空快照持久化和补录幂等。清理 CLI 参数入口已检查；真实定时调度、worker 和设备未在本轮验证。

## Worker 增量（schema 3）

最新实现已增加初次 final 的 worker 领取、有限重试、租约回收和原子发布；schema 为 **3**，提供显式 v2→v3 事务迁移。此前“worker 未执行到 publish_initial”的阶段说明由此更新。详见 [Worker 实现与运行](WORKER-IMPLEMENTATION.md)。v1 就诊类型回填仍未自动处理，HTTP/真实模型/设备仍未完成验证。

## 2026-09-22：Schema v4 音频上传存储

当前 Core/worker 要求schema v4，新库initialize直接创建v4。已有v3库需停写，配置SCRIBE_DATABASE_URL后执行 `python scripts/migrate_capture.py --schema <schema>`，再启动Core/worker。迁移只新增capture_audio（录音ID、BYTEA音频、到期时间及索引），不改已有病历；可重复执行。旧v2的run_worker.py --migrate-from-v2现在依次升级到v3、v4。启动不会隐式迁移。

Core默认不开放音频接收；`--upload-wav`仅开放受限WAV联调上传与到期清理，不启用ASR。临时音频与录音登记同事务存储；接收和格式校验在数据库写事务外。外部清理脚本现在同时清理到期音频，服务停机期间也应安排清理。数据库/WAL/备份留存不由本应用逻辑删除保证，不应将该联调实现直接视作生产数据留存验收完成。
