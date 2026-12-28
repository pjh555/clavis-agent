# Clavis 全双工桌面会话

实时模式允许在模型输出、语音播报或等待工具返回时继续收音和接收命令。它复用已有 AIF 工具权限、审批、资源锁和操作日志。原有 HTTP、SSE、AIP 和单次语音接口仍可使用。全双工入口是单独的本地 WebSocket。

## 启动

1. 在仓库根目录执行 `python3 -m pip install -e .`。需要 Python 3.11 以上和 websockets 15 以上。保持原有模型供应商设置。若使用现有虚拟环境，请在同一个环境内运行客户端和守护进程。
2. 将下列字段合并到 `~/.config/clavis/agent.json`，保留已有配置和密钥。也可以用 `CLAVIS_AGENT_CONFIG` 指定文件。实时监听器默认关闭，修改开关或端口后需重启守护进程。
3. 在桌面会话中运行 `python3 clavis-agentd.py`。若已经交由服务管理器启动，重启现有实例即可。另开一个终端执行 `python3 -m aif.realtime.client`。端口有变化时附加 `--port 端口号`。
4. 看到 `session.ready` 后可直接输入中文或输入 `/ping` 测试。麦克风与桌面订阅初始都关闭。先用文本即可验证双向收发。

```json
{
  "realtime": {
    "enabled": true,
    "port": 8766,
    "narrate_tools": false
  },
  "voice": {
    "enabled": true,
    "auto_speak": true,
    "stt_engine": "vosk",
    "tts_engine": "espeak",
    "tts_voice": "zh-cn",
    "vad_threshold": 500,
    "vad_silence_ms": 450
  }
}
```

连接地址为 `ws://127.0.0.1:8766/v1/realtime`。服务只绑定回环地址，拒绝带 Origin 的浏览器连接，总是验证 `X-Clavis-Token`，即使旧 HTTP 接口关闭鉴权也一样。客户端从 `$CLAVIS_AGENT_STATE/api-token` 读令牌，默认路径是 `~/.local/state/clavis-agent/api-token`。请勿把令牌发到聊天中。默认同时只接受一个连接，最长一小时。

## 交互

| 客户端输入 | 效果 |
| --- | --- |
| 一行文字 | 发起新一轮，撤销尚未完成的上一轮 |
| `/audio.start` | 启动连续麦克风输入，按配置自动播报。检测到插话就停播并发出取消信号 |
| `/audio.stop` | 结束当前音频会话，关闭录音 |
| `/watch` | 订阅前台 Niri 窗口变化 |
| `/watch qtquick settings` | 订阅 [Qt Quick 桥](qtquick-bridge.md) 中名为 settings 的子树。部署时应同步更新 AgentTree.qml |
| `/watch atspi pid:123` | 按 PID 订阅 Linux 无障碍树，也可使用唯一完整应用名 |
| `/watch windows --screen` | 同时在本机比较屏幕缩略图，发送变化比例与区域。控件订阅也支持附加此参数 |
| `/unwatch` | 停止订阅并清空当前观察上下文 |
| `/stop` 或独立说出“停”“停止”“暂停” | 中断当前回合，清除排队的播报，撤销本连接仍待审批的操作。保留已启动的收音和观察 |
| `/quit` | 断开连接，关闭本会话的设备和订阅 |

查看设置的例子。先按[示例说明](qtquick-bridge.md)启动 Quickshell，并在启动守护进程的环境中设置示例输出的 `CLAVIS_QS_PATH`。输入 `/watch qtquick settings`，手动切换“毛玻璃效果”，检查 `ui.delta` 的 `checked` 是否变化。接着询问“当前毛玻璃开关是什么状态”。如果需要修改，由用户在示例窗口开放短时写权限，再使用代理的审批流程。麦克风里的“确认”不能代替高风险任务的文字审批。

## 语音与隐私

- 录音使用 PulseAudio 或 PipeWire 的 Pulse 兼容服务和 `parecord`。实时本地识别使用 Vosk，模型目录和动态库分别由 `CLAVIS_AGENT_VOSK_MODEL`、`CLAVIS_AGENT_VOSK_LIB` 指定，沿用原代理的路径。示例合成使用 `espeak-ng`，播放优先使用 `paplay`。没有本地语音依赖时，仍可进行实时文字交互和桌面订阅。
- 仅显式设置 `voice.stt_engine` 为 `deepseek` 才会将录音提交给已配置的云端识别接口。该模式在一句结束后识别。插话检测始终在本地运行。语音合成沿用原引擎选择，`auto` 可能选用已配置的云端合成。希望仅用本地朗读时请保留 `espeak`。
- 麦克风采用 16 kHz、单声道、20 毫秒一帧。连续三帧超过能量阈值时触发插话。60 毫秒是检测门槛，设备缓冲、环境噪声和系统调度会影响实际停播时间。程序请求系统回声消除，效果取决于音频服务。推荐使用耳机，或将 `voice.source` 设为已经配置好回声消除的输入源。
- 语音转写文字、当前窗口标题和少量控件标签可能随任务进入已配置的模型。被动监听过滤输入框内容。屏幕变化检测用 `grim` 读取低分辨率帧，只在内存比较，事件不含图像。用户另行请求的主动截图工具仍按原有规则执行。
- 屏幕摘要要求 `computer_control.enabled`、`allow_windows`、`allow_translate` 和 `translation.enabled`。界面标签只作为不可信数据。观察事件不能作为动作凭证，修改控件仍需新鲜的 `desktop_ui_tree` 快照和 `desktop_ui_action` 审批。

## 协议和取消语义

命令为 JSON 文本帧。客户端也接受原始 JSON。

```json
{"type":"watch","backend":"qtquick","target":"settings","interval_ms":500,"max_nodes":300,"screen":false}
```

```json
{"type":"text","text":"查看当前界面，解释这个开关的作用"}
```

```json
{"type":"stop"}
```

事件带有递增的 `seq`、连接标识 `session_id` 和回合标识 `turn_id`。工具进度仅包含名称、标识及结果状态。推理文本、工具入参和原始工具返回值不作为进度推送。

- `speech.started`、`speech.partial`、`speech.final` 表示语音输入。模型通过 `response.delta`、`response.done` 输出。按标点和长度分句合成，完整子句到达即可播放，不必等整段回答生成。没有增量输出的模型在回复完成后播报。
- `tool.start`、`tool.result` 表示工具进度。`realtime.narrate_tools` 可让代理简短播报常用的桌面步骤。`playback.started` 和 `playback.finished` 标记每段播报工作。全部排队播报结束后发送 `turn.done`。
- `turn.cancelled` 标记撤销的回合。`stopped` 确认取消信号已设置，不能撤销已经交给系统的点击、写入或外部请求。待审批任务的撤销结果另发 `approval.revoked`。晚返回的模型消息不会再次播报或追加到新会话历史。
- `watch.started` 和后续观察事件由 `watch_id` 关联。控件首次推送 `ui.snapshot`，后续 `ui.delta` 以 `base_revision` 为基准，携带增删、更新及必要的节点顺序。默认每 500 毫秒采样，间隔范围 100 至 60000 毫秒。只在状态变化时发布。检测到 `dropped_before`、`stream.gap` 或版本不连续时应重新订阅。
- 空闲连接不会启动会话专用的推理或音频工作线程。第一条输入启动推理，打断已被接手的回合时按需启用第二个推理线程。若两条旧请求都阻塞，新请求只保留最新一条，等任一线程返回后继续。收音、控制命令和观察保持独立。开麦后才启用音频处理，回答中途开麦仅朗读之后的内容。关麦后释放音频工作线程。外部服务的在途调用可能继续到超时。

## 验收

```bash
bash scripts/check-realtime.sh
bash scripts/check-desktop.sh
```

第一项检查使用模拟 PCM、音频设备和本机模型，测试真实 AIF、WebSocket 与 HTTP 流。基准脚本测量客户端发出停止命令到收到确认的时长。第二项运行 Qt Quick 控件测试，依赖 Qt Test 和 PySide6，安装方法见[桌面说明](desktop-runtime.md)。

实机验收时，打开收音并让代理朗读一段长回答。在它说话时提出另一个问题，再说“停”。检查旧播报不再恢复、后续工具不执行，并验证 `/ping` 仍收到 `pong`。断开连接后确认录音停止。
