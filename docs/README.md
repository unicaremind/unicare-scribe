# 设计与交付文档导航

核对起点：2026-09-29；交接更新：2026-10-01。本页区分批准的目标、当前代码入口和历史实现记录；不改变 F1.1 范围，也不证明任何环境已上线。

最新进度、剩余事项及接手验证入口见 [2026-10-01 交接](HANDOFF-2026-10-01.md)。

## 阅读顺序

1. [BASELINE](BASELINE.md)：批准的范围、核心不变量及变更流程。
2. [MINIPROGRAM-V1-SPEC](MINIPROGRAM-V1-SPEC.md)：F1.1 交互、录音、审核及手动专业 QC 目标契约。
3. [V1-IMPLEMENTATION](V1-IMPLEMENTATION.md)、[CODE-DESIGN](CODE-DESIGN.md)、[可执行契约](../contracts/v1/README.md)：协议、职责及已生成的 Schema。历史章节与基线不一致时不得自行启用延期功能；新增实现也不能自动视为范围批准。
4. [设计与实现对账](DESIGN-REVIEW-2026-09-29.md)：本次静态核对发现的差异、完善项及验收条件。
5. [减负验证计划](MINIPROGRAM-V1-TIME-VALIDATION.md)：实验方法及分批实现记录。追加记录只证明对应批次，不是最新完整能力清单。
6. [PostgreSQL Core 运行手册](CORE-RUNNING.md)：当前启动、身份、迁移、清理与回滚机制；与旧工作台 RUNNING 分开使用。
7. [记忆撤回与 ASR 派发边界](MEMORY-REVOCATION-DESIGN.md)：D07 的后续设计建议，定义撤回版本、派发授权、已冻结上下文及迁移验收；派发门控已实现，部分清理和跨端接入待办。
8. [ASR 持久任务与恢复设计](ASR-RECOVERY-DESIGN.md)：D04/D05 的目标协议及整文件实现记录，包含状态机、事务边界、流/文件协调与故障验收。

9. [外部质控返回边界](EXTERNAL-QC-RETURN-BOUNDARY.md)：D06 的返回授权、快照时效及未保存输入绑定；持久任务生命周期仍待完成。

10. [外部质控持久任务与恢复设计](EXTERNAL-QC-LIFECYCLE-DESIGN.md)：D06 后续实现建议，明确槽占用、幂等、取消、unknown 与故障验收；未接入运行时。

11. [外部质控供应商接入验收](EXTERNAL-QC-PROVIDER-ACCEPTANCE.md)：现有适配器证据、能力登记与合成验收；未核实真实供应商。

12. [基础出稿试点验收记录](CORE-PILOT-ACCEPTANCE.md)：D09–D11 的冻结环境、证据链、故障及计时记录模板；真实试点未执行。

13. [跨仓兼容核对](CROSS-REPO-COMPATIBILITY-2026-10-01.md)：本机医生端/网关只读证据及X01–X05修复项，未验证实际部署。

ARCHITECTURE 供理解设计理由；history 和旧仿真草稿不作为当前接口或正确答案。不同文件的冲突以对账项处理，不按文件修改时间推断批准顺序。

## 当前代码入口矩阵

下表以提交 `0ad9edc` 为核对起点，并纳入本轮未提交的 ASR/上下文撤回 v6 增量；“有代码”不等于真机、实际供应商或部署验收通过。

| 入口 | 存储与身份 | 已有代码路径 | 边界 |
|---|---|---|---|
| `make serve` / `make serve-qwen` / 安装命令 `unicare-scribe` | SQLite、账号文件 | `unicare_scribe.server`、旧网页工作台、转写/抽取/确认导出 | 独立的旧工作台实现；见 RUNNING，不能作为 F1 Core 的运行手册 |
| `python scripts/run_core.py` | PostgreSQL schema v6；试点 Bearer 或配置的 JWT | FastAPI `/api`、事实审核修订、原文处置、用药组操作、prepare/confirm | 现有路由不是完整规划 `/v1`；本次未启动服务或验证登录 |
| Core 加 `--upload-wav --asr --worker` | 同一 PostgreSQL；配置的 ASR/抽取 provider | WAV 存储、Core 内整段 ASR、final 交接、初次与补录抽取 | 当前整段 ASR 在 Core 内执行；不等于独立 ASR gateway 或流式闭环 |
| Core 加 `--clipboard-output` | 服务端登记的剪贴板输出 profile | 实际输出准备、确认；可配医院版式 | 过渡复制输出，不是 HID；跨端和 HIS 保存验收另列 |
| Core 配置 `--qc-url` / `--medication-check-url` | 部署注入的外部服务凭据 | 按请求调用内涵质控/用药核对适配器，返回前复查权限并标记 current/stale | 不能据此声称已完成规格中的持久 ExternalQCRun 生命周期；用药核对的范围待对账 |
| Core 加 `--doctor-memory` | 独立 `<schema>_memory` | 术语/纠错学习、ASR 上下文、医生常用语 | 跨任务留存与 F1.1 基线需对账，不因代码开关存在就视为已准入 |
| 流式 ASR adapter / smoke 脚本 | 供应商 WebSocket 适配 | 协议适配与测试入口 | [提案](STREAMING-ASR-PROPOSAL.md)仍需真实录音、失败恢复及服务接线验证 |

源码入口：[Core 启动](../scripts/run_core.py)、[HTTP](../services/core/unicare_scribe/adapters/http/app.py)、[旧工作台](../services/core/unicare_scribe/server.py)、[包入口](../pyproject.toml)。配置项完整语义以对应入口为准；不要混用两套工作台的环境变量、身份、数据文件或请求体。

医生端已迁至 `doctor-assistant-app`，经 `unicare-gateway` 访问本引擎，见[仓库说明](../README.md)。本轮已核对医生端及网关代码，并落实医生端修复；真实部署及端到端验收仍未完成。见[跨仓记录](CROSS-REPO-COMPATIBILITY-2026-10-01.md)与[交接](HANDOFF-2026-10-01.md)。旧小程序批次记录不能单独代表迁移后客户端状态。

## 文档用途

| 文档 | 用途与限制 |
|---|---|
| ARCHITECTURE / BASELINE / V1-IMPLEMENTATION / MINIPROGRAM-V1-SPEC | 架构理由、批准范围和目标契约；存在历史段落，差异见本次对账 |
| CORE-IMPLEMENTATION / POSTGRES-IMPLEMENTATION / WORKER-IMPLEMENTATION | 各阶段实现证据；旧“尚未实现”不能直接代表当前状态 |
| IMPLEMENTATION-PLAN / DOCUMENT-RECONCILIATION | 原冻结批次清单；结合最新对账使用 |
| MINIPROGRAM-V1-USABILITY-REVIEW / MINIPROGRAM-V1-TIME-VALIDATION | 问题来源、后续修复记录及计时方案；不是未修复问题的平面列表 |
| RUNNING | SQLite 旧工作台操作说明，不能覆盖 F1.1 基线 |
| CORE-RUNNING | PostgreSQL Core 当前运行/维护入口与验收边界，不代表已部署 |
| OUTPUT-FORMATS | Core 过渡复制输出的版式配置，不证明手机到 HIS 的跨端交付 |
| STREAMING-ASR-PROPOSAL / PROGRESS-NOTE-PROPOSAL | 提案，不自动扩大录音时长或门诊范围 |
| INTEGRATION-CONTRACTS / OPENSCRIBE-REUSE-REVIEW | 外部接口和复用观察，不能推断外部部署、权限或数据覆盖已就绪 |
| OUTPATIENT-NOTE-EXAMPLES-v1 / history | 历史材料；不得直接用作当前 golden |

## 状态记录约定

当前状态表记录需求 ID、适用入口、源码提交、契约版本、实现状态、测试证据及未验证边界。历史批次保留日期，但不再把多处累计测试数量当作发布清单。范围变更遵循 BASELINE；纯实现状态更新不需要重复批准。

语义正确性与人工审核的能力边界及固定反例见 [来源与语义审核边界](SEMANTIC-REVIEW-BOUNDARY.md)。

多片段口述及纠正来源的现状、缺口和后续协议建议见 [多片段口述与明确纠正](DICTATION-CORRECTION-DESIGN.md)。
