# Clavis 0.17.0 原生语音与后台任务

## 用法

旧版 `voice-live` 和 `voice-stream` 仍使用 16 kHz 输入。新增的 `voice-live --native` 在同一条长连接上传麦克风音频和接收模型音频，双向均为 24 kHz、单声道、16 位小端 PCM。语音服务直接看到原始音频，Clavis 使用最终转写做路由，发起对话回复时保留原始音频作为模型输入。无需本地 TTS。服务端等待转写完成才决定是否打断，转写和意图分类延迟都会影响响应时间。

从 Linux 预编译包根目录开始。机器需要 PulseAudio 或 pipewire-pulse，并提供 /usr/bin/pactl 和 /usr/bin/pacat。建议先用耳机。原先的实验性 AEC 只适用于旧采样率。

```bash
umask 077
cp -n agent.example.json voice.json
export CLAVIS_AGENT_CONFIG="$PWD/voice.json"
export CLAVIS_AGENT_STATE="$(mktemp -d)"
```

在 voice.json 中保留 `realtime.enabled=true`，把 `voice.enabled` 和 `voice.native.enabled` 设为 true。按实际供应商修改语音模型、音色、转写模型和连接地址。示例使用名为 OPENAI_API_KEY 的环境变量。请在启动守护进程前由本地密钥管理器注入。只允许 WSS 或回环 IP 上的 WS，URL 不能附带认证信息、查询参数或片段。运行时添加 model 参数，密钥仅通过 Authorization 请求头传递。启动原生模式会持续发送麦克风数据，直至停止或断开。启用本地唤醒词、日期或时间确认的实例必须继续使用旧通道，配置检查拒绝同时启用原生模式。

```bash
./bin/clavis-agentd --check
./bin/clavis-agentd &
pid=$!
./bin/clavisctl voice-devices
./bin/clavisctl voice-live --native
kill "$pid"
```

用 Ctrl+C 结束语音客户端。要交给后台执行，先在配置中启用支持函数调用的 models.providers，并设置 voice.native.routing 和 voice.native.allowed_tools。重启后运行 `./bin/clavisctl voice-live --native --auto-route`。两处都要开启。用示例白名单可尝试说“后台执行，列出工作区文件”。监控终端中的 task.event 和 task.done，必要时通过现有审批入口确认。后台结果只返回已认证的客户端，不自动回传给语音服务，也不会自动朗读。

| 路由设置 | 行为 |
| --- | --- |
| off | 只进行语音对话和播报控制。默认关闭自动派发 |
| rules | 根据明确的中英文任务口令派发。支持“后台执行”“补充后台任务”“后台任务状态”“取消后台任务” |
| model | 先使用规则。其余最终转写可发给配置的文本模型，分类请求只含转写和后台忙闲标志，不携带工具或完整历史 |

“嗯嗯”“我在听”等短回应不打断输出。“停止播报”只中止当前语音回复。“取消后台任务”只作用于说话开始时仍在运行、执行决定时 ID 仍匹配的任务。新任务不能替换正在执行的任务。模型仅可建议继续听、对话、派发或修订，不可取消。派发和修订的最低置信度为 0.90，继续听为 0.75。分类超过 1200 毫秒、超过每分钟 16 次、格式异常或低置信度时回到普通对话。分类器不能重写原指令，执行器仍检查白名单、审批、规划预算与完成证据。

## 宿主协议

连接经过鉴权的 /v1/realtime，等待 session.ready 中的 native_available。原生会话独占该连接的前台音频，开始前须结束现有前台、录音和正在执行的委派任务。

```jsonl
{"type":"native.start","auto_route":true}
```

收到 native.started 后才发送二进制音频。建议每帧 960 字节，即 20 毫秒。每帧须有完整采样且不超过 24000 字节。上游须支持 Realtime 事件、semantic_vad、手动生成回复、输入转写及响应 metadata 回传。客户端按以下规则处理事件。

| 事件 | 宿主行为 |
| --- | --- |
| native.speech_started | 记录输入项。保留当前播放队列 |
| native.transcript、native.route | 显示最终文字与路由。部分转写不触发工具 |
| playback.started | 记录 item_id，开始接收二进制音频 |
| native.response_done | 模型已结束本次输出，本地仍可能有未播放音频 |
| playback.stopped、native.stopped | 清空旧音频和设备队列。后者同时结束原生通道 |
| native.route_rejected | 任务已变化或不可用。不会自动改派到另一个任务 |

按实际播放进度发送累计单声道采样数。下例在 24000 Hz 下对应已播 500 毫秒。

```jsonl
{"type":"native.played","item_id":"对应的输出项","samples":12000}
```

只有当前项允许单调递增且不超过已发送量的回执。换话题时，服务端撤销旧响应并用已确认进度截断上游对话音频。没有回执时从零截断。Linux 客户端用提交给 pacat 的数据量扣除预留缓冲来估算，存在误差。对接有硬件时钟的宿主时请直接报告真实进度。客户端可发 playback.stop 静音，native.stop 退出原生通道，stop 同时停止后台。关闭连接会触发现有会话清理。

## 源码对照和限制

- [Codex Realtime WebSocket](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/codex-api/src/endpoint/realtime_websocket/methods.rs) 中的音频追加、音频增量与后台交接，对应 [Clavis 会话](../src/realtime/native.rs)。Clavis 只识别受限控制事件，语音端无直接执行权限。未移植完整的 Codex App Server 事件集。
- [AmphionLive 语音提供器](https://github.com/AmphionTeam/AmphionLive/blob/d6449ca0e294faed218eaa26c7e5897a77f2cc08/harness/provider/realtime/src/provider.ts) 与[委派决策](https://github.com/AmphionTeam/AmphionLive/blob/d6449ca0e294faed218eaa26c7e5897a77f2cc08/harness/provider/amphionlive1/src/delegation-route.ts) 提供了语义 VAD 和路由思路。[Clavis 路由](../src/realtime/native/route.rs) 采用独立的中文规则、受限模型输出和任务 ID 校验。未集成 AmphionLive 专用模型权重、训练、WebRTC、受保护语音结尾或桌面控制。
- 这里交付的是 Rust 实时模型客户端、任务调度和设备桥接。语音模型由兼容服务提供。语音转写可能误识别，建议使用最小只读工具白名单，避免将敏感内容送往未经批准的服务。尚未用付费端点、真人麦克风和远场扬声器做效果验收。

[双端 WebSocket 测试](../tests/duplex/native.rs) 用本地可控服务验证协议和真实守护进程。运行 `cargo test --locked --test daemon duplex::native`。这些测试不衡量语音模型的听懂率、真实打断延迟或声学回声消除效果。

在已安装 PulseAudio 工具的 Linux 上，另可运行下面的设备测试。测试只启动私有虚拟设备，不使用默认麦克风。

```bash
cargo test --locked --test daemon private_pulse_native -- --include-ignored
```

测试在握手前检查没有打开录音流，之后用虚拟输入注入音频，检查每帧为 960 字节，并在输出回执出现后中断旧音频，验证后续音频可以播放且退出时没有遗留设备流。
