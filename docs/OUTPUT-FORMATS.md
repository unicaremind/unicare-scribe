# 医院输出格式（过渡输出 · 一次粘贴）

目标：医生确认后点一次「确认并复制全文」，在医院 HIS 的病历编辑器里 **Ctrl+V 一次** 就得到符合该院模板的格式，不用再逐项粘贴或手工调整标题。

## 只改版式，不改内容
格式只能改：标题样式（`主诉：` / `【主诉】` / `主诉: `）、标题文字、段间空行、同一标题下多条合并（可编号 `1.` `2.`）、用药属性是否紧凑写成一行（`阿莫西林胶囊 0.5 g 每日三次`）。
事实文字逐字复制，不增、不删、不改写；段落顺序仍由模板（RenderPolicy）决定。单测逐条断言每条事实原文都在输出中。

## 绑定与审计
- 格式随剪贴板设备的 `profile_version`（`his:<id>@<版本>`）走；prepare 与 confirm 用同一格式重新渲染并比对 output_hash。
- 修改格式必须升版本号（`@2`）：旧设备的确认仍按旧格式可复核；服务端不再认识的格式直接拒绝，不会退回别的版式。
- 医生看到并复制的就是确认过的这段文字。

## 配置
`SCRIBE_OUTPUT_FORMATS_FILE=/etc/scribe/output-formats.json`（或 `run_core.py --output-formats`），示例见 `templates/output-formats.example.json`：
- `formats`：`"<id>@<版本>"` → 格式定义（字段：name、heading、section_gap 0/1、merge、numbering、join `；，、 `、medication labeled/compact、labels）。
- `workspaces`：工作区 UUID → 格式；未映射的工作区用默认格式（与病历正文一致）。
- 可改名的标签：各字段键、`diagnosis`、`plan`（处置类统一标题）、`medications`（用药行标题）。

## 上线一家医院
1. 拿到该院 HIS 门诊病历模板截图（标题写法、顺序、诊断/处理是否编号）。
2. 写格式，先用测试工作区在该院 HIS 里粘贴验证。
3. 映射到该院工作区；bootstrap 的 `clipboard_output.format` 会带出格式名，前端显示“输出格式：xxx”。
