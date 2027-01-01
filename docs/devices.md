# 无图形界面的全双工语音设备

`clavisctl voice-live` 在本机终端持续收音并播放回复。使用 Linux 的 PulseAudio 或 PipeWire 的 `pipewire-pulse` 兼容服务，需要 `/usr/bin/pactl` 和 `/usr/bin/pacat`。守护进程无需连接桌面会话。设备选择只来自启动客户端时的命令行和当前音频服务。

## 先检查设备

在运行音频服务的用户会话中执行以下命令。它只列出设备，不打开录音或播放流，也无需启动 Clavis 守护进程。

```bash
./bin/clavisctl voice-devices
```

输出一行 JSON。`sources` 为可选输入，`sinks` 为可选输出，`default_source` 和 `default_sink` 是当前默认设备。`pacat_available` 表示播放和录音程序是否已安装且有执行权限。客户端沿用当前用户的 PulseAudio 环境，包括 `PULSE_SERVER`。如需音频留在本机，请确认该服务指向本机。

## 开始和停止

1. 按[连续语音配置](realtime.md#连续语音输入与输出)或[离线语音配置](offline-speech.md) 配好语言模型、识别和合成后端。启用 `realtime.enabled` 与 `voice.enabled`。使用 Vosk 时配置 `voice.vosk` 并启用 `realtime.streaming_asr`。如果希望模型生成时就开始播放，还需开启 `realtime.streaming_tts` 和模型流式输出。
2. 用 `./bin/clavis-agentd --check` 检查配置，再启动 `./bin/clavis-agentd`。另开终端使用相同的 `CLAVIS_AGENT_CONFIG` 和 `CLAVIS_AGENT_STATE`。
3. 戴上耳机，确认可以持续录音后，运行 `./bin/clavisctl voice-live` 使用当前默认输入和输出。也可以从设备列表中指定一对实际的名称。下面用示例名演示参数顺序。

```bash
./bin/clavisctl voice-live alsa_input.usb-00.analog-stereo alsa_output.usb-00.analog-stereo
```

输入名以 `.monitor` 结尾时可能录到桌面播放的内容，默认模式会拒绝此类输入。只有显式提供输入、输出设备名才会选用它。设备名必须与相应列表中的名称匹配。设备名前可以加 `--aec` 开启[本地声学回声消除](echo.md)，不能追加音频工具参数。

按 **Ctrl+C** 结束采集和播放。语音中的“停止”可以中断当前回答，连接仍会继续监听。断线、服务出错或音频进程提前退出时，客户端清理设备并退出。再次使用时需重新启动命令。

## 数据流与打断

- 通过本地守护进程的令牌认证并收到匹配的 `audio.started` 后，客户端才会启动录音和播放。它发送 16 kHz 单声道 PCM16LE，接收 24 kHz 单声道 PCM16LE。会话固定为 `discussion_only=true`，不向模型开放工具。
- 事件写入标准错误，其中可能含有转写和回复。守护进程会按配置把话音片段交给识别服务、把文字交给语言模型和语音合成服务。请确认这些服务的数据处理范围。客户端不保存录音。
- 采集与播放独立读写。收到 `speech.started`、`turn.cancelled`、`response.interrupted` 或 `stopped` 时，客户端丢弃排队的旧音频。若已写入播放管道，它会终止旧播放器并新建播放流。音频服务或硬件已接收的少量采样可能仍然可听。请求的 40 毫秒缓冲时长不代表实际端到端延迟。
- 播放队列上限为 90 秒。超出上限、输出格式错误、连接阻塞或设备消失时，检查标准错误。若扬声器回声触发打断，可尝试 `./bin/clavisctl voice-live --aec` 或改用耳机。已使用系统回声消除输入时，建议关闭客户端滤波。
- 已有音频采集程序或希望用文件测试时，可继续使用 `clavisctl voice-stream` 的标准输入和标准输出管道。

## 无硬件验证

```bash
cargo test --offline --locked --test daemon duplex::voice_pipe
cargo test --offline --locked --test daemon duplex::devices -- --include-ignored
```

第二条命令包含默认跳过的设备集成测试，需要同时安装 `/usr/bin/pulseaudio`、`/usr/bin/pactl`、`/usr/bin/pacat`。测试在回环地址启动独立 PulseAudio 实例，只加载两个虚拟输出和本机通信模块，使用私有临时目录。测试通过真实客户端和模拟 WebSocket 服务验证双向 PCM、打断积压的旧播报、切换新播报及退出后流已关闭。第一条命令另行验证真实守护进程与模拟识别、模型和合成端点的交互。另有一次完整的设备集成测试，真实客户端经私有虚拟输入把采样送到真实守护进程，模型暂停时确认首句已抵达第二个虚拟输出，模型恢复后确认第二句和回合结束。所有测试均不使用物理麦克风、扬声器或云端账号。
