# Rust 全双工会话

中文输入可使用[普通话识别与唤醒](mandarin.md)。启用唤醒限制后，收到 `speech.detected` 时保留已有回复，等待最终转写确认。

同一个 WebSocket 连接可以同时接收用户输入、模型增量、工具事件、后台规划和合成语音。前台负责对话，后台可独立执行一个委托任务。协议处理、语音活动检测、外部转写接入、分句、调度和取消均由 Rust 实现。使用文本或外部转写时无需音频设备。

## 连接

在配置文件中打开 `realtime.enabled`。连接 `ws://127.0.0.1:8766/v1/realtime`，端口以 `realtime.port` 为准。使用本地 `X-Clavis-Token` 或 Bearer 令牌，不带 Origin。一个守护进程同时服务一个实时连接，每次连接最多持续一小时。握手成功后收到 `session.ready`，消息携带 `session_id`、递增的 `seq` 以及前台 `turn_id`。后台事件另有 `task_id` 和 `thread_id`，按这两个字段关联。

以下示例可以在 `clavisctl realtime` 中逐行输入。第一条只访问本地服务，后几条需要配置模型。要接收或发送二进制音频，请使用 WebSocket 客户端。

```jsonl
{"type":"text","text":"/status"}
{"type":"task.delegate","text":"查找项目内的会议记录并整理待办清单","allowed_tools":["list_files","search_files","read_file"]}
{"type":"task.status"}
{"type":"text","text":"解释一下如何划分任务优先级","discussion_only":true,"output":"client"}
{"type":"ping"}
{"type":"stop"}
```

## 前台和后台

| 客户端消息 | 行为和服务端响应 |
| --- | --- |
| text | `text` 为用户请求。替换前台回合并撤销旧回合的待批项。普通对话可调用已授权工具。传 `planning:true` 启用规划 |
| steer | 传入 `turn.started` 的 `task_id` 和新 `text`。当前回合采样时可追加要求。自主规划的工具组执行中也能接收改向，当前组执行完成后跳过尚未派发的步骤，再按新要求规划。收到 `response.interrupted` 时清掉旧草稿和排队语音 |
| task.delegate | 传入 `text`，默认 `planning:true`。返回 `task.delegated`。执行中以 `task.event` 封装模型、计划、工具和审批消息，原始消息在 `event` 字段 |
| task.steer | 以后台 `task_id` 和 `text` 修正该任务，接收时机与前台 `steer` 一致 |
| task.status | 查询最近一次委托的数据库状态。等待批准的委托可在 HTTP 端批准、拒绝或取消 |
| task.stop | 只停止委托。建议携带当前 `task_id`，过时的 ID 会被拒绝 |
| stop | 终止前台、委托、转写和播报，撤销两条会话的待批项，清除临时上下文，返回 `stopped`。监听模式保持开启 |
| ping | 返回 `pong`，不影响两条执行路径 |

前台会依次报告 `turn.started`、进度事件、`response.done` 和 `turn.done`。出现错误时检查 `error` 和响应的 `status`。前台进度可能包含 `response.delta`、`plan.updated`、`tool.start` 或 `tool.result`。委托的 `task.done` 表示本次事件流结束，实际状态以 `response.done.status` 或 `task.status` 为准。遇到 `waiting_approval`，需要使用原票据通过任务审批接口进行确认，之后可查询 `task.status`。等待期间前台仍可对话。暂停或等待审批的委托需要先恢复、解决或取消，之后才能创建新的委托。

`text`、`task.delegate`、`speech.start` 和 `audio.start` 可指定 `agent_id`、`allowed_tools`、`denied_tools`、`discussion_only` 及 `planning`。前台和委托拥有各自的线程与作用域。更正和最终转写不能扩大最初授予的权限。断线后取消两侧工作。已经交给外部系统的动作无法保证回滚。

## 选取宿主数据

```jsonl
{"type":"context.publish","topic":"jobs","data":{"remaining":2},"ttl_ms":30000}
{"type":"context.list"}
{"type":"text","text":"还有多少任务","discussion_only":true,"context_topics":["jobs"]}
{"type":"context.clear"}
```

发布只更新当前连接的内存。发送任务时通过 `context_topics` 显式选取，服务端把选中的内容标为不可信的用户数据。默认有效期 30 秒，范围 100 至 300000 毫秒，最多 8 个主题。单个主题和选中数据的 JSON 总长度分别不得超过 4096 字节。缺失或过期会拒绝该次请求。过期或清除无法撤回此前已送往模型或存入审批检查点的内容。

## 外部转写与语音打断

当宿主已有语音识别时，先发送 `speech.start`。服务端立刻打断前台执行和播报，分配新的 `speech.started.utterance`。请将下列 1 换成实际收到的编号。

```jsonl
{"type":"speech.start","discussion_only":true,"output":"client"}
{"type":"speech.partial","utterance":1,"text":"帮我"}
{"type":"speech.final","utterance":1,"text":"帮我整理今天的重点"}
```

只有匹配当前语句编号、70 秒内返回的首次最终转写可以开始一个回合。默认只回显中间文字。语音输入不会触发显式 `/tool` 快捷调用。整句“停止”“取消”或“stop”会停止前台和后台。近期已播报的完整语句、静音和常见噪音标签会被过滤。这是文字级回声抑制，麦克风端仍需处理声学回声。客户端收到 `speech.started`、`turn.cancelled`、`response.interrupted` 或 `stopped` 时应立即清空自己的播放队列。

可选的 [日期冲突与口头更正](mandarin.md#日期冲突与口头更正) 由宿主设置 `realtime.mandarin=true` 和 `realtime.confirm_dates=true`。当 `session.ready.confirm_dates=true` 时，半句预判和推测回复都关闭。收到 `speech.date_required` 后应展示确认提示，此句不会启动新回合，无需等待 `turn.done`。下一句需使用新的语句编号。更正成功时 `speech.final.corrects` 指向旧编号，`text` 给出实际提交的内容。

[钟点冲突与口头更正](mandarin.md#钟点冲突与口头更正) 可独立开启。设置 `realtime.mandarin=true` 与 `realtime.confirm_times=true` 后，检查 `session.ready.confirm_times`。半句预判和推测回复关闭，`speech.time_required` 表示此句暂停派发。请展示 `prompt` 与 `choices`，依照 `can_select` 和 `date_conflict` 引导用户选择或重述。更正成功会在 `speech.final` 返回 `time_resolution` 和 `corrects`。

## 0.4 可选的半句语义预判

默认只回显中间转写。若愿意将尚未说完的文字交给已配置的语言模型，请在本地配置中设置 `realtime.preview=true` 并重启。连接时 `session.ready.preview_available` 表示服务端开关。还需在当次 `speech.start` 中显式设置 `preview=true`。使用 `audio.start` 时仅 `source=pcm` 且 `transcriber=client` 接收外部中间文字。单独在 `speech.partial` 中添加开关无效。

```jsonl
{"type":"speech.start","preview":true}
{"type":"speech.partial","utterance":1,"text":"帮我保存这份文档"}
```

请替换 `utterance` 为当前 `speech.started` 分配的编号。半句保持稳定约 180 毫秒后，服务端开启独立预测。示例响应中省略了连接和事件编号。

```json
{"type":"speech.preview","utterance":1,"revision":1,"status":"ready","hint":{"intent":"task","summary":"保存文档","missing":["文件名"]}}
```

客户端只显示与当前 `speech.partial` 回显的 `utterance` 和 `revision` 一致的结果。收到更正、下一句语音、正式转写或中断时应立即清除旧提示。意图可为 `question`、`task`、`correction`、`stop` 或 `unknown`。即使提示是 `stop`，也不能据此执行操作。模型文本为不可信展示数据，正式转写仍单独启动正常回合。

- 预判只发送固定分类指示和本条中间文字。无工具、技能、历史、宿主上下文、代理指令和语音数据。预判请求不会创建任务、审批或写入本机会话历史。独立模型调用可能由已配置的备选端点接收并计费。服务端取消请求无法撤回已经发出的文字。
- 每个连接最多一条预判在途。新转写会撤销旧任务。空文本或超过 1024 个 UTF-8 字节的中间文字不预判。每句最多发出 4 次请求，每条连接滚动 60 秒最多 16 次。超过配额时为 `limited`。请求耗时超过 1.5 秒时为 `timeout`，服务不可用、响应结构无效或含工具调用时为 `unavailable`。这些情况下可继续输入及提交正式转写。

## 0.5 纯对话预生成

如果外部语音识别服务在用户说完前就能给出稳定文字，可以提前生成候选回答。服务端先在内存保留一份结果，正式转写通过核对后才能发送正文和开始播报。未启用时维持原有的回显或语义预判行为。

1. 在服务配置中启用 `realtime.speculative_reply=true` 后重启。连接时检查 `session.ready.speculative_reply_available`。
2. 客户端在 `speech.start` 里同时声明 `speculative_reply=true` 和 `discussion_only=true`。使用客户端转写的 PCM 输入时，也能在 `audio.start` 传入同样的选项。
3. 用本次收到的 `speech.started.utterance` 替换示例编号。建议在有稳定中间结果时发送 `speech.partial`。用户说完就提交 `speech.final`，无需等待预测完成。

```jsonl
{"type":"speech.start","speculative_reply":true,"discussion_only":true,"output":"client"}
{"type":"speech.partial","utterance":1,"text":"为什么下雨后会出现彩虹"}
{"type":"speech.final","utterance":1,"text":"为什么下雨后会出现彩虹"}
```

在正式提交前，服务端最多发出以下状态，不会推送候选回答或合成音频。

```json
{"type":"speech.draft","utterance":1,"revision":1,"status":"ready"}
```

| 条件 | 处理 |
| --- | --- |
| 两端开启，纯讨论，转写稳定 | 约 180 毫秒后请求一次模型。没有工具定义、技能或附件，期间不创建正式任务、审批和历史记录 |
| 返回 `ready` | 在内存保留 5 秒。正式转写与中间文字须逐字节一致，包含标点与首尾空格 |
| 当前句通过噪音、停止指令和回声过滤 | 按普通前台回合获取执行权，重新构造系统指令和会话记录。只有完整模型输入仍一致且工具列表为空时才直接使用候选回答 |
| 文字、历史或系统指令已变化，结果过期或还未完成 | 丢弃旧回答，照常对正式转写请求模型。仅正式回合的回答进入对话历史 |
| 新中间结果、用户插话、停止或断线 | 撤销之前的预测并清除未采用的结果。旧语句编号失效后不能再提交 |
| `limited`、`timeout` 或 `unavailable` | 分别表示超出配额、超时和结果不可用，均不妨碍正常提交正式转写 |

**数据范围与成本**　这个选项会把未定稿的文字、配置的系统和 Agent 指令、当前会话同一 Agent 的可见历史一起发给模型。只有在允许提前发送这些数据时才建议启用。模型服务可能对被取消或最终未使用的请求计费。每次预测最多接收 1024 字节的中间文字，模型输入消息上限 32 KiB，回答上限 4 KiB，单次超时 1.5 秒。与语义预判共用每句 4 次、每连接每分钟 16 次的限额。

预生成不能与 `preview=true`、`planning=true`、`attachments`、`required_checks`、`required_changes`、`required_commands` 或 `context_topics` 同时使用。工具操作仍需要正式提交到具备相应授权的独立回合。此模式不在半句话时主动执行任务或提前出声。

可用 `cargo test --locked --test daemon duplex::drafts -- --nocapture` 运行 WebSocket 测试。计时用例人为给回环模型增加 600 毫秒等待，分别记录预生成耗时、普通提交和候选命中后从 `speech.final` 到 `turn.done` 的等待时间。该测量不含真实麦克风、识别和音频播放。

## 连续语音输入与输出

设备使用见[设备接入](devices.md)。本机英语识别和合成、切换识别后端见[本机语音](offline-speech.md)。回环延迟的测量定义见 [双工基准](benchmark.md)。

要让用户说话时就出现中间转写，并在模型说完前听到第一段回答，可将下方配置合入已有文件。聊天模型还需配置为可用的流式服务。这里假定已在本机部署匹配语言的 Vosk WebSocket 识别服务，以及兼容音频合成接口的 PCM 服务。发布包不含语音模型或服务。

```json
{
  "realtime": {
    "enabled": true,
    "port": 8766,
    "streaming_asr": true,
    "streaming_tts": true
  },
  "voice": {
    "enabled": true,
    "vad_threshold": 500,
    "vad_silence_ms": 450,
    "vosk": {"endpoint":"ws://127.0.0.1:2700"},
    "tts": {
      "endpoint":"http://127.0.0.1:8090/v1/audio/speech",
      "model":"your-tts",
      "voice":"your-voice"
    }
  }
}
```

### 从终端使用

在同一套 `CLAVIS_AGENT_CONFIG` 和 `CLAVIS_AGENT_STATE` 环境中启动守护进程，另开终端连接音频管道。

```bash
./bin/clavis-agentd --check
./bin/clavis-agentd
```

```bash
./bin/clavisctl voice-stream < user-16k.pcm > reply-24k.pcm
```

实时麦克风与扬声器可用 ALSA 的 `arecord` 和 `aplay` 连接。建议先戴耳机，避免将播报重新录入。

```bash
arecord -q -t raw -f S16_LE -r 16000 -c 1 |
  ./bin/clavisctl voice-stream |
  aplay -q -t raw -f S16_LE -r 24000 -c 1
```

输入与输出均为单声道、有符号 16 位小端 PCM，无 WAV 头。输入 16 kHz，输出 24 kHz。JSON 事件单独发送到标准错误，其中包含转写与回复，请按私有数据处理。输入结束时客户端补足静音后等待末句，半个采样点会引发错误。Ctrl+C 断开连接。客户端只进行纯对话，不授予工具权限。

### 与业务客户端集成

在已认证的 `/v1/realtime` WebSocket 上检查 `session.ready` 的 `streaming_asr_available` 和 `streaming_tts_available`。发送下一帧，等待 `audio.started` 后持续发送二进制 PCM。

```json
{"type":"audio.start","source":"pcm","transcriber":"vosk","output":"pcm","streaming_tts":true,"discussion_only":true}
```

- 每个语句使用一个独立的识别连接。VAD 检出连续 60 毫秒语音后，连同起始帧一起按 160 毫秒分块发送，每个采样点只提交一次。最后的短块也会发送。每个连接最多 4 个未答复块，单块响应限时 6 秒，单句限时 55 秒。VAD 音频上限 30 秒。
- 识别端遵循 [Vosk WebSocket 服务器协议](https://github.com/alphacep/vosk-server/blob/master/websocket/asr_server.py)，使用 16 kHz 采样率，依次处理音频块和结束标志。中间文字可以修订，已稳定的分段会保留到整句。只有语句结束且收到完整结果后才能提交正式回合。超时、畸形响应、停止与插话都会使未完成的结果失效。
- 只接受守护进程配置的 WSS 地址或数字回环 IP 的 WS 地址。连接不跟随重定向。支持 `voice.vosk.api_key_env` 引用环境变量。部署时应核对接收音频的服务。Vosk 和 `progressive_asr` 不能同时启用，后者适合只有 WAV 接口的识别端。
- 纯对话且客户端和服务端均启用增量合成时，执行器按短句请求 TTS，可以预取下一段，按原顺序发送 PCM。含规划、工具或待处理附件的回合等待最终确认。详见 [增量合成](stream-tts.md)。
- 自定义客户端应在收到 `turn.cancelled`、`response.interrupted` 或新一轮 `speech.started` 时清空自身播放缓冲。已交给声卡的声音不能撤回。服务端会进行文本回声抑制，Linux 设备客户端可启用[本地回声消除](echo.md)。

可运行 `cargo test --locked --test daemon -- duplex::vosk:: duplex::stream_tts:: duplex::voice_pipe::`，在没有声卡或云端凭据时复测双向流和管道结束处理。

## 兼容模式下用 WAV 获取中间转写

可以直接发送音频，让服务端在说话期间分次识别已有的语音。默认只在句末上传一次完整 WAV。要打开中间识别，请先配置下文的 `voice.enabled` 与 `voice.asr`，设置 `realtime.progressive_asr=true` 并重启。连接时 `session.ready.progressive_asr_available` 反映服务端开关。客户端还要逐次在 `audio.start` 中请求启用。

```jsonl
{"type":"audio.start","source":"pcm","transcriber":"provider","progressive_asr":true,"discussion_only":true,"speculative_reply":true,"output":"client"}
```

示例同时请求了纯对话预生成，需要服务端允许 `realtime.speculative_reply`。只要中间文字时可省略 `speculative_reply`。需要意图预判时可改用 `preview=true`，并在服务端启用 `realtime.preview`。三个服务端开关互相独立。

检查 `audio.started.progressive_asr`。收到 `false` 或没有该字段时按普通整句识别处理。只有 PCM 输入配合 `provider` 转写接受 `progressive_asr=true`。客户端不能为这种输入提交 `speech.partial` 或 `speech.final`。

下面是按时收到一次候选回复时的事件节选，省略了连接编号等公共字段。每次 `speech.partial.text` 都替换同一 `utterance` 的上一版文字，`samples` 表示此次识别覆盖的采样点数。启用预测后用 `revision` 匹配对应结果。

```jsonl
{"type":"speech.started","utterance":1}
{"type":"speech.partial","source":"provider","utterance":1,"samples":12800,"text":"今天几号","revision":1}
{"type":"speech.draft","utterance":1,"revision":1,"status":"ready"}
{"type":"speech.ended","utterance":1,"samples":20160}
{"type":"speech.final","utterance":1,"text":"今天几号"}
```

- 从累计 800 毫秒开始，每新增至少 800 毫秒 PCM 才会尝试一次，仅在有声音且累计不超过 8 秒时发送。每次把句首到当前的音频封装为 WAV，使用原有识别端点。服务端不要求供应商实现流式识别协议。发送含完整短句的单个二进制帧可能只收到最终转写。
- 每连接同时最多一个中间识别，不排队。每句最多 4 次，每连接滚动 60 秒最多 16 次，和语言模型的预判配额分别计算。单次限时 1.5 秒。失败、超时、空结果和相邻重复文字都会被忽略。
- 句末取消在途的中间识别和未完成的预测，完整音频另行识别。只有最终转写通过校验后才能开启该回合、执行工具或播报。仅允许复用此时已就绪、仍有效且文字与上下文一致的纯对话草稿。最终识别失败会返回错误并丢弃草稿。
- `stop`、`audio.stop`、插话和断线会使旧结果失效。已传到识别服务的音频无法撤回。重复上传的语音片段可能产生额外费用，包括已取消的请求。

可运行 `cargo test --locked --test daemon duplex::progressive -- --nocapture`。测试将合成的 PCM 通过 WebSocket 发给本机守护进程，检查回环服务收到的 WAV、半句修订、草稿复用、打断和故障恢复。计时使用即时送入的音频数据和模拟服务，未计入实际说话时间、麦克风及云服务延迟。

## PCM 音频

```jsonl
{"type":"audio.start","source":"pcm","transcriber":"provider","output":"pcm"}
```

收到 `audio.started` 后发送 WebSocket 二进制帧，每帧 1 至 32000 字节，内容为单声道、有符号 16 位小端、16 kHz 的连续 PCM。Rust 会按 20 毫秒重组样本。连续三个热帧触发 `speech.started`，达到静音阈值或 30 秒时触发 `speech.ended`。最后一个音节后要持续发送静音，默认静音尾长约 450 毫秒。发送 `audio.stop` 放弃未完成的转写并关闭该输入。

| 字段 | 值及作用 |
| --- | --- |
| transcriber | `client` 为默认值，由宿主在 `speech.ended` 后提交 `speech.final`。`provider` 把单句 WAV 交给配置的识别服务。`local` 使用配置好的 whisper-cli。`vosk` 通过 WebSocket 发送连续 PCM 块 |
| output | `none` 不播报。`client` 在 `playback.started.text` 返回可直接合成的短句。`pcm` 调用配置的语音合成服务，按二进制帧返回音频 |
| source | `pcm` 使用客户端音频。省略时使用可选的本机麦克风，需要 parecord、whisper-cli 和 voice.whisper_model。开启 voice.auto_speak 可使用 espeak-ng 本地播报 |

服务端合成时，`playback.started` 指明 `format=pcm16le`、`rate=24000` 和 `channels=1`。后续二进制帧均属于当前短句，直至收到 `playback.finished` 或被打断。JSON 进度可穿插其间。每回合最多合成 2048 个字符，不截断文字回复。语音服务仅在操作者已配置且客户端相应选择时调用。外部识别默认按语句提交，语音合成逐段流出，模型不直接收发连续语音。

可选本地语音服务配置如下，型号和服务地址请按部署调整。

```json
{
  "realtime": {"enabled":true,"port":8766},
  "voice":{
    "enabled":true,
    "vad_threshold":500,
    "vad_silence_ms":450,
    "asr":{"endpoint":"http://127.0.0.1:8090/v1/audio/transcriptions","model":"your-asr"},
    "tts":{"endpoint":"http://127.0.0.1:8090/v1/audio/speech","model":"your-tts","voice":"your-voice"}
  }
}
```

只接受完整的 HTTPS 地址或回环 IP 上的 HTTP 地址。各服务可独立设置 `api_key_env` 指向保存令牌的环境变量。识别服务接收包含 model、file 的 multipart 请求，file 为 WAV，返回带 text 字段的 JSON 对象。合成服务接收 model、voice、input 和 response_format=pcm，返回类型应为 audio/pcm、audio/x-pcm 或 application/octet-stream。服务地址与密钥不取自实时消息。可通过 `cargo test --test daemon duplex` 运行内置回环测试，不需要真实音频硬件、云密钥或推理服务。
