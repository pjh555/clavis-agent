# 本机语音与设备接入

在已有聊天模型的配置中合入下列字段，可在本机通过 FFmpeg 的 PocketSphinx 和 Flite 滤镜识别及合成英语。语言模型仍按 `models` 配置工作，使用远程聊天模型时会将转写文字发送给它。此路径面向英文验证。中文对话可用本机 Paraformer、匹配语言的 Vosk、Whisper 或兼容转写服务，并配置支持中文的合成服务。

## 准备

在守护进程所在的 Linux 机器上运行下列命令，确认滤镜列表包含 `asr` 和 `flite`。守护进程启动子进程时只从 `/usr/bin` 和 `/bin` 查找 FFmpeg。

```sh
ffmpeg -hide_banner -filters | grep -E ' (asr|flite) '
```

Linux 包未附带 FFmpeg、语音模型或 Python 环境。可以使用已有的 PocketSphinx 英语模型，也可在单独的临时环境获取本次验证使用的模型数据。下列示例仅用于获取数据，运行 Clavis 不依赖 Python。

```sh
python3 -m pip download --only-binary=:all: --no-deps pocketsphinx==5.0.4
unzip 'pocketsphinx-5.0.4-*.whl' 'pocketsphinx/model/en-us/*'
realpath pocketsphinx/model/en-us
```

将输出的绝对目录写入 `pocketsphinx_dir`。该目录须包含 `en-us/mdef`、`en-us/feat.params`、`cmudict-en-us.dict`、`en-us.lm.bin` 和完整声学模型的其余文件。

```json
{
  "realtime": {"enabled":true,"streaming_asr":false,"streaming_tts":true},
  "voice": {
    "enabled":true,
    "transcriber":"pocketsphinx",
    "pocketsphinx_dir":"/absolute/path/pocketsphinx/model/en-us",
    "vad_threshold":180,
    "vad_silence_ms":480,
    "tts":{"engine":"flite","voice":"slt"}
  }
}
```

`voice.transcriber` 决定 `voice-live` 与 `voice-stream` 选择的识别后端，省略时仍用 Vosk。WebSocket 客户端从 `session.ready.voice_transcriber` 读取此设置，通过 `audio.start` 选择后端，服务端用 `audio.started` 确认。配置一个没有加载成功的语音引擎不会自动改用其他网络服务。

| 后端 | 输入和时机 | 配置 |
| --- | --- | --- |
| `vosk` | 连续接收 PCM，可返回中间识别 | 配置 `voice.vosk`，开启 `realtime.streaming_asr` |
| `local` | 语音段结束后调用 whisper-cli | `voice.whisper_model` 指定本机模型文件 |
| `provider` | 发送一段 WAV | `voice.asr.endpoint` 和 `model`。使用自定义客户端还可选择中间转写 |
| `hybrid` | Vosk 流式中间结果，本机 Paraformer 定稿 | 两套识别设置，见[普通话配置](mandarin.md) |
| `paraformer` | 语音段结束后在本机识别中文 | Sherpa-ONNX、本机模型及 Linux memfd，见普通话配置 |
| `pocketsphinx` | 语音段结束后本地处理 PCM | 上述绝对目录，依赖 FFmpeg 的 asr 滤镜 |

## 管道检查

先用 `./bin/clavis-agentd --check` 检查配置，再运行守护进程。另开终端使用相同的配置和状态目录，将测试句送入实际语音管道。

```sh
ffmpeg -v error -f lavfi -i 'flite=text=one two three four five:voice=slt' -ar 16000 -ac 1 -f s16le pipe:1 \
  | ./bin/clavisctl voice-stream > reply-24k.pcm
```

先检查标准错误中的 `speech.final` 和 `playback.finished`。标准输出是 24 kHz 单声道 PCM16LE。用 `./bin/clavisctl voice-live --aec` 连接真实设备时，确保操作系统已选对输入输出。CLI 语音会话只允许纯对话。语音端点、语言模型、终端日志和音频设备都应在预期的数据处理范围内。

Flite 支持 `slt`、`kal`、`kal16`、`rms` 和 `awb`，默认 `slt`。合成时文本写入独立的临时目录，正常结束和取消时清理，进程强杀后需检查临时目录。子进程以固定滤镜读取文件，回复内容不会拼入命令或滤镜。每个语音段边读边输出，停止或插话时释放子进程和旧回复。识别和合成运行时依赖 FFmpeg 的实际编译选项，配置检查无法代替管道试验。

源码中的整链路测试使用受控聊天回复和实际语音引擎。安装对应滤镜和数据后运行。

```sh
CLAVIS_TEST_POCKETSPHINX_DIR="$(realpath pocketsphinx/model/en-us)" \
  cargo test --locked --test daemon local_recognition_model_and_pcm_playback -- --include-ignored
```
