# 首版实现与验收清单

> **2026-09-20 · F1.1 补充**：新增小程序 MP01–MP05、手动专业 QC 及三条完整验收轨迹见 [首版规格 §8–9](MINIPROGRAM-V1-SPEC.md#8-三条完整验收轨迹)。新增项均为 planned；本轮仅文档整理，无新增运行证据。以局部实现记录区分已实现与真机/生产验收，不以旧测试数量推断完整状态。

2026-09-12。按 [F1 冻结基线](BASELINE.md) 执行。已交付四份 JSON Schema、三条消息轨迹样例及离线校验；运行时闭环待实现。以下为完整需求的状态，已有局部实现不代表端到端完成。

| ID | 需求 / 代码位置（目标） | 必测反例 | 当前状态 |
|---|---|---|---|
| S01 | domain/draft + identity：个人 workspace，无患者绑定 | assistant 无 ID 正常创建；跨用户不可读；hospital 缺绑定拒绝 | planned |
| S02 | facts + source：稳定对象与复合证据 | 两录音 s01 不串；删药后旧 patch 不误改；证据跨任务拒绝 | planned |
| S03 | processing：ASR final 与候选抽取 | 缺帧、partial、迟到、伪造 source、否定/单位变更 | planned |
| S04 | rendering + coverage：唯一正文 | 模板无正常默认句；末句遗漏可见；旧模板切换不丢字段 | planned |
| S05 | qc：显式执行状态、适用规则 | 空注册表/规则异常/空 findings 不能假通过；摘要不套诊断必填 | planned |
| S06 | review + persistence：原子确认 | confirm 与 edit 并发；伪造 hash；改输出范围/设备配置后旧确认失效 | planned |
| S07 | injection + BLE：独占与短许可 | 两手机抢设备、断网、boot 变化、进度未知、旧 START | planned |
| S08 | 延期：knowledge/vault 最小检索 | 跨租户、缺版本/来源、partial、MCP 下游错误与权限传播 | planned |
| S09 | 延期：agents/openclaw 真实准入 | 无 admission、错 audience、hash 篡改、错 session、unknown 取消 | planned |
| S10 | lifecycle：删除与恢复 | 删除后幂等重放不返正文、备份恢复不复活、凭证不进日志 | planned |
| S11 | 首版一个科室包；多科室/SpeechProfile 扩展延期 | 每科室×语言的药名/否定/剂量、热词偏置、不同说话人盲测 | planned |
| S12 | 真机交付 | 目标 HIS 中文混合字符、输出速度/停止延迟/权限中断 | planned |

## 分阶段交付

1. **契约与纯核心**：先创建事实/请求/两进程 final 交接/输出确认 schema 和三条完整样例，再实现 S01/S02/S04/S05、生成 DTO；复核已有默认句删除与唯一正文修复。Hub 样机验证同时启动。单元反例通过后才能接 UI。
2. **应用与持久化**：实现 S03/S06/S10，两进程按持久化回执交接，模型/设备用显式 fake；使用 PostgreSQL 并发测试验证 CAS/锁/取消恢复。离线测试不调用真实模型。
3. **云出稿闭环**：真实录音、一个 ASR、一种抽取模型、一个科室包、小程序审核；测漏项与修改时间。异常明确返回原文。
4. **输入闭环**：S07/S12，先 simulator 故障注入，再真实一体式 BLE/HID 与医院批准的目标环境；硬件准入不通过不得宣称已完成。
5. **可选复用与扩展**：S08/S09 的真实准入和数据覆盖就绪后启用；未就绪可交付基础链路。S11 按试点逐组扩展。

## 必须先拿到的外部输入

- Hub 型号、协议、中文机制、停止/租约/独占能力；不能凭商品名称推断。
- OS 允许 scribe 使用的 Agent 注册、tenant 映射、Policy/Harness 准入签发方式、mTLS 材料；正文数据留存/出网策略。
- Vault 可用鉴权入口、知识包版本/科室范围与真实术语覆盖；若使用 MCP，确认下游权限传播。
- 首个模板及试点医生授权录音；云与院内 provider 按同一评测验收。

这些是联调依赖，不阻止纯核心及模拟接口测试。缺少真实依赖时保持 planned/implemented 状态，不制造凭证或用假数据冒充在线验收。

## 文档与代码真源

[V1 规范](V1-IMPLEMENTATION.md) 是产品规则；[代码设计](CODE-DESIGN.md) 是模块/事务决策；[集成契约](INTEGRATION-CONTRACTS.md) 是外部接口映射；[contracts/v1](../contracts/v1/README.md) 已提供事实/请求/交接/输出 Schema 及三条样例，入口及未覆盖消息见契约说明。其他 API 和领域 DTO 尚需在对应阶段补齐，不能宣称已有完整 OpenAPI。

本阶段新增契约制品与开发校验，不修改运行时模型、不调用生产系统、不发送真实临床内容、不提交 git。冻结时已有 68 条测试和三道闸通过，覆盖局部核心；现有 schema 与样例校验只验证结构及指定关联约束，不证明业务规则、鉴权、并发或设备行为。

## 冻结后的验收记录

每项记录 requirement_id → 代码入口 → 反例/集成用例 → 结果 → 验证日期/提交；planned、implemented、verified、live 分开。现有证据身份、关系校验、模式支持及默认句删除已有局部代码/测试，S02/S04 等完整需求仍待验收。

首批端到端样例：正常出稿；错误被医生修正并使旧确认失效；中断恢复且不重复输入。额外覆盖 final 回执丢失/异内容重放、来源整句遗漏、确认编辑并发、删除后迟到结果、字段选择后的 output_hash、HID UNKNOWN。

上线前填写质量阈值、并发预算、输出速度/停止与短许可上限、审计/备份期限及兼容矩阵，附真实结果；空白或只有模拟结果不得标 live。可选 OS/Vault 依赖不阻塞首版基础链路。

### 契约制品验收（2026-09-12）

| ID | 制品/入口 | 证据 | 状态 |
|---|---|---|---|
| C01 | contracts/v1/facts.schema.json | 候选伪造 source、跨任务/越界引用、十进制、稳定 item 身份反例 | verified（离线） |
| C02 | contracts/v1/requests.schema.json | 禁止客户端写权威字段、禁止索引寻址 | verified（离线） |
| C03 | contracts/v1/handoff.schema.json | partial/摘要篡改拒绝、回执/源身份匹配样例 | verified（离线） |
| C04 | contracts/v1/output.schema.json | 空规则/QC 未完成、输出哈希、旧确认、UNKNOWN 重放反例 | verified（离线） |
| C05 | contracts/v1/examples/*.json | 正常、修正、中断三条消息轨迹及事实/输出关联 | verified（离线） |

命令：`conda run -n unicare_env make all`；83 条测试与三道闸、契约检查通过。没有数据库/真实 ASR/模型/设备调用，样例规则为 fixture-only，不代表 S01–S12 已完成。下一步接入生成 DTO 与纯核心，再实现持久化交接及 PostgreSQL 并发验证。

### 纯核心增量（2026-09-12）

| ID | 实现入口 | 证据与边界 |
|---|---|---|
| C06 | scripts/generate_contracts.py、contracts/generated.py | 从四份 Schema 生成 TypedDict/离线运行时定义，--check 防漂移 |
| S02 部分 | domain/facts.py | 候选信任字段拒绝、复合证据、稳定对象分组；仅接受逐字文本，不含归一化/增量合并 |
| S04 部分 | rendering/__init__.py、domain/processing.py | 无临床默认句、药物分组、事实位置映射、输出哈希、遗漏可见；医院模板/overlay 渲染待接入 |
| S05 部分 | qc/f1.py | 固定必需规则、执行状态、异常 fail-closed、待人工复核；尚无医院必填/临床关系完整规则集 |
| S06 部分 | domain/editing.py | 纯函数版本递增、稳定身份、输入中拒绝、旧确认失效意图；鉴权与数据库 CAS/确认事务未实现 |

unicare_env 执行 make all：99 条测试、三道闸、Schema/生成代码检查通过。C01–C05 为历史契约验收批次；当前测试增加 16 条纯核心反例。不标记 live，不声称并发事务或真实设备已验证。

### 模板与审核增量（2026-09-12）

| ID | 实现入口 | 当前证据与边界 |
|---|---|---|
| S04 增量 | rendering/policy.py、rendering/__init__.py | 同一 base+overlay 的标签/顺序映射；模板 hash 绑定、默认句拒绝；不执行自由临床短语 |
| S05 增量 | qc/f1.py | 模板必填/来源/字数规则，缺项 code+field_keys；真正医院批准与完整关系规则待验收 |
| S06 增量 | domain/review.py、review_events.py、editing.py | 显式复核/原文排除、事实指纹与模板绑定、新 revision 与旧确认失效意图；身份/数据库事务未实现 |

unicare_env 下 make all：114 条测试通过，包括新增 15 条审核/模板反例；三道闸及契约/生成文件检查通过。示例医院 overlay 缺既往史仍阻断，复核不能解除来源或模板 BLOCK。旧 99/83/68 条数字保留为各批次记录。

### PostgreSQL 事务增量（2026-09-12）

| ID | 实现入口 | 证据/剩余边界 |
|---|---|---|
| S01 部分 | ports/identity.py、adapters/persistence/postgres.py | scopes + DB membership + owner/workspace；微信/医院实际登录未接入 |
| S03 部分 | PostgresRepository.accept_final | 原子 final/回执/job/幂等；真实流采集、worker 执行及模型未接入 |
| S06 增量 | application/drafts.py、adapters/persistence/workflow.py | 行锁/CAS、确认状态前提、实际输出/设备配置、确认撤销；真实输入租约未接入 |
| S10 部分 | PostgresRepository.delete_draft | 内容清除、墓碑、拒绝迟到写回/幂等重放；到期清理器与备份恢复仍待实现 |

[事务实现说明](POSTGRES-IMPLEMENTATION.md)：PostgreSQL 16.13 的隔离 schema 中 14 条集成测试通过；unicare_env 的 make all 仍为 114 条测试。集成目标单独要求 SCRIBE_TEST_DATABASE_URL，不可用 SQLite 或 skipped 替代。
