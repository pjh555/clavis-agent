# 普通话实时对话

将以下字段合并到现有配置并重启守护进程。`mandarin` 和 `require_wake_word` 默认关闭，可以单独启用。录音、识别和播报端点沿用[实时会话配置](realtime.md)。中文识别需要支持中文的转写服务，例如本机 Paraformer、加载中文模型的 Vosk 或两者配合的混合模式。合成服务也要配置中文音色。

```json
{
  "realtime": {
    "enabled": true,
    "mandarin": true,
    "require_wake_word": true
  },
  "voice": {
    "wake_word_enabled": true,
    "wake_word": "小羽"
  }
}
```

## 唤醒与打断

服务端在 `session.ready` 返回 `mandarin` 和 `require_wake_word`。启用唤醒要求时，须同时启用 `voice.wake_word_enabled`，唤醒词限字母、数字、汉字和空格，最多 128 个 UTF-8 字节。每句单独检查。外部转写客户端可以用以下消息测试，将 1 替换成 `speech.detected.utterance`。

```jsonl
{"type":"speech.start","discussion_only":true}
{"type":"speech.partial","utterance":1,"text":"小 羽，今 天"}
{"type":"speech.final","utterance":1,"text":"小 羽，今 天 天 气 怎 么 样"}
```

1. `speech.detected` 只表示检测到声音。旧回复和播放继续，已有审批保持有效。中间转写不回显，不送语言模型。即使客户端请求了半句预判或预生成，服务端也会禁用这两项。
2. 最终转写必须以唤醒词开头，汉字之间可有空格，英文字母忽略大小写。只说唤醒词、未命中、命中近期完整播报或仅有噪声时返回 `speech.ignored`，不发送原话。PCM 输入的 `speech.ended` 可以早于最终判定。
3. 默认通过最终判定后才打断旧回合，发送同一编号的 `speech.started` 和去掉唤醒词的 `speech.final`。上例送入模型的文字为“今天天气怎么样”。客户端应在打断事件到达时清理旧播放队列，收到 `speech.detected` 时保留队列。
4. 整句“小羽，停止”或“小羽，请停一下”会停止前台和委托，清空临时上下文并撤销待批项。说“小羽，请不要停止”或“小羽，停止播放音乐”会进入普通请求流程。明确发送的 `stop` 和 `text` 消息始终按原协议处理。

关闭唤醒要求时，仍在检测到语音时立即打断。唤醒判断依赖最终转写，存在等待和误识别风险。它无法验证说话者身份，原始声音仍会发给配置的识别端点。仅在可信环境下开启工具权限。需要立即中止时直接发送 `{"type":"stop"}`。

## 日期冲突与口头更正

在配置文件中将 `realtime.mandarin` 和 `realtime.confirm_dates` 都设为 `true`，重启守护进程。后者默认关闭，客户端无法在单句里绕过。检查 `session.ready.confirm_dates` 即可确认。该模式禁用半句预判和推测回复，以免在发现日期冲突前发送片段给语言模型。流式识别、显式停止、提前唤醒打断仍可使用。音频仍按原配置送往转写端点。

识别词表是“大前天、前天、昨天、今天、明天、后天、大后天”。可以识别汉字间带空格的转写。检查同一语句内收到的所有中间结果和最终转写。开启唤醒要求时，只统计带有正确唤醒词且未命中回声过滤的片段。唤醒检查仍对每次最终转写独立生效。

- 中间结果出现过不同日期时，在允许回显的 `speech.partial` 上标记 `date_conflict=true`。需要唤醒词时继续隐藏中间文字。
- 最终转写含多个不同日期时返回 `speech.date_required`，原因为 `conflicting_days`。中间出现的日期在最终文字中改变或消失时，原因为 `partial_mismatch`。此时没有 `speech.final`、新任务、模型调用、工具或合成。事件提供 `utterance`、`text`、`choices`、`prompt`、`can_select` 和 `expires_in_ms`。`prompt` 由客户端呈现，服务端不会朗读。事件含转写原文，应按私有数据保护。
- 继续在同一连接讲话时，每句使用新编号。开启唤醒要求时每次都要再次说唤醒词。客户端提交外部转写时为下一句重新发送 `speech.start`，以新收到的编号提交定稿。已启用的 PCM 输入流可直接接收下一句音频。
- 仅在 `can_select=true` 的普通纯对话中，下一句可说“改成明天”或“确认明天”。须选 `choices` 中的一项。系统将待确认原文里所有词表日期统一替换为选定日。若确实要比较多个日期，可说“确认原文”保留原句。两种方式分别返回 `speech.final.date_resolution=selected` 或 `original`，并用 `corrects` 标记被更正的语句编号。
- 需要分别修改多个日期、原句没有可替换的日期、出现代码或路径、使用工具、指定 Agent、附加内容或指定上下文时，请完整重述。例如说“小羽，更正为明天上午几点开会”。只将新问题送入正常的权限和审批流程，`date_resolution=restated`。旧句中的工具参数不会沿用。新的独立提问会取代待确认内容。
- 待确认状态仅存于本次连接的内存，最多 45 秒。说“放弃日期确认”可丢弃它。无效的短选择返回 `speech.ignored`，需要重新提问。成功的文本回合、`audio.stop`、停止或断开连接也会清除待确认状态。“取消”仍会执行通常的全局停止，包含同一连接的后台委托。使用 `voice-stream` 时，如果在等待确认时遇到输入结束，客户端会输出事件到标准错误并正常退出。

例如，先听到“小羽，明天的航班”，最终却识别成“小羽，今天的航班”。服务端请求确认。说“小羽，改成明天”后，只有“明天的航班”会提交给模型。另一个例子是“今天和明天哪个更冷”。两天都是用户有意提到的，需确认原文或换一种说法。

此功能只核对上述相对日期词，不能理解“今晚”、星期、数字日期、时区或用户的日历。若所有转写都一致听错，或者缺少相关的流式片段，就可能漏检。简短纠错词也可能被识别错。真实本机合成录音测试中，“你好，改成明天”在一个音色下未命中唤醒词，另一音色下正确生效。涉及预约、发送或修改安排时仍应核对完整日期、时间和操作范围。

## 钟点冲突与口头更正

在服务端开启 `realtime.mandarin` 和 `realtime.confirm_times`，连接后检查 `session.ready.confirm_times`。钟点核对默认关闭，可以单独启用，也可以和 `confirm_dates` 一起启用。任一核对开启时，均关闭半句预判和推测回复。客户端不能通过单条消息关闭核对。唤醒、打断、停止和语句编号规则沿用日期核对。

例如，中间识别是“明天上午九点开会吗”，最终识别变成“明天上午十点开会吗”。服务端暂缓提交，返回如下事件。示例省略会话与传输序号。

```json
{
  "type": "speech.time_required",
  "utterance": 7,
  "text": "明天上午十点开会吗",
  "choices": ["09:00", "10:00"],
  "reason": "partial_mismatch",
  "can_select": true,
  "date_conflict": false,
  "truncated": false,
  "expires_in_ms": 45000,
  "prompt": "听到的时间不一致。说“改成”加候选钟点，或以“重新说”开头完整重述。"
}
```

下一句说“改成上午九点”或“确认09:00”，只替换最终转写中唯一的钟点。更正后的 `speech.final` 带有 `corrects=7` 与 `time_resolution=selected`。本例只有更正后的一句会送给聊天模型。中间转写只贡献候选钟点，无法替代整句话。

- 同一句中出现过不同的明确钟点时，可回显的 `speech.partial` 带有 `time_conflict=true`。最终文字缺少或改变了已听到的时刻会产生 `partial_mismatch`。最终文字含多个钟点位置时为 `multiple_times`，发现不支持的时刻组合时可能为 `ambiguous_time`。候选按日内分钟排序，最多显示 8 个。
- 只有普通纯对话中的单一明确位置允许短选择。候选过多、多个位置、没有可替换的钟点、含路径或代码、允许工具或指定上下文时，`can_select=false`。日期与钟点同时冲突时只发一次钟点确认，`date_conflict=true`，须一起重述。说“重新说明天上午九点开会吗”或“更正为明天上午九点开会吗”提供新问题，成功时 `time_resolution=restated`。上次的工具参数和授权不随之继承。
- 待确认期间，如果语音里有明确钟点却没有识别到有效的选择或重述开头，服务端不会把它当成独立任务。对含单个明确钟点且不带指令开头的句子，返回 `speech.ignored` 和 `reason=explicit_time_restatement_required`。此时可以继续用“重新说”或“更正为”开头重述，原确认期限保持不变。若想改问另一个含钟点的问题，请先说“放弃时间确认”。
- 短选择必须完整匹配候选。“确认原文”“改成九点”、未提供的候选和二次出现冲突的选择都会被忽略。可说“放弃时间确认”。待确认内容仅在本连接内存保留最多 45 秒。超时、停止、无效选择或独立新请求会清除旧问题。收到 `speech.time_required` 时没有新回合，不要等待 `turn.done`。客户端应保护包含转写的事件。
- 支持形如“上午九点”“下午两点半”“凌晨三点零五分”“中午十二点”“二十三点整”和 `09:30` 的本地时刻，按分钟比较。例如“晚上九点半”和 `21:30` 等价。没有时段的“一点”至“十二点”不会单独作为明确候选。未覆盖时区、相对时长、口语近似说法或所有数字写法。渐进识别把“上午九点”补全为“上午九点半”也可能触发确认。没有流式片段或识别结果一致出错时仍可能漏检。

## 中文处理范围

启用 `realtime.mandarin` 后，纯对话模式（`discussion_only:true`，包括 `voice-stream`）会去除汉字间的分词空格，保留英文词间空格和换行。允许工具的请求保留转写中的空格，避免改写路径。纯对话预生成仍要求原始中间文字和最终文字逐字节一致。回声过滤会检查最近播报的完整相邻短句，不能代替硬件或软件声学回声消除。

本机播报及 PCM 合成只改写送入语音引擎的副本。屏幕回复、历史记录和 `output:client` 保留原文。例如，`2027年` 读作“二零二七年”，`09:05` 读作“九点零五分”，`12.5%` 读作“百分之十二点五”，`25°C` 读作“二十五摄氏度”。规则覆盖常用格式，复杂数字、单位和多音字仍依赖合成引擎。每回合最多合成 2048 个字符，数值展开也计入限额。

## 验证

```sh
cargo test --locked --offline --lib realtime
cargo test --locked --offline --test daemon duplex
```

这些测试在本地检查分段修订、唤醒前的模型隔离、语音打断、播放文本以及管道输入结束后的等待行为。常规测试中的 Vosk 和 PCM 服务使用协议模拟，Paraformer 测试用本机替身检查每次收到的 WAV 长度、失败恢复与最终重识别，不能据此推算真实语音识别准确率。

## 本机普通话识别

Linux 可调用宿主安装的 Sherpa-ONNX Paraformer。它始终在本机 VAD 判定一段话结束后重新识别整段，可以另行开启中间识别。需要常驻流式引擎时可继续使用 Vosk。以下配置示例保留独立合成端点，合并到含有模型配置的 agent.json 即可。

```json
{
  "realtime": {
    "enabled": true,
    "streaming_asr": false,
    "streaming_tts": true,
    "mandarin": true,
    "require_wake_word": true
  },
  "voice": {
    "enabled": true,
    "transcriber": "paraformer",
    "paraformer": {
      "program": "/opt/sherpa/bin/sherpa-onnx-offline",
      "model_dir": "/opt/sherpa/sherpa-onnx-paraformer-zh-small-2024-03-09"
    },
    "wake_word_enabled": true,
    "wake_word": "你好",
    "tts": {
      "endpoint": "http://127.0.0.1:9070/tts",
      "model": "aishell3",
      "voice": "8"
    }
  }
}
```

程序和模型目录必须由宿主指定为绝对路径，模型目录包含 `model.int8.onnx` 和 `tokens.txt`。已测 Sherpa-ONNX 2.0.4。进程清空环境变量，动态库需可由程序本身或系统加载。模型、第三方程序、合成服务和音色均需另行准备。示例地址需要兼容的中文 PCM 合成服务。默认的单次识别模式下，音频由密封的 Linux memfd 以 WAV 格式通过标准输入传递，需支持 `/proc/self/fd/0`。每段最多 60 秒，识别超时 45 秒，模型每次重新加载。识别失败不回退到云端。

```bash
./bin/clavisctl voice-stream <question-16k-mono-s16le.pcm >answer-24k-mono-s16le.pcm
```

`voice-stream` 使用纯对话模式。即使识别在本机完成，转写文本仍可能发往所选语言模型，回复会发给指定合成端点。开启唤醒检查后，默认等待最终文本通过检查再打断。低延迟停止请使用明确的协议控制消息。测试中“您好”和“你好”会被识别为不同词，建议先在实际设备和声学环境下校准。

## 让普通话模型常驻内存

在 Linux x86-64 上要连续对话，可将上例中的 `voice.paraformer` 整段替换为下面的设置。单独使用 Paraformer 做中间识别和定稿、或在混合模式下仅做定稿，均可复用同一个模型。未配置 `resident` 时继续使用单次识别模式。

```json
{
  "resident": true,
  "program": "/opt/clavis/bin/clavis-asr",
  "library": "/opt/sherpa/lib/libsherpa-onnx-c-api.so",
  "model_dir": "/opt/sherpa/sherpa-onnx-paraformer-zh-small-2024-03-09",
  "idle_secs": 300
}
```

- 宿主提供可信的可执行文件、模型、Sherpa-ONNX C 动态库及其 ONNX Runtime 依赖。Rust 工作进程可单独用 `cargo build --locked --release --bin clavis-asr` 构建。动态库需能在无环境变量的子进程中解析依赖。安装包不含第三方模型或动态库。
- 工作进程使用 [Sherpa-ONNX 2.0.4 C 接口](https://github.com/k2-fsa/sherpa-onnx/blob/v2.0.4/sherpa-onnx/c-api/c-api.h)，在传入识别器配置前核对版本号和修订号前缀 `fc437bea`。不符合时拒绝启动。版本核对不能代替对安装来源的验证。程序以守护进程用户权限运行，进程隔离用于隔离原生推理故障。
- 收到适用的 PCM `audio.start` 后，守护进程异步预热模型。`audio.started.resident_asr=true` 只确认所选模式。首次转写可能仍需等待装载。启动时只验证路径和配置，库或模型无法装载时识别会报错。客户端无法覆盖宿主的程序、库或模型路径。
- 每个守护进程至多保留一个工作进程，使用 CPU 两线程推理。每次新建识别流，按顺序从私有管道读写带编号的 PCM 和 UTF-8 转写，最多排队两条消息。进程空闲 `idle_secs` 秒后释放模型，默认 300，范围 1 至 3600。断开语音连接不会立刻卸载模型，下一个连接可以复用。关闭守护进程会终止工作进程。
- 每个请求最多等待 45 秒，包含排队时间。取消后跳过未开始的音频，已进入推理的请求最多再等待 500 毫秒以排空旧响应。超时、子进程退出、序号不符或数据异常时弃用该进程。下一次识别可重新加载，失败的音频不会自动重试或上传其他服务。连续对话可以减少反复加载的开销，代价是空闲期间仍占用模型内存。

使用一段单句的 16 kHz 单声道小端 PCM16 做本地验证。下列集成测试通过 WebSocket 依次使用 Paraformer、混合模式和 Paraformer，检查三次定稿及工作进程 PID。测试需要 Linux 的 `/proc`，混合模式的流式端点由本地测试模拟。

```bash
export CLAVIS_TEST_PARAFORMER_LIB=/opt/sherpa/lib/libsherpa-onnx-c-api.so
export CLAVIS_TEST_PARAFORMER_DIR=/opt/sherpa/sherpa-onnx-paraformer-zh-small-2024-03-09
export CLAVIS_TEST_PARAFORMER_PCM=/opt/test/question.pcm
export CLAVIS_TEST_PARAFORMER_EXPECT=今天的天气怎么样
cargo test --offline --locked --test daemon resident_mandarin -- --ignored
```

## 一边采集一边识别

对于较长句子，可在上面配置的 `realtime` 中增加 `"progressive_asr": true`。选择本地 Paraformer 时，`voice-stream` 和 `voice-live` 自动请求中间识别。WebSocket 客户端需要同时在 `audio.start` 里请求。检查 `audio.started.progressive_asr` 了解是否生效。

```json
{
  "type": "audio.start",
  "source": "pcm",
  "transcriber": "paraformer",
  "discussion_only": true,
  "progressive_asr": true,
  "output": "pcm",
  "streaming_tts": true
}
```

- 已收音频每增长至少 800 毫秒、当前帧有声音且总长度不超过 8 秒时，可以提交一次从开头到当前帧的识别。每条连接同时只做一次中间识别。等待期间继续收音，本地识别完成后只尝试最新的合格片段。每句最多 4 次，每条连接每分钟最多 16 次。
- 本地每次中间识别限时 5 秒。兼容接口 `provider` 的中间请求仍限时 1.5 秒。遇到失败、超时、限额或重复结果时，完整语音仍交由最终识别。语音结束会撤销未完成的中间识别。快速灌入录音文件时，可能来不及返回中间结果。
- 未启用唤醒要求时，客户端可收到 `speech.partial`，其中 `samples` 为此次片段的累计采样数，`source` 表示识别后端。中间结果会被修订。默认配置中 Paraformer 每次调用都会加载语音模型文件，在冷启动较慢的设备上可能增加 CPU 和内存压力，无法保证缩短等待时间。

## Vosk 流式中间结果与 Paraformer 本机定稿

需要尽早获得片段，同时由本机模型复核整句话时，可以设置 `voice.transcriber="hybrid"`。以下字段合入前面的普通话配置。保留 `voice.paraformer` 和中文合成服务。原始语音会发送给指定的 Vosk 端点，即使最终转写使用本机模型也是如此。

```json
{
  "realtime": {
    "streaming_asr": true,
    "require_wake_word": true,
    "early_wake": true
  },
  "voice": {
    "transcriber": "hybrid",
    "vosk": {"endpoint": "ws://127.0.0.1:2700/asr"}
  }
}
```

`voice-stream` 和 `voice-live` 自动读取服务端选择。WebSocket 客户端可以发出下面的命令。混合模式使用连续流，不可与分段快照选项 `progressive_asr:true` 同时申请。

```json
{
  "type": "audio.start",
  "source": "pcm",
  "transcriber": "hybrid",
  "discussion_only": true,
  "early_wake": true,
  "output": "pcm",
  "streaming_tts": true
}
```

- `audio.started` 应包含 `partial_source="vosk"` 和 `final_source="paraformer"`。Vosk 的片段、分段定稿都只能作为中间识别。开启唤醒限制时，中间文字不会发送给界面和聊天模型。
- 本机 VAD 保留整句 PCM，每句最多 30 秒。到达语音边界即丢弃流式队列，并在后台尝试关闭 Vosk 连接，无需等远端确认。只有本机 Paraformer 用完整语音得出的结果能进入 `speech.final`，响应中带有 `source="paraformer"`。默认每次定稿会重新加载模型。若启用常驻模式，可复用预热后的模型。
- 连接中途失败或协议出错时，`speech.partial_unavailable` 表示当前句失去中间结果。已产生的草稿作废，采集继续，下一句重新连接。若本机定稿失败，返回错误，不会用 Vosk 的文字代替。中间和最终文字可能差别较大，不能据中间文字确认任务。

## 提前打断正在进行的纯对话

在 `require_wake_word=true` 的前提下，服务端可额外设置 `realtime.early_wake=true`。WebSocket 客户端再在上述请求加上 `"early_wake": true`，并核对 `audio.started.early_wake`。使用 Vosk 或混合模式时只需开启相应的流式识别，无需 `progressive_asr`。命令行客户端自动为已启用的本机 Paraformer 中间识别、Vosk 及混合模式申请此选项。

1. 只在新输入和正在进行的前台回合均为纯对话时生效。仅接受服务端根据 PCM 生成的识别结果。客户端自报的文字不能启用提前打断。
2. 连续两次中间结果都必须以配置的唤醒词开头，后续首个字母、数字或汉字一致，且音频至少增加了 120 毫秒。回声、噪声、空白和识别失败会中断确认。若满足条件，服务端先取消当前的对话和播放，发出 `turn.cancelled`，其中 `reason` 为 `early_wake`。客户端应清空旧播放队列并继续收音。
3. 在最终判定前不会发出中间文本或预生成回复，不会执行指令、撤销审批或取消后台任务。即使片段含“停止”也一样。最终整句仍须重新通过唤醒、回声和控制词判定。误识别造成的提前打断无法恢复旧播放，要求严格防误触时请保留默认值 `false`。

## 预生成纯对话回复

仅当 `require_wake_word` 与 `early_wake` 均关闭、允许把中间文字交给聊天模型时，再开启 `realtime.speculative_reply=true`。在上面的 `audio.start` 中添加 `"speculative_reply": true`，或在启动客户端时选择以下方式。

```bash
CLAVIS_VOICE_SPECULATE=1 ./bin/clavisctl voice-live
```

命令行只对 Vosk、混合模式或开启中间识别的本机 Paraformer 申请预生成。模型调用可能额外计费。服务端仅向客户端发送 `speech.draft` 的准备状态，确认前不会播放或写入会话记录。只有同一句的原始转写逐字节一致、上下文仍匹配且草稿有效时才会复用。任何更正均以最终识别为准。
