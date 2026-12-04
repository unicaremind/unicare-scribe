# 无 HIS 首版：运行与验收

> **适用范围澄清（2026-09-29）**：本文对应 `unicare_scribe.server` / `make serve` 的 SQLite 旧工作台，不是 `scripts/run_core.py` 的 PostgreSQL F1 Core 运行手册。下文患者关联、本机历史、确认后续期和字段模型描述只适用于该工作台，不能覆盖 F1.1 基线或视为首版已批准能力。两套入口及待对账项见[文档导航](README.md)与[设计对账](DESIGN-REVIEW-2026-09-29.md)。本轮未改动其代码行为。

## 当前交付边界

PostgreSQL Core 的启动、身份与迁移步骤请使用 [CORE-RUNNING](CORE-RUNNING.md)；不要使用下列 SQLite 初始化命令替代 Core 建库。

本版支持**初诊与复诊**，终点是医生确认并复制草稿。支持浏览器录音（需配置 ASR）、粘贴转写、抽取、字段审核修改、补录、确定性成文、QC、确认和复制。没有 HIS、BLE、电子签名或自动提交。医生姓名只是草稿中的文字。

正文由已验证字段按模板段落顺序与标签渲染，缺项留空，不使用模板的临床套话，也不调用自由润色 Composer。主诊断等缺项允许展示和修正，但阻断最终确认。整个版本的显式确认覆盖所有字段、警告和未采用的抽取项。

## 本地启动

需要 Python 3.10+ 和 PyYAML。已有依赖时：

```bash
make init-local
make serve
```

打开 `http://127.0.0.1:8080`（本机模式），或使用内网监听的千问服务地址；在本机查看 `.local/scribe/accounts.json`，将其中的 `token` 输入页面。初始化不会覆盖已有账号。令牌不会由服务打印，不进入 URL 或浏览器本地存储；页面刷新后重新输入。

账号配置是一个数组，每项包含 `token`（至少 32 字符且唯一）、`tenant_id`、`doctor_id`、`doctor_name`、`department`。同医院不同医生也不能读写彼此草稿。修改账号或吊销令牌后重启服务生效。这是试点账号配置，不是完整的医院统一身份系统。

默认没有外部模型或语音服务。**本地模式只解析带标签的口述文本，不是自然语言模型**。可直接粘贴：

```text
主诉：咳嗽三天。
现病史：咳嗽三天，伴黄痰。
查体：双肺呼吸音粗。
诊断：急性支气管炎。
处置：一周后复诊。
```

选择初诊／复诊、新建病例标签 → 提交转写 → 核对字段和正文 → 勾选审核确认 → 确认草稿 → 复制。录音按钮在未配置 ASR 时禁用，手工填写所有字段也能走通。

## 安装包

```bash
python3 -m pip install .
unicare-scribe --init-local
unicare-scribe
```

安装包包含界面、模板、规则和 prompt。默认先查当前目录的项目制品，否则使用安装环境的 `share/unicare-scribe`。可用 `--assets /path/to/assets` 显式指定。其他参数：`--data-dir`、`--accounts`、`--host`、`--port`。

```bash
make all
make package-smoke
```

后者不联网下载依赖；先安装 setuptools、wheel、PyYAML。它在临时目录构建并安装 wheel，离开源码目录启动服务，再访问页面和鉴权 API。HTTP 测试需要允许监听本机端口。

## 外部模型与语音

### 本地 DashScope 配置

已提供显式千问启动入口：`make serve-qwen`，默认监听 `0.0.0.0:8082`，可通过 `SCRIBE_HOST`、`SCRIBE_PORT` 覆盖。这样同一内网可访问 `http://<本机内网IP>:8082`；普通 `make serve` 仍默认只监听本机。它安全解析 `.local/scribe/dashscope.env`，不执行其中的 shell 内容；文件必须为 0600。优先使用 `VAULT_DASHSCOPE_API_KEY`，缺省时使用 `VAULT_LLM_API_KEY`，不会向其他厂商地址发送这些密钥。内网开放时应在防火墙限制来源，并通过 HTTPS 反向代理部署，不要将此开发 HTTP 服务直接暴露公网。

临时内网 HTTPS 可用 `SCRIBE_TLS_ARGS="--tls-cert .local/scribe/tls/cert.pem --tls-key .local/scribe/tls/key.pem" make serve-qwen`。证书必须包含访问用的 IP/域名，浏览器首次需信任自签名证书；正式部署应使用已有 Nginx TLS 终结并反代到本地 8082。

抽取接口固定为 `https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions`，模型默认 `qwen3.6-plus`，超时 60 秒，显式 `enable_thinking=false`，参数记入草稿版本信息。DashScope 非思考输出允许完整单层 JSON 代码围栏，剥离后仍严格解析，拒绝额外解释。可通过 `python -m unicare_scribe.server --dashscope-env <路径> --qwen-model <模型名> --port 8081` 显式修改模型。不可与 `SCRIBE_EXTRACTOR_URL` 同时配置。

`make serve-qwen` 现在同时传入 `--dashscope-asr`，启用 `qwen3-asr-flash`。音频以 base64 data URI 在内存中提交，`enable_itn=false`；不使用要求公开音频 URL 的 filetrans 异步接口。单独使用 `--dashscope-env` 不启用语音。ASR 已用公开 MP3 样例验证真实调用；实际麦克风、浏览器生成格式与医疗口述准确率仍待验证。

`python3 scripts/smoke_dashscope.py` 会发起真实计费请求，使用仿真文本与临时数据库验证抽取、确认、导出，不打印凭据。2026-09-24 首次实测：qwen3.6-plus 抽取 55.4 秒，无拒绝或阻断，确认导出成功。单样本不能代表质量或 P90，当前延迟不满足 5 秒目标。ASR 与真实麦克风仍未完成联调。

同日关闭思考模式并兼容 JSON 围栏后，同一仿真用例抽取 6.25 秒，无拒绝或阻断，确认导出成功。该单次比较不代表 P90。依据：[阿里云思考模式](https://help.aliyun.com/zh/model-studio/deep-thinking)、[千问 ASR 接口](https://help.aliyun.com/zh/model-studio/qwen-asr-api-reference)。

### 真实 ASR 冒烟验证

2026-09-24，使用 [DashScope 公开 welcome.mp3](https://dashscope.oss-cn-beijing.aliyuncs.com/audios/welcome.mp3)：直接调用 `qwen3-asr-flash` 耗时 0.52 秒，通过运行中工作台的鉴权 `/api/transcribe` 耗时 0.54 秒，两次均返回 8 字转写并命中“欢迎”。没有发送患者音频，也没有输出完整转写或密钥。这只证明该短 MP3 的接入链路，不代表 20–40 秒门诊录音的识别质量与延迟。

```bash
# 显式指定公开或仿真录音；这两条命令会发起真实计费请求。
python3 scripts/smoke_dashscope_asr.py /path/to/public-test.mp3 --expect 欢迎
python3 scripts/smoke_dashscope_asr.py /path/to/public-test.mp3 --expect 欢迎 --service http://127.0.0.1:8082
```

HTTP 模式仅允许 localhost/127.0.0.1，读取本机账号令牌并发给该工作台；不允许用此选项向远程地址发送本机令牌。脚本只输出耗时、字符数和预期词是否命中。

除上述显式 DashScope 入口外，通用接口通过服务端环境变量配置，凭据不传给浏览器。普通启动没有默认云端地址。两个接口独立配置：

| 变量 | 含义 |
|---|---|
| `SCRIBE_EXTRACTOR_URL` | 完整抽取接口地址 |
| `SCRIBE_EXTRACTOR_TOKEN` | 该接口 Bearer 凭据 |
| `SCRIBE_EXTRACTOR_MODEL` | 明确的模型或部署版本；配置 URL 后必填 |
| `SCRIBE_EXTRACTOR_PROTOCOL` | `gateway`（默认）或 `chat_completions` |
| `SCRIBE_ASR_URL` | 完整语音接口地址 |
| `SCRIBE_ASR_TOKEN` | 该接口 Bearer 凭据 |
| `SCRIBE_ASR_MODEL` | 明确的语音模型或部署版本；配置 URL 后必填 |
| `SCRIBE_ASR_PROTOCOL` | `gateway`（默认）或 `audio_transcriptions` |

远程地址必须 HTTPS；本机开发网关可 HTTP。禁止重定向，超时为 30 秒，响应最多 1 MB。外部失败不会覆盖已经保存的草稿，页面保留待提交的文本供重试。

### 标准接口协议

`chat_completions` 将版本化严格抽取 prompt 和模板字段契约放在 system 消息，将最终转写放在 user 消息。接口必须返回 `choices[0].finish_reason = "stop"`，且 `choices[0].message.content` 是 JSON patch 数组。拒绝截断输出、Markdown 代码块和非 JSON 内容。需要在目标厂商确认该模型支持此协议；没有强行指定温度、推理参数或默认模型。

`audio_transcriptions` 以 multipart/form-data 发送 `file`、`model`、`response_format=json`，读取 JSON 的 `text`。支持 webm、ogg、mp4、wav、mp3。浏览器录音最长 60 秒，上传上限 8 MB。HTTPS 或 localhost 才能正常使用浏览器麦克风；手机访问开发机需配置 HTTPS。

实现时官方文档站点返回 403，无法完成最新页面核对；这些适配器已做请求/响应契约测试，**未使用真实厂商凭据或真实麦克风联调**。适配层测试不代表识别准确率、生成质量或延迟已经达标。

### 自定义 gateway 协议

抽取请求：

```json
{
  "operation": "extract",
  "model": "your-version",
  "instructions": "版本化 prompt",
  "fields": {"chief_complaint": {"type": "text"}},
  "segments": [{"segment_id": "s01", "text": "主诉：咳嗽三天"}]
}
```

响应：

```json
{"patches": [{"field": "chief_complaint", "value": "咳嗽三天", "source": "transcribed", "evidence": ["s01"], "confidence": 0.95}]}
```

语音请求为 `operation=transcribe`、`model`、`mime_type`、`audio_base64`，响应 `{"text":"最终转写"}`。网关必须把 instructions 和转写放在不同的模型消息通道，不得把转写拼进系统指令。

## 数据契约与修改规则

- 字段以 `templates/base/outpatient_note.西医/fields.yaml` 为准。`plan` 为文字，`medications` 和 `examinations` 为独立字段；`diagnosis` 为 `{primary, others}`。本版本覆盖旧架构中嵌套 plan 的设计草案。
- 服务记录只在 `fields.visit_type` 保存初诊类型；进入旧核心模型时由它派生顶层值。复诊必须填写 `interval_history`（上次诊疗后的病情变化）；纯“继续原方案”等占位处置不能定稿。本机患者关联可选，不关联时需口述或填写完整方案。
- 模型来源强制为 `transcribed`；禁止模型填写 `name_normalized`、系统登记字段或未知字段。字段类型、子字段、长度、证据和来源全部先验证再应用。
- 字段值必须沿用最终转写中的原文片段。字面证据仍不能证明字段语义归属或 ASR 正确性，因此所有生成字段必须经医生核对。
- 补录作为新的不可变转写片段追加；只抽取本次片段。有效 patch 替换同名模型字段，医生手改或点选本机方案的字段保留并显示未采用原因。补录不是跨字段语义纠错引擎，需检查其他字段有无旧表述。
- 正文没有独立修改 API。医生通过字段修改正文，避免两个事实源。结构化字段在页面中提供普通表单，无需编辑 JSON。
- 编辑和补录使原确认失效。每次变更递增 revision；旧版本写入返回 409。迟到模型结果不会覆盖更新后的草稿。
- 同一操作重试必须复用 Idempotency-Key；同键不同内容返回 409。已成功的请求重放返回该草稿的当前版本，不重复应用操作。删除或到期清理后幂等键同时失效。
- 确认必须提交 `reviewed=true` 并指定当前 revision；重新运行全部硬约束。导出只允许当前已确认版本，并校验确认时的正文哈希。
- `pending_results` 表示本次仍有待回报检查，可在医生核对提示后确认当前记录，不表示结果已回报。

## API

`GET /health/live` 不需要令牌，只表示进程可响应；`GET /health/ready` 不需要令牌，检查模板、规则和 prompt 已加载，并在启用 ASR 时检查模型名。它不向外部模型发送请求。

除页面静态资源外均需要 `Authorization: Bearer <token>`。POST JSON 请求需要 Content-Type 和 Idempotency-Key（语音接口除外）。不接受客户端传入医院、医生身份或直接修改状态。

| 方法与路径 | 请求／用途 |
|---|---|
| GET `/api/session` | 当前账号及语音、抽取能力 |
| GET `/api/drafts` | 当前医生最近 100 份未过期草稿 |
| POST `/api/drafts` | `{case_label, visit_type?, patient_ref?}`；patient_ref 为本机 HMAC，不接收原患者编号 |
| GET `/api/drafts/{id}` | 恢复完整草稿 |
| POST `/api/drafts/{id}/extract` | `{revision, text}` |
| POST `/api/drafts/{id}/edit` | `{revision, fields, pending_results?}` |
| POST `/api/drafts/{id}/adopt-plan` | `{revision, patient_ref, record_id, plan_text, reviewed: true}`，只接受复诊当前患者的显式点选 |
| POST `/api/drafts/{id}/confirm` | `{revision, reviewed: true}` |
| GET `/api/drafts/{id}/export?revision=N` | 获取当前确认正文 |
| DELETE `/api/drafts/{id}` | 删除草稿、转写、编辑历史及幂等记录 |
| POST `/api/transcribe` | 原始音频；Content-Type 为音频 MIME |
| GET `/api/audit` | 当前医生最近 1000 条无正文操作记录 |

## 留存、审计与部署边界

- 本地 SQLite 保存草稿、转写、字段修改前后值、模板/配置快照、prompt 与模型版本；文件权限 0600，默认数据目录 0700。数据库没有应用层加密，部署时需使用加密磁盘并保护主机账号。
- 未确认草稿从创建起保留 24 小时，修改不顺延；确认后保留 24 小时。删除或到期时连同转写、编辑历史、幂等记录删除。服务运行时每分钟清理，读取前也检查过期；停止服务期间不执行清理，重启后恢复。SQLite 使用 secure_delete，但不能保证磁盘快照或备份同步擦除。
- 审计保留 365 天，只包含医院/医生/随机草稿 ID、动作、时间、版本以及耗时、字符数、patch 拒绝数等指标，不包含病例标签或正文。修改前后内容只在有到期限制的草稿内保存。
- 音频只在浏览器和服务内存处理，不写数据库或磁盘，不实现离线音频队列。关闭页面后未提交的文本、录音和未保存修改不恢复；已提交草稿可恢复。
- 外部 ASR 仍会收到原始音频。浏览器在提交转写／临床字段前遮盖规则可识别的姓名标签、手机号、身份证、邮箱、带标签的卡号与地址，并支持手动补充敏感词；服务器在存储与抽取前拦截仍可检测的未遮盖信息。映射仅在本机加密保存。规则不能识别所有姓名、间接标识或自由口述身份信息，不能宣称完整匿名化。
- 内置 HTTP 服务默认仅监听本机，最多并发 16 个连接。远程试点需在受控 HTTPS 反向代理后运行，配置速率限制、请求大小限制和独立服务账号。当前账号文件不是 SSO，吊销需重启。
- 未提供微信小程序、跨设备患者关联、医院正式签名或临床上线认证。浏览器界面做了脚本语法检查与 HTTP 集成测试；真实浏览器录音、复制授权和移动端交互需实机验收。

## 验收清单

已自动覆盖：文本生成到确认导出、缺诊断阻断与补填、确认后修改失效、医生手改保护、并发迟到结果、幂等重试、租户/医生隔离、到期清理、外部错误、恶意来源、数字/否定/单位回归、安装包启动。

仍需实际环境完成：选定模型与 ASR 联调、麦克风/浏览器兼容性、医生标注样本与连续病例评估。不要用单元测试通过代替事实正确率、首稿可用率、修改率或 P90 延迟的实测。


## 本机加密存储与复诊（v0.3）

1. 在页面设置至少 12 字符的本机口令，解锁加密存储。口令不会上传，也不是服务端医生令牌。浏览器需支持 WebCrypto；有 Web Locks 时使用原生锁，没有时使用带租约的 localStorage 兼容锁。`crypto.subtle` 只在安全上下文可用：本机使用 `http://localhost:8082`，内网设备必须通过 HTTPS；普通内网 HTTP（如 `http://<LAN-IP>:8082`）可以使用草稿工作流，但不能解锁本机加密存储。
2. 新建时选择就诊类型。若要使用本机复诊历史，填写本机患者编号；浏览器用按医院/医生隔离的 HMAC 计算关联值，原编号不会发送。
3. 初诊或复诊确认前，可以显式勾选“保存本机方案”，保留 1–90 天，默认关闭。仅保存处置文本（含本次用药）、本机患者标识、日期和关联随机草稿 ID；不保存完整病历、诊断或主诉。最多保存最近 200 条。
4. 复诊输入同一编号后，仅展示同一医生、同一本机患者的未过期方案。方案不会自动填入。医生点击并确认沿用后才上传**本次采用的处置文本**，来源记为 `picked_local`，附记录 ID 与点选时间。历史库整体不会上传。
5. 沿用会替换本次 plan 并清除独立 medications，避免旧用药与新方案同时出现；开立检查不自动改，必须由医生复核。复诊病情变化仍必须单独填写。
6. 客户端的本机记录并非服务端可独立认证的历史病历；服务端验证登录医生、患者关联值、复诊状态、显式核对和版本号，不把它当作从 HIS 读取的事实。

本机存储采用 PBKDF2-SHA256（210000 次、随机 salt）派生不同的 AES-256-GCM 与 HMAC 密钥；医院/医生作用域作为 AES 附加认证数据，随机 IV 每次更新。密文保存在 localStorage，口令和密钥仅在页面内存中。不同账号隔离，过期记录不展示；解锁或写入时清除过期条目。关闭浏览器时不能主动删除密文，下一次解锁才进行物理清理。可逐条删除历史方案，或解锁后清除全部本机数据。多页面写入优先用 Web Locks；旧浏览器使用 8 秒租约的 localStorage 兼容锁，并始终做密文版本比较，防止旧页面覆盖新数据。

去标识映射按草稿保留至服务端 expires_at，确认后同步顺延；删除草稿时，已解锁的本机映射也删除。若本机未解锁，删除服务器草稿不会远程抹去密文，映射按原期限失效。服务器与其他设备都不能恢复原值。丢失口令、清除本机数据或过期后，含占位符的草稿不能自动回填；页面会阻断含未知占位符的确认／复制，需医生重新填写核对。

正文预览和复制可在本机恢复身份信息；上传和服务端确认的正文仍是占位符版本。导出 API 返回占位符，不返回本机原始身份值。自动遮盖为有限规则，提交前可预览并补充姓名、地址等遮盖词；元数据中的医生姓名、科室、就诊日期不使用患者遮盖词处理。

验证：`make browser-test` 使用 Node WebCrypto 执行遮盖、最长匹配、回填、加密持久化、口令失败、账号/患者隔离、过期、并发旧写入及清除测试。它不是实际浏览器录音测试。

待提交转写也属于未完成修改：页面禁止确认、复制和再次录音，切换病例、新建或退出前需确认是否放弃。其他页面更新或清除本机密文时，当前页面锁定本机存储并清除已回填正文；读取映射、方案或计算患者标识时也检查密文版本，防止使用旧页面缓存。`make browser-test` 同时运行这些界面状态回归。

录音设备启动失败或报告错误时会释放麦克风。转写请求失败后，音频只暂存在当前页面内存，可点击“重试转写”或“丢弃录音”；关闭页面即丢失，不写本机磁盘。暂存音频绑定录音时的草稿，未处理前禁止切换病例和确认复制；重试不能覆盖已有转写。空录音或超过 8 MB 的录音直接丢弃并提示重录。相关回归使用模拟设备与请求，不代表真实麦克风兼容性已经验证。
