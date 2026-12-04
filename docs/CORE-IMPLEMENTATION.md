# F1 pure core implementation

2026-09-12。已交付初始纯函数链路，遵守 [F1](BASELINE.md)。这是迁移中的一个可测试增量，不是可部署的门诊产品。

## 调用入口

- `contracts.parse(document, definition, payload)`：Schema 验证后深拷贝；拒绝额外字段，错误仅返回稳定代码。使用生成的离线 Schema，不依赖源码仓库路径。
- `domain.processing.process_initial(...)`：已由应用限定任务范围的 sources + CandidateBatch → 接受/拒绝候选、完整原文区间覆盖、Snapshot、fact_spans、QCRun。revision 是读取时的当前草稿版本；候选 base_revision 必须与之相等，生成快照版本为 revision+1。应用须以输入 revision 执行 CAS，冲突结果不能写回。
- `domain.editing.apply_edits(...)`：按 fact_id/item_id/base_revision 修改已存在字段；不移动药物身份、不更新其他字段、不延长 TTL，返回新 revision 和撤销确认的意图。`active_input` 必须来自服务端事务记录，不能从客户端直接透传。
- `rendering.render(...)`：按字段标签生成确定性文本和码点位置。药物同 item_id 成组；选定剂量不能脱离药名。控制字符拒绝，不静默删改事实。
- `rendering.prepare_output(...)`：独立计算实际输出 hash/UTF-8 字节数；仅实现单框分号转换。应用负责鉴权、时效、设备配置查验，不允许用户任意提供可信 host_profile。
- `qc.f1.run_qc(...)`：执行全部固定机械规则，异常状态为 failed 并产生 BLOCK。`mechanical_checks_passed` 只表示此机械检查集合通过，不是允许确认/输入的授权函数。

生成命令 `make generate-contracts`；生成文件不能手改。构建时 `make contracts` 检查与 JSON Schema 一致。TypedDict 为生成的静态 DTO；运行时入口仍执行 Schema 校验，不能把 Python 类型提示当安全校验。

## 本批保守边界

当前自动接受仅限与单一证据区间逐字一致的 text 值。数字/单位规范化尚未实现，quantity 候选进入拒绝列表；没有用宽松相似度放行。模型缩窄证据、漏掉“考虑”等前缀，会产生原文未覆盖区间并阻断。片段覆盖不能证明句内语义或药物属性归属正确，所以所有新抽取事实保持 pending，必须人工复核。

所有原文区间包括未归类片段均可见；已提供带事件的医生原文排除；口头纠正 superseded 操作仍待实现。原文全未接受时返回 REVIEW_REQUIRED、snapshot=null、qc=null 和覆盖清单，不制造空白“通过”草稿。字段删除后留下未处理原文时会阻断；医生可显式排除尚未整理范围，不自动抹去原文。

医生替换字段保留原证据作修改前来源记录，新的值来源为 doctor_edited。原证据不表示对新值的字面支持。应用层必须认证医生并把 request_id 对应到实际操作事件；纯函数无法验证账号身份或事件数据库。

默认渲染仅含语法标签与已接受事实，不含临床正常默认句。已接入现有 base/overlay 的必填、来源、字数规则；真正医院批准及完整语义规则仍待验收，不允许以当前机械 QC 通过宣称完整病历质控完成。

## 迁移与下一步

旧 `models.py`、`evidence.py`、`composer_guard.py`、`qc/engine.py` 保留供旧测试/调用方，F1 新入口不调用它们。不做旧字段与新 DTO 的双向写同步。等 F1 的医院模板、编辑复核、关系规则及对应旧反例迁移完成，再迁移调用方并撤销旧入口。

模板/overlay 和显式人工复核/覆盖排除现已接入。下一步实现认证应用入口、PostgreSQL revision CAS、final 幂等回执和确认事务。第三条中断样例仍仅由契约检查器验证预期轨迹，本批不实现 HubSimulator 或真实设备。

验证：unicare_env 下 99 条测试、三道闸和契约/生成代码检查通过。覆盖错误来源、原文遗漏、丢弃疑似前缀、规则崩溃、旧版本、稳定编辑身份、输入中修改以及实际输出 hash 等反例。未调用模型、数据库、生产系统；没有真实临床数据。

## 模板与人工复核增量（2026-09-12）

本批已接入以下能力，替代上文“尚未接入”中对应的历史状态：

- `rendering.policy.compile_policy(resolve(base, overlay))`：把同一套 base+overlay 编译为不可变 F1 策略，保留段落顺序、字段标签、临床必填组、来源限制及字数上限。快照/QCRun 绑定完整模板 hash；锁定字段也纳入有效模板 hash。overlay 引用错误 base/version、字符串冒充 boolean、临床默认值、未知映射字段、已加载模板被修改均拒绝。
- 旧模板的 visit_date/department/doctor_signature 不作为本工具临床事实的必填，不代填 HIS 签名；visit_type 仍为快照元数据。新增 smoking_history/temperature/blood_pressure 契约词汇以覆盖现有模板字段，吸烟史与过敏史归既往史，生命体征归查体。此映射不是增加科室范围。
- Renderer 按编译策略执行标签与排序，不执行旧自由短语拼接。固定随访建议已改为 `{follow_up}` 事实槽；未口述时不生成。模板规则缺项返回 `code` 与 `field_keys`，便于 UI 定位，规则不自动补临床内容。
- `domain.review.review_facts(snapshot, request, actor_id=..., policy=...)`：显式选择当前事实，生成 ReviewEvent 并递增 revision、重跑 QC；复核记录绑定事实指纹与 template_hash，不仅依赖 reviewed 标记。无变化的事实可复用复核，事实或模板变化后旧记录不生效。
- `domain.review.exclude_source(...)`：只能排除尚未抽取的证据范围，必须提供理由并记录操作者事件；拒绝跨任务/越界、重叠排除或排除已抽取事实。后续出现与旧排除重叠的新事实时阻断，不能静默继承排除决定。
- `apply_edits(..., actor_id=..., policy=...)`：可信医生操作上下文可记录本次修改的复核事件。无 actor 的兼容纯调用不能凭写入 reviewed 标记获得复核通过。所有动作均保留 TTL，并返回撤销旧确认意图；输入活跃时拒绝。

`review_events` 是服务端权威快照数据，客户端只提交受限 ReviewFacts/ExcludeSource 请求；身份必须由应用认证取得。原文排除理由可能含敏感内容，随任务 TTL 保存，不能直接复制到长期审计或普通日志。当前没有认证/数据库边界，纯函数参数本身不能证明身份。

模板检查通过只表示已配置规则通过，不声称示例医院模板已获实际医院批准，也不等于完整临床质量判断。source 语义、药物关系的进一步校验、增量抽取合并、空草稿人工补入、superseded 处置、模板切换应用事务和原文排除撤销仍待后续实现。

本批新增 15 条模板/审核生命周期测试；累计 114 条测试、三道闸和契约/生成代码检查通过。下一步按既定顺序实现应用层身份边界、持久化版本 CAS、final 幂等交接及确认事务；并发与真机验收仍未完成。

持久化后续状态：应用端口与 PostgreSQL 身份/并发/确认事务增量已交付，见 [POSTGRES-IMPLEMENTATION](POSTGRES-IMPLEMENTATION.md)。上面的待办反映此前纯核心批次；实际登录、HTTP、worker、模型与设备仍待接入。

## 审查修复：空草稿与人工补录

空提取不再返回 snapshot=None：现在持久化空正文、来源、coverage 和拒绝原因，必需 QC 明确阻断空事实。医生可通过 AddFacts 补齐漏提取字段，服务端分配身份、记录审核并重新计算 QC；删除最后一条事实也能保留可继续修复的空草稿。人工补录不会自动排除原文，药物属性只能绑定当前草稿存在的药名。PostgreSQL 任务状态、到期清理及就诊类型绑定的更新见 [事务实现](POSTGRES-IMPLEMENTATION.md)。此前有关空结果不可持久化的描述由本节替代。

## 初次抽取 Worker

新增可替换的模型抽取适配器与 PostgreSQL 租约 worker，正常成功路径单次模型调用，随后仍由原有事实接受、确定性渲染与强制 QC 处理。支持 final→revision 2；补录增量执行尚未实现。运行、边界和迁移见 [Worker 实现](WORKER-IMPLEMENTATION.md)。模型响应测试使用合成数据，未验证实际临床质量。
