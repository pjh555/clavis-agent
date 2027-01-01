# 纯对话的增量语音合成

适用于需要尽快听见回答、又希望随时打断的实时客户端。用户说话时，半句转写和候选回答不会触发播报。收到有效最终转写或文字消息，且运行时确认该回合没有工具和计划后，才允许把模型增量文字提前送给合成服务。

## 启用方法

需要 Flite 时，使用[本机语音](offline-speech.md)中的合成配置。下面以 HTTP 合成服务为例。

合并下列字段到已有配置。请换成实际提供 PCM 接口的服务，模型也需启用流式输出才能观察到首句提前返回。语音服务只能使用 HTTPS 或回环 IP 的 HTTP 地址。令牌可通过 `voice.tts.api_key_env` 指定环境变量提供。

```json
{
  "realtime": {"enabled":true, "port":8766, "streaming_tts":true},
  "voice": {
    "enabled":true,
    "tts": {
      "endpoint":"http://127.0.0.1:8090/v1/audio/speech",
      "model":"your-tts",
      "voice":"your-voice"
    }
  }
}
```

使用已认证的 `/v1/realtime` WebSocket。`session.ready.streaming_tts_available` 表示服务端是否开启此选项。每个请求仍需指定 `streaming_tts=true` 和 `output="pcm"`。可以用以下文字消息验证。

```json
{"type":"text","text":"请用三句话介绍西湖","discussion_only":true,"output":"pcm","streaming_tts":true}
```

语音客户端把同样的三个开关放在 `speech.start` 或 `audio.start` 上。例如使用客户端转写时，以实际收到的 `utterance` 代替示例中的 1。发送 `speech.final` 之前服务端不会向合成接口提交这段话。

```jsonl
{"type":"speech.start","discussion_only":true,"output":"pcm","streaming_tts":true}
{"type":"speech.partial","utterance":1,"text":"请介绍"}
{"type":"speech.final","utterance":1,"text":"请介绍西湖"}
```

- 建议使用 `discussion_only=true`。运行时检查合并后的实际工具范围，显式的空工具列表也可以满足要求。若有规划、附件动作、可用工具，或服务端和客户端任一方没有开启增量合成，PCM 输出等待任务成功后才提交正式回复。审批、失败消息和工具中间说明不会提交给合成服务。
- 合成接口按段接收 JSON 中的 `model`、`voice`、`input` 和 `response_format="pcm"`。响应内容须为 24 kHz 单声道有符号 16 位小端原始 PCM。使用流式 HTTP 响应可边合成边返回音频。每段发起一次 HTTP 请求，供应商可能逐次计费。
- 模型每个增量内部也会拆分句子。较长短语遇到逗号等停顿可提前发送。未完成的文本缓冲约 220 毫秒后，若至少有 8 个非空白字符，会尽量在词或中日韩字符边界提交。该值只控制等待更多文字的时间，不包括模型、合成、网络和播放延迟。
- 每回合最多提交 16 段、2,048 个字符，PCM 总量最多 90 秒。文本队列最多 8 段，队列已满时未提交的文字会合并。合成时最多预取下一段，按原顺序发送，后一段不会抢占前一段。超过语音额度时界面仍可展示完整文字。
- 每段 `playback.started` 后接收二进制 PCM 帧，每帧最多 4,096 字节，保持 16 位采样对齐。JSON 进度事件可能穿插出现。以 `playback.finished` 判断单段结束，`ok=false` 时本回合停止继续合成。`response.done` 表示文字执行结果，全部播报清空后才收到 `turn.done`。
- 收到 `turn.cancelled`、`speech.started`、`response.interrupted` 或 `stopped` 时，客户端需立即清空播放器未播放的音频。模型输出中途失败也可能收到 `response.interrupted`。已听到的语音无法撤回。已提交的合成请求可能仍被服务商处理。要求先验收整个结果时，请保持 `streaming_tts` 关闭。

## 回环验证

```bash
cargo test --locked --test daemon duplex::stream_tts
cargo test --locked --lib realtime::turn
```

测试启动真实守护进程和本机模拟模型、合成接口，阻塞模型最后一段和首个合成请求的尾部。通过真实 WebSocket 验证模型结束前已收到 PCM、预取一段、顺序、打断、改向、错误清理、工具审批以及两侧开关。测试不依赖麦克风与云端密钥，不能推导真实设备的端到端延迟。
