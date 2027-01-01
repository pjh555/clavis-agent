# Clavis 0.19.0 本地推理与持久调度

## 开始使用

从 0.18 升级前，停止旧守护进程并备份整个状态目录。首次打开会将数据库迁移到 schema 15。旧版不支持这个数据库，回滚时请使用升级前的备份。

Linux x86_64 包含 Rust 可执行程序。模型、动态库、音频设备服务和文本规划模型另行配置。所有模型及其目录应由受信任的宿主管理，放在工具可写工作区以外。以下配置保留其他默认字段，路径需按安装位置修改。

```bash
umask 077
cp -n agent.example.json local.json
export CLAVIS_AGENT_CONFIG="$PWD/local.json"
export CLAVIS_AGENT_STATE="$HOME/.local/state/clavis-019"
mkdir -p "$CLAVIS_AGENT_STATE"
```

将下列顶层字段合并到 local.json。规划服务使用 models.providers 配置，需支持函数调用。仅做本地语音推理不会自动把文本规划器切换为本地服务。若要求全程离线，请同时使用本地规划器并限制工具的网络权限。

```json
{
  "scheduler": {"enabled": true, "parallel": 2, "voice_tools": ["list_files"]},
  "recovery": {"auto_resume": true},
  "realtime": {"enabled": true, "port": 8766, "mandarin": true, "streaming_tts": true},
  "voice": {
    "enabled": true,
    "transcriber": "paraformer",
    "paraformer": {
      "resident": true,
      "program": "/opt/clavis/bin/clavis-asr",
      "library": "/opt/sherpa/lib/libsherpa-onnx-c-api.so",
      "model_dir": "/opt/sherpa/sherpa-onnx-paraformer-zh-small-2024-03-09"
    },
    "tts": {
      "engine": "vits",
      "program": "/opt/clavis/bin/clavis-asr",
      "library": "/opt/sherpa/lib/libsherpa-onnx-c-api.so",
      "model_dir": "/opt/sherpa/vits-zh-aishell3"
    }
  }
}
```

- 识别模型目录包含 model.int8.onnx 和 tokens.txt，常驻工作进程接收 16 kHz 单声道 PCM。
- 合成目录包含 vits-aishell3.onnx、lexicon.txt、tokens.txt、phone.fst、date.fst、number.fst。运行库与依赖需要可由动态链接器找到。工作进程核对 [Sherpa-ONNX C 接口](https://github.com/k2-fsa/sherpa-onnx/blob/v2.0.4/sherpa-onnx/c-api/c-api.h) 的 2.0.4 版本和 fc437bea 修订前缀。合成使用 CPU、音色 0，转换为 24 kHz PCM16。每段单独加载模型，限制为 8192 输入字节、45 秒推理时间和 90 秒输出。语音中断会结束子进程。
- 这是识别、规划、合成分开的语音链路。要使用直接处理双向音频的 AmphionLive 服务，沿用 [0.18 接入说明](Clavis-Harness-0.18.0.zh-CN.md)。两种模式的输出确认机制不同。

```bash
./bin/clavis-agentd --check
./bin/clavis-agentd &
./bin/clavisctl schedule '{"message":"列出文件","allowed_tools":["list_files"],"schedule":{"priority":4,"notify":true}}'
./bin/clavisctl queue
./bin/clavisctl voice-live --feedback
```

最后一条命令使用 pactl 和 pacat。希望通过麦克风创建持久任务时，使用 `./bin/clavisctl voice-live --schedule`，例如说“后台执行列出文件”。只处理 Paraformer 的最终识别结果。认可“后台执行”“请在后台”和英文 run in background 前缀。未命中的对话仅供讨论。宿主必须设置非空 scheduler.voice_tools，范围限于 list_files、read_file、search_skills、load_skill、office_get_status。语音不能改写清单或通过审批。识别存在误差，建议使用耳机、独立工作区和最小工具权限。在共享空间中请避免启用语音委派。

## 持久目标与调度

通过已认证的 POST /v1/harness/schedule 或带 schedule 对象的 POST /v1/harness/tasks 创建。GET /v1/harness/schedule 对应 `clavisctl queue`。示例中的依赖 ID 必须替换为已提交的调度任务 ID。

```json
{
  "message": "逐项检查文档中出现的旧版本号并生成报告",
  "session_id": "audit-019",
  "allowed_tools": ["list_files", "read_file"],
  "yield_after_steps": 2,
  "auto_resume_slices": true,
  "schedule": {
    "priority": 5,
    "delay_secs": 10,
    "depends_on": ["previous_task_id"],
    "notify": true
  }
}
```

[调度实现](../src/store/schedule.rs) 让同一守护进程下的会话共享 SQLite 队列。接受任务时在同一事务写入任务、工作区身份、工具范围、检查点和调度参数。任务表用 paused 和 queued 阶段表示初始等待，队列接口展示 queued。同一会话有未完成目标时，请等待或另开 session_id。

- 每秒轮询。自动调度并发 1 至 8，默认 2。最多 256 项活跃或等待中的调度目标，每项最多 16 个已存在的依赖。只在全部依赖成功后执行。上游失败、取消或结果不确定会取消未启动的下游。
- priority 为 0 至 9，数值越大越优先。等待每满 30 秒增加一档权重，同权重按上次调度和入队顺序排序。delay_secs 最长七天。优先级影响下次选择，不抢占正在运行的工具。
- 运行中可用 `clavisctl pause 会话ID 任务ID` 请求安全暂停，`clavisctl continue 会话ID 任务ID` 继续，`clavisctl cancel 任务ID` 取消。手动恢复和批准也要取得调度名额。初始等待期间不能靠手动恢复绕过延迟和依赖。
- scheduler.enabled 与 recovery.auto_resume 都要开启。后者也会启用原有持久目标的安全重启恢复。自动分片还需在目标上设置 auto_resume_slices 和 yield_after_steps。预算与审计证据随检查点延续。审批、用户暂停及未知副作用不会自动重放。守护进程需由用户或系统服务启动。
- 原有 task.delegate、普通 HTTP 即时任务及团队仍有各自的生命周期。全局调度只管理明确进入持久队列的目标。已完成的任务可以在任务报告和时间线中查看。

## 快慢决策与源码对照

[SkyCUA 路由特征](https://github.com/Accio-org/SkyCUA/blob/41490cd327296e3fdfae4b166487cea679f2cfa6/src/skycua/routing_features.py) 包含循环、计划年龄、置信度和预算等信息。Clavis 把其中的时效与重复保护用于工具规划。当前为确定性策略，未部署视觉模型或训练分类器。

[快路径](../src/planner.rs) 仅为精确的“列出文件”“查看文档工具”和对应英文请求构造一次只读计划，省去第一次模型提案。显式上下文、依赖、历史消息、验收要求、强制模型选项或超过 30 秒的任务走慢路径。快路径计划仍经范围校验、日志记录、正常执行和结果验收。失败后的重规划使用慢路径。队列中的 route 和 reason 可用于排查选择依据。

[Codex 执行许可](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/agent/control/execution.rs) 用守卫追踪运行容量。Clavis 在 [线程准入](../src/threads.rs) 的互斥区检查运行任务数，并通过检查点代次防止过期恢复。尚无跨机器调度和 GPU 资源抢占。

## 跨连接播报

参考 SkyDive 公开研究预览 [AmphionLive 的结果等待机制](https://github.com/AmphionTeam/AmphionLive/blob/d6449ca0e294faed218eaa26c7e5897a77f2cc08/model_serving/amphionlive1/tool_hold.py)，[Clavis 播报逻辑](../src/realtime/feedback.rs) 在活动对话或识别期间等待。仅 notify=true 的持久调度任务进入语音收件箱。终态和通知在同一事务提交。只朗读通知序号与状态，不读工具输出、审批内容或任务正文。

在普通认证 WebSocket 上发送 `{"type":"feedback.subscribe"}`。本地 VITS 或 Flite 合成后发送 playback.started、PCM、playback.finished、feedback.ready。客户端播放结束后发送 feedback.ack，携带原 notification_id 和 task_id。中断可使用 feedback.defer。未确认时断开，下一次订阅从首条未确认通知继续。投递语义为至少一次，故障时可能重播。CLI 按音频时长估计播放完成，无法证明用户实际听到。此收件箱属于同一个守护进程的授权客户端，未做多用户隔离。AmphionLive 原生会话仍使用其会话内播报。

## 验证范围

[集成测试](../tests/duplex/schedule.rs) 覆盖重启后依赖、拒绝绕过队列、失败取消、快慢路径模型调用次数、语音权限和未确认播报重投。真实 VITS 测试需要 CLAVIS_TEST_PARAFORMER_LIB 和 CLAVIS_TEST_VITS_DIR。未加载 GPU 端到端双工模型，未在实体麦克风上测量延迟，未完成多日稳定性验证。

### 本轮本机联调

- 使用同一个常驻 Paraformer 进程将 VITS 生成的中文音频回读。首组四句中三句逐字一致，“后台任务已完成”读回“卧谈任务已完成”。另一组四句任务指令逐字一致。样本来自合成语音，样本量很小，不代表真人录音准确率。
- 用 VITS 合成“后台执行列出文件”，转换为 16 kHz 后发送给 Rust 守护进程。Paraformer 输出最终字幕，快路径调度 list_files。原连接关闭后，另一连接收到了 170712 字节 VITS 音频并确认。文本模型由本地测试服务模拟。
- 启动 18 个独立调度目标，parallel 为 3，每个目标分四步读取四个临时文件。出现分片检查点时强制终止进程，再用同一状态目录重启。最终 18 项全部成功，操作日志各四条，共 72 条。只验证了只读工作流，不代表对任意外部写操作能保证恰好执行一次。
