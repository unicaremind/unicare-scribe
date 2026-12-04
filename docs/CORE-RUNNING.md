# PostgreSQL Core：运行、维护与验收

2026-09-29，以 `0ad9edc` 为核对起点，并更新到本轮尚未提交的 ASR schema v6 实现。本手册对应 `scripts/run_core.py`，不是 [RUNNING](RUNNING.md) 中的 SQLite 工作台。以下命令在仓库根目录执行；环境变量、账号与路径由部署方配置。本文未执行建库、迁移、模型调用或生产部署，不证明任何配置已通过试点准入。

产品边界见 [BASELINE](BASELINE.md)，当前差异见[设计对账](DESIGN-REVIEW-2026-09-29.md)。本页描述实际运行机制，不批准记忆、临床知识检查或其他范围变更。

## 1. 选择正确入口

| 入口 | 实际作用 |
|---|---|
| `python scripts/run_core.py` | PostgreSQL Core，FastAPI `/api` 与调试审核台；可在同进程启动抽取和整段 ASR |
| `python scripts/run_worker.py` | 独立抽取 worker；开发/运维入口，不是必需第三服务，也不执行 ASR |
| `make serve` / `make serve-qwen` / `unicare-scribe` | SQLite 旧工作台，不适用本手册 |

使用已准备的 Python 3.10+ 环境；运行依赖声明在 [pyproject.toml](../pyproject.toml) 的 `web` extra，安装方式为 `python -m pip install '.[web]'`。若已有 `unicare_env`，先激活或用 `conda run -n unicare_env` 执行。该安装命令不会把 `unicare-scribe` 改成 Core 入口。

当前 Core 从源码树加载模板和调试静态文件；旧 `package-smoke` 验证的是旧工作台 wheel，不能证明 Core 部署镜像完整。部署需保留源码、scripts、templates 等被引用制品，并记录提交及配置版本。

## 2. 数据库初始化与迁移

数据库连接通过 `SCRIBE_DATABASE_URL` 注入，不放入源码、命令参数或日志。以下示例 schema 为 `scribe`；应使用专用 schema。Core 和抽取 worker 都要求 `schema_versions` 为 6，启动时不自动迁移。

| 数据库状态 | 操作 | 限制 |
|---|---|---|
| 新专用 schema | `python scripts/init_core_db.py --schema scribe` | 显式创建 schema 与 v6 表；重复运行检查现有版本/表集合 |
| v2 | `python scripts/run_worker.py --schema scribe --migrate-from-v2` | 依次 v2→v3→v4→v5→v6；每步分别提交，不是一个整体事务 |
| v3 | 先 `python scripts/migrate_capture.py --schema scribe`，再 `python scripts/migrate_asr.py --schema scribe` | 依次升级到 v4/v5/v6；不自动启动消费者 |
| v4 | `python scripts/migrate_asr.py --schema scribe` | 新增持久 ASR；旧有效但未交接音频保守标记 unknown |
| v5 | `python scripts/migrate_context.py --schema scribe` | 新增上下文授权；旧非空冻结上下文不可自动再次派发 |
| v6 | 直接启动 | 不用初始化命令修补未知或不完整表结构 |
| v1 / 未管理的表结构 | 另定迁移方案 | 没有自动猜测 visit_type 的升级路径 |

迁移前停止 Core 与独立 worker 写入，按批准的留存策略备份并验证恢复方法。v2 有 running job 时升级拒绝，应先调查并处置任务，不能为通过迁移而直接修改版本号。分步迁移中途失败时先核实实际 schema 版本，再恢复执行。

**初始化脚本的额外行为**：`init_core_db.py` 还会创建 `scribe_memory` schema，即使未启用运行时记忆；创建表不等于开启学习。Core 的 `--doctor-memory` 也会初始化该独立 schema。它使用独立 memory v2 版本管理，不随 Core v6 自动升级，数据库权限和恢复清单需单独登记。示例使用 `scribe` 可同时满足两套名称校验；memory 名称校验比初始化脚本更严格。

源码：[初始化脚本](../scripts/init_core_db.py)、[迁移实现](../services/core/unicare_scribe/adapters/persistence/schema.py)。

## 3. 身份与成员资格

启动至少配置试点 Bearer 或 JWT 一种方式。HTTP body 与网关自报身份头不能代替认证。草稿/设备仓储还检查数据库 membership，合法令牌不自动保证可访问草稿。

### 试点 Bearer

`--auth-file` 接收 JSON 数组。医生记录严格包含 `token_sha256`、`role=doctor`、`workspace_id`、`doctor_id`、`scopes`、`expires_at`；scopes 仅支持 `draft:read`、`draft:write`。期限使用带时区时间，身份使用部署分配的 UUID。原 token 为 32–256 位字母、数字、下划线或短横线；文件保存其小写 SHA-256，而非明文 token。

gateway 记录改为 `role=gateway` 与 `service_id`，不含 doctor_id/scopes，用于内部 final 身份；不要把医生凭据当 gateway 凭据。明文 token 通过受控渠道发给对应使用者，不打印或提交到仓库。文件仅允许运行账号及授权运维读取；当前加载器不替部署检查文件权限。

Bearer 文件在启动时载入，修改文件后需要重启以更新内存配置。医生还需要已建立且 active 的 membership；本仓未提供独立的成员管理 CLI，可通过受信管理流程调用 `PostgresRepository.provision_member(workspace_id, doctor_id)`，它不重新激活已停用成员。不要复制旧工作台 accounts.json，它的结构不同。

### JWT

配置 `SCRIBE_JWT_ISSUER`、`SCRIBE_JWT_AUDIENCE`、`SCRIBE_JWT_JWKS_URI`，或对应 `--jwt-*` 参数。当前默认要求 `unicare:workspace_id`、`unicare:doctor_id` UUID claims；scope 中 `scribe:read` / `scribe:write` 映射到引擎权限。验签支持 RS256/ES256，要求 kid、iss、aud、iat、exp；默认最大令牌寿命 3600 秒，时间容差 30 秒。

`--jwt-provision-members` 允许可信 issuer 的医生首次访问时建立 membership，默认关闭；不重新激活已停用成员。开关属于身份准入配置，不应只为消除 403 而打开。JWT 适配器是资源服务器验签，不负责小程序登录、刷新或账号绑定；这些需在医生端/网关联调。JWKS 地址和传输保护由部署核实，不把配置成功当身份链路验收。

源码：[Bearer](../services/core/unicare_scribe/adapters/http/auth.py)、[JWT](../services/core/unicare_scribe/adapters/http/jwt_auth.py)。

## 4. 分阶段启动

先检查参数，不连接数据库：

```bash
python scripts/run_core.py --help
```

仅审核 API 与调试台，示例凭据路径须替换为已配置文件：

```bash
python scripts/run_core.py --schema scribe \
  --auth-file /etc/scribe/pilot-auth.json \
  --host 127.0.0.1 --port 8080 --origin http://127.0.0.1:8080
```

只用 JWT 时省略 `--auth-file`，通过前节变量配置。默认加载门诊模板；`--template` 可重复指定目录，`--overlay` 必须匹配已加载模板的 base。模板、prompt、模型及输出格式随部署记录版本，不能随意替换进行中任务所依赖的配置。

在身份、数据库及供应商配置完成后，整段音频链路为：

```bash
python scripts/run_core.py --schema scribe \
  --auth-file /etc/scribe/pilot-auth.json \
  --host 127.0.0.1 --port 8080 --origin http://127.0.0.1:8080 \
  --upload-wav --asr --worker
```

| 配置 | 生效条件与用途 |
|---|---|
| `SCRIBE_MODEL_BASE_URL`、`SCRIBE_MODEL_NAME`、`SCRIBE_MODEL_API_KEY` | `--worker`；适配器向 base URL 后追加 `/chat/completions`，不要再填完整 completion 路径 |
| `SCRIBE_ASR_BASE_URL`、`SCRIBE_ASR_MODEL`、`SCRIBE_ASR_API_KEY` | `--asr`；同样追加 `/chat/completions`，使用内联 WAV 音频的 chat 请求，不是通用 multipart transcription 接口 |
| `--upload-wav` | 开放原始 WAV 上传及音频清理；单独开启只存储，不启动 ASR |
| `--asr` | 必须同时 `--upload-wav`；当前 Core 内单个整段 ASR 循环 |
| `--worker` | Core 内单个抽取循环；没有它或独立 worker 时 final 后不会自动抽取 |

模型与 ASR 地址显式配置；非回环地址要求 HTTPS，不自动加载旧 `.local/scribe/dashscope.env`。API key 是否必需取决于获准供应商；不得用随意占位凭据冒充配置成功。开启后实际录音处理会访问供应商并可能计费。

上传端点为 `PUT /api/drafts/{id}/recording-grants/{grant}/audio`，需医生认证、有效预留、`Content-Type: audio/wav` 和完整文件 `X-Audio-SHA256`。请求体是原始字节，不是 multipart。成功回执的 `audio_stored` 只证明音频入库，`queued` 不证明识别或抽取已成功。final 已接受后的重复上传返回 `source_accepted` / `transcription=completed`，不恢复已清理音频；抽取是否完成仍查询 jobs。格式限制见 [WAV 校验器](../services/core/unicare_scribe/adapters/capture/wav.py)。

当前整文件 ASR 使用 PostgreSQL 租约和持久调用预算，已发出但结果不确定的任务进入 unknown，不自动重新识别。结果保存后重启只重交接；同库多个新消费者的领取隔离已有集成测试，但整体吞吐和供应商限流仍未做负载验收。当前部署继续从单实例起步；升级必须停止所有旧 ASR 消费者，不能新旧混跑。

v4→v5 对旧未确定音频不推断重试次数或是否曾发出请求，保守迁为 unknown。当前提供 `resolve-asr` 显式重试/放弃接口和本仓调试审核台入口；常规重试适用于有已知剩余预算、原配置和有效原音频的 unknown；上下文受阻任务另支持明确的无记忆重试。旧迁移任务预算未知，不开放重试，可明确放弃。当前仍没有供应商结果查询。不得通过手改任务表、回滚旧程序或换 request_id 绕过 unknown。


## 5. 可选能力与默认配置

| 能力 | 入口 | 当前限制 |
|---|---|---|
| 确认复制 | `--clipboard-output` 或 `SCRIBE_CLIPBOARD_OUTPUT=1` | 过渡输出；不是 HID 或 HIS 保存；医院格式另见 [OUTPUT-FORMATS](OUTPUT-FORMATS.md) |
| 输出版式 | `--output-formats` 或 `SCRIBE_OUTPUT_FORMATS_FILE` | 配置文件须配合实际复制链路使用；改版式要升版本 |
| 内涵质控 | `--qc-url` 或 `SCRIBE_QC_URL`；`SCRIBE_QC_API_KEY` 或其 `_FILE` 配置 | 当前请求级适配，未完成持久 ExternalQCRun；不作为本地确认前置 |
| 用药安全核对 | `--medication-check-url` 或 `SCRIBE_MEDCHECK_URL`；`SCRIBE_MEDCHECK_KEY` 或其 `_FILE` 配置 | 范围与规则准入待对账，不因 advisory 自动获得基线批准 |
| 医生记忆/常用语 | `--doctor-memory` 或 `SCRIBE_DOCTOR_MEMORY=1` | 独立 schema、学习及留存边界待对账；不属于草稿清理脚本覆盖范围 |

外部检查和处置返回前会复查当前凭证、草稿权限及 TTL；成功结果绑定原快照并标记 current/stale，字段检查另绑定未保存输入摘要。客户端接收时仍须比较最新版本。详见 [外部质控返回边界](EXTERNAL-QC-RETURN-BOUNDARY.md)；这不代表持久任务生命周期或独立医生端已接入。

无参数不一定等于关闭：启动前核对部署注入的可选环境变量。当前 CLI 没有对应的负向布尔开关，关闭时需要移除正向参数并清除相应启用变量。本文不启用上述任何能力。

## 6. 网络、状态与故障定位

Core 默认监听回环地址，TLS 由已配置的反向代理终结。`--origin` 是单个允许的 Origin，应填写实际浏览器页面的 origin，而不是 API 路径；当前不是任意跨域 CORS 配置。小程序合法域名、网关路由、手机网络和证书仍须联调。内部 `/internal/final` 使用独立 gateway 认证，代理不要把它当普通医生接口开放。

| 观察 | 能证明什么 | 不能证明什么 |
|---|---|---|
| `GET /health/live` | 进程响应，返回 alive | 数据库、模型、ASR、手机或设备可用；当前 Core 没有 `/health/ready` |
| 鉴权 `GET /api/bootstrap` | 当前模板、设备和能力配置；worker/asr 最近状态 | 配置对应能力已验收；`recording_upload` 和 `device_input` 当前仍固定 false，WAV 能力单列为 `wav_upload` |
| `POST /api/drafts/{id}/revise-source` | 医生将1至16个完整未归属区间用于一次修订已有非药物文本事实；幂等、审核与确认撤销同事务 | 自动语义纠正、药物组、任意子区间或多目标；详见[边界说明](DICTATION-CORRECTION-DESIGN.md) |
| `POST /api/drafts/{id}/undo-source-revision` | 医生核对后恢复一个依赖未变化的事实；整次选定原文重新未归属，旧确认撤销 | 级联撤销、恢复已改动或删除目标；未处置原文仍阻断确认，预览读取最多32个候选 |
| `GET /api/drafts/{id}/jobs` | 抽取 job 与已有转写 | ASR 调用状态，请使用下一接口 |
| `POST /api/drafts/{id}/resolve-asr` | 显式重试或放弃；版本/任务状态校验、同请求重放 | 不重置预算、不延长录音 TTL、不保证供应商取消或不重复计费 |
| `GET /api/drafts/{id}/asr-tasks` | owner-scoped 录音识别状态、派发次数、固定错误码、可用操作 | 供应商执行/退款保证；不返回租约、上下文或结果正文 |
| 可读取快照及 QC | 当前草稿/事实与已执行检查 | 外部质控、HIS 保存或事实正确性已获证明 |

启动失败当前统一返回 `core_start_failed`。按依赖环境→schema v6→身份配置→模板→显式启用的 provider 顺序检查；不要通过输出完整环境、DSN、token 或正文排错。运行中的 `401` 核对令牌/期限/角色，`403` 核对 scopes 与 membership，`409` 保留编辑意图并重新读取版本，不换请求 ID 盲目覆盖。

## 7. 清理、停止与回滚

Core 开启 `--upload-wav` 后每 15 秒执行有界音频清理；此循环不清理所有草稿。部署方需通过现有调度器运行：

```bash
python scripts/purge_expired.py --schema scribe --batch-size 100
```

一次分别清理最多指定数量的过期音频及草稿，非持续服务。按到期速率设调度周期并监控失败/积压；停机期间也应有清理安排。到期访问拒绝与物理清除是两件事。该脚本不覆盖 memory、浏览器文件、剪贴板、外部 provider、WAL 或备份。

停止前先在入口停止接收新写入/录音，允许正在执行的 Core 循环退出；当前生命周期会等待循环结束，不等于有完整的发布排空管理。进程管理器的强制终止期限需按实际 provider 超时和恢复行为验证。抽取租约可防迟到发布，但不能保证供应商调用恰好一次；ASR may_have_sent 租约失效转 unknown，不能将其作为可安全重新识别的任务；发布排空仍需实际演练。

没有提供 schema 降级脚本。代码回滚前确认旧程序可读取现有 v6 及进行中任务的模板/契约；不能只改 schema_versions 数字。备份恢复先在隔离环境应用删除墓碑与到期清理、验证不可复活数据，再恢复访问；此完整流程尚未完成验收，不能把恢复备份直接列为已验证方案。

## 8. 最小验收记录

每次发布记录提交、Python/依赖、schema、模板 hash、provider/model、客户端/网关版本、启用开关、清理计划及结果。记录非敏感配置，不收集凭据或临床正文。

1. 入口：确认运行 Core 而非旧工作台；live、鉴权、跨医生拒绝及停用成员行为正确。
2. 合成链路：录音预留→原始 WAV 上传→final→抽取→来源/事实审核→prepare/confirm；分别记录每阶段结果。
3. 故障：回执丢失、旧版本修改、取消、到期/删除、重启及 provider 失败；成功阶段不得无解释重做。
4. 输出：若启用复制，在实际客户端与目标电脑核对字节/格式、旧确认失效及人工保存；HID 单独验收。
5. 运维：清理失败可被发现；恢复不复活过期内容；多实例或新并发配置必须有独立证据。

工程校验可使用 `make all`、`make test-ui`；PostgreSQL 集成用 `make integration`，必须为隔离测试库配置 `SCRIBE_TEST_DATABASE_URL`，不能拿业务库代替。这些命令不等于真实模型或手机测试。旧 `make package-smoke` / `make browser-test` 不可代替 Core 或迁出前端的验收。

本轮以合成数据验证了持久任务、并发、迁移和 HTTP 状态/上传重放，具体证据见 [ASR 实现记录](ASR-RECOVERY-DESIGN.md#11-整文件实现记录2026-09-29)。未连接业务数据库、外部模型或手机；本节完整试点链路与备份恢复仍未验收。

### memory v2 迁移

停止启用记忆的消费者后，执行 `python scripts/migrate_memory.py --schema scribe`；连接通过 `SCRIBE_DATABASE_URL` 注入。迁移核对旧业务表的表集合、列名、类型、可空性和主键，登记独立版本并新增 prefs.context_epoch，不修改偏好、词条或常用语，可重复执行。缺表、列不兼容或未知版本拒绝迁移。新空 schema 仍由初始化创建；已有未版本化 schema 启动报 `memory_migration_required`。未启用记忆的 Core 不依赖 memory 版本。ASR 派发已在同事务内校验记忆撤回版本与到期时间。使用记忆前需先升级 memory 至 v2、Core 至 v6，并停止全部旧消费者；不能只升级其中一侧后启动旧消费者。


### 冻结上下文撤回

禁用、删除或重新启用记忆都会推进撤回版本；ASR 重试只能使用仍有效的原授权。首次读取与派发授权使用同一数据库连接和事务；配置要求 memory 与 Core 共享同一 engine。撤回优先于派发提交时不调用供应商、不消耗派发预算；已有派发授权仍可能在撤回后发送，不能承诺远端取消。

受阻任务显示 `asr_context_revoked`，调试审核台可明确选择“不带记忆重新识别”，或放弃录音。无记忆重试保留原录音、provider、期限和预算，并继续提示历史调用可能重复计费。result_ready 不重新识别，只交接原结果。独立医生端尚需接入；已提供下面的批量正文清理命令；生产调度及积压告警尚需部署接入，现有取消/到期清理仍有效。


### 已撤回或过期的记忆上下文清理

在 Core v6、memory v2 的数据库上执行：

```sh
python scripts/purge_memory_contexts.py --schema scribe --batch-size 100
```

连接由 `SCRIBE_DATABASE_URL` 注入。一次最多检查指定数量的失效上下文，清除其 task.context 并保留不可再次派发的撤回标记；不改变任务状态、预算、租约、录音或暂存识别结果。有效上下文不占此批次名额；被锁住的草稿会跳过，因此返回零不等于积压已清空。命令输出 `purged_memory_contexts=N`，失败只输出固定错误码；不初始化或迁移 schema，不输出临床内容。

需由部署调度重复执行并监控退出码；本轮未创建生产定时任务。只有已迁移的数据库才能运行。服务暂时停用记忆时仍可独立运行此命令；没有 memory schema 的部署无需运行。已发到供应商的数据及 worker 内存副本不在此清理保证内。

只读查询清理积压：

```sh
python scripts/purge_memory_contexts.py --schema scribe --status
```

输出 JSON：`pending_contexts` 为仍含冻结正文且授权失效的任务总数；`unverified_contexts`、`revoked_contexts`、`expired_contexts` 为各原因计数，原因可重叠，不应相加作为总数。`oldest_expired_seconds` 仅表示最早到期上下文已超期的秒数，没有过期项时为 null；它不是禁用/删除后的等待时长。输出不含任务、医生、租户标识或正文。

状态查询不清理、不加写锁，使用同一条 SQL 聚合；是当次查询快照，后续并发操作可改变结果。清理返回零但 `pending_contexts > 0` 时，应检查锁竞争和任务运行状态；不能直接视为清空，也不能据一次零结果断言故障。部署告警可依据持续积压、超期时长及命令失败设置，阈值须结合实际调度周期确定。本轮未创建告警或调度。

完整试点的可填写记录、阶段声明及故障验收见 [基础出稿试点验收记录](CORE-PILOT-ACCEPTANCE.md)。环境、阈值和样本尚未填写，不能据此宣称实际闭环已验收。
