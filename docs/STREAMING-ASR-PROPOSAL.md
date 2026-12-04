# 边说边转（流式转写）方案与技术验证

状态：技术验证（适配器 + 冒烟脚本已就绪，尚未接入录音流程）。需用真实密钥跑冒烟后再决定是否实施。

> 2026-09-29 设计补充：流/文件兜底须遵守待实现的 [ASR 恢复状态机](ASR-RECOVERY-DESIGN.md)。下文“任何流式失败都走整段兜底”不适用于调用结果未知或 final 回执丢失；先查询持久任务。长连接不扩大 F1.1 的单次 60 秒采集范围；模型间字符相似度仅是诊断指标，正确性须对照人工参考转写与关键事实。本文时间估计与平台/供应商协议仍待实测核验。

## 现在的等待从哪来
医生点停止 → 上传整段 WAV（1–3 秒）→ ASR 排队 + 整段识别 qwen3-asr-flash（约 3–8 秒/分钟音频）→ 抽取整理。
“先出原文”已让医生在抽取期间先读原文，但**停止 → 看到原文**这段仍需上传 + 整段识别。

## 目标
医生说话时就看到文字；点停止后约 1 秒内拿到完整原文，抽取立即开始。

## 协议（qwen3-asr-flash-realtime，WebSocket）
- 连接：`wss://…/api-ws/v1/realtime?model=qwen3-asr-flash-realtime`，头 `Authorization: Bearer <key>`、`OpenAI-Beta: realtime=v1`。**北京地域的确切地址需在百炼控制台确认**（文档示例为工作空间专属域名；冒烟脚本 `--endpoint` / `SCRIBE_ASR_REALTIME_URL` 可配置）。
- 客户端：`session.update`（pcm、16 kHz、`input_audio_transcription.language`、`corpus.text` 作为热词上下文、`turn_detection: server_vad`）→ `input_audio_buffer.append`（base64 PCM16，约 100 ms 一块）→ `session.finish`。
- 服务端：`…transcription.text`（`text` 为已确定前缀、`stash` 为可能修正的后缀，实时预览 = text + stash）、`…transcription.completed`（每个 VAD 分句的最终结果）、`…failed`、`error`、`session.finished`。
- 非 VAD（手动提交）模式单次累计音频建议不超过 60 秒；server VAD 模式按停顿自动分句，适合长口述。

## 已完成（本次）
- `adapters/transcription/realtime.py`：`RealtimeTranscriber.session(context, on_partial)` → `send(pcm)` / `finish()`；分句按出现顺序拼接；任一分句未完成、错误、空结果都明确报错，不静默截断。
- `tests/test_realtime_asr.py`：模拟服务端协议的单测。
- `scripts/smoke_dashscope_realtime.py`：同一段 WAV 按实时速度流式发送，并用现在的整段接口再识别一次，输出：停止后等待时间（实时 vs 整段）、首个实时文字时间、两份原文及字符相似度。已对本地模拟服务端跑通（真实 websockets 库）。

## 需要你用真实密钥验证（半小时）
```
python scripts/smoke_dashscope_realtime.py 口述样例.wav --context "阿莫西林、上呼吸道感染"
```
用 5–10 段模拟口述（非真实患者，含药名、数字、否定句），看：
1. 停止后等待：实时是否稳定 ≤ 1 秒（整段通常 3–8 秒，还不含上传与排队）。
2. 准确度：相似度 ≥ 95%，药名、剂量、否定词不比整段差。注意整段接口关闭了 ITN（“三天”不转“3天”），实时接口未见 ITN 开关，要看它是否会把数字改写。
3. 热词上下文 `corpus.text` 是否让药名更准。
4. 价格：按分钟计费是否与整段接近。

## 实施方案（验证通过后，约 4–5 天）
1. **小程序**（1.5 天）：`RecorderManager.start({format:'PCM', sampleRate:16000, numberOfChannels:1, frameSize:4})`，`onFrameRecorded` 把 PCM 块经 `wx.connectSocket` 发到 scribe；录音区实时显示文字。同时在本机保留 PCM，任何流式失败都在停止后拼成 WAV 走现有上传通道（整段识别兜底），口述不丢。
2. **scribe**（2 天）：`/api/drafts/{id}/stream` WebSocket 路由，沿用 HTTP 的令牌认证与录音授权；服务端转发给实时识别（带习惯上下文），节流回传预览；停止后用最终原文直接写入 final（与现在 ASR worker 相同的受信通道）并保存音频，抽取立即开始。服务端音频按 60 秒切段存为多段录音（沿用接续录音的规则），无需前端分段。
3. **网关与配置**（0.5 天）：Kong 路由允许 WebSocket 升级、超时 ≥ 11 分钟；小程序后台配置 socket 合法域名 `wss://<your-gateway-domain>`。
4. **开关**：`SCRIBE_ASR_REALTIME_URL` 为空即走现有整段流程；可按医生灰度。

## 风险
- 实时与整段模型识别结果不同（尤其数字写法），需以验证数据决定。
- 长连接在弱网下更易断；兜底为本机 PCM + 整段上传。
- 服务端要同时维持医生侧与识别侧两条长连接，需限制并发（先按 worker 数量限流）。
