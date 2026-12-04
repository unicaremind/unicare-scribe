# 冻结后的文档对账

> **当前入口（2026-09-29）**：本页保留冻结批次记录。最新静态核对见[设计与实现对账](DESIGN-REVIEW-2026-09-29.md)，运行入口和适用范围见[文档导航](README.md)。下表中的“尚未交付”不代表当前源码状态。

> **2026-09-20 · F1.1 补充**：F1.1 已按用户本轮决定更新 [基线](BASELINE.md)；统一入口为 [首版规格](MINIPROGRAM-V1-SPEC.md)。下表保留 F1 历史批次状态，不代表当前代码清单；新增专业 QC、录音和语音修改契约仍待实现。

2026-09-12。用户已批准冻结 [F1 基线](BASELINE.md)。原对账保留在 [历史记录](history/DOCUMENT-RECONCILIATION-before-freeze.md)，其中“已拍板”仅代表此前批次，不再作为当前范围。

| 议题 | F1 结论 | 当前文档 |
|---|---|---|
| 进程 | 同仓同镜像，ASR gateway + Core，同机起步 | ARCH §2.1、CODE-DESIGN §1.1 |
| 成文/QC | 一次抽取、确定性渲染、规则 QC；独立模型 Composer/常规 LLM QC 延期 | V1 §1/§5 |
| 患者与历史 | assistant 无患者档案/local_subject_id；90 天历史方案延期 | ARCH §0.3.2/§1.0.4 |
| 生命周期 | draft 创建起 24h，派生数据继承上限；音频最长 30 分钟且不超过任务期限 | BASELINE §5、V1 §8 |
| 哈希 | body_hash 为完整正文，output_hash 为实际输入字节；设备验证后才 START | V1 §4/§6、CODE-DESIGN §3 |
| Schema | 四份 Schema + 三条样例 + 离线校验已交付；DTO/完整 OpenAPI 尚未交付 | IMPLEMENTATION-PLAN |
| 实现状态 | 83 条测试含 15 条契约反例/制品检查；闭环待实现/验收 | IMPLEMENTATION-PLAN |

旧版 ARCH 的讨论过程和 §17 历史代码记录不定义当前产品入口；后续新增需求进入待办，范围变更按 BASELINE 的流程记录。历史仿真包不作为当前 golden。
