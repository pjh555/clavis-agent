# Clavis Agent Harness 0.28.0

一个可嵌入的 Rust Agent 运行时，面向工具调用、目标规划和实时语音协作。宿主可直接链接 `clavis_agent`，也可以启动本地守护进程，通过 HTTP、SSE、App Server 或全双工 WebSocket 调用同一套执行逻辑。运行时不依赖窗口、屏幕、键鼠或 UI 树。

## 0.28 跨进程工程任务

启用守护进程调度后，`clavis-repo` 与计划任务共享队列和并发额度。用 `clavisctl queue` 查看任务，`clavisctl cancel TASK_ID` 取消，`clavis-repo --replay DIR [AFTER_SEQ]` 离线读取会话事件。私有 Git 工作树由独立进程监护。详见[使用、故障恢复与模型验证](docs/Clavis-Harness-0.28.0.zh-CN.md)。

## 0.27 工程检查与会话恢复

工作树模式的模型请求和 Cargo 检查共用一个 Harness。继续使用 `clavis-repo --session DIR --worktree CONFIG.json JOB.json`。检查的任务与操作记录保存在 `DIR/runtime`，恢复时重新执行验收。详见[运行、中断与恢复](docs/Clavis-Harness-0.27.0.zh-CN.md)。

## 0.26 工程会话与工具调度

用 `clavis-repo --session DIR --worktree CONFIG.json JOB.json` 保存工程决策，重启时复用已完成的推理并重新运行验收。工程模式支持按需搜索和读取 Rust 函数。SDK 和 HTTP 可以按操作 ID 取消单次工具调用。详见[会话恢复、并发边界和 Tokio 实测](docs/Clavis-Harness-0.26.0.zh-CN.md)。

## 0.25 自动选择修复范围

在 clavis-repo 的 worktree 配置中开启 `select_functions`，模型可从授权文件的 Rust 函数中选择修复子集和执行顺序。宿主校验选择、复现失败并验证最终补丁。详见[用法、限制与 Codex 架构对照](docs/Clavis-Harness-0.25.0.zh-CN.md)。

## 0.24 分层任务与工程验收

手工任务图最多 256 个节点，其中最多 8 个编辑节点。按阶段规划时，上一阶段的结果会参与下一阶段的任务分解。团队可以检索已确认的长期经验。clavis-repo 新增 Git worktree 模式，在隔离的 Cargo 环境中验证原测试、生成验收测试、修复并导出补丁。详见[架构、命令与 7B 实测](docs/Clavis-Harness-0.24.0.zh-CN.md)。

## 0.23 长任务验收与局部重算

讨论节点支持确定性 JSON 验收和重新计算。后补证据与已完成结果冲突时，暂停图可以只撤销受影响的分支。团队共享并发额度，独立审核池可要求与执行池使用不同模型。通过验收后可按字段提炼长期知识。详见[架构取舍、操作示例和真实模型测试](docs/Clavis-Harness-0.23.0.zh-CN.md)。

## 0.22 多 Agent 长任务

团队控制逻辑移入 Rust 核心。暂停后可按版本替换未执行节点，保留已完成的证据。审核支持单独的模型端点和宿主 JSON 验收条件。跨任务经验需要显式归档、提升和按版本引用。详见[架构对照、操作示例和本地模型压力测试](docs/Clavis-Harness-0.22.0.zh-CN.md)。

## 0.21 滚动规划与澄清恢复

任务请求设置 `"rolling":true` 后，第二阶段起会根据前一阶段的结果复核后续执行方法。若需要澄清，可保留原任务、检查点和后续依赖，补充指令后继续。参见[滚动规划说明与操作示例](docs/Clavis-Harness-0.21.0.zh-CN.md)。

## 0.20 长目标与阶段验收

使用 `clavisctl mission-plan` 预览路线图，或用 `clavisctl mission` 提交长目标。每个阶段建立独立的规划与验收循环。阶段间只传递有界摘要和受限的文件操作凭据。支持暂停、追加指令、取消和安全检查点恢复。参见[长任务使用指南](docs/Clavis-Harness-0.20.0.zh-CN.md)。

## 0.19 本地 CPU 语音和全局调度

Linux x86_64 可通过 Paraformer 和 VITS 在本地完成识别与合成。新增 `clavisctl schedule`、`queue` 和 `voice-live --schedule`，支持优先级、任务依赖、分片续跑与跨连接结果播报。模型文件和运行库需单独配置。详见[部署、协议和源码对照](docs/Clavis-Harness-0.19.0.zh-CN.md)。

## 0.18 本地语音和持续执行

接入本机 AmphionLive 服务，支持语音委派、后台结果播报、并发任务和有界排队。持久目标可按授权自动续跑。默认配置仍使用单任务，自动路由和播报需要显式启用。详见[部署、验证与 SkyCUA 论文分析](docs/Clavis-Harness-0.18.0.zh-CN.md)。

## 0.17 原生语音

`clavisctl voice-live --native` 让实时语音模型直接接收和生成 24 kHz PCM。听到“嗯嗯”时可以继续播报，换话题时会截断旧回复。可通过 `--auto-route` 允许模型把任务交给受限的后台规划器。需要先配置语音服务和工具权限。详见[原生语音、任务路由与源码对照](docs/Clavis-Harness-0.17.0.zh-CN.md)。

## 0.16 新增能力

语音可以改动指定的后台任务，前台也可单独停止播报。模型可通过 `update_plan` 公开进度，通过 `search_skills` 搜索提示词之外的文件技能，并使用经过审批的 MCP 资源模板。详见[源码对照、协议示例与限制](docs/Clavis-Harness-0.16.0.zh-CN.md)。

## 0.15 新增能力

| 任务 | 入口和行为 |
| --- | --- |
| 跨文件重命名 | [clavis-repo --rename](docs/semantic.md) 不调用语言模型。检查原项目、逐次审批、复测并反向核对引用，最后导出可审阅的 Git 补丁 |
| 修复被阻塞的计划 | [adapt.max_diagnostics](docs/auto-teams.md) 允许先增派只读节点查找备用来源，再交给接替者读取。默认关闭 |
| 调用 MCP 提示模板 | [mcp_list_prompts 和 mcp_get_prompt](docs/mcp.md) 分别审批目录和模板请求，只向指定服务发送已批准的字符串参数 |
| 查找技能资料 | [list_skill_resources](docs/skills.md) 按目录分页列出文件，模型按需读取正文。技能清单可提供展示名和建议提问 |
| 更正中文钟点 | [realtime.confirm_times](docs/mandarin.md) 暂停时间冲突的语音请求，支持选择候选或完整重述。默认关闭 |

从源码检验新功能，无须配置在线模型。在 Linux 的项目根目录执行以下命令。

```bash
cargo test --locked --workspace
cargo run --locked --example adaptive_team -- --diagnose-before-edit
```

[0.15 开发说明](docs/Clavis-Harness-0.15.0.zh-CN.md) 介绍运行时如何处理这些请求。[验证记录](docs/validation.md) 列出专项测试、环境和限制。

## 其他核心能力

| 场景 | 操作 |
| --- | --- |
| Rust 类型和调用查询 | [rust_semantic](docs/semantic.md) 用独立的 rust-analyzer 进程区分同名方法，查定义、类型、实现、调用与重命名预览。需宿主启用 |
| 编程协作 | [编辑复核](docs/teams.md) 以实际写入片段为依据。预设接替者先重读文件，再预览并单独申请修正 |
| 写入前重规划 | [repair_before_edit](docs/auto-teams.md) 在前置读取失败后改派只读角色，保持原编辑任务、权限和验收条件 |
| 中文日期纠错 | [confirm_dates](docs/mandarin.md) 在不同识别阶段出现日期冲突时暂缓派发，允许口头更正或重述 |
| Rust 符号检索 | [rust_symbols](docs/symbols.md) 查定义、引用和调用链，按已批准的编辑更新会话索引。单独查询用 `clavis-repo --query` |
| 独立复核 | [review](docs/teams.md) 使只读节点在发布结果前经过复核，退回后可由预设的另一任务或 Agent 接手一次 |
| 长任务证据 | [context.evidence_recall](docs/context.md) 在上下文预算内，根据新线索找回早期读取结果中的原文和字节位置 |
| 常驻中文识别 | [clavis-asr](docs/mandarin.md) 复用本机 Paraformer 模型，支持空闲退出和故障后的重新装载。需另备匹配的原生库和模型 |
| Cargo 工作区 | [clavis-repo](docs/repository.md) 发现已提交的源码、分析锁定依赖与受影响的本地包，先复现失败再修复、重测和导出补丁 |
| 隔离测试 | [isolated_cargo](docs/execution.md) 在私有命名空间运行离线测试，只读挂载选定源码与预置依赖 |
| 中文对话 | [混合识别](docs/mandarin.md) 由 Vosk 产生实时中间结果，本机 Paraformer 生成最终文字。纯对话可选择提前打断或推测回复 |
| 后台团队 | [自动续跑](docs/teams.md) 允许只读任务按预算定时继续，重启后保留截止时间、批次和结果。人工暂停会解除定时 |
| 只读检查 | [seccomp_stdin](docs/execution.md) 让宿主信任的静态检查器从密封的标准输入读取一份快照 |
| 任务评测 | `clavis-agent-eval` 检查读取顺序、多文件审批、失败恢复、最终数值与工具日志。用 `--provider` 接入已有模型 |
| 旧工具结果的摘录 | `context.model_summary` 在预算内自动选择可验证的原文，选择失败时沿用常规压缩 |
| 向量记忆 | `memory index` 显式增量建库，`memory vector` 查询，`memory unindex` 只清理索引。支持本地字符向量和兼容的嵌入服务 |
| 全双工设备 | `voice-live --aec` 启用实验性回声消除。终端客户端新增本机英语识别和合成选项 |
| 动态改派 | `team-auto-json` 可携带 `adapt`。在失败后或每批结束后审查剩余任务，成功节点沿用原结果 |
| 后台提炼 | `memory-job` 从指定会话提取有原文依据的事实，合并提案等待审批。`memory semantic` 用模型选择相关记录。两项均默认关闭 |
| 运行时管理 | `skills-refresh` 原子替换技能索引。`mcp-sessions` 查看持久连接，`mcp-disconnect` 精确关闭指定连接 |
| 目标拆解 | `clavisctl team-plan` 预览任务图，`team-auto` 按自然语言目标启动讨论，`team-auto-json` 使用宿主授权的角色和工具 |
| 长期记忆 | `clavisctl memory` 维护事实、版本、过期和固定状态。`chat-memory` 显式选定命名空间，自动召回默认关闭 |
| 设备与延迟 | `clavisctl voice-devices` 列出设备，`voice-live` 接入 PulseAudio。`clavis-duplex-bench` 用本机可控服务测量首帧和打断回执 |
| 可恢复长任务 | `clavisctl goal 目标` 提交任务，`jobs` 查询进度，`continue 会话ID 任务ID` 恢复。模型上下文默认整批压缩，未结算的工具调用不会自动重放 |
| 自主编程 | `./bin/clavis-code-lab --provider ./configured-agent.json` 启动两文件 Rust 编译练习。需要可用模型、rustc 和逐次审批。常驻服务通过 `clavisctl code 检查命令名 目标` 提交工作区修复任务 |
| 多 Agent 协作 | `clavisctl team-submit` 提交后台依赖图，`edit` 节点可分别修改指定文件，补丁逐次审批，完成后由后续节点复核 |
| 语音对话 | `clavisctl voice-stream` 接收 16 kHz PCM，默认使用 Vosk 流式识别，边生成边返回 24 kHz PCM。需要启用语音服务和流式配置 |

## 运行预编译示例

在 Linux x86-64 预编译包根目录运行以下命令。

```bash
sha256sum -c SHA256SUMS
./bin/clavis-example
./bin/clavis-repair
./bin/clavis-resume
./bin/clavis-team-demo
./bin/clavis-auto-team
./bin/clavis-adaptive-team
./bin/clavis-memory-lab
./bin/clavis-agent-eval --seed 2027
./bin/clavis-duplex-bench --iterations 30 --warmup 3
```

示例在临时目录内启动嵌入式 Harness，以脚本化模型返回一个计划，调用 Rust 注册的队列查询工具，按宿主给出的 `/pending = 0` 验收，再生成回复。成功结果含 `"status": "succeeded"`、两轮模型调用、一次工具调用。无需联网、账号、麦克风或常驻进程。示例代码在 `examples/embedded.rs`。

第二个示例使用固定的 `/usr/bin/grep` 和临时文件，经历检查失败、精确补丁、再次检查和内容验收。仅示例程序确认预定义的三次审批。

第三个示例按 32 个文件中的路径连续读取，第 8、16、24 步后分别关闭并重新打开运行时。最后由宿主确认文件内容。

第四个示例为两个编辑 Agent 各分配一个文件，示例宿主自动核对并批准两个指定补丁，最后由一个只读 Agent 复核。所有示例均在临时目录内运行并使用脚本化模型。

第五个示例演示自动拆分、拒绝循环依赖、并行读取两个计数文件并汇总为 `42`。可用 `./bin/clavis-auto-team --provider ./agent.json` 让已有模型生成实际任务图。第六个示例在真实文件缺失时改用备用来源，汇总值为 `47`。为第六个示例加上 `--before-edit` 时，将在读取失败后改派来源，再核对并批准临时目录内的一个预设补丁。第七个演示从会话提炼原文、去重和审批后写回。第八个运行三项任务评测，检查 JSON 里 `passed=3`、`failed=0`。最后一条命令用独立守护进程和本机模拟识别、语言模型、合成端点测量回环延迟，结果不含物理设备和真实模型计算时间。

使用源码包时，先执行以下命令。守护进程和 CLI 位于 `./target/release`。示例程序位于 `./target/release/examples`。

```bash
cargo run --locked --example embedded
cargo run --locked --example repair
cargo run --locked --example durable
cargo run --locked --example edit_team
cargo run --locked --example auto_team
cargo run --locked --example adaptive_team
cargo run --locked --example memory_lab
cargo run --locked --example agent_eval -- --seed 2027
cargo build --locked --release --workspace --bins --examples
```

预编译程序面向 glibc 2.39 或以上。文件工作区依赖 Linux 5.6 引入的 openat2。构建需要支持 Rust 2024 的工具链、C 编译器及链接器。验证环境为 rustc 1.101.0。

## 运行真实文件任务

从解压目录启动独立实例。示例配置启用工作区文件工具，默认关闭模型、麦克风、网页和 MCP 服务。请先确认本机 8765 和 8766 端口空闲。

```bash
export CLAVIS_AGENT_CONFIG="$PWD/agent.example.json"
export CLAVIS_AGENT_STATE="$(mktemp -d)"
./bin/clavis-agentd --check
./bin/clavis-agentd &
agent_pid=$!
./bin/clavisctl status
./bin/clavisctl execute "$(cat examples/plan.json)"
./bin/clavisctl pending
```

若启动后首个请求恰逢服务尚未就绪，等到日志出现 listening 后再运行客户端。查看待审批的文件名和计划。将返回的两个 ID 填到同一终端中的命令。

```bash
./bin/clavisctl approve TASK_ID APPROVAL_ID
./bin/clavisctl task TASK_ID
./bin/clavisctl trace SESSION_ID TASK_ID
./bin/clavisctl call read_file '{"path":"harness-note.txt"}'
```

这会在专用工作区创建 `harness-note.txt` 并读回 `hello`。重复执行时默认拒绝覆盖已有文件。可通过 `reject TASK_ID APPROVAL_ID` 拒绝或 `cancel TASK_ID` 停止。测试后执行 `kill "$agent_pid"`。保留状态目录和配置文件路径即可在下次启动时恢复历史。

## 调用真实模型

在独立配置中设置 `models.providers[0]` 的 `enabled=true`、实际 `base_url` 和 `model`。若需要认证，将 `api_key_env` 设置为存放密钥的环境变量名。重启服务。自主规划依赖模型支持函数调用。

```bash
./bin/clavisctl plan '检查工作区，读取 harness-note.txt 并概括内容'
./bin/clavisctl submit '查询工作区中的文本资料并生成一份提纲'
./bin/clavisctl task TASK_ID
./bin/clavisctl realtime
```

在实时会话内可发送 `/delegate 检查工作区`，一边交谈一边执行委托，`/tasks` 查询状态，`/stop` 停止前台、委托及播报，`/quit` 退出。委托随实时连接关闭而取消。需要脱离连接时使用 `submit`，还需跨进程恢复时使用 `goal`。模型配置、语音网关、文件工具、联网权限、MCP 配置均由部署者掌控。

## 连接流式语音

参照 [语音输入与管道](docs/realtime.md) 和 [增量合成](docs/stream-tts.md) 配置本机识别及合成端点。开启 `realtime.streaming_asr` 和 `realtime.streaming_tts` 后，先用 `clavis-agentd --check` 检查配置。真实音频服务和声学模型需另外部署。下方命令仅用于纯对话，标准错误输出含转写和答复。

```bash
./bin/clavisctl voice-stream < user-16k.pcm > reply-24k.pcm
```

在本机 PulseAudio 或兼容服务上使用 `./bin/clavisctl voice-devices` 查看设备。戴好耳机后运行 `./bin/clavisctl voice-live` 开始持续采集。`Ctrl+C` 结束。使用扬声器时可以尝试 `./bin/clavisctl voice-live --aec`。如需在本机进行英文语音识别和合成，按[离线语音](docs/offline-speech.md)配置 PocketSphinx 和 Flite。该模式不需要 Vosk 服务。

## 其他入口

- `clavisctl skills` 列出文件技能与启用的模板。将示例目录复制到工作区的 `.agents/skills/` 后运行 `clavisctl skills-refresh`。文件技能可通过 `$weekly-brief` 显式选择，详见技能手册。
- `clavisctl mcp` 查看已配置的服务。`clavisctl mcp-sessions` 查看实际连接及其目录是否发生变化。需要连接复用时使用固定的 `CLAVIS_SESSION_ID`。
- `clavisctl pause SESSION_ID TASK_ID` 请求暂停自主任务。确认状态为 paused 后，通过 `clavisctl resume SESSION_ID TASK_ID` 恢复。模型采样或自主工具组执行期间，可用 `clavisctl steer SESSION_ID TASK_ID 新要求` 改向。用 `新目标：` 开头可替换原自然语言目标，宿主指定的检查仍有效。
- 自主规划默认启用结果复核。模型需支持函数调用和严格 JSON 输出。配置了 `required_checks` 的任务按宿主条件验收。还可指定 `required_commands` 和 `required_changes`，分别要求复测与文件写入。普通聊天和手工计划仍按各自的协议执行。

## 开发资料

- [多步骤任务评测](docs/agent-eval.md) · [向量记忆](docs/vectors.md) · [离线语音](docs/offline-speech.md) · [回声消除](docs/echo.md)
- [自动团队规划](docs/auto-teams.md) · [可控长期记忆](docs/memory.md) · [音频设备](docs/devices.md) · [双工基准](docs/benchmark.md)
- [持久化任务和重启恢复](docs/durable.md) · [自主编程与验收](docs/coding.md) · [多 Agent 编排](docs/teams.md)
- [标准 Skills 与资源](docs/skills.md) · [MCP 服务](docs/mcp.md) · [受控进程与精确补丁](docs/execution.md)
- [0.19 CPU 语音、持久队列与跨会话反馈](docs/Clavis-Harness-0.19.0.zh-CN.md)
- [0.18 本地全双工语音、并发任务与持久执行](docs/Clavis-Harness-0.18.0.zh-CN.md)
- [0.17 原生语音与自动任务路由](docs/Clavis-Harness-0.17.0.zh-CN.md) · [0.16 规划、MCP 与技能](docs/Clavis-Harness-0.16.0.zh-CN.md)
- [0.15 源码与协议变动](docs/Clavis-Harness-0.15.0.zh-CN.md) · [0.14 架构和协议基线](docs/Clavis-Harness-0.14.0.zh-CN.md)
- [Rust 工具注册和审批](docs/tools.md) · [本地工作区、文档和 MCP](crates/local/README.md)
- [模型协议与路由](crates/model/README.md) · [双工、语音、任务委托](docs/realtime.md)
- [上下文和持久化](docs/context.md) · [验证记录](docs/validation.md)

升级到 0.19 前请停服并备份整个状态目录。0.19 会自动迁移到 SQLite schema 15。0.15 至 0.18 沿用 0.14 的 SQLite schema 14，更早的版本首次启动时自动迁移。请使用升级前的备份回退。0.1 与 0.2 的旧文件操作票据需重新审批，0.3 至 0.14 的同工作区文件票据可在有效期内继续使用。旧版未绑定命名空间的记忆写入需要重新确认。守护进程面向单用户本机环境，状态目录和凭据必须保持私有。会话间共用文件工作区。第三方进程和原生回调需要宿主信任。
