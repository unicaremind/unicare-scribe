# unicare-scribe

[English](README.en.md)

门诊病历口述助手 —— **确定性核心 + 无 HIS 草稿工作台**。

**文档入口**：[设计与交付导航](docs/README.md)区分 F1.1 目标、PostgreSQL Core 与 SQLite 旧工作台；[2026-09-29 对账](docs/DESIGN-REVIEW-2026-09-29.md)记录当前源码与历史文档差异。下文旧实现状态与运行说明须按入口阅读，不用累计测试数量或接口存在推断真机验收。

医生对着手机说一段话，出来一份接近定稿的门诊病历草稿，医生看一眼、改两处、签字。
本仓现已包含可运行的初诊／复诊草稿服务：转写／录音 → 抽取 → 字段审核与修改 → 确定性成文 → QC → 确认 → 复制。默认没有 HIS 通道。

[F1 纯核心实现状态](docs/CORE-IMPLEMENTATION.md)：Schema 生成 DTO、候选验证、覆盖、确定性正文、字段修改、模板/overlay 渲染及显式人工复核/QC 已有纯函数实现；PostgreSQL 事务增量见 [实现说明](docs/POSTGRES-IMPLEMENTATION.md)；API/实际登录、worker、真实模型与设备尚待接入。

## 首版实现基线

**[F1 冻结基线](docs/BASELINE.md)**：同仓同镜像两进程，一次抽取、确定性渲染、规则 QC；历史方案库、常规 LLM QC 和复杂 Agent 延期。范围已冻结，闭环仍待实现与真机验收。

[V1 实现方案与协议规范](docs/V1-IMPLEMENTATION.md) 定义当前方案：
手机小程序采集 → 后端 ASR + 一次结构化抽取 → 模板成文与规则质控 → 小程序确认 → BLE Hub → USB HID 输入 HIS。
同一后端支持云端与院内部署，完全离线场景另预留原生客户端。
首版按独立口述任务工作，不绑定患者 ID；正式医院版再强制绑定患者与本次就诊。
已有医疗知识库与 Agent 经适配器复用，用于术语/规范参考、资料整理和受控修改，参考知识不自动成为病历事实。
文档包含 API、事实 schema、版本确认、Hub 输入协议、数据留存、费用估算及验收顺序。
当前决策记录在 F1 基线，ARCHITECTURE 解释架构、V1 定义协议；旧决定已归档。当前代码尚未迁移完毕，不代表新链路已实现。

## 前端

医生端界面（微信小程序、PC 侧边栏 / H5）已迁至 **unicare-doctor-assistant** 仓库，经 unicare-gateway `/assistant/scribe` 访问本引擎；本仓只保留引擎与调试用网页工作台。

## 一句话定位

- **门诊**，不是住院。语音要解决的是"一边问诊一边打字"这件事（ARCHITECTURE §0.0）。
- **只录医生**，不录患者。转写里只有一个人的声音。
- **在 UnicareOS 体系外运行**，运行时对 UnicareOS 零依赖（§13.9，由 `scripts/check_no_kernel_import.py` 守卫）。
- **正规化**：面向医院、经科室与信息科同意后接入。本仓任何文档与对外话术都不含
  "绕过 / 不需要同意 / 不易发现"一类表述（§16.4）。

## SaMD 红线

一条判据，贯穿全仓：

> 依据来自**医生自己说过的话、点过的选项、模板写死的必填规则** → 可以做。
> 依据来自**临床知识或分组规则** → 不能做。

所以这里没有药物相互作用检查、没有诊断—处置一致性判断、没有 ICD 编码生成
（《住院病案首页数据填写质量规范（暂行）》第二十四、二十五条：编码是编码员的职责）。
`services/core/unicare_scribe/qc/rules.py` 开头记录了一条被**删掉**的规则和删它的理由。

## 目录

```
services/core/unicare_scribe/
  models.py          数据模型；source 是整个设计的支点
  evidence.py        evidence 锚定 —— 用代码去转写里核对，不信模型的自我声明
  composer_guard.py  正文防编造 —— 数值/药名的 token 子集校验
  template.py        base + overlay 模板解析，禁止操作在解析期抛错
  qc/                质控规则（纯函数，可单独跑、单独测、单独关）
templates/
  base/<doc_type>.<流派>/        我们维护的唯一真源 + golden 用例
  overlays/<hospital>/…         医院维护，只能表达受限的 op
rules/base/…                    QC 阈值与措辞表（调不出新的临床判断）
prompts/                        prompt 是受版本管理的制品，带 sha256
scripts/                        三道闸
docs/ARCHITECTURE.md            架构设计（本仓所有 §x.y 引用都指向它）
docs/OUTPATIENT-NOTE-EXAMPLES-v1.md   5 份门诊仿真草稿；§6 记录它逼出来的设计缺陷
```

## 跑起来

```bash
make init-local  # 首次生成本地开发账号，不覆盖已有账号
make serve       # http://127.0.0.1:8080
```

在本机查看 `.local/scribe/accounts.json` 中的令牌并输入页面。千问内网工作台使用 `SCRIBE_HOST=0.0.0.0 SCRIBE_PORT=8082 make serve-qwen`，通过 `http://<本机内网IP>:8082` 访问。默认本地模式只解析“主诉：… 现病史：… 查体：… 诊断：… 处置：…”等带标签文本；自由口述模型和录音转写需配置外部接口。正文由字段确定性渲染，不使用自由润色。

完整配置、接口协议、留存与部署边界见 [运行说明](docs/RUNNING.md)。支持初诊与复诊，复诊须补充病情变化；本机加密方案可显式沿用。支持转写去标识与本机回填。缺项可修正但不可确认；修改后必须重新确认，复制只取当前确认版本。

## 验证

```bash
make gates    # 三道闸：独立性 / 模板 / prompt 哈希
make test     # unittest；请先执行 pip install -e ".[dev]"
make all
make browser-test  # 本机遮盖、加密、隔离和过期测试
make package-smoke  # 构建、安装，并在源码目录之外启动验收
```

运行时依赖为 `pyyaml` 与 `jsonschema`（F1 DTO 输入验证）。契约校验同样使用 `jsonschema`，安装依赖后运行 `make all`。

[F1 可执行契约与三条样例](contracts/v1/README.md) 已交付，`make contracts` 校验结构与关联；不代表真实服务和 Hub 已通过验收。

## 三道闸

| 闸 | 判据 | 为什么 |
|---|---|---|
| `check_no_kernel_import.py` | import 闭包不得触达 `kernel.*` / `unicare_sdk.*` | "是库不是服务"不足以判定可依赖。`unicare_sdk.data.multi_tenant.*` 看着像可移植库，实测 6 个文件全部反向 import kernel |
| `check_template_overlay.py` | base 可解析、overlay 可解析且不触碰禁止操作、叠加后锁定字段仍在且仍必填 | 医院改了模板，不该把安全性改没。绝对判定，不设 `max_issues` 基线 |
| `check_prompt_hash.py` | prompt 文件哈希 == manifest | prompt 改了而版本号没改，等于悄悄换了一台机器的行为 |

## 设计里几个反直觉的地方

**被拒的 patch 是丢弃，不是降级填入。** 一个空字段会被 QC 拦下来让医生补说一句；
一个编出来的字段可能被签字后写进病历。

**抽取器不许润色。** 它越"写得好"，evidence 锚定丢的越多。润色是 composer 的活，
而 composer 又被 token 子集校验锁死在"只能复述 draft_state"。

**硬约束规则不可关闭；QC 规则自己崩了，按不通过处理。** 静默放行是最坏的失败形态。

**假红比真红危险。** 它会让人回滚一个正确的改动。所以闸的判据都写成绝对判定，
不留"允许错几条"的基线 —— 基线会随时间静默膨胀。

初次 final 的自动抽取与发布入口：参见 [Worker 实现与运行](docs/WORKER-IMPLEMENTATION.md)。支持租约、有限重试与取消后拒绝迟到结果；真实模型质量、HTTP 和设备链路仍待验证。
