# Clavis 0.18.0 本地语音与自主执行

## 接通本地语音

先按 [AmphionLive 部署说明](https://github.com/AmphionTeam/AmphionLive/blob/d6449ca0e294faed218eaa26c7e5897a77f2cc08/model_serving/README.md) 在本机启动具备 Talker 的 batched_server，启用 `--user-asr` 并等到模型加载完成。Clavis 的连接建立上限为 12 秒。需要支持中文提示的服务。Clavis 提供 Rust 客户端和调度器，模型权重、Python 推理服务及其 GPU 依赖单独安装。后台规划还需要支持工具调用的模型。若要求完全离线，规划器也要配置成本地端点。

从 Linux 包根目录执行以下命令。

```bash
umask 077
cp -n agent.example.json voice.json
export CLAVIS_AGENT_CONFIG="$PWD/voice.json"
export CLAVIS_AGENT_STATE="$HOME/.local/state/clavis-018"
mkdir -p "$CLAVIS_AGENT_STATE"
```

在 voice.json 保留原有其他设置。将顶层 port 改为 18765，避免与语音模型的 8765 端口冲突。将 voice.enabled 和 realtime.enabled 打开，**整体替换** voice.native，避免沿用云端凭据。只接受回环 IP 的明文 WebSocket。

```json
{
  "enabled": true,
  "protocol": "amphion_live",
  "endpoint": "ws://127.0.0.1:8765",
  "voice": "serena",
  "routing": "rules",
  "allowed_tools": ["list_files", "read_file", "search_skills", "load_skill"],
  "feedback": "status"
}
```

在 realtime 中设 `max_delegates` 为 2，`delegate_queue` 为 4。按规划服务的实际地址配置 models.providers。Linux 音频客户端使用 pactl 和 pacat，建议戴耳机。

```bash
./bin/clavis-agentd --check
./bin/clavis-agentd &
pid=$!
./bin/clavisctl voice-devices
./bin/clavisctl voice-live --native --auto-route
kill "$pid"
```

试说“后台执行列出文件”。不带 `--auto-route` 只做问答。rules 使用确定的委派前缀，model 需要服务端 delegate 调用与近 10 秒内收到的最后一条完整字幕逐字一致。修正后的 ASR 文本、改写请求和先于字幕到达的调用可能被拒绝。仅转交用户原话，忽略模型提供的权限和工具参数。AmphionLive 通道当前只从语音新建任务，取消、查询和改动使用显式控制帧。请勿将扬声器回声或陌生人的声音视为身份验证。

[语音桥接](../src/realtime/native/amphion.rs) 在设备侧保留 24 kHz PCM16 单声道。输入按 80 ms 转为 16 kHz，每次发送 2560 字节，输出由 48 kHz 转为 24 kHz。采用分组加权平均，未做高阶抗混叠滤波。收到 yield 时清除播放队列，下一次 reply.started 前忽略迟到音频。没有启用服务端播放完成回执。建议持续上传静音帧以维持服务端时钟。

[服务端协议](https://github.com/AmphionTeam/AmphionLive/blob/d6449ca0e294faed218eaa26c7e5897a77f2cc08/model_serving/amphionlive1/batched_server.py) 和[推理引擎](https://github.com/AmphionTeam/AmphionLive/blob/d6449ca0e294faed218eaa26c7e5897a77f2cc08/model_serving/amphionlive1/batched_engine.py) 分开处理结果消息和播报文本。启用反馈要求 result_speech。status 只读短任务号和状态，summary 另读成功回复前 160 个字符，可能包含私人信息。默认 off。当前语音会话内的委派结果经 input.text、spoken 和 agent_event 返回，避开正在生成的回复和最近 700 ms 的字幕活动。最多保留 40 条未发送通知，溢出淘汰最早的记录。native.feedback 表示结果已发送，无法证明用户听到了声音。断开后不补播，HTTP 任务与 OpenAI 通道未接入该通知流。

## 并发与跨重启执行

[实时调度器](../src/realtime/delegate.rs) 的并发数为 1 至 8，等待数为 0 至 32，默认分别为 1 和 0。每项独立创建线程和任务，保留提交时的工具范围。task.delegated 表示已启动工作线程，task.queued 返回预分配的 task_id。完成或停止释放空位，按提交顺序自动补位，监听 task.event 内的 turn.started 确认启动。task.list 列出当前会话任务，多任务时使用 task_id 查询、停止或修改。排队中仅支持查询与撤销。待审批记录保留，关闭会话撤销关联审批。排队任务只存在于会话内存中。

需要离开客户端继续工作时，配置 `recovery.auto_resume=true`，通过已认证的 `POST /v1/harness/tasks` 提交持久目标。例如使用以下请求体。

```json
{
  "session_id": "audit-018",
  "message": "分步检查工作区文档，列出过期的版本号并报告文件路径",
  "planning": true,
  "durable": true,
  "yield_after_steps": 2,
  "auto_resume_slices": true,
  "allowed_tools": ["list_files", "read_file"]
}
```

守护进程启动时和此后每秒扫描一页，最多 16 项，按行号轮转。原有安全重启恢复仍由宿主开关控制，主动分片续跑还需任务显式同意。达到步数且还有待执行动作时才分片。恢复事务核对检查点代次与工作区身份。不会自动同意审批、恢复手动暂停、重放结果未知的工具。步骤、轮次与重规划预算随检查点延续。达到预算后需要重新评估目标。长时间运行依赖守护进程和外部服务可用性。

## 源码对照与 SkyCUA 论文

- [Codex 的并发许可](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/agent/control/execution.rs) 通过守卫释放运行名额。Clavis 在实时会话的工作线程结束时释放名额，上层仍受全局 16 个活跃线程限制。尚未实现跨客户端的持久优先级队列和资源抢占。
- [AmphionLive 前端](https://github.com/AmphionTeam/AmphionLive/blob/d6449ca0e294faed218eaa26c7e5897a77f2cc08/harness/provider/amphionlive1/src/frontend.ts) 是 SkyDive 全双工语音的公开研究参考。其播放时钟补偿、受保护尾音、长通话上下文切换仍需单独验证。无法从公开预览推断完整产品的实现。
- [SkyCUA 论文](https://arxiv.org/abs/2612.48821) 和[推理代码](https://github.com/Accio-org/SkyCUA/blob/41490cd327296e3fdfae4b166487cea679f2cfa6/src/skycua/serving/policy.py) 面向视觉计算机操作。共享主干的快路径利用思考槽和结构化动作头一次预测操作，慢路径为后续步骤提供计划。训练时使用教师执行动作前的隐藏状态进行蒸馏。[路由特征](https://github.com/Accio-org/SkyCUA/blob/41490cd327296e3fdfae4b166487cea679f2cfa6/src/skycua/routing_features.py) 包括预测熵、重复次数、计划年龄和慢路径预算。
- 论文第 7 至 9 页展示了速度与成功率的取舍。9B 在 Aim Trainer 单目标用时从原生推理的 2091 ms 降至 208.3 ms，但在 OSWorld-G 与原生直接预测相比，得分从 74.29% 降至 65.60%。任务与基线不同，两组数据不能合并为一个收益指标。这些是论文报告值，不能当作语音延迟或 Clavis 的实测结果。
- 对本项目的启发是让打断、排队、去重走短路径，复杂工作交给受限规划器，过期意图重新核实。当前未训练视觉路由器，也没有引入截图、键鼠或桌面环境。后续可分别统计误委派率、首音延迟、打断后残留音频和任务完成率，再判断是否需要学习型分流。

## 验证边界

[语音集成测试](../tests/duplex/native.rs) 启动真实守护进程和模拟语音端点，覆盖双向 PCM、迟到帧、字幕匹配、重复委派和主动结果反馈。[恢复测试](../tests/recovery/mod.rs) 覆盖自动分片到审批边界。[数据库测试](../src/store/goals_tests.rs) 检查重启后过期代次无法覆盖新检查点。未使用 GPU 加载语音权重，未进行实体声卡通话或多日稳定性测试。

本轮还做了两项独立联调，均使用本地模拟规划模型。

1. 让 Rust 守护进程在 rules 和 summary 模式下委派列目录，将实际生成的消息送入上游 batched_server.py 提取的原始 _input_text 方法和 ToolHold，验证接收端向模拟引擎插入结果和播报文本。回送 15360 字节合成 PCM，客户端收到 7680 字节。此测试覆盖协议，音色、可懂度与真实打断延迟尚未测量。
2. 在临时工作区创建四个文件，将 harness.parallel_reads 设为 1，提交 18 个独立持久目标，每个依次执行四次 read_file，每步分片。观察到分片检查点后强制终止守护进程，用同一状态目录重启。18 项均成功，每项日志恰好四条成功操作，合计 72 条。测试跨越一页 16 项的扫描边界，仅覆盖读取操作。
