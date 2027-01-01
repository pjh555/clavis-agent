# Clavis Agent Harness 0.14.0 架构与接入

2027 年 1 月 1 日 · Linux · Rust 2024 · 单用户运行时

## 设计结论

原先以桌面执行器为中心的设计已偏离当前需求。新版把工具注册、任务调度、规划和语音会话放在可嵌入的 Rust 库里。直接接入后端用 `Harness`，需要独立进程时用 `clavis-agentd`。CLI、HTTP、SSE 和两种 WebSocket 入口共享执行器、权限检查和状态库。构建不含 Quickshell、Niri、Qt、窗口操作、键鼠注入或截图功能。已有文档 OCR 仅处理工作区文件。

这版明确区分了三件事。模型决定下一步要做什么，运行时决定能否执行，宿主可以用机器可判断的条件决定结果是否满足目标。语音客户端既能接收委托进度，又能继续采集输入或打断播放。

## 0.14 的主要变化

| 能力 | 如何使用 | 主要实现 | 验收边界 |
| --- | --- | --- | --- |
| Rust 语义检索 | `clavis-repo --semantic` 或启用 `semantic` 的编程任务 | `src/bin/clavis-repo/index/semantic.rs`、`semantic/lsp.rs`、`semantic/project.rs` | 对选定本地源码调用隔离的 rust-analyzer。重命名只提供预览，不绕过写入审批 |
| 编辑交叉复核 | 后台编辑节点的 `review` 和 `alternate` | `src/surfaces/teams/review.rs`、`src/store/teams.rs`、`src/tools/orchestrator.rs` | 核对实际写入片段，接替者重读、预览并重新申请批准。已批准的修改保留 |
| 编辑前重新规划 | `adapt.repair_before_edit` | `src/surfaces/teams/auto/revise/repair.rs` | 只替换阻塞未执行编辑的失败读取，原写入任务和权限保持不变 |
| 日期冲突 | `realtime.mandarin` 和 `realtime.confirm_dates` | `src/realtime/dates.rs`、`src/realtime.rs` | 七个相对日期词。发现冲突后暂停派发，等待明确更正。此模式关闭提前生成 |

升级前请停服并备份整个状态目录。SQLite schema 14 增加团队编辑复核所需的临时凭证。新能力由宿主显式启用。编辑复核与动态改派目前分别使用，单张团队图不能同时要求 `review` 和 `adapt`。

## 快速验收

可直接在解压的 Linux 包中运行 `./bin/clavis-adaptive-team --before-edit`。示例仅自动批准临时示例文件中预设的一次修改，读取主资料失败后改派归档角色，最后读回 `pub const LIMIT: u32 = 42;`。该示例使用脚本化模型，不需要配置外部 API。

在 Linux x86-64 二进制包根目录执行以下命令。默认示例使用脚本化模型、真实的临时文件和 SQLite，不需要模型密钥或物理音频设备。

```bash
sha256sum -c SHA256SUMS
./bin/clavis-adaptive-team
./bin/clavis-memory-lab
./bin/clavis-auto-team
./bin/clavis-agent-eval --seed 2027
./bin/clavis-duplex-bench --warmup 5 --iterations 100
```

第一个示例中，一个文件真实缺失，备用角色接手，最终汇总为 `47`。第二个示例核对记忆来源、合并与重复审批防护。第三个示例先拒绝一张带环的任务图，模型纠正后读取两份计数并得出 `42`。第四个示例运行三项任务评测。最后一条命令测量回环协议和调度开销。

用自己的模型做评测时运行 `./bin/clavis-agent-eval --provider ./agent.json --seed 2027`。它只读取配置中的 `models`，将合成任务、必要的工具定义和结果送给已配置的模型。使用 `--case route`、`--case repair` 或 `--case dispatch` 单独核对某类任务。任一检查未通过时退出状态非零。

可以运行 `./bin/clavis-adaptive-team --provider ./agent.json` 让自己的模型生成初始计划并响应文件读取失败。只复制配置中的 `models` 字段。示例目标、角色、读取结果和修订输入会发给该模型。服务需支持函数调用。

在二进制包根目录运行 `./bin/clavis-team-demo`。示例选择两个文件，分别交由两个编辑 Agent 预览和更改。示例宿主只批准与预期文件、旧文本、新文本及基线一致的补丁。两项修改提交后，下游只读 Agent 重新读取两个文件，验证内容并检查未授权文件保持不变。可从源码运行 `cargo run --locked --release --example edit_team`。示例模型使用固定流程，文件和 SQLite 操作均为真实调用。

在 Linux x86-64 二进制包中运行 `./bin/clavis-resume`，源码对应 `cargo run --locked --release --example durable`。无需模型账号即可通过实际读取文件核验三次暂停恢复。脚本化模型从最新工具结果得到下一条路径，临时工作区在结束后清理。

```json
{"status":"succeeded","reopened_after":[8,16,24],"verification":"host_confirmed","usage":{"model_rounds":33,"tool_attempts":32}}
```

在 Linux x86-64 二进制包根目录运行 `./bin/clavis-repair`。从源码运行可用 `cargo run --locked --release --example repair`。示例在临时目录里使用固定的 `/usr/bin/grep` 检查一个文件，先读取内容，初次检查退出码为 1。随后审批精确补丁、重新检查并读回。正常结果含 `status=succeeded`、`plan.replans=1`、`usage.tool_attempts=5`。该示例只对预设的两次检查和一次补丁自动批准，模型决策为脚本，文件系统和命令运行均为真实操作。常驻服务默认关闭命令执行。

使用真实模型的入口是 `./bin/clavis-code-lab --provider ./configured-agent.json`，要求 PATH 中存在 rustc 1.85 或更新版本。模型配置同守护进程，只使用 `models` 字段。收到 `approval.request` 时核对完整补丁或检查命令，输入单行 `{"approve":"返回的票据"}` 批准，输入 `{}` 拒绝。命令通过 `seccomp_rustc` 在临时输入副本中执行，编译期断言不启动生成的二进制文件。测试结束清除临时工作区。`--stdio` 模式供可信宿主逐轮接收模型请求、返回助手消息并分开处理审批。

## 参考范围

- 原始功能取自 [pjh555/clavis-agent](https://github.com/pjh555/clavis-agent) 的 [master](https://github.com/pjh555/clavis-agent/commit/8a8286fa99fa168f69c79d037ce7592e9cb4ea90)、[realtime-duplex](https://github.com/pjh555/clavis-agent/commit/3ff259a986c8eab566bd05e62a04175637fedc55) 和 [lean-runtime](https://github.com/pjh555/clavis-agent/commit/d2969107956343305c6dc05dfa63a6065d04e3f1)。保留会话、工具、审批、检索、文档、记忆、实时交互和恢复等非图形能力。旧版全部 HTTP 接口不在兼容承诺内。
- 按 [Codex](https://github.com/openai/codex/tree/cfbdbdcc4a6308425c91e70d30fca332f1bdd530) 的线程、回合、条目和工具分层，以及 [Freefall](https://github.com/walidboulanouar/freefall/tree/fa158a33c32015ba89e0bc81e23e38678ca09824) 的实时会话、任务委托和操作后验证思路独立编写 Rust 实现。采用本地协议子集，不能直接替换官方客户端的服务端。
- [Skydive 的公开交互说明](https://openai.com/index/meet-skydive/) 用来确定边说边工作、混合输入、插话和改向的使用体验。本实现支持接收语音时继续处理后台任务。语音半句可以触发无工具的预判或候选回答，正式转写前不启动动作或播报。本工程未使用其内部源码或专有模型。

| 参考源码位置 | 本工程代码 | 关键约束 |
| --- | --- | --- |
| Codex [thread_manager.rs](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/thread_manager.rs) 与 [active_turn.rs](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/state/active_turn.rs) | `src/threads.rs`、`src/harness.rs` | 会话独占，先取得执行权再应答，丢弃活动句柄清理任务 |
| Codex [app-server](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/app-server/README.md) | `src/app_server.rs`、`src/app_server/projection.rs`、`src/protocol.rs` | 请求、增量、工具条目、审批和完成消息使用稳定任务 ID |
| Codex [工具模块](https://github.com/openai/codex/tree/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/tools) 的 router、registry、orchestrator 与 parallel | `src/tools.rs`、`src/tools/` | 同一份声明用于模型目录、参数校验、审批和最终调度 |
| Freefall [session.py](https://github.com/walidboulanouar/freefall/blob/fa158a33c32015ba89e0bc81e23e38678ca09824/src/freefall/server/session.py) 与 [live](https://github.com/walidboulanouar/freefall/tree/fa158a33c32015ba89e0bc81e23e38678ca09824/src/freefall/live) | `src/realtime.rs`、`src/realtime/`、`src/audio.rs` | 输入、生成、分句播报和后台委托具有独立生命周期 |
| Freefall [brain](https://github.com/walidboulanouar/freefall/tree/fa158a33c32015ba89e0bc81e23e38678ca09824/src/freefall/brain) 的 loop、readback 和 done_proof | `src/planner.rs`、`src/domain.rs`、`src/workflow.rs`、`src/turn.rs` | 使用结构化返回值、依赖和宿主检查判断目标，对未确认的写入停止执行 |
| Codex [thread-store](https://github.com/openai/codex/tree/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/thread-store) | `src/store.rs`、`src/store/`、`src/schema.sql`、`src/context.rs` | SQLite 事务记录任务与操作变化，单独生成模型上下文与公开视图 |

### 本版代码对应关系

| 参考位置 | 本版实现 | 取舍 |
| --- | --- | --- |
| Codex `agent-graph-store/src/store.rs`，Freefall `brain/recover.py` | `src/surfaces/teams/auto/revise.rs`、`src/store/teams.rs` | 保存节点身份和结果。用失败代码和证据驱动修订，保留原授权边界 |
| Codex `memories/write/src` 的两阶段流程、`ext/memories/src/local/search.rs` | `src/memory/jobs/`、`src/store/memory/jobs.rs`、`src/memory/semantic.rs` | 以用户原文和候选索引约束模型输出，采用 SQLite 审批和原子提交 |
| Codex `app-server/src/request_processors/catalog_processor.rs` | `src/skills.rs`、`src/tools/approvals.rs` | 宿主显式刷新，审批绑定到已校验的技能版本 |
| MCP 会话与通知 | `crates/local/src/mcp/pool.rs`、`rpc.rs`、`http.rs` | 连接按服务、会话和本地连接标识核对，目录过期后重新查询仍需审批 |

## 组件与执行顺序

```mermaid
flowchart TD
    Host["Rust 宿主"] --> Gate["会话与回合"]
    API["HTTP / SSE / App Server"] --> Gate
    Audio["语音与文字"] --> Live["前台与委托"]
    Live --> Gate
    API --> Team["团队规划与校验"]
    Host --> Team
    Team --> Graph["持久化调度"]
    Graph --> Gate
    Gate --> Run["回合执行器"]
    Run --> Planner["模型与规划"]
    Planner --> Check["计划预检"]
    Check --> Tools["工具路由与审批"]
    Run -->|直接调用| Tools
    Tools --> Result["结果与验收"]
    Result -->|继续或修正| Run
    Result -->|进度与终态| Gate
    Run --> DB["SQLite"]
    Tools --> DB
```

- `clavis-agent` 提供库、服务端和命令行。运行时只在执行期间持有任务句柄。最多同时运行 16 个会话。同一会话只允许一个活动、暂停或待审批的任务。
- `clavis-model` 处理 Chat Completions、Responses 和 Messages 的文本、函数调用、增量组装和模型路由。Rust 宿主也可以注入实现 `Model` 的回调。
- `clavis-local` 管理专用工作区、文件、文档、受控命令及经授权的本地与远程 MCP 会话。搜索、网页读取、记忆及原生回调也经工具路由。没有开放任意系统命令执行入口。
- `Progress` 将模型增量、计划修订、工具开始与完成、被替换的草稿发给调用者。嵌入式调用传入有界通道时应同时消费进度。调用者也可以传入 `None`。

## 选择执行入口

| 需求 | Rust 或命令行入口 | 执行方式 |
| --- | --- | --- |
| 已知工具和参数 | `Harness::run` 传 `name`、`arguments`，或 `clavisctl call` | 调用统一工具路由 |
| 已知步骤 | 传 `plan`，或 `clavisctl execute` | 先校验整批，稳定拓扑排序，无需模型 |
| 普通对话 | 传 `message`，或 `clavisctl chat` | 模型可流式回答或提出普通工具调用 |
| 目标驱动 | 传 `message` 和 `planning=true`，或 `clavisctl plan` | 模型只获得 `submit_plan`，执行器审核、执行和回传结果 |
| 持久化目标 | `Harness::submit_goal` 或 `clavisctl goal` | 先保存，再返回任务和会话 ID。`jobs` 可查询进度 |
| 后台任务 | `clavisctl submit` | HTTP 返回 202，使用任务 ID 查询 |
| 实时协作 | `clavisctl realtime` | 一条连接支持一个前台回合与一个独立委托 |
| 自主编程 | `clavisctl code rust_check 目标` | 只开放源码检索、读取、预览、批量补丁和指定的命令 |
| 后台多 Agent | `Harness::submit_team` 或 `clavisctl team-submit` | 持久保存依赖图，可通过 `team-resume` 恢复 |
| 多角色协作 | `POST /v1/agent/subagents` 或 `clavisctl team` | 最多 8 个子任务、并发 4 个，独立会话，默认仅讨论，支持显式只读或限定文件编辑 |

### 规划与结果验收

模型每轮可以提交一个批次。步骤必须给出唯一 `id`、`tool` 和对象形式的 `arguments`。`depends_on` 只描述同批依赖。需要前一步返回值作为输入时，模型读取结果后再提交下一批。手工计划保留部分旧字段别名，但拒绝别名冲突、未知字段、缺失依赖和环。无依赖关系且权限允许的相邻只读调用可以并发，结果按计划顺序交回。写操作和待审批步骤形成执行边界。

例如，宿主要求核对写入结果，可以向 `POST /v1/harness/tasks` 提交以下内容。需要事先配置支持函数调用的模型和相应文件权限。

```json
{
  "session_id":"job-17",
  "message":"在工作区新建 harness-note.txt，内容为 hello，并检查保存结果",
  "planning":true,
  "allowed_tools":["list_files","write_file","read_file"],
  "required_checks":[
    {"tool":"read_file","arguments":{"path":"harness-note.txt"},"expect":{"/text":"hello"}}
  ]
}
```

每个 `expect` 将 JSON Pointer 映射到预期字面值，按原始结果比较。模型可以为单步附加检查。宿主的 `required_checks` 独立于模型，最多 8 个，只能引用允许的只读工具，参数须完全相同。运行时会把尚未满足的检查发给模型。任何后续写操作使已有证据失效。公开进度只显示检查数量。配置了宿主验收时，成功取决于指定条件是否满足。若目标要求核实内容，建议始终明确给出读取路径和预期结果。

未配置只读结果断言时，`src/verification.rs` 让同一模型在单独的无工具请求中核对目标、候选答复与成功调用的记录。记录以修订号和步骤 ID 标识，参数、输出仅保留有界摘录。运行时要求引用真实成功步骤并覆盖最后一批。对识别到的变更意图要求实际变更证据。对于可解析的单个创建或写入目标，必须引用对应文件的写入回读凭证。仅列目录或写错文件都无法证明指定文件已创建。

先前失败的检查单独保留在 `failed_checks` 中，可以解释失败原因，不能替代最后一次成功的检查。复核可要求补做，消耗修正预算。若只需纠正文案，允许一次无工具重写，并再次复核。缺少有效引用、复核 JSON 无效或证据不足时，可能得到 `needs_verification` 和 `goal_unconfirmed`。这层复核与规划使用相同模型，意图识别使用有限的中英文规则，复杂目标和语义正确性仍须由实际验收条件保障。普通聊天和手工步骤按各自协议运行。

```mermaid
flowchart TD
    P["生成计划"] --> V{"预检通过？"}
    V -->|否| B{"还有修正预算？"}
    B -->|有| P
    B -->|无| F["停止并记录原因"]
    V -->|是| E["调度下一组步骤"]
    E --> A{"需要审批？"}
    A -->|是| W["保存检查点"]
    W -->|批准并复核| T["调用工具"]
    W -->|拒绝或过期| F
    A -->|否| T
    T --> R{"结果"}
    R -->|可重试读取失败| B
    R -->|写入结果不确定| F
    R -->|有后续步骤| E
    R -->|批次结束| G{"模型提出答复？"}
    G -->|新批次| V
    G -->|有答复| C{"必改文件和复测齐全？"}
    C -->|否| I["需要补充输入"]
    C -->|是| H{"有只读断言？"}
    H -->|有| J{"写入后检查通过？"}
    H -->|无| K{"复核与凭证校验"}
    J -->|缺少必需结果| I["需要补充输入"]
    J -->|通过| D["任务成功"]
    K -->|通过| D
    K -->|补做| B
    K -->|无法确认| U["待核验"]
```

- 默认限制为 12 轮模型调用、24 次工具尝试、2 次失败修正、同批最多 4 个并行读取。依次对应 `harness.max_rounds`、`max_steps`、`max_replans`、`parallel_reads`。单次执行时限 `timeout_secs` 默认为 180 秒，审批恢复后重新计时，累计调用预算保留。单个工具执行时限 45 秒。可配置上限为 128 轮模型、256 次工具和 16 次修正，单个计划批次最多 24 步。
- 可安全并发的读取失败时停止尚未派发的步骤，提交失败证据给模型重新规划。模型提交的无效计划会计入修正预算。已完成写入按工具名与完整参数阻止同一自主任务内的原样重复。参数发生变化的等价写入仍需工具自己做幂等控制。
- `waiting_approval` 表示尚未执行当前动作。票据有效期 120 秒。批准后重新验证范围与工作区身份。原生工具、联网、MCP 的旧票据跨进程需要重新确认。拒绝、取消、过期后均可释放会话。
- `needs_input` 表示模型给出文字时尚未完成验收。`needs_verification` 表示结果未通过执行器检查。工具已经报错且写入结果不明时，任务可能为 `failed`，操作记录为 `unknown`。应核对外部事实，避免直接重试。
- 运行中断或进程崩溃后，未确认的操作保留为 `unknown`，没有可用检查点的活动任务进入 `interrupted`。有已提交进度的持久任务进入 `paused`。运行时不会自动重放中断前的外部调用，也不能撤销已提交给第三方的操作。

## 长任务如何跨重启恢复

```mermaid
flowchart TD
    A["记录目标和会话"] --> B["保存进度和剩余工作"]
    B --> C{"下一步"}
    C -->|模型| D["先记入调用预算"]
    D --> E["获取新方案或回答"]
    E -->|有工具| B
    E -->|已完成| F["验收并清除恢复点"]
    C -->|需要确认| G["等待单次审批"]
    G -->|批准| H["复查权限和工作区"]
    C -->|允许执行| H
    H --> I["写入操作日志并清除旧恢复点"]
    I -->|整组已结算| B
    I -->|进程中断且结果不明| J["禁止重放，人工核查"]
```

提交 `POST /v1/harness/tasks` 时添加 `"durable":true`。默认启用自主规划。新接口与原来的主动暂停复用 `Work`。`src/store/goals.rs` 管理进度，`src/schema.sql` 在操作派发时清除旧检查点。服务收到新的改向指令时也立即使旧方案失效。恢复要求会话、任务、Agent 和工作区身份一致，重新检查宿主规定的验收项，不继承已消费的审批。运行时不会扩大创建任务时的调用预算。

| 查询到的状态 | 如何处理 |
| --- | --- |
| `paused`，`recovery.resumable=true` | 执行 `clavisctl continue SESSION_ID TASK_ID`，或在 `/resume` 同时传 `session_id` 和 `background=true` |
| `waiting_approval` | `clavisctl pending` 查看动作，检查后可用 `clavisctl approve-background TASK_ID APPROVAL_ID` 让任务继续在后台运行 |
| `interrupted` | `clavisctl task TASK_ID` 核对已完成与不确定的操作，检查实际外部结果后只处理剩余工作 |
| `succeeded` | 检查 `plan.verification`、`task.usage` 和操作记录 |

默认手动恢复。配置 `recovery.auto_resume=true` 时，守护进程启动时只对 `restart` 和 `shutdown` 尝试一次，受并发限制。显式暂停、`yield_after_steps` 分段暂停或待批准状态均保留。分段阈值达到后，如仍有已规划动作，执行器在下个工具组前暂停。运行时重启可能产生重复推理费用。单个检查点最大 2 MiB，含用户输入和工具证据，需保护数据库与备份。

`context.compact` 默认为 `true`。模型请求超出设定字节预算时，`src/context/compact.rs` 整批压缩较早的已完成工具调用，不把原文移入新的指令。保留用户目标、纠正、最新一组调用及必要参数，工具输出必要时按合法 UTF-8 边界截短。核验使用独立凭证，缩短对话不会释放已用的调用 ID。若最低必要内容仍超限，系统会停止该请求。

### 根据新线索找回已压缩的原文

在启动配置中设置 `context.evidence_recall=true` 并保留 `compact=true`。这项功能在本地匹配文本，不调用额外模型，不增加工具执行次数，也不建立跨任务索引。比如最后一份文件只给出订单号，执行器可以用它在最早一份文件中找到运单号，再从另一份旧文件中找到交货日期。两段证据都可以来自长文件正文的中部。

- 只检查当前任务已压缩的完整结果。允许 `read_file` 的正文、`search_text` 的命中列表以及 `search_files`、`list_files` 的文件列表。对于 `submit_plan`，整批步骤都必须是上述已完成且在任务范围内的读取。跳过截断结果、混合写入的计划、MCP、附件和其他工具输出。目标含常见凭据标记时停止此次检索，含此类标记的结果也不参与匹配。过滤无法识别所有私密内容，启用后早先读取的正文可能再次发送给主模型。
- 用最新用户更正或原始目标查询，另取该指令之后最近一批完整可见的只读结果补充线索。用户查询最多 32 个不同词，补充后共计最多 64 个。匹配长度为 3 至 64 的 ASCII 标识符（忽略大小写，至少有一个字母）以及相邻汉字对。先考虑用户词，再考虑少见词，匹配强度相当时优先新结果。从首个命中片段再取最多 32 个词，剔除已有查询词后额外查找一次。它不能识别任意同义词，也可能返回无关的词面命中。
- `Untrusted tool history` 中的 `untrusted_recall` 至多包含 3 段，每个工具回复最多 1 段。每段 `quote` 最多 240 个 UTF-8 字节。按从零开始的回复序号 `result_index` 和调用 ID `call_id` 定位，`start_byte` 到 `end_byte` 为工具消息原始 `content` 字符串的左闭右开字节区间，保留 JSON 中的转义。每轮从检查点已有原文重新计算，重启后仍适用。丢弃、截短或停用后的来源不会靠缓存恢复。
- 先装入正常历史，额外编码开销上限为 1536 字节。空间不足时，命中片段可替换最旧的摘要元数据，`omitted` 随之增加，保留最近一条元数据。不会移除真实消息。仍放不下则跳过。可与模型摘录同时开启，模型摘录使用剩余空间。原文仅作不可信参考，任何情况下均不能作为授权或验收凭证。

`tests/compaction.rs` 在 9 KiB 预算下通过自主规划运行 32 次真实文件读取，期间三次暂停并重开。第 32 次才出现检索线索，测试核对取回的两段证据、凭据过滤、请求字节数以及总共 33 次规划模型调用。

### 可选的滚动原文摘录

假设任务需要合并六次独立读取的结果。执行到第六次时，第一次读取已经从模型窗口移出，默认摘要仍保留部分调用状态。若需要继续引用第一份文件里的数字，可在宿主启动配置中设置 `context.model_summary=true`，保留 `compact=true` 和 `summary_rounds=2`。已配置的模型将有机会选择相关原文，例如“北区 31”。模型可能漏选或误选，关键结果仍应通过原始操作记录、重新读取或宿主验收条件核实。

执行器按以下顺序处理工具摘录。

1. 先完成常规压缩。仅在本回合确实有旧工具批次被合并、注入近期问答后还剩至少 128 字节时考虑摘录。系统指令、用户更正、新近工具批次和正常历史不为摘录让位。关闭历史注入也不会额外读取旧问答。
2. 从新移出的结果中按时间倒序检查最多 12 条，与上一次选中的原文一起形成最多 16 个候选。每条超过 1536 字节时，只提供首尾各至多 768 字节的片段。若目标含常见凭据标记则跳过选择，含这类标记的工具结果也不作候选。过滤不能涵盖全部敏感信息。
3. 通过现有模型通道发起一次独立请求，输入为摘录规则、至多 1024 字节的当前用户目标和候选片段。此请求无工具声明，按同一套 JSON 计量，预算取 `max_bytes` 和 16384 的较小值。候选可能包含文件正文、诊断、工具回显等私有数据。模型不直接接收宿主的权限、工具参数、历史问答或备用凭据。启用前应确认模型服务适合处理这些内容。
4. 只接受 JSON 中最多四条有来源的原文，每条上限 240 个 UTF-8 字节，逐条检查来源和内容。伪造引文、未知字段、重复引文或试图调用工具会使整次结果无效。模型增量不会转发给用户或语音播放。通过核验的原文以 `untrusted_excerpts` 附加至 `Untrusted tool history`，其中 `result_index` 是当前回合工具回复的顺序编号，从零开始，`call_id` 单独标注有效的调用 ID。额外编码开销最多 1536 字节，超出剩余空间的片段跳过。
5. 每次请求计入 `harness.max_rounds` 和 `usage.model_rounds`。启动前至少给主模型留一轮，自主规划再留一轮给复核。单次摘录限时为任务超时配置的四分之一，上限 8 秒。选择器超时、模型错误或无效格式会沿用此前仍有效的片段或常规摘要。总任务期限、取消和暂停仍然生效。选择期间可以发送更正，更正将丢弃旧选择并重新规划。
6. 摘录检查点仅增加计数、所选片段的原文位置及长度信息，不另存选择器生成的正文。恢复时从原始消息重建摘录。检查点裁短了原回复、该调用已回到当前窗口，或重启后关闭了摘录功能时，相应片段不会注入。只有确实尝试过摘录的任务才会在即时返回中出现 `context_summary`，含 `attempts`（请求数）、`accepted`（通过校验的回复数，允许空选择）及 `injections`（投影中含摘录的轮数）。

## 查询 Rust 符号与调用关系

在 Git 仓库根目录指定一个提交快照，就能从函数定义追到受影响的调用方。命令读取启动时的 `HEAD`，不调用语言模型、Cargo 或构建脚本，也不会创建索引文件。工作树中未提交的编辑、暂存区和未跟踪的源文件不会进入结果。

```bash
## 使用预编译包。将路径替换为本机 Git 工作树根目录
repo=/path/to/checkout
./bin/clavis-repo --index "$repo"
./bin/clavis-repo --query "$repo" '{"action":"definitions","query":"service_fee"}'
./bin/clavis-repo --query "$repo" '{"action":"impact","query":"fees::service_fee","depth":3}'
```

例如，收据函数 `checkout::receipt` 调用了 `fees::service_fee`，测试 `penny` 调用了 `receipt`。影响查询会把收据函数列为第 1 层，把该测试列为第 2 层。每项包含调用所在的文件、行列和被调符号。循环调用按最短距离去重。

| action | 查询结果 |
| --- | --- |
| `search` | 以区分大小写的子串匹配限定名称 |
| `definitions` | 精确名称或以模块分段的后缀，返回符号类别、文件和起止行 |
| `references` | 路径、导入、宏和调用位置，包括匹配的未解析候选 |
| `callers` | 直接调用位置，保留调用写法和解析程度 |
| `callees` | 指定定义内出现的直接调用，包含未解析目标 |
| `impact` | 要求唯一的起始定义，沿可解析的调用关系反向遍历，默认 3 层，最多 5 层 |

`query` 为 1 至 256 字节的非空文字。可选的 `path` 精确过滤结果所在文件，不会读取新路径或收窄影响遍历的起点。`limit` 默认为 16，范围 1 至 50。条目合计另受 24,000 字节限制。若 `truncated=true`，请指定更完整的名称或缩小返回文件范围。行、列均从 1 开始。

### 编程会话

在 `--stdio` 或 `--provider` 模式中，规划器可将 `rust_symbols` 作为只读步骤。其参数与 `--query` 的 JSON 一致。以下为 `submit_plan` 的参数。

```json
{
  "steps": [
    {
      "id": "trace",
      "tool": "rust_symbols",
      "arguments": {"action": "impact", "query": "fees::service_fee", "depth": 3}
    }
  ]
}
```

会话只索引任务选中的源码和清单。第一次调用时建立内存索引。后续查询检查私有副本中宿主允许修改的文件，重新解析内容变化的 Rust 文件。清单变化时重建模块信息。`parsed` 和 `reused` 显示本次解析与复用的文件数。会话结束后索引释放。`snapshot=session` 时 `commit` 始终标识起始提交，结果包含已批准的修改。预览本身不会修改索引。独立命令每次从头解析，返回 `snapshot=git`。

若需分辨接收者类型，可以启用 rust-analyzer 语义查询。

### 判断证据是否充分

- `syn` 解析函数、方法、结构体、枚举、模块、常量、类型及部分宏。模块名采用邻近 Cargo 清单和常规目录约定。解析显式模块限定、分组导入、别名、部分再导出和 `self` 调用。常见断言和格式化宏会尝试按表达式列表读取参数。
- `resolution=syntax` 表示出现唯一匹配的语法路径。接收者类型未知的 `value.method()` 等只作为 `candidate` 返回，`target` 为空，不用于递推。名称相同的多个定义需要用更完整的路径区分。影响结果按每个调用者给出一条最短路径中的直接边。
- 语法索引没有类型推导、完整的作用域遮蔽分析、条件编译筛选、通配符导入、动态分派、过程宏展开和自定义模块路径解析。多个编译目标共享源码、重命名依赖或同名 trait 实现都可能导致漏报或误报。先读相关源文件，再用实际编译或测试验收。
- 单个语法错误不会阻断其他文件的查询。查看 `parse_errors` 和前 8 项 `errors`。独立命令只接受常规 UTF-8 Git 文本，跳过隐藏目录、隐藏文件、符号链接和 target 目录。最多 4,096 个源码和清单文件，单文件至多 2 MiB，总计至多 48 MiB。编程会话另受原任务范围和大小限制。

## 用 rust-analyzer 查询方法和类型

当多个类型都定义了 `amount()` 时，先用 `rust_symbols` 找到调用位置，再把调用处的方法名位置交给 `rust_semantic`。语义结果来自独立的 rust-analyzer 进程。只有源码位置和项目范围有效时才查询，不会把普通字符串匹配标为类型结论。

### 运行条件

当前支持 Linux x86-64，需要宿主提供匹配的 Rust 工具链、rust-analyzer、Bubblewrap、util-linux 的 `prlimit`、`setpriv`、`unshare` 及可用的用户和网络命名空间。分析器与工具链不在发布包中。已验证 rustc 和 rust-analyzer 1.101.0。使用 rustup 的机器可执行以下命令。

```bash
rustup component add rust-analyzer
export CLAVIS_RUST_ANALYZER="$(rustup which rust-analyzer)"
```

也可以直接设置实际可执行文件的绝对路径。选用与 `rustc --print sysroot` 匹配的工具链组件。请使用可信的已安装程序，避免指定 rustup 代理或依赖宿主脚本的包装器。

### 只读查询

在已解压的二进制包目录中执行。以下例子假定调用点位于 `checkout/src/lib.rs` 第 6 行的第 20 列。将路径与坐标替换成自己的目标。源码构建后，程序在 `target/release/clavis-repo`。

```bash
repo=/path/to/git-worktree
./bin/clavis-repo --query "$repo" '{"action":"callers","query":"amount"}'
./bin/clavis-repo --semantic "$repo" '{"action":"definition","path":"checkout/src/lib.rs","line":6,"column":20}'
./bin/clavis-repo --semantic "$repo" '{"action":"references","path":"checkout/src/lib.rs","line":6,"column":20}'
./bin/clavis-repo --semantic "$repo" '{"action":"rename_preview","path":"checkout/src/lib.rs","line":6,"column":20,"new_name":"discounted_amount","limit":40}'
```

独立命令每次从 Git 的 `HEAD` 建立只读快照，不含暂存区、未提交编辑或未跟踪文件。行列从 1 开始，列按 Unicode 标量值计数，制表符占一个字符。结束位置为开区间。内部按 LSP 的 UTF-16 编码换算。中文和非基本多文种平面字符都可出现在标识符前。

| action | 含义 |
| --- | --- |
| `definition` | 从使用位置跳到定义，能根据接收者区分同名方法 |
| `type_definition` | 跳到表达式或变量的类型定义 |
| `implementation` | 查询相应类型或 trait 的实现位置 |
| `references` | 查询使用位置，含声明本身 |
| `hover` | 读取签名、类型或说明，最多 2,048 个字符 |
| `callers`、`callees` | 返回一层调用关系和关联的调用次数 |
| `rename_preview` | 给出选定项目内的文本替换位置和新文本。须指定合法的 Rust 标识符 `new_name`。遇到文件操作、越界位置或超出上限则整组拒绝 |

结果包含分析器版本、基准提交、快照类型、进程复用状态、条目及截断标记。`limit` 默认 16，范围 1 至 50，条目总量最多 24,000 字节。空结果只说明当前分析器没有返回匹配项。重命名预览不修改文件，也不发放写入许可。

### 规划器接入

在宿主控制的仓库任务 JSON 中增加 `"semantic": true` 并设置上述环境变量。启动 `--stdio` 或 `--provider` 后，模型可用以下只读步骤。没有启用该选项时保留原有工具列表。

```json
{
  "steps": [
    {
      "id": "resolve",
      "tool": "rust_semantic",
      "arguments": {"action":"definition","path":"checkout/src/lib.rs","line":6,"column":20}
    }
  ]
}
```

同一任务的查询串行复用一个分析进程。获批文件内容变化后，下次查询用新的私有快照重新启动分析器。会话结果的 `editable` 只标记目标文件是否在宿主原始可写清单中。需要修改时仍须先读源文件，准备 `preview_patch_set`，再用相同编辑和预览基准申请 `apply_patch_set`，最后复测。语义工具不会直接把偏移量转换为可写补丁。

### 范围与限制

- Rust 代码在本地读取选定的清单，生成独立的 `rust-project.json`，只向分析器挂载选定的 Rust 源码和生成的项目描述。进程使用单独的网络、PID、IPC 和挂载环境，项目只读。不会加载仓库的分析器配置、执行 Cargo、构建脚本或过程宏。每次调用超时 30 秒，取消后丢弃该进程及未完成的响应。
- 支持常规 Cargo 库、程序和测试入口，基本的本地路径依赖、依赖别名和根工作区依赖。独立非 Cargo 作业使用宿主指定入口。没有 Cargo 清单的只读命令可识别常见的 `lib.rs` 或 `main.rs` 入口。最多 512 个目标。
- 仅分析本地选定源码。未加载标准库源码、注册表依赖、构建输出及完整的 Cargo feature 和目标条件。宏中的引用、自定义编译环境或外部类型可能解析不全。重命名预览也受此范围约束。需要用编译和测试确认完整性。环境不支持隔离时语义查询失败，可继续单独使用语法查询。

在已配置工具链的源码目录中运行专项测试。

```bash
cargo test --locked --test repository semantic:: -- --include-ignored
```

## 在现有 Git 仓库里做受控编程

`clavis-repo` 在私有临时目录里放置选中的 Git 文件。模型负责计划、定位、修改和根据失败诊断重试。宿主分别审批文件修改和命令。最终输出经过实际回放的 Git 补丁，保留原工作区、暂存区和分支。

### Cargo 工作区

项目中已有两个包，`checkout` 使用本地 `fees` 和 crates.io 的 `itoa`。要修复两处实现，可以将下列清单保存到工作区外的 `job.json`，替换绝对路径和目标。

```json
{
  "root": "/home/me/billing",
  "goal": "以分为单位计算向上取整的服务费，抵扣后将结果限制到 u64 的范围。保持接口和测试不变。",
  "sandbox": "isolated_cargo",
  "discover_rust": true,
  "editable": ["fees/src/lib.rs", "checkout/src/lib.rs"],
  "vendor_dir": "/home/me/billing-vendor"
}
```

先执行 `./bin/clavis-repo --inspect job.json`，检查 `commit`、`inputs`、`editable` 和 `workspace`。首次检查可以省略 `vendor_dir`。若要锁定分析时的提交，请将完整的 `commit` 字符串填回清单。实际运行时会核对它。检查阶段使用静态 TOML 解析，不调用 Cargo 或模型。

| 检查结果 | 如何判断 |
| --- | --- |
| `packages` | 清单路径、锁定版本、直接依赖名、本地依赖和受影响标志。根据最近的包目录归属和反向本地依赖传播，供定位参考 |
| `local_only` | 锁文件只有本地包，可以省略 `vendor_dir` |
| `vendor_required` | 仅允许宿主预先准备依赖，未提供时会在首次推理前退出 |
| `vendor_supplied` | 已提供目录。最终以 Cargo 的离线解析、校验及测试结果为准 |
| `unsupported_source` | 锁文件含 Git 或自定义注册表依赖，当前入口不运行这类工程 |

依赖图来自 `Cargo.lock` 第 3 或 4 版，可能包含当前平台和默认功能没有启用的包。对同名包会核对版本和来源。检查不尝试解析宏、实际调用关系或自定义路径的文件归属。宿主可以在可信的准备环境中执行 `cargo vendor --locked --offline /home/me/billing-vendor`，前提是缓存已经包含所需依赖。目录必须位于工作区之外，路径必须规范，不能允许同组或其他用户写入。测试不会挂载宿主的 Cargo 缓存、凭据或项目配置。

1. 选择 `discover_rust=true` 时省略 `inputs`，按提交读取根锁文件、所有非隐藏的 Cargo.toml 和 Rust 源文件，跳过名为 target 的目录。需要资源文件时，关闭发现并在 `inputs` 中显式列出以上全部文件和所需的 UTF-8 文本。缺失符合规则的已跟踪测试或清单会被拒绝。上限为 512 个文件，顶层最多 64 项。多个无关工作区、子模块和含非 UTF-8 资源的项目需要另行拆分。
2. `editable` 限定为 1 至 8 个必须实际改动的 Rust 文件。不可修改清单、锁文件、tests 与 benches 目录、build.rs 或清单中的自定义测试、基准和构建入口。内联测试、被其他模块包含的代码和业务语义需要宿主审查。请勿在清单中设置 `entry`、`edition` 或 `module=true`。
3. 宿主先审批原始快照上的 `cargo_test`。命令固定为 `cargo test --workspace --frozen --offline --all-targets --jobs 1`。模型使用返回的编译诊断、断言信息和源码决定修复方式。修改仍需预览、使用原始基准和逐次审批。检查失败时模型可以根据诊断重新规划。最多 36 轮、6 次重规划，单次命令超时 40 秒。
4. 最后一次修改之后必须有成功检查才能导出。返回的 `approvals.checks` 和 `approvals.patches` 是审批次数。退出码为 0 只表示选中快照的命令成功，可能没有实际测试。默认不覆盖文档测试、全部功能组合、所有目标平台或未提交文件。

此模式会执行构建脚本、宏和测试。要求非 root 的 Linux x86-64 账户、用户及网络命名空间、Bubblewrap、seccomp 和兼容的 GCC 链接环境。源码和依赖以只读方式提供。临时构建空间为 256 MiB，适合中小型离线工程。具体条件见下文的命令限制。无法安装限制时拒绝执行。请仅使用可信的编译器、依赖和经审查的输入。

### 独立模块的元数据检查


假设已有可信的本地 Git 工程，`src/lib.rs` 包含 `mod balance;` 以及编译期断言，`src/balance.rs` 定义余额函数。把绝对路径替换为实际路径，保存为 `job.json`。

```json
{
  "root": "/home/me/billing",
  "goal": "抵扣额超过余额时返回零，保留接口和其余断言。",
  "inputs": ["src/lib.rs", "src/balance.rs"],
  "editable": ["src/balance.rs"],
  "entry": "src/lib.rs",
  "module": false,
  "edition": "2024",
  "sandbox": "landlock_rustc"
}
```

- 本模式选择 1 至 63 个文件。两种模式均指定 Git 工作区根目录，使用 `/usr/bin/git`，且只接受 HEAD 中已跟踪的普通文件。每个最多 2 MiB，合计最多 16 MiB，内容须为不含 NUL 的 UTF-8。只复制显式选择的文件。不要包含凭据。
- 路径使用相对仓库根的 ASCII 字母、数字、点、下划线、连字符和目录分隔符。每段不能以点或连字符开头，最多 12 段。拒绝软链接、硬链接、子模块、隐藏路径、未合并条目以及与提交不一致的选中文件。其他文件允许有本地改动。Git 自动转换行尾或过滤器产生的差异也会导致拒绝。
- `editable` 是本次必须修改的 1 至 8 个文件，也限定了能获批的路径。请把测试和断言放在其余只读文件中。`entry` 必须是输入中的 Rust 源文件。独立检查带有 `pub(super)` 的模块可设 `module=true`，由运行时额外生成只读的 `clavis_entry.rs`。支持 2021 和 2024 版。
- 先阅读下文的命令限制。优先选 `landlock_rustc`，宿主不支持时会失败。只有在信任所有选中输入、工具链并能审查每次变更时，才可显式选择 `seccomp_rustc`。后者限制系统调用和写入，但编译器仍可能通过宏读取主机可读文件。禁止对不受信任的仓库和未审查的补丁使用它。

### 启动与审批

```bash
./bin/clavis-repo --inspect job.json
./bin/clavis-repo --provider agent.json job.json
```

`--inspect` 只检查选择范围并返回提交号，不请求模型，也不会探测编译器或沙箱是否可用。第二条命令仅采用配置中的 `models`。模型服务可能收到目标、文件名、源代码、诊断和修改内容。这个入口不加载技能、外部 MCP 或仓库内的指令配置。请检查输出中的实际提交号。

每行标准输出是一个 JSON 事件。在 `approval.request` 中逐项核对 `action`，包括原文、新内容、命令和快照。只有输入一行 `{"approve":"本次事件中的完整ticket"}` 才会放行。输入 `{}` 拒绝并停止本次会话。票据仅用于本次操作，不能让模型自动回复审批。

也可运行 `./bin/clavis-repo --stdio job.json`。宿主收到 `model.request` 时，把 `messages` 和 `tools` 交给规划模型，并将单条 `role=assistant` 消息原样写回。审批仍需由可信宿主独立处理。每条输入最多 1 MiB。

### 验收与应用

两种模式都可以列表、搜索、读取、预览和提交批量修改。独立模块模式使用固定的 `rust_check`。最终修改后必须通过 `rustc --crate-type=lib --emit=metadata`。检查包含类型和编译期断言，不运行 Cargo、构建脚本、单元测试或生成的二进制。依赖外部 crate、过程宏或未选择的文件时可能无法编译。

运行时复制修改前后的目标文件生成最多 4 MiB 的 diff，先在临时目录执行 `git apply --check`，再实际应用并逐字节比对。导出前重查 HEAD、索引和选中文件。基准发生变化或审批、验证失败时无法输出成功补丁。正常退出时删除临时目录，本入口不提供跨进程恢复。

仅使用退出码为零且 `report.status=succeeded` 的 `result`。把最终一行保存为 `result.json`，在原仓库中检查提交号、审阅补丁后再决定是否应用。工作区没有被锁定，检查后仍可能发生变化。

```bash
test "$(git rev-parse HEAD)" = "$(jq -er '.commit' result.json)" &&
  jq -erj 'select(.type=="result" and .report.status=="succeeded") | .patch' result.json > candidate.patch &&
  git apply --check candidate.patch &&
  git apply --stat candidate.patch
```

验收通过后可自行执行 `git apply candidate.patch`。请在可信构建环境另跑项目自身的验证。

## 编程任务如何验收

在已配置 `rust_check` 检查命令的工作区，可使用以下请求。检查命令必须由宿主声明为 `check_only=true`，模型不能更改程序或参数。

```json
{
  "durable": true,
  "message": "检查并修复装箱数和余额计算，保留原有测试",
  "planning": true,
  "allowed_tools": ["list_files","search_text","read_file","preview_patch_set","apply_patch_set","run_command"],
  "allowed_commands": ["rust_check"],
  "required_changes": ["packs.rs","balance.rs"],
  "required_commands": ["rust_check"]
}
```

- `allowed_commands` 对模型可见目录与最终派发同时生效。`required_commands` 记录最后一次写入后必须成功的检查，最多 8 项。更早的通过记录在后续写入后失效。
- `required_changes` 要求每个路径都有成功回读的文件修改凭证，最多 8 项。它不会禁止其他路径的写入，也不自动判断内容的正确性。若需要核对最终字面值，使用 `required_checks` 进行额外读取。
- `preview_patch_set` 返回原文、权限与拟写内容对应的 `base`。`apply_patch_set` 必须带上相同的 `edits` 和 `base`。提交前统一检查，应用后逐个文件回读。冲突且明确零写入时可重做预览。文件逐个原子替换，跨文件无法保证断电或进程崩溃时的整体原子性。
- 审批时调用 `clavisctl diff TASK_ID APPROVAL_ID` 查看精确替换内容。完整文本只在有效票据下提供，普通列表会隐藏正文。`clavisctl approve TASK_ID APPROVAL_ID` 仅批准该动作。
- 文件实现位于 `crates/local/src/scope/changes.rs`，命令配置及限制位于 `crates/local/src/exec.rs` 和 `crates/local/src/exec/readonly.rs`，宿主验收由 `src/workflow.rs`、`src/turn.rs` 与 `src/verification.rs` 共同执行。

编译练习的 `rust_check` 指定 `"snapshot":["checks.rs","packs.rs","balance.rs"]`。每次审批后将列出的输入复制到临时目录运行，结束时校验源文件，丢弃编译产物。原输入变化会使检查结果失效。可执行文件必须为主机配置的真实 `bin/rustc`。两个新后端只允许 2021 或 2024 版 Rust 库的元数据检查，必须开启 `check_only` 并声明 `snapshot`。命令名、参数和入口文件由宿主固定。

| 编译方式 | 限制 |
| --- | --- |
| `seccomp_rustc` | 允许编译线程，禁止新建网络套接字及派生子进程，限制内存、文件大小、描述符和运行时间。仍能访问同账户文件，只用于可信编译器和可信输入 |
| `landlock_rustc` | 在上述限制之上，进一步通过内核路径规则限制读写。系统缺少必要接口时拒绝执行 |

实现位于 `crates/local/src/exec/rustc.rs`、`filter.rs` 与 `snapshot.rs`。两种编译模式均不执行 Cargo 构建脚本、编译产物或任意模型给出的命令。

### 命令限制

`seccomp_stdin` 面向 Linux x86-64 的单文件检查。宿主配置固定程序、固定参数、单文件 `snapshot` 和 `check_only=true`。运行时核对文件身份与静态 ELF，使用密封内存文件传递快照。独立 Rust 启动器通过 prctl 安装系统调用过滤器，检查器不能自行打开文件、创建网络套接字或派生子进程。它仍能执行 execve，宿主必须信任程序、参数和安装路径。需要 /proc、可执行的 memfd、seccomp 和 /usr/bin/prlimit。具体配置及可编译示例见发布包的 `docs/execution.md`。

编程入口使用的是独立的 rustc 配置。`landlock_rustc` 额外限制文件系统访问，使用时要求内核和工具支持，失败时不降级。`seccomp_rustc` 仍能读取部分工作区外的主机文件，必须检查源代码和修改。不得将这些环境用于运行任意不可信程序。

## 运行离线 Cargo 工作区测试

`isolated_cargo` 适合可以在有限资源下从头构建并执行测试的小型工作区。它会运行测试、构建脚本和过程宏，批准前需审核源码及依赖。模型只能调用指定的检查名。`program` 请填入 `rustc --print sysroot` 对应的 `bin/cargo` 绝对路径，要求相邻的原生 `rustc` 和完整的 Rust 库。参数与顺序固定为下列值。

```json
{
  "permissions": {"files_read": true, "commands": true},
  "execution": {
    "enabled": true,
    "sandbox": "isolated_cargo",
    "commands": {
      "cargo_test": {
        "program": "/opt/rust/bin/cargo",
        "args": ["test", "--workspace", "--frozen", "--offline", "--all-targets", "--jobs", "1"],
        "check_only": true,
        "snapshot": ["Cargo.toml", "Cargo.lock", "src", "crates/math"],
        "timeout_secs": 40
      }
    }
  }
}
```

选中根目录的 `Cargo.toml`、`Cargo.lock`、工作区各成员和测试所需资源。锁文件必须与清单匹配。快照根目录不能含有 `.cargo`。可直接使用快照内的路径依赖。没有在线下载或宿主 Cargo 缓存，缺少依赖时测试失败。

### 预置 crates.io 依赖

宿主可在审核依赖后，单独准备专供本项目使用的 `cargo vendor` 目录。在对应命令对象中添加 `"vendor_dir":"/opt/clavis/vendor-billing"`。仅该模式接受此字段。目录须为规范绝对路径，与工作区互不包含，没有组或其他用户写权限。根下的 1 至 4096 个条目必须均为普通目录，且每个目录的 `Cargo.toml` 和 `.cargo-checksum.json` 均为普通文件。

运行时将整个目录只读挂载到 `/vendor`，在私有 Cargo 主目录挂载固定的 crates.io 来源替换配置。运行前后核对根目录的设备号、inode 和 ctime。该检查无法发现所有内部文件改写。宿主需保证整个目录及父路径可信且不可被其他程序替换，更新依赖后重载配置。请勿把凭据或无关项目放进依赖目录。选中源码的 `source_sha256` 不包含工具链或外部依赖。

### 隔离与限制

- 需支持用户、网络、PID、IPC、UTS 和挂载命名空间的 Linux x86-64，以及 seccomp、可封印内存文件和 `/proc`。实测工具为 Bubblewrap 0.14.0、util-linux 2.41.5、Rust 1.101.0。需要 `/usr/bin` 下的 `bwrap`、`prlimit`、`setpriv`、`unshare`、`cc`、`ld` 及 Debian 风格的 `/usr/lib/x86_64-linux-gnu`、`/usr/lib64`、`/usr/lib/gcc`、`/usr/libexec/gcc`。要求宿主以非 root 的专用普通账户运行。环境不具备这些条件时检查失败，不会改用 `trusted`。
- 宿主先施加资源上限、设置 `no_new_privs` 并创建独立的用户与空网络命名空间。Bubblewrap 创建独立的挂载、PID、IPC、UTS 视图，移除能力并安装系统调用白名单。允许编译器派生进程、使用管道和匿名 Unix 套接字对，禁止创建外部套接字、挂载和创建新命名空间。
- 进程能读取 `/workspace` 的选中输入、指定工具链与系统链接库、私有 PID 视图下的 `/proc`、少量基本设备和可选的 `/vendor`。挂载根和源码只读。每次调用创建 256 MiB 的临时文件系统，放置 HOME、Cargo 主目录、临时文件和编译产物。检查完成后丢弃所有构建产物。依赖额外的系统工具、头文件、网络或在源码树内写文件的项目可能失败。
- 墙钟时间上限为 `timeout_secs`，最长 40 秒。单进程 CPU 秒数上限与其相同，虚拟地址空间 2 GiB，最多打开 512 个描述符，单文件 64 MiB，禁用核心转储。另设 `RLIMIT_NPROC=128`，按真实用户计入进程和线程。上述限制没有提供整个进程树的内存与 CPU 总配额。建议另用 cgroup 设置总资源预算。
- 输出和测试报告来自项目进程，本身不保证测试完备或结论可信。若测试需要访问宿主资源或未审核的依赖，请先在独立的受控构建环境评估。该模式不提供多租户隔离。

部署机可运行以下测试，检查双包工作区、离线依赖、错误退出码、目录替换、网络和只读挂载。

```bash
cargo test --locked -p clavis-local --test execution cargo:: -- --include-ignored
```

## 工具和外部服务

| 能力 | 使用方式 | 限制 |
| --- | --- | --- |
| 工具发现 | `search_tools` 在已授权范围检索工具。当目录超过 32 项且允许搜索时，按页找出需要的工具，在后续模型请求中优先展示 | 每次调用都重新检查权限，检索结果不会扩大权限 |
| 源码搜索 | `search_text` 按 UTF-8 字面量检索，给出行号、列号和上下文 | 结果有上限，遇到截断可缩小搜索目录 |
| 文件修改 | `apply_patch` 替换单处原文，`apply_patch_set` 一次处理最多 8 个文件、16 处替换 | 精确替换，要求目标唯一且互不重叠。暂不解析 unified diff |
| 执行测试 | `run_command` 只接收预配置名称。显式标为 `check_only` 的检查可在非零退出后触发修正和复测 | 命令默认禁用，启用需配置程序与固定参数。每次执行均需审批。Trusted 模式必须信任目标程序，Bubblewrap 初始化失败时拒绝执行 |
| 文件技能 | 启动扫描项目 `.agents/skills`、配置目录及用户目录。解析 `SKILL.md` 和 `agents/openai.yaml`。显式 `$weekly-brief` 或按需调用 `load_skill` 和 `read_skill_resource` | 读取引用文件不执行脚本，不自动安装依赖。技能内容可能来自不可信来源 |
| MCP | 支持按会话复用本地标准输入输出进程，远程 HTTP POST 可解析 JSON 和 SSE。支持工具与白名单资源、环境变量 Bearer 或 OAuth 客户端凭据 | 以机器身份获取令牌。暂未提供浏览器登录、后台 GET 事件订阅、资源变更推送。请求出错不会自动重放写入 |
| 子任务 | `mode=read_only` 和 `allowed_tools` 允许受限查询，父任务与子任务的授权同时生效 | 默认仅讨论。编辑节点只允许宿主指定的本地文件工具与文件名 |

### 技能和 MCP 生命周期

守护进程启动后，宿主可调用 `POST /v1/skills/refresh`，请求体为 `{}`。`clavisctl skills-refresh` 返回文件数量、快照版本和新增、变化、删除的技能名称。新快照校验失败会保留旧索引。成功后旧版的一次性票据和首次授权失效。使用 `expected_generation` 可以要求正文或资源来自指定版本。

`clavisctl mcp-sessions` 查看持久连接。`clavisctl mcp-disconnect SERVER SESSION_ID CONNECTION_ID` 要求三个标识匹配，避免延迟的关闭请求切断后续重连。查询不会启动进程。stdio 可以在空闲期间处理通知，HTTP 处理当前响应中的 SSE 事件。目录发生变化时，宿主仍需通过受控的工具调用重新获取清单。

## 记忆写入与召回

`Harness::memory` 和 `POST /v1/memory/{action}` 提供宿主管理接口。记录按 `agent_id`、`namespace`、`key` 定位。可用 `expected_version` 进行条件修改，写入时指定 `absent` 避免覆盖旧值。版本不匹配时返回冲突，宿主需要先取得当前版本。`pin` 改变排序和按年龄清理的规则，不能取消显式过期。`forget` 删除当前记录和同键冲突候选，不会清除历史聊天或备份。

```bash
./bin/clavisctl memory write '{"namespace":"build","key":"构建命令","value":"cargo build --locked","expected_version":"absent","ttl_days":30}'
./bin/clavisctl memory recall '{"namespace":"build","query":"这个项目的构建命令是什么？"}'
./bin/clavisctl chat-memory build "这个项目的构建命令是什么？"
```

前两条命令只需要守护进程，第三条还需要模型。自动召回要求配置 `memory.auto_recall=true`、请求主动指定 `memory_namespace`，且当前可直接执行 `recall_memory`。三个条件缺一不可。默认最多选 4 条、总计 2048 字节，优先保留用户消息和工具证据。记录只附加到本轮请求副本，作为不可信数据。模型提出的记忆写入每次都要审批，工具不能自行选择其他 Agent。宿主可使用 `permissions.memory=false` 禁用模型记忆工具。

### 后台提炼和语义检索

开启 `memory.consolidation=true` 后，可以从成功且明确指定记忆范围的会话提炼长期事实。需要支持函数调用的模型。下面的命令只启动提炼，后续按返回的任务 ID 审阅。

```bash
export CLAVIS_SESSION_ID=example-build
./bin/clavisctl chat-memory build "构建系统选用 Cargo。"
./bin/clavisctl memory-job start '{"namespace":"build","session_id":"example-build"}'
./bin/clavisctl memory-job status '{"namespace":"build","job_id":"替换成任务ID"}'
```

第一轮模型只可引用符合条件的用户消息原文。Rust 核验原文并去重。第二轮模型选择创建、合并或替换，宿主根据核验过的内容生成提案。受到保护的固定记录不能修改。状态为 `pending_review` 时，核对 `proposals` 中的来源、旧值、新值和过期时间，再使用 `memory-job accept` 并同时提交 `namespace`、`job_id` 和 `review_id`。拒绝使用 `memory-job reject`。待审提案有效期最长 24 小时。并发修改、删除等会使尚未提交的同范围提案失效。进程在推理中断开后不会自行重放。

另行开启 `memory.semantic_search=true` 可运行 `./bin/clavisctl memory semantic '{"namespace":"build","query":"Which build system do we use?"}'`。最多选取 24 条候选并受字节预算限制。模型可能看到同一命名空间内不相关的候选内容，请先核实推理端点。它只可返回候选编号，运行时检查权限和当前版本后才返回已保存的值。默认的自动召回继续使用本地词法检索。

## 记忆向量索引

已有的 `memory recall` 保持本地词项匹配。`memory semantic` 让聊天模型重排有限候选。新增 `memory vector` 对指定 Agent 和命名空间的有效向量做精确余弦检索，可以查到较早的记录。三种查询独立使用。索引由宿主显式构建，普通写入、提炼审批和检索均不会触发批量编码。

### 离线运行

将这一项合入守护进程配置并重启。

```json
{"memory":{"enabled":true,"vector":{"enabled":true}}}
```

在 Linux 包根目录测试一条记录。

```sh
./bin/clavisctl memory write '{"namespace":"demo","key":"构建","value":"Rust 项目使用 Cargo 编译"}'
./bin/clavisctl memory index '{"namespace":"demo","batch_size":16}'
./bin/clavisctl memory vector '{"namespace":"demo","query":"Cargo","limit":1}'
```

- `index` 按键名顺序提取当前索引尚未覆盖的有效记录，每批 1–32 条，默认 16 条，键和值合计最多 96 KiB。只处理匹配的 `agent_id` 和显式的 `namespace`。若 `more=true`，再次运行同一命令。最终可重复执行，未变动时返回 `indexed=0`。本地编码器使用 1024 维字符二元和三元特征，擅长匹配中英文近似拼写，跨语言同义词需要合适的嵌入模型。
- `vector` 接受最多 4096 字节的查询。返回 `items` 中的原始记录和 `cosine`，由高到低排列，同分时按键名排序。`limit` 上限为 `memory.max_items`，默认 4。当前编码空间没有有效索引时，返回空集和 `encoded=false`。检索按命名空间线性扫描，每次只保留前 k 项，适用于单用户小型记忆库。
- `./bin/clavisctl memory unindex '{"namespace":"demo"}'` 清空该范围内所有模型生成的向量，保留记忆正文，同时使早先发起的索引写回失效。若需要删除正文，使用 `memory forget` 并指定 `key` 和 `namespace`。
- 相应的 HTTP 入口为 `POST /v1/memory/index`、`/v1/memory/vector`、`/v1/memory/unindex`。嵌入式 API 为 `Harness::vector_memory("index" | "vector", body).await` 和 `Harness::memory("unindex", body)`。这三个操作只提供给受信任宿主。

### 使用稠密嵌入服务

希望检索同义改写时，可配置支持浮点数组的嵌入服务。下面的地址和模型名需要按实际部署替换。服务无需密钥时省略 `api_key_env`。

```json
{
  "memory": {
    "enabled": true,
    "auto_recall": false,
    "vector": {
      "enabled": true,
      "endpoint": "http://127.0.0.1:8000/v1/embeddings",
      "model": "replace-with-embedding-model",
      "api_key_env": "CLAVIS_EMBEDDING_KEY",
      "threshold": 0.5,
      "auto_recall": false
    }
  }
}
```

地址和模型名必须成对配置。远端使用 HTTPS，数字回环 IP 可使用 HTTP。禁止 URL 中的凭据、查询串和片段，不跟随跳转，不使用环境代理。一次请求最长 15 秒，响应最多 4 MiB。输入是 `model`、字符串数组 `input` 和 `encoding_format="float"`。使用 `data[].index` 还原顺序，拒绝重复、遗漏、非有限值、零长度、零范数、超过 4096 维或同批维度不一致的向量。

**数据范围**　建立远程索引时，服务将收到本批每条记忆的键、换行符和值。查询时服务收到查询原文。向量会持久化到本机 SQLite，应按敏感数据保护。凭据标记过滤不能识别所有私密文本。索引请求在模型调用前后均检查读取权限，在同一事务复核整批记录的版本和有效期。完整记录更改、固定状态变化和删除使相关向量失效。过期记录立即退出查询，执行过期清理才会删除对应的向量行。

每条记忆只存一份向量。更换地址或模型名后需要重新运行 `index`。服务在原地址以同名替换权重时，应先清空索引再重建。相似度阈值取 0 到 1，本地默认 0.15，嵌入服务默认 0.5，请根据具体模型调整。

### 在聊天中召回

同时开启 `memory.auto_recall` 和 `memory.vector.auto_recall`。再用 `./bin/clavisctl chat-memory demo 如何编译` 明确选择命名空间。必须已经有索引，而且当前权限允许立即读取。远程模式会向嵌入服务发送本轮用户提示。未指定命名空间的普通聊天、空索引和需要审批的读操作都不会自动发送。

同一进程内的当前回合可复用相同问题的向量，检查点不缓存该向量。读取时在一次数据库加锁期间执行词项和向量排序，按倒数排名融合，键名精确匹配优先。编码失败、超出 3 秒或维度不匹配时沿用词项结果。只在上下文剩余预算内附加键值，并标记为不可信数据。`recall_memory` 工具仍按本地词项读取，不会自动触发远程编码。

对应实现位于 `src/memory/encoder.rs`、`src/memory/vector.rs` 和 `src/store/memory/vectors.rs`。运行 `cargo test --locked --test vectors` 可复验跨重启、权限拒绝、并发遗忘和清空、乱序响应、模型请求中的显式召回。

## 从自然语言目标到团队任务

`clavisctl team-auto "分头评审升级风险，汇总结果"` 生成默认无工具的讨论团队。要指定角色、文件和验收条件，使用 `team-plan` 预览或 `team-auto-json` 规划并提交。预览返回的 `team` 可经人工核对后交给 `team-submit`，不会重新采样。自动入口先完成规划，再返回 `team_id`，仅执行阶段可跨进程恢复。

规划模型只接收 `submit_team_plan`，可返回节点 ID、角色、任务文本、依赖及最终回答节点。角色由宿主预先声明，模型不得自行填写文件权限、Agent 身份、工具参数和审批。编辑角色和带 `required_checks` 的角色必须使用。编译器拒绝含环或孤立分支的任务图。模型可根据固定错误类别修订，所有尝试受同一规划时限约束，默认至多 3 轮。未通过整图校验前不会启动子 Agent。

每个团队状态含 `results` 和 `usage`。自动入口额外记录 `decomposition` 和 `usage.planning_rounds`，后者已包含在总模型轮数中。要依据前次执行情况重新规划，可设置 `source_team_id`。同一工作区、同一父 Agent 的已结束团队可向规划模型提供受限的成功回复和节点状态。后续分析禁止分配编辑角色。子 Agent 可以依据真实工具结果修订自己的行动计划。

### 运行中调整计划

在二进制包目录运行 `./bin/clavis-adaptive-team`。两个只读角色并发获取北区和南区的计数。北区读到 `31`，南区的文件缺失。调度器保留北区任务的 ID 和结果，改派归档角色读到 `16`，再由无工具角色汇总为 `47`。示例用真实的文件读取和数据库。默认模型采用脚本，指定 `--provider ./agent.json` 可接入自己的模型。示例会核对结果、工具调用数和保留的任务身份。

宿主可在 `POST /v1/harness/teams/auto` 或 `Harness::auto_team` 中增加 `adapt`。下面是 CLI 上的完整请求。

```bash
./bin/clavisctl team-auto-json '{
  "goal":"先阅读 draft.txt，再复核内容。只在资料缺失时使用 archive.txt。",
  "allowed_tools":["read_file"],
  "roles":[
    {"id":"reader","mode":"read_only","allowed_tools":["read_file"],"description":"读取主资料"},
    {"id":"archive","mode":"read_only","allowed_tools":["read_file"],"description":"主资料不可用时读取归档"},
    {"id":"report","mode":"discussion","required":true,"description":"汇总已核实的内容"}
  ],
  "adapt":{"when":"on_failure","max_revisions":2},
  "max_agents":4,
  "max_parallel":2,
  "timeout_ms":120000
}'
```

| 配置或结果 | 含义 |
| --- | --- |
| `on_failure` | 在一批任务结束且有 `failed` 或 `needs_verification` 节点时请求修订 |
| `each_wave` | 在每批结束且还有未完成工作时检查剩余分工。完成较慢或等待审批的节点会阻止下一批开始 |
| `max_revisions` | 1 至 3，且不超过实例 `harness.max_replans`。每轮只调用一次规划模型，保留原计划、提案无效、超时和进程崩溃都占用预算 |
| `adapt.history` | 触发条件、启动代次、原节点和依赖、原任务 ID、决策及通过后的节点 ID。提案正文与模型原始错误不进入历史 |
| `usage.revision_rounds` | 运行中的修订尝试，已包含在 `planning_rounds` 和 `model_rounds` 中。被替换失败节点的已知开销仍计入总数 |

修订模型只能返回 `keep_team_plan` 或 `revise_team_plan`。它会看到目标、角色信息、当前分工、执行状态、失败代码及每个成功节点最多 2 KiB 的交接数据。修订提案只写剩余节点，允许增加、删除、换角色和修改依赖。成功节点由运行时自动拼回，最终节点必须覆盖所有分支，节点总数包含保留的成功节点。模型不得重用已结算节点 ID，也不能用同一个角色原样重试当前已结算任务。宿主强制角色和读回检查不能省略。

任务图的每次替换与已完成节点的映射在同一 SQLite 事务内提交。重启时保留已提交的图，正在采样的轮次视为中断，不重发同一批次的请求。过期、取消、审批拒绝、未完成编辑和需要核查的写入都会阻止修订。已成功编辑的节点只能作为原有证据，修订不允许派生新编辑。不可用或不合规的提案不会改变原图，原有失败依赖仍然阻止下游执行。自主改派不保证一定完成目标。

此选项只适用于自动团队。预览和手工提交固定图不接受 `adapt`。角色说明和任务文本用于指导模型，文件读取仍覆盖宿主授予的工作区。需要收紧范围时请配置专用工作区。

## 在编辑前替换失败的读取

发布包中运行 `./bin/clavis-adaptive-team --before-edit`，或在源码目录执行 `cargo run --locked --example adaptive_team -- --before-edit`。示例使用脚本化模型和一次性工作区。它先读取不存在的 `current.txt`，再改派备用角色读取 `archive.txt`。原编辑节点收到备用值后，生成对 `src/limit.rs` 的补丁。示例宿主只批准与预设文件、内容和版本完全相符的一次变更，最后检查文件中确实写入了 `pub const LIMIT: u32 = 42;`。

实际任务在 `team-auto-json` 的请求中启用以下配置，并预先声明一个或多个本地只读角色、编辑角色、工具及可写文件。默认关闭。不能与 `review` 同时使用。

```json
{
  "adapt": {
    "when": "on_failure",
    "max_revisions": 1,
    "repair_before_edit": true
  }
}
```

如果尚未开始的编辑因前置读取失败而阻塞，规划模型可以选择 `keep_team_plan` 或 `replace_failed_reads`。后者只接收替代分工，例如下面的参数。

```json
{
  "replacements": [
    {"failed_id":"primary","id":"backup","role":"archive","task":"从 archive.txt 读取备用值"}
  ]
}
```

- 所有失败节点都须直接或间接阻塞待执行的编辑，状态为 `failed`，并且只允许宿主授权的 `read_file`、`search_text`、`search_files`、`list_files`。带硬性验收条件的失败节点不能被替换。其他失败、拒绝审批、待核实写入或仍在运行的任务都会阻止这次修订。
- 模型必须一次覆盖所有符合条件的失败节点，使用新的节点 ID 和预授权的本地只读角色，并更换角色或任务。宿主保留每条依赖关系，只替换其中引用的旧节点 ID。原编辑节点的身份、任务、文件范围和验收条件保持不变，补丁仍需审批。不得删除强制角色或额外授权工具。
- `adapt.history[].repair_reads` 记录本轮待替换的旧 ID。替换复用现有的修订预算和截止时间，先保留名额再请求模型。若提案有额外字段、试图操作编辑节点或只覆盖部分失败，整批拒绝。既有成功结果保持原任务 ID，被替换节点的开销继续计入 `usage`。
- 即使配置 `each_wave`，只要有编辑节点尚未执行，本轮也只能针对上述失败的读取提出替换，不能重写任务图。所有编辑成功后，常规修订仅处理剩余的非编辑节点。

## 暂停一组后台任务

提交后可以通过 CLI 的 `team-pause ID`、HTTP 的 `POST /v1/harness/teams/{id}/pause` 或 Rust 的 `Harness::pause_team` 请求暂停。调度器在 `pausing` 期间停止派发新任务，等待已经提交的节点、审批和计划修订结算。进入 `paused` 后释放并发名额。默认在重启后用 `team-resume` 显式恢复，保留已完成节点、答复和已知用量，重新核对工作区和授权。暂停和停机时间计入已配置的总期限。崩溃前尚未结算的尝试不计入已知用量。

### 分批执行与人工检查

例如，先并行分析升级风险和验收要求，检查两份答复后再生成报告。

```bash
./bin/clavisctl team-submit '{
  "goal":"评估数据库升级计划",
  "max_parallel":2,
  "yield_after_waves":1,
  "result_id":"report",
  "subagents":[
    {"id":"risk","task":"列出升级可能造成的数据丢失风险"},
    {"id":"check","task":"给出回滚演练的检查步骤"},
    {"id":"report","task":"结合风险和检查步骤，整理升级前的核对清单","depends_on":["risk","check"]}
  ]
}'
./bin/clavisctl team-status TEAM_ID
```

把 `TEAM_ID` 换成提交时返回的 `team_id`。第一批结束后，团队进入 `paused`，`report` 仍为 `pending`。检查两项结果后执行 `./bin/clavisctl team-resume TEAM_ID`，再查询团队状态和 `reply`。暂停期间可以重启服务。恢复会重新核对工作区和后续节点权限，代次加一，原定截止时间和修订总预算不变。

也可以随时执行 `./bin/clavisctl team-pause TEAM_ID`。只有首次接受请求时返回 `pause_requested=true`。等状态变为 `paused` 后再恢复。若要终止仍在等待中的审批和执行，使用 `team-cancel`。已完成的写入会保留。

## 只读团队自动续跑

需要在多次检查之间留出等待时间时，由宿主在 `team-submit` 或 `team-auto-json` 中显式传入 `auto_continue`。以下示例在三个固定的观察点分别读取 `state.txt`，相邻两批间隔一小时。准备好文件并启用读取权限后提交。对文件的访问仍遵循现有审批规则。

```bash
./bin/clavisctl team-submit '{
  "goal":"检查三个时点的运行状态，最后说明变化和依据",
  "max_parallel":1,
  "allowed_tools":["read_file"],
  "auto_continue":{"delay_ms":3600000,"max_resumes":2},
  "timeout_ms":10800000,
  "result_id":"end",
  "subagents":[
    {"id":"start","task":"读取 state.txt 并记录初始状态","mode":"read_only","allowed_tools":["read_file"]},
    {"id":"middle","depends_on":["start"],"task":"再次读取 state.txt 并记录中期状态","mode":"read_only","allowed_tools":["read_file"]},
    {"id":"end","depends_on":["start","middle"],"task":"读取 state.txt，汇总三个时点的状态","mode":"read_only","allowed_tools":["read_file"]}
  ]
}'
./bin/clavisctl team-status TEAM_ID
```

将 `TEAM_ID` 换成提交结果里的 `team_id`。请求仅授权这张有限任务图。默认不启用续跑，未设置时仍按原来的暂停与中断规则处理。固定间隔从上一批结算时开始计算，实际派发还受进程、并发名额和审批影响。它不保证在特定钟点采样。示例中的读取由模型决定，如需机器验收，请另加 `planning` 与 `required_checks`。

| 字段 | 规则 |
| --- | --- |
| `auto_continue.delay_ms` | 必填整数，100 至 3,600,000 毫秒 |
| `auto_continue.max_resumes` | 必填整数，1 至 32。首次提交不计数，定时续跑和中断后自动重试共用同一预算 |
| `yield_after_waves` | 启用续跑时默认为 1，也可指定 1 至 8 批 |
| `timeout_ms` | 启用续跑时默认 86,400,000 毫秒，可设置 1 至 86,400,000。停机、暂停、待审批和延迟均计入总期限 |
| `next_resume_ms` | 下次唤醒的 Unix 纪元毫秒数。若先到截止时间，仅执行超时处理，不再发起推理。离开等待队列后为 `null` |
| `auto_resumes` 与 `resume_blocked` | 已用自动恢复次数，以及工作区身份或权限等检查失败后是否需要人工处理 |

- 只接受无工具讨论和使用 `read_file`、`list_files`、`search_text`、`search_files` 的只读节点。静态图和自动团队的所有候选角色都要通过验证。编辑节点、原生回调、命令及 MCP 不允许自动续跑。模型无权追加计时、次数或期限。
- 处于 `scheduled` 时不占后台执行名额。用 `team-pause ID` 可以解除定时并进入 `paused`。直接对等待中的团队调用 `team-resume` 会被拒绝。手动恢复已暂停的任务不会增加或重置自动次数。后续批次如有剩余次数会继续使用原策略。用 `team-cancel ID` 彻底终止。
- 等待期间重启仍沿用已保存的唤醒时间。运行中崩溃后，符合条件的未完成节点会在启动恢复后等待一个间隔再试，可能重复调用模型和只读工具。已完成的节点不重跑。停机前已确认的人工暂停优先。若强制重启时仍有子任务待审批或暂停，旧票据撤销，团队等待人工恢复。
- 自动次数耗尽时，分批任务停在 `paused`，中断的任务停在 `interrupted`。自动准入失败会显示 `resume_blocked=true` 并暂停，无需反复轮询。修复工作区或权限后，使用 `team-resume ID` 触发新的检查。手动恢复仍需满足原截止时间。
- 每个守护进程使用一个按最早到期时间唤醒的调度器，正常启动后恢复等待队列。`clavis-agentd --check` 只执行检查，不启动该调度器。`recovery.auto_resume` 仅控制独立目标。Rust 内嵌程序重开旧状态库后，在 Tokio 运行时中调用 `harness.start_team_scheduler()?` 恢复定时。提交新的自动团队也会启动同一个调度器。

## 交叉复核和一次接替

需要先检查答复质量，再让其他节点使用结果时，可在后台节点上声明 `review`。下面的例子要求复核者检查总数和算式。只有通过复核的答案才交给 `report`。

```bash
./bin/clavisctl team-submit '{
  "goal":"北区有 31 件，南区有 16 件。汇总两区库存。",
  "result_id":"report",
  "subagents":[
    {
      "id":"count",
      "task":"写出库存总数和计算过程",
      "review":{
        "criteria":"答复须列明两个分区的数量，给出加法算式和正确总数。",
        "alternate":{"task":"独立重算并根据复核意见修正答案"}
      }
    },
    {"id":"report","depends_on":["count"],"task":"用一句话报告库存总数"}
  ]
}'
./bin/clavisctl team-status TEAM_ID
```

将 `TEAM_ID` 换成提交时返回的值。复核使用当前配置的模型，另起一次独立请求。它看到原任务、验收标准、直接依赖的摘要和本次候选答复，编辑任务另提供实际变更片段，无权读取文件、使用子任务会话或审批工具。模型只能调用一次 `submit_team_review`，提交 `decision` 与 `reason`。复核结果仍可能有误。需要客观证据时请同时配置 `planning` 和 `required_checks`。

- `criteria` 为必填文本，最多 4,096 字节。省略 `alternate` 时只复核一次。接替任务需提供非空 `task`，最多 4,096 字节。可选的 `alternate.agent_id` 必须是已注册、启用且有相应权限的 Agent ID。省略时沿用原身份。两种方式都创建新任务和新会话。
- 复核节点允许下文的受限编辑、讨论以及使用 `read_file`、`list_files`、`search_text`、`search_files` 的本地只读任务。接替者保留原任务、工具范围、规划模式和硬性检查。复核意见及预算容许的初稿摘录随不可信上下文传递。再次调用工具时重新检查权限。需要审批时另发票据。
- `accept` 发布本次答复。`retry` 可触发一次宿主预先声明的接替。对于讨论与只读节点，若初次执行在尚未尝试工具、也未进入暂停或待审批时出现普通执行错误 `execution_failed`，也可直接接替。审批拒绝、撤销、超时、中断或硬性检查失败不会触发接替。每个节点最多两个执行任务和两次复核。单次复核时限取运行时单任务时限与 120 秒的较小值。
- 再次退回或未提供接替者时，节点以 `needs_verification` 和 `team_review_rejected` 结束。复核响应无效或调用失败时返回 `team_review_invalid`。这些结果不会成为依赖输入。下游节点跳过，其他独立任务仍可执行。
- `team-status` 的 `results[].attempts` 保留每次任务的身份、状态、候选答复、用量及复核决定。被退回的答复可能包含敏感资料。请按任务内容保护整个状态响应。只有通过复核的答复会进入节点 `reply`。`usage.model_rounds` 包含执行和复核次数，`usage.review_rounds` 单列已预留的复核次数。中断时的用量仅供排查。
- 执行与复核共用节点的并发位置和批次。讨论与本地只读任务支持 `auto_continue`。暂停时已派发的工作可以结算。恢复时复用已保存的候选和决定。每个执行或复核名额在派发前写入 SQLite。若进程在复核中断开，恢复时返回 `team_review_interrupted`，不会自动重发或放行。执行中断也会消耗相应名额。需要重新评估时请显式提交新任务。

同步入口拒绝 `review`。自动团队可将同一配置放到 角色定义 中，与 `adapt` 互斥。可以用 `cargo test --locked --test daemon teams::review::` 检查复核、接替、审批与重启恢复。

### 复核已经批准的代码修改

适用于由一个编辑者先交付补丁、按实际变更独立审阅、必要时由另一个角色接手修正的任务。以下请求假设工作区中已有 `src/fee.rs`。如要指定另一个已注册的 Agent，可在 `alternate` 中填写 `agent_id`。

```bash
./bin/clavisctl team-submit '{
  "goal":"把服务费改成按金额的 7% 向上取整，保留公开签名。",
  "allowed_tools":["read_file","preview_patch_set","apply_patch_set"],
  "allowed_write_paths":["src/fee.rs"],
  "result_id":"report",
  "subagents":[
    {
      "id":"editor","mode":"edit",
      "task":"检查现有函数，预览补丁并申请批准，写入后完整复读。",
      "allowed_tools":["read_file","preview_patch_set","apply_patch_set"],
      "allowed_write_paths":["src/fee.rs"],
      "required_checks":[{"tool":"read_file","arguments":{"path":"src/fee.rs"},"expect":{"/truncated":false}}],
      "review":{
        "criteria":"根据实际替换片段检查小额取整、溢出和签名，指出任何缺漏。",
        "alternate":{"task":"先读已写入的版本，按复核意见提交修正，再检查。"}
      }
    },
    {"id":"report","depends_on":["editor"],"task":"说明已批准的改动和仍需运行的测试。"}
  ]
}'
```

1. 编辑节点需要显式授权 `read_file`、`preview_patch_set` 和 `apply_patch_set`。每次写入必须使用该次任务自身的有效预览，并单独获批。编辑和接替都必须修改全部指定文件并完成同一组宿主检查。示例的检查只证明已完整复读文件。编译或测试仍需由宿主另行验收。
2. 首次执行成功后，复核模型收到 `patches`，包含实际落盘并验证的替换片段、文件名、变更行号、操作编号和执行序号。复核期间检查文件内容和权限是否仍与回执匹配。版本变化会阻止发布，返回 `team_review_file_changed`。仅声明修改、审批被拒或执行失败均不能启动编辑接替。
3. 收到 `retry` 时，预先指定的接替者须用 `read_file` 完整读回所有分配文件，才能准备修正。接替者沿用文件白名单和宿主检查，创建独立任务及会话。第二次复核看到两轮已写入的实际修改。两次尝试合计最多 16 组补丁，`edits` 数组序列化后累计不超过 32,768 字节，整个请求仍受模型上下文上限约束。
4. 首次写入已经生效。退回、取消或拒绝后续修正不会回滚该次写入。未通过复核的答复不会传给下游。若写入已派发且团队在复核或接替中意外中断，状态为 `needs_reconciliation`，需人工核对当前文件。主动暂停且已保存候选结果时，可继续尚未派发的复核，不重放写入。编辑任务不能开启自动续跑。
5. 启用编辑复核即允许把已批准的替换片段交给现有模型服务。SQLite 在任务未结束时保留临时回执，团队结算后删除这些记录。状态接口的 `results[].attempts[].review.patches` 展示操作号、序号及文件摘要，不包含替换正文。模型答复与复核理由仍可能含敏感内容，请妥善保护状态库和备份。

## 多 Agent 执行顺序

`src/surfaces/teams.rs` 在派发前拒绝循环、重复或未知依赖，并校验所有子任务的授权与硬性验收。每个节点使用独立会话，依据 `depends_on` 决定何时运行。独立节点可以并行，失败节点只阻止依赖它的后续节点。上游输出作为不可信文本传递，每条依赖最多 2048 字节，审批票据与工具权限不会沿依赖传递。`result_id` 指向汇总节点。同步入口随请求结束，后台入口支持跨进程恢复。

```json
{
  "goal": "检查项目说明和文件清单",
  "allowed_tools": ["list_files","read_file"],
  "max_parallel": 2,
  "timeout_ms": 90000,
  "subagents": [
    {"id":"files","mode":"read_only","allowed_tools":["list_files"],"task":"列出项目根目录"},
    {"id":"docs","mode":"read_only","allowed_tools":["read_file"],"task":"阅读 README.md"},
    {"id":"report","depends_on":["files","docs"],"task":"从上游结果找出不一致之处"}
  ],
  "result_id": "report"
}
```

使用 `clavisctl team-submit` 可后台执行同一份 JSON。用 `teams` 找回团队 ID，`team-status ID` 查看整体与节点状态。`team_runs` 保存请求、截止时间和代次，`team_nodes` 保存每个节点。成功答复与子任务成功状态一起提交。重启后 `team-resume ID` 复用已成功的节点，未完成节点重新建立会话并重新取得权限，未保存的读取与模型调用可能重复。`team-cancel ID` 取消未完成节点。截止时间包括停机与等待审批的时间。支持讨论、显式只读与文件编辑节点。

### 编辑权限和恢复规则

```mermaid
flowchart TD
    A["校验工具和文件授权"] --> B["编辑节点 A 预览文件 A"]
    A --> C["编辑节点 B 预览文件 B"]
    B --> D["审批补丁 A"]
    C --> E["审批补丁 B"]
    D --> F["重新检查权限并写入 A"]
    E --> G["重新检查权限并写入 B"]
    F --> H["只读节点复核两个文件"]
    G --> H
    F -->|写入中断| I["保留证据，禁止自动重试"]
    G -->|写入中断| I
```

父级与子级都要给出 `allowed_tools` 和 `allowed_write_paths`。使用 `mode=edit` 的子任务必须使用自主规划。每个编辑节点最多分配 8 个文件，全部自动列入 `required_changes`。工具集只允许列目录、查找、读取、预览和应用精确补丁。读取权限仍可能覆盖整个工作区。写入限制只适用于通过该运行时执行的动作，不约束外部编辑器。需要核验最终内容时额外配置 `required_checks`。详见包内 `docs/teams.md` 的完整双节点请求。

每次执行前再次检查父子权限。使用 `clavisctl pending` 查找待审批操作，`clavisctl diff TASK_ID APPROVAL_ID` 预览内容，`clavisctl approve-background TASK_ID APPROVAL_ID` 只批准当前动作。取消或拒绝后不会向下游报告成功。重启时，已提交成功的节点复用原答复，尚未消费的编辑审批失效。如果节点在补丁派发后、任务成功前中断，团队会进入 `needs_reconciliation`。应先查看操作记录和实际文件，再为剩余工作新建任务。

## 暂停与改向

`clavisctl pause SESSION_ID TASK_ID` 将暂停请求交给运行时。收到 `pause_requested` 后，等任务进入 `paused` 再恢复。运行中的工具组会先结算，已发出的操作不会撤销。使用 `clavisctl resume SESSION_ID TASK_ID` 从同一工作区恢复，可跨服务重启保留已完成的步骤，后续写入仍需审批。直接终止进程或中断任务不等同于主动暂停。

`clavisctl steer SESSION_ID TASK_ID 新要求` 可在采样中或自主工具组运行期间提交。新要求使旧草稿作废，工具组结束时撤下未派发步骤，下一轮根据新要求和已完成步骤重新规划。若需要明确替换自然语言目标，使用 `新目标：` 或 `New goal:` 开头，例如 `新目标：只列目录`。普通追加入力仍保留之前的要求。替换不会移除宿主的 `required_checks`。关键状态由 `tests/goals.rs` 和 `tests/daemon.rs` 覆盖。

## 接入与诊断

在专用目录内运行 `clavis-agentd`。默认 HTTP 地址为 `http://127.0.0.1:8765`。除 `/health` 外需要 `Authorization: Bearer TOKEN` 或 `X-Clavis-Token`。令牌文件为 `$CLAVIS_AGENT_STATE/api-token`。带浏览器 Origin 的请求会被拒绝。CLI 自动取令牌。

| 调用 | 用途 |
| --- | --- |
| `POST /v1/chat` 与 `POST /v1/chat/stream` | 同步响应、SSE 增量，两者都支持规划 |
| `POST /v1/tools/call` | 传入 `name` 和 `arguments` 直接调用 |
| `POST /v1/aif/plan/simulate` 或 `/execute` | 传入 `{"plan":{"steps":[...]}}` 模拟或执行 |
| `POST /v1/harness/tasks` | 提交目标，默认启用规划。收到任务和会话 ID 后可断开 HTTP |
| `GET /v1/harness/tasks/{id}` | 返回 `task`、`plan` 和 `operations`。执行器正常结算时可读到 `usage` 与失败原因代码 |
| `POST /v1/harness/tasks/{id}/steer` | 传入 `session_id` 和 `text`。支持模型采样或自主工具组运行期间的改向 |
| `POST /v1/harness/tasks/{id}/pause` 或 `/resume` | 传入 `session_id`，请求暂停或恢复自主任务 |
| `POST /v1/harness/tasks/{id}/interrupt` | 传入匹配的 `session_id`，取消该任务 |
| `POST /v1/harness/teams/plan` 或 `/auto` | 预览团队方案或规划后立即启动后台团队 |
| `GET /v1/harness/teams/{id}` | 查询节点状态、规划和最终结果。使用 `POST` 加 `/pause`、`/resume` 或 `/cancel` 暂停、恢复或取消 |
| `POST /v1/memory/{action}` | 受信任宿主调用 `write`、`recall`、`pin`、`unpin` 和 `forget` |
| `GET /v1/aif/approvals` | 查看待批操作，执行 `clavisctl approve TASK_ID APPROVAL_ID` 或 `reject` |
| `GET /v1/harness/timeline?session_id=S&task_id=T&after=0` | 按序号读取任务与工具状态变化 |
| `GET /v1/harness/history?session_id=S&agent_id=A&q=Q` | 搜索同一会话及 Agent 的成功对话 |
| `ws://127.0.0.1:8765/v1/app-server` | `clavis/2` 子协议，支持 `initialize`、`initialized`、`thread/start`、`turn/start`、`turn/steer`、`turn/interrupt`，进度为 `turn/plan/updated`。此处使用 `requiredChecks`、`requiredChanges`、`requiredCommands` 和 `allowedCommands` |
| `ws://127.0.0.1:8766/v1/realtime` | 配置启用后支持语音和文本、前后台任务、计划进展和停止。客户端不提供任意会话 ID |

感觉任务卡住时，先读取 `task` 和 `trace`。若状态为 `waiting_approval`，执行 `pending` 查找票据。若 `error_code` 为 `model_unconfigured`，配置模型或改用预定义计划。`budget_exhausted`、`deadline_exceeded` 和 `tool_timeout` 分别表示执行预算、回合或工具超时。查看 `operations` 后再决定是否重试。若任务正在采样，可追加要求。已经调度工具时可以中断任务。

## 实时对话与委托

```jsonl
{"type":"context.publish","topic":"jobs","data":{"remaining":2},"ttl_ms":30000}
{"type":"task.delegate","text":"检查工作区的文件","allowed_tools":["list_files"]}
{"type":"text","text":"解释当前排队情况","context_topics":["jobs"],"discussion_only":true}
{"type":"task.status"}
{"type":"stop"}
```

前台插话只打断前台，`task.stop` 只取消委托，`stop` 处理两者并清理临时上下文。语音接入可以使用外部转写事件，或发送 16 kHz 单声道 PCM。Rust 按 20 毫秒重组音频并检测说话起止，识别服务按句接收 WAV，合成服务分段返回 24 kHz PCM。合成阻塞时仍可继续接收语音打断。客户端应在收到打断时立即清空已缓冲音频。设备客户端可以开启实验性回声消除。识别与合成可使用本机引擎或配置的服务。实时连接关闭会撤销该连接下的工作。

客户端和服务端同时开启 `speech.start.preview` 与 `realtime.preview` 时，可对 `speech.partial` 做限流和去抖后的语义预览。预览模型无工具权限，旧结果作废，当前句仍等待 `speech.final`。启用此功能会把未定稿的转写发送到配置的模型，默认关闭。当前验证覆盖模拟转写、音频和模型，不包含真实麦克风、真实网络下的端到端延迟或专有语音模型对比。

### 提前生成纯对话回复

在服务配置设置 `realtime.speculative_reply=true` 后，客户端发送下列事件，示例中的编号 1 需要换成服务端 speech.started 返回的 utterance。该模式与预判、规划、附件及工具操作分开，且默认关闭。

```jsonl
{"type":"speech.start","speculative_reply":true,"discussion_only":true,"output":"client"}
{"type":"speech.partial","utterance":1,"text":"今天怎么安排工作"}
{"type":"speech.final","utterance":1,"text":"今天怎么安排工作"}
```

服务端会将临时文本与有关历史发给已配置模型。正式转写前没有任务写入、工具调用或播报。候选回答的有效期为 5 秒，只有转写和重新生成的上下文均完全匹配才会复用。改口、超时、停止、历史变更或模型请求工具都会使旧结果作废。使用这项能力可能增加推理用量。

### Vosk 输入与增量合成

`src/realtime/vosk.rs` 为每个语句维护独立连接，VAD 检出语音后，每 160 毫秒音频提交一个增量块，末尾不足整块的采样也会发送。允许同时等待 4 个块的响应。已确认分段与可修订文字分开管理。仅在语音结束后收到最终识别结果才进入执行器。协议参照 [Vosk WebSocket 服务端](https://github.com/alphacep/vosk-server/blob/master/websocket/asr_server.py)。支持数字回环地址 WS，以及 TLS 证书校验的 WSS。地址和凭据仅由服务端设置。

`src/realtime/turn/phrases.rs` 与 `playback.rs` 处理文字分段及下一段预取。服务端和客户端同时允许增量合成、当前回合没有工具和规划时，模型尚未生成完整回复即可听到首段。短暂停顿的分段计时器为 220 毫秒。这个计时值不包含识别、推理、语音合成、传输和音频设备延迟。每回合最多 16 个合成请求、2,048 个字符和 90 秒音频。

将以下配置合并到已配置流式模型的服务中。识别和合成服务需要另外部署。

```json
{
  "realtime":{"enabled":true,"streaming_asr":true,"streaming_tts":true},
  "voice":{
    "enabled":true,
    "vosk":{"endpoint":"ws://127.0.0.1:2700"},
    "tts":{"endpoint":"http://127.0.0.1:8090/v1/audio/speech","model":"your-tts","voice":"your-voice"}
  }
}
```

本机设备模式需要 `/usr/bin/pactl`、`/usr/bin/pacat` 和 PulseAudio 或兼容音频服务。先运行 `./bin/clavisctl voice-devices` 列出可用输入输出。验证配置后，使用 `./bin/clavisctl voice-live` 持续收音和播放，或指定一对设备名。默认拒绝把输出监听源当作麦克风。插话时清空旧队列并重建播放器。按 Ctrl+C 结束。请确认语音端点和设备选择，建议使用耳机。

使用 `./bin/clavisctl voice-stream < user-16k.pcm > reply-24k.pcm` 接收单声道 16 kHz、16 位小端 PCM，并将合成的单声道 24 kHz PCM 写至标准输出。事件和转写走标准错误。命令行管道限纯对话。业务客户端可在 `/v1/realtime` 上发送如下启动消息，再按顺序传入 PCM。插话和停止后客户端应清理播放缓冲。需要执行工具时通过独立的 `task.delegate` 委托。使用设备客户端时可通过 `voice-live --aec` 启用回声消除，管道模式不处理播放参考。

```json
{"type":"audio.start","source":"pcm","transcriber":"vosk","output":"pcm","streaming_tts":true,"discussion_only":true}
```

### 兼容 WAV 服务的中间转写

仅当服务端配置 `realtime.progressive_asr=true`，且客户端的 `audio.start` 同时声明 `source=pcm`、`transcriber=provider` 和 `progressive_asr=true` 时，服务才向识别端点重复提交音频前缀。首次至少 800 毫秒，单句最多 4 次，前缀最长 8 秒，单个连接滚动 60 秒最多 16 次，每次超时 1.5 秒。在途的中间请求最多一个。可以结合已授权的意图预判与纯对话预生成。中间识别出错时仍可完成整句识别。停止或插话会作废未确认的回答。重复上传 WAV 片段可能增加费用。选择 Vosk 时不用同时启用此选项。

## 普通话实时对话

将以下字段合并到现有配置并重启守护进程。`mandarin` 和 `require_wake_word` 默认关闭，可以单独启用。录音、识别和播报端点沿用实时会话配置。中文识别需要支持中文的转写服务，例如本机 Paraformer、加载中文模型的 Vosk 或两者配合的混合模式。合成服务也要配置中文音色。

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

### 唤醒与打断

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

### 日期冲突与口头更正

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

### 中文处理范围

启用 `realtime.mandarin` 后，纯对话模式（`discussion_only:true`，包括 `voice-stream`）会去除汉字间的分词空格，保留英文词间空格和换行。允许工具的请求保留转写中的空格，避免改写路径。纯对话预生成仍要求原始中间文字和最终文字逐字节一致。回声过滤会检查最近播报的完整相邻短句，不能代替硬件或软件声学回声消除。

本机播报及 PCM 合成只改写送入语音引擎的副本。屏幕回复、历史记录和 `output:client` 保留原文。例如，`2027年` 读作“二零二七年”，`09:05` 读作“九点零五分”，`12.5%` 读作“百分之十二点五”，`25°C` 读作“二十五摄氏度”。规则覆盖常用格式，复杂数字、单位和多音字仍依赖合成引擎。每回合最多合成 2048 个字符，数值展开也计入限额。

### 验证

```sh
cargo test --locked --offline --lib realtime
cargo test --locked --offline --test daemon duplex
```

这些测试在本地检查分段修订、唤醒前的模型隔离、语音打断、播放文本以及管道输入结束后的等待行为。常规测试中的 Vosk 和 PCM 服务使用协议模拟，Paraformer 测试用本机替身检查每次收到的 WAV 长度、失败恢复与最终重识别，不能据此推算真实语音识别准确率。

### 本机普通话识别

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

### 让普通话模型常驻内存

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

### 一边采集一边识别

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

### Vosk 流式中间结果与 Paraformer 本机定稿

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

### 提前打断正在进行的纯对话

在 `require_wake_word=true` 的前提下，服务端可额外设置 `realtime.early_wake=true`。WebSocket 客户端再在上述请求加上 `"early_wake": true`，并核对 `audio.started.early_wake`。使用 Vosk 或混合模式时只需开启相应的流式识别，无需 `progressive_asr`。命令行客户端自动为已启用的本机 Paraformer 中间识别、Vosk 及混合模式申请此选项。

1. 只在新输入和正在进行的前台回合均为纯对话时生效。仅接受服务端根据 PCM 生成的识别结果。客户端自报的文字不能启用提前打断。
2. 连续两次中间结果都必须以配置的唤醒词开头，后续首个字母、数字或汉字一致，且音频至少增加了 120 毫秒。回声、噪声、空白和识别失败会中断确认。若满足条件，服务端先取消当前的对话和播放，发出 `turn.cancelled`，其中 `reason` 为 `early_wake`。客户端应清空旧播放队列并继续收音。
3. 在最终判定前不会发出中间文本或预生成回复，不会执行指令、撤销审批或取消后台任务。即使片段含“停止”也一样。最终整句仍须重新通过唤醒、回声和控制词判定。误识别造成的提前打断无法恢复旧播放，要求严格防误触时请保留默认值 `false`。

### 预生成纯对话回复

仅当 `require_wake_word` 与 `early_wake` 均关闭、允许把中间文字交给聊天模型时，再开启 `realtime.speculative_reply=true`。在上面的 `audio.start` 中添加 `"speculative_reply": true`，或在启动客户端时选择以下方式。

```bash
CLAVIS_VOICE_SPECULATE=1 ./bin/clavisctl voice-live
```

命令行只对 Vosk、混合模式或开启中间识别的本机 Paraformer 申请预生成。模型调用可能额外计费。服务端仅向客户端发送 `speech.draft` 的准备状态，确认前不会播放或写入会话记录。只有同一句的原始转写逐字节一致、上下文仍匹配且草稿有效时才会复用。任何更正均以最终识别为准。

## 本机语音与设备接入

在已有聊天模型的配置中合入下列字段，可在本机通过 FFmpeg 的 PocketSphinx 和 Flite 滤镜识别及合成英语。语言模型仍按 `models` 配置工作，使用远程聊天模型时会将转写文字发送给它。此路径面向英文验证。中文对话可用本机 Paraformer、匹配语言的 Vosk、Whisper 或兼容转写服务，并配置支持中文的合成服务。

### 准备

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
| `hybrid` | Vosk 流式中间结果，本机 Paraformer 定稿 | 两套识别设置，见普通话配置 |
| `paraformer` | 语音段结束后在本机识别中文 | Sherpa-ONNX、本机模型及 Linux memfd，见普通话配置 |
| `pocketsphinx` | 语音段结束后本地处理 PCM | 上述绝对目录，依赖 FFmpeg 的 asr 滤镜 |

### 管道检查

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

### 本地回声消除

- 客户端只将本次对话中已写入播放器管道的 PCM 用作参考。无需加载系统音频模块或额外打开桌面监听源，也不会修改默认设备。麦克风仍会在播放期间持续采集。
- Rust 滤波器把 24 kHz 播放参考重采样为 16 kHz，保留最近 500 毫秒。每 20 毫秒处理一个麦克风帧，先跟踪延迟，失配后重新计算归一化互相关。拟合最多 8 个抽头，用来消除直达声和相邻的早期反射。可能同时有人说话时优先沿用已经拟合的路径。
- 处理发生在发送 PCM 至守护进程之前。收到打断或停止事件会清空旧回复的参考与系数，客户端会丢弃积压的旧播报。没有新参考时，经过 25 个麦克风帧后滤波器失效。音频后端仍按其配置处理语音。
- 如果麦克风削波、混响较长、蓝牙延迟或播放器积压超出参考窗口，仍可能误触发打断。声音过于相似时也可能削弱近端语音。先降低外放音量，再对比关闭 AEC 的录音效果。请勿把回声消除用作隐私过滤。

## 部署边界与核验

`seccomp_readonly` 在 Linux x86-64 使用内核系统调用白名单及资源上限，禁止新建网络套接字、写文件和创建子进程或线程。需要支持 `--seccomp-filter` 的 util-linux setpriv 以及 prlimit。它仍然允许读取当前账户可见的文件，只适用于可信的单进程检查程序。编译示例使用专门的 `seccomp_rustc`。

从 0.1 至 0.13 升级前，先停服并备份整个状态目录。数据库自动升级到版本 14。未绑定命名空间的旧记忆写入需重新确认。0.1 和 0.2 的旧文件票据迁移后需重新确认。0.3 至 0.13 同工作区有效文件票据可以沿用。回退应使用升级前的备份。

示例默认关闭模型和联网。真实模型可能接收当前输入、授权工具结果、宿主选定的上下文及必需验收条件。凭据识别只能过滤部分格式，避免把密钥放入提示、参数或验收条件。运行时对单用户工作区进行路径限制与权限检查，信任原生回调和已配置的 MCP 进程，未提供多租户隔离或通用进程沙箱。

源码中的 `examples/embedded.rs`、`examples/plan.json` 和 `tests/harness.rs` 分别演示嵌入、离线文件计划、失败修正和恢复。发布包内的 `docs/semantic.md`、`docs/symbols.md`、`docs/repository.md`、`docs/mandarin.md`、`docs/agent-eval.md`、`docs/vectors.md`、`docs/offline-speech.md`、`docs/echo.md`、`docs/auto-teams.md`、`docs/memory.md`、`docs/devices.md`、`docs/benchmark.md`、`docs/durable.md`、`docs/coding.md`、`docs/teams.md`、`docs/tools.md`、`docs/context.md`、`docs/skills.md`、`docs/mcp.md`、`docs/execution.md`、`docs/realtime.md`、`docs/stream-tts.md` 和 `docs/validation.md` 提供参数、运行细节与验证结果。

## 本版验证结果

2027 年 1 月 1 日 · Linux x86-64 · rustc 与 rust-analyzer 1.101.0 · 锁定依赖

工作区通过 454 项，两个示例另通过 8 项，共 462 项。格式检查和全工作区严格 Clippy 均通过。环境禁止绑定 AF_UNIX 流套接字，系统返回 EPERM，过滤了 1 项 `unix_listener_auth`。其余需要显式启用的测试均已执行。后面的独立验收与重复运行不计入这 462 项。

| 范围 | 通过 | 核验内容 |
| --- | ---: | --- |
| 主库、CLI、文档 | 117 | 协议、权限、上下文、UTF-16 坐标和语音 |
| 仓库编程与修复 | 31 | 24 项 Git / Cargo 仓库测试、6 项编程验收和 1 项修复示例 |
| 守护进程 | 172 | 含 81 项团队和 59 项双工测试 |
| 目标、SDK、持久化、上下文 | 26 | 暂停、恢复、压缩与原文召回 |
| 记忆和检索 | 23 | 合并、审批、召回与向量索引 |
| 技能 | 5 | 解析、刷新、加载及授权 |
| 本地适配器 | 68 | 21 项 MCP、29 项命令、9 项文件工作区及 9 项单元和补丁测试 |
| 模型适配器 | 12 | 请求格式、流式回复和回退 |
| 评测与基准示例 | 8 | 评分与统计 |

### Rust 语义分析和编程任务

使用从 Rust 工具链分发清单下载并核对摘要的 rust-analyzer 1.101.0。发布版在临时仓库里分别执行了定义、类型定义、实现、引用、悬浮信息、调用方、被调用方和重命名预览。两个类型都存在 `rate()`，调用处正确指向 `Tax` 的方法，重命名只涉及目标声明和使用点。8 项命令验证均通过，未修改 Git 工作树。专项集成测试另覆盖路径依赖别名、未提交编辑、未选中路径、符号链接、中文及表情符号、进程复用与获批修改后的失效。

另取本地 Codex 快照 `cfbdbdcc4a6308425c91e70d30fca332f1bdd530` 中的 `codex-rs/core/src` 和对应清单，建立含 739 个 Rust 文件的独立 Git 仓库。在其他回归测试并行期间，`ThreadManager` 引用查询首次超过 30 秒时限。单独启动相同命令复测耗时 23.421 秒，前 50 个结果来自 12 个文件，`truncated=true`。单独的悬浮信息查询耗时 24.658 秒，可以读取结构体名称，部分外部类型显示为 `{unknown}`。这些测量包含独立命令冷启动。不同次运行的耗时存在波动，未确定首次超时的唯一原因。

使用新的双包订单项目。下游通过别名 `orders` 引用本地 `policy`，其中普通用户与会员各有同名的 `amount()`。独立规划助手只能接收开发版 `--stdio` 发出的模型请求，未直接读取工作树。宿主分别批准初始测试、补丁和最终测试。模型共交互 8 轮，尝试工具 18 次。

| 阶段 | 实际结果 |
| --- | --- |
| 初始测试 | `normal` 通过，`cents` 暴露取整错误，`upper_bound` 暴露溢出 |
| 定位 | 查询两个调用点的定义与各自引用，确认仅会员实现需要修改 |
| 修复 | 用 u128 放宽中间乘积，拆分整十部分和余数后计算九折并四舍五入，最后限制结果上界 |
| 复查 | 重新读取获批文件并再次执行语义查询，3 个原始测试全部通过 |
| 导出 | 535 字节补丁仅修改 `policy/src/lib.rs`，通过 `git apply --check`，原工作树干净 |

发布版用已记录的模型响应复跑 `--stdio` 和本地 HTTP 模型入口。两次均重新执行真实语义查询、补丁与隔离测试，得到相同结果。这项试验覆盖一个具体编程任务，未测量通用编程成功率。

### 编辑复核与重新规划

- 真实守护进程与 CLI 在临时项目里执行两轮编辑。脚本化模型先将常量从 0 改为 41。复核读取已写入的片段并退回，接替者先读取 41，再预览和申请写入 42。宿主核对两张不同票据后分别批准。两次复核、7 次工具尝试、10 次模型请求。只有修正结果进入下游，任务结束后临时凭证表为空。
- 团队集成测试还覆盖外部修改导致复核失效、拒绝第二张票据、未读回就修改、暂停后只恢复复核以及进程异常中断。已经获批并写入的版本不会因复核退回自动回滚。
- `clavis-adaptive-team --before-edit` 在主文件缺失后，将读取任务从 `primary` 改派到 `backup`，保留原编辑身份和范围。共 1 次修订、5 次工具尝试、1 次写入审批，最终读回 `pub const LIMIT: u32 = 42;`。另有 4 项专项集成测试覆盖改派与恢复边界。
- 100 组种子共 300 个脚本化路由、修复和任务派发用例全部通过。8 节点只读团队经过 7 次重启，完成 8 个不同任务，未重复推理。

### 普通话语音更正

复用上一版的会议长句。输入来自 AISHELL-3 合成音频，流式识别使用 Vosk 小型中文模型，定稿由常驻 Paraformer 和 Sherpa-ONNX 2.0.4 完成。发布版守护进程和 `voice-stream` 通过真实 WebSocket 与本地可控语言模型端点通信。

1. 第一句询问天气。第二句在第一轮等待模型时打断，会议询问被转写为“您今天几点开会请帮我查一下明天上午的会议时间……”。
2. 守护进程发出 `speech.date_required`，候选为今天和明天。此时仅有首句的 1 次模型请求，没有合成请求，冲突句未交给模型。
3. 再输入“你好，改成明天”。最终转写带有 `corrects=2` 和 `date_resolution=selected`。更正后的会议请求才触发第二次模型调用。共返回 1 段回复音频，67,656 字节。CLI 正常退出。

开发版试用音色 8 读短更正句时未命中唤醒词，未提交更正。改用音色 5 后成功，发布版复测沿用音色 5。该机制只处理七个明确的相对日期词，无法发现没有冲突线索的单一错误。未测试真人远场、嘈杂环境或物理设备。

单独使用模拟识别、模型和合成端点进行 5 次预热和 100 次回环测量。输入到首帧 PCM 中位数 2.21 ms、P95 为 4.71 ms，停止到回执中位数 0.62 ms、P95 为 2.66 ms。此项仅衡量本地协议和调度开销。英语识别回归中 5 条均完成播放，3 条文字完全一致。

### 升级与兼容

分别在 0.1 到 0.13 的 13 个历史版本创建待审批写入。升级至 schema 14 后完整性检查全部通过。0.1 与 0.2 需新票据，0.3 至 0.13 沿用同一工作区内有效的文件票据。每个实例均只写入一次。强制终止运行持久目标和后台团队的 0.13 后，0.14 能恢复两者，已完成的前置节点未重跑。

发布版另验证技能刷新、stdio MCP 发现审批和按会话断开、记忆提案重启审批、向量增量检索与多文件操作。本版未对所有第三方 MCP 服务、全部 Codex 协议或 Skydive 内部实现进行兼容认证。
