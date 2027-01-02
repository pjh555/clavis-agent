# 多 Agent 任务编排

需要从自然语言目标产生任务图时，请先阅读 [自动团队规划](auto-teams.md)。下文介绍显式任务图和两种入口共用的调度器。

二进制包运行 `./bin/clavis-team-demo` 可离线观察两个编辑节点、两次审批和一个只读复核节点。对应源码命令为 `cargo run --locked --release --example edit_team`。示例中的审批只对两个指定文件的已知变更生效，真实工作区仍需核对待批内容。

把一组相关工作提交给 `POST /v1/agent/subagents`、`clavisctl team` 或 Rust SDK 的 `Harness::subagents(request).await`。这三种同步入口都在当前请求内等待执行结果。需要跨进程重启保留进度时，用 `team-submit` 提交同一份 JSON。两种方式都需要先配置模型。未声明依赖的旧请求仍可并行讨论，每个任务使用新会话。

## 让两个角色并行检查，再由第三个角色汇总

下面的例子需要工作区根目录存在可读的 `README.md`，同时开启 `permissions.files_read`。清点任务使用自主规划，宿主要求读取完整的根目录列表。摘要任务可读取指定文件，汇总任务只能根据两份答复作答。若目录列表被截断，汇总任务不会执行。

```bash
./bin/clavisctl team '{
  "goal": "检查当前项目的运行说明是否齐全",
  "allowed_tools": ["list_files", "read_file"],
  "max_parallel": 2,
  "timeout_ms": 90000,
  "result_id": "report",
  "subagents": [
    {
      "id": "inventory",
      "task": "列出根目录的文件名并指出有哪些运行脚本",
      "mode": "read_only",
      "allowed_tools": ["list_files"],
      "planning": true,
      "required_checks": [
        {"tool":"list_files","arguments":{},"expect":{"/truncated":false}}
      ]
    },
    {
      "id": "guide",
      "task": "读取 README.md 并概括其中的启动步骤",
      "mode": "read_only",
      "allowed_tools": ["read_file"]
    },
    {
      "id": "report",
      "depends_on": ["inventory", "guide"],
      "task": "对照启动步骤和实际文件，列出缺失的脚本或文档，标明不确定项"
    }
  ]
}'
```

`allowed_tools` 限制工具名。授予 `read_file` 意味着工作区内所有符合本地文件策略的路径都可能被读取。自然语言中提到 `README.md` 不会强制限定文件名。只允许模型读到适合该任务的工作区内容。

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

同步入口拒绝 `review`。自动团队可将同一配置放到 [角色定义](auto-teams.md) 中，与 `adapt` 互斥。可以用 `cargo test --locked --test daemon teams::review::` 检查复核、接替、审批与重启恢复。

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

## 两个 Agent 并行修改不同文件

`edit` 节点使用自主规划。每个 Agent 只能对分配的已有文件提出精确补丁，每次提交均需操作者批准。需要让汇总节点在审批后继续工作时，请使用后台入口 `team-submit`。同步 `team` 会返回当时的独立票据，后续批准仅继续相应节点。

以下示例假设工作区包含两个 UTF-8 文件 `a.txt`、`b.txt`，各自完整内容均为 `before`，不带换行。启用 `permissions.files_read` 和 `permissions.files_write`。运行命令后记录 `team_id`。

```bash
./bin/clavisctl team-submit '{
  "goal":"把两个文件的 before 分别替换为 after，保留其他内容",
  "allowed_tools":["read_file","preview_patch_set","apply_patch_set"],
  "allowed_write_paths":["a.txt","b.txt"],
  "max_parallel":2,
  "result_id":"report",
  "subagents":[
    {
      "id":"first","mode":"edit","task":"修改 a.txt，先预览，写入后读回",
      "allowed_write_paths":["a.txt"],
      "allowed_tools":["read_file","preview_patch_set","apply_patch_set"],
      "required_checks":[{"tool":"read_file","arguments":{"path":"a.txt"},"expect":{"/text":"after"}}]
    },
    {
      "id":"second","mode":"edit","task":"修改 b.txt，先预览，写入后读回",
      "allowed_write_paths":["b.txt"],
      "allowed_tools":["read_file","preview_patch_set","apply_patch_set"],
      "required_checks":[{"tool":"read_file","arguments":{"path":"b.txt"},"expect":{"/text":"after"}}]
    },
    {"id":"report","depends_on":["first","second"],"task":"汇总两项修改的验收结果"}
  ]
}'
./bin/clavisctl team-status TEAM_ID
./bin/clavisctl pending
./bin/clavisctl diff TASK_ID APPROVAL_ID
./bin/clavisctl approve-background TASK_ID APPROVAL_ID
```

对每个待批补丁分别核对任务、文件、原文与替换内容。使用对应的 `TASK_ID` 和 `APPROVAL_ID`。拒绝执行使用 `reject TASK_ID APPROVAL_ID`。只有两个节点都通过验收后，调度器才会启动汇总节点。

- 父级和每个 `edit` 节点必须显式列出 `allowed_tools` 与 `allowed_write_paths`。工具必须同时包含 `preview_patch_set` 和 `apply_patch_set`，可额外授予 `read_file`、`list_files`、`search_text`、`search_files`。禁止命令、通用写文件工具、MCP 和自定义工具。文件读取权限仍覆盖整个工作区中符合文件策略的路径。
- 父级最多声明 64 个规范相对文件路径，每个编辑节点声明 1 至 8 个，必须同时符合父级、子级和已注册 Agent 的限制。精确匹配路径，不支持目录前缀和通配。即使有先后依赖，同一张图也不能把同一路径分给两个编辑节点。整组预检失败时不会启动任何节点。
- 每个已分配路径都必须有已验证的实际修改记录。无需另填 `required_changes`，显式填写时必须与 `allowed_write_paths` 完全一致。仅靠读取或文字报告不能通过验收。建议用 `required_checks` 核验最后一次写入后的具体值。
- 多个 Agent 可同时规划、读取和等待票据。工具执行器串行提交写入，复查当前授权、补丁基线并回读结果。即使把工具设为 `always_allow`，仍需逐次确认该补丁。各子任务共用一个工作区，跨团队的任务不会互相预留路径。取消、超时和下游失败都不会撤销此前已完成的写入。
- 在补丁尚未派发时中断，可在重启后使用 `team-resume TEAM_ID` 重新规划，旧票据失效。若执行器已记录补丁派发，而编辑节点尚未提交成功状态便中断，团队进入 `needs_reconciliation`，受影响的节点报告 `team_write_needs_review`。此时系统拒绝恢复整组任务，必须先查看 `task TASK_ID` 的操作日志并核对实际文件，再按剩余工作另建任务。若节点已成功，仅下游中断，恢复会复用该节点的答复。


## 可恢复的后台任务

把上述示例中的 `team` 换成 `team-submit` 即可提交后台任务。执行器先检查整张图，在 SQLite 中保存计划和每个节点，再返回 `{"ok":true,"status":"accepted","team_id":"…","generation":1}`。客户端断开后任务继续执行。Rust 内嵌调用者需要维持 Tokio 运行时。每个运行时最多同时执行 16 组后台任务，每组序列化后的计划上限为 512 KiB。

| 操作 | clavisctl | HTTP | Rust SDK 的 Harness 方法 |
| --- | --- | --- | --- |
| 提交 | `team-submit JSON` | `POST /v1/harness/teams` | `submit_team(request).await` |
| 找回最近 100 组任务的 ID 和进度 | `teams` | `GET /v1/harness/teams` | `teams()` |
| 读取状态和答复 | `team-status ID` | `GET /v1/harness/teams/{id}` | `team_status(id)` |
| 请求暂停 | `team-pause ID` | `POST /v1/harness/teams/{id}/pause` | `pause_team(id)` |
| 恢复暂停或中断的任务 | `team-resume ID` | `POST /v1/harness/teams/{id}/resume` | `resume_team(id).await` |
| 取消整组任务 | `team-cancel ID` | `POST /v1/harness/teams/{id}/cancel` | `cancel_team(id)` |

查询时 `ok=true` 表示查询成功。检查顶层 `status` 判断进度，`results` 按原始顺序显示各节点状态。列表仅含进度、时间、代次和 ID。详细结果可能包含敏感的文件内容，需保护本地数据库及其访问凭证。

- `running` 表示正在执行，可能包含 `waiting_approval` 或 `paused` 的子任务。用 `clavisctl pending` 核对审批，按普通任务流程批准或拒绝，暂停的节点用 `clavisctl resume 会话ID 任务ID` 处理。调度器在节点成功后才派发其下游。整组答复与依赖数据都不会附带审批票据。
- `pausing` 表示调度器已停止接收新节点和新修订。已派发的任务会继续，已经预留的模型修订也会结算。若有待审批的补丁，请照常核对并批准或拒绝，团队暂停不会代替审批。若全部工作已经结束，团队会直接报告最终状态。
- `scheduled` 表示等待宿主预授权的自动续跑，见下文。
- `paused` 表示后台调度已经停止，释放并发名额。调用 `team-resume ID` 才会继续，已完成的节点保留任务 ID、会话 ID、答复和已知用量。若进程在 `pausing` 期间终止，重启后会保留暂停请求，未完成节点按中断规则处理，写入仍可能需要人工核对。
- `interrupted` 表示运行中断。进程重启后需显式执行 `team-resume ID`。系统校验工作区身份、当前工具权限和写路径后，只重跑允许重试的中断节点和未派发节点，代次 `generation` 加一。并发恢复最多一次成功。已经提交的成功节点直接复用答复。尚未提交成功结果的节点可能再次调用模型和只读工具。每次重试使用新的任务和会话，旧的暂停和待审批任务会被撤销。若存在尚未结算的补丁，团队改为上文所述的 `needs_reconciliation`。不得为子任务另设 `durable:true`。
- `succeeded` 表示所有节点均成功。`incomplete` 表示有节点未成功，失败分支的下游会跳过，独立分支仍可成功。`usage` 不含被替换的中断尝试。
- `cancelled` 和 `expired` 分别代表整组已取消和超时。若指定 `timeout_ms`，期限从首次提交起算，包含主动暂停、停机和等待审批的时间。`deadline_ms` 是 Unix 纪元毫秒数，未设期限时为 `null`。取消与超时都会撤销未完成节点的待审批和暂停状态。仅未过期的 `paused` 或 `interrupted` 团队可恢复。

## 分批执行与人工检查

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

## 配置和调度

| 字段 | 含义 |
| --- | --- |
| `goal`、`subagents` | 必填。共享目标和 1 至 256 个任务，可混合讨论和只读节点，最多 8 个编辑节点 |
| `max_parallel` | 同时执行的任务数，1 至 4，默认 4。仍受运行时总会话限制 |
| `yield_after_waves` | 仅后台团队可用。每次提交或恢复最多执行 1 至 8 批。一批包含至多 `max_parallel` 个就绪节点，全部结算后才调度下一批。仍有后续工作时自动暂停 |
| `auto_continue` | 仅限后台只读团队。指定批次间隔和最大自动恢复次数，详见上文 |
| `timeout_ms` | 未启用自动续跑时可选。常规整组时限为 1 至 3,600,000 毫秒，自动续跑时可延长至 24 小时。单个任务仍受运行时的轮数、工具次数与时间限制 |
| `result_id` | 可选。指定需要复制到顶层 `reply` 的任务。汇总任务必须显式列出所需的前置任务 |
| `id` 与 `name` | 建议用 `id` 作为稳定标识。未指定时使用无空白且不重复的短名称，或按输入顺序生成 `agent-1` 等标识。可另填展示名称 |
| `agent_id` | 已注册 Agent 的身份，可在请求或单个子任务指定。与本组内部的 `id` 相互独立 |
| `review` | 后台讨论、本地只读或受限编辑节点可要求独立复核，并指定一次接替，详见上文 |
| `task` | 分配给该任务的说明。兼容原有 `instructions` 字段 |
| `depends_on` | 当前任务需要的直接前置任务 ID 列表。允许引用后面声明的任务。未知 ID、重复依赖、重复 ID、自依赖或环都会在派发前被拒绝 |
| `mode` | 默认 `discussion`，无工具。选择 `read_only` 时，父级和子任务均须指定允许工具。子任务只接受 1 至 32 个在两边授权范围内的只读工具。选择 `edit` 时还需显式分配写路径和补丁工具 |
| `planning` 与 `required_checks` | 只读任务可启用自主规划，编辑任务强制启用。两者可在子任务内设置硬性验收。顶层不能设置统一的检查条件 |

以下说明适用于未设置分批暂停的静态调度。自动团队启用 `adapt` 时，调度器会在一批任务全部返回后评估调整。执行器先检查整组依赖、工具授权和必需验收。只要前置任务均已成功，后续任务就可获得空闲执行位置。执行器在任务启动和工具调用时仍按当前父子 Agent 的设置检查权限。仅允许编辑节点提交经审批的文件补丁，禁止命令执行和越权工具。已配置的只读原生回调仍需宿主信任。

每条依赖仅传递相应答复的文本摘录。接收端的用户消息附带标为不可信数据的 `subagent_results`，按 `depends_on` 顺序排列。每项只含 `id`、`reply` 和 `truncated`，JSON 序列化后至多 2,048 字节。不会传递系统指令、工具调用对象、审批票据、会话历史或其他无关任务的结果。答复文本本身可能包含来自文件的敏感信息，应按实际信任关系声明依赖。

## 同步请求如何判断完成

- `results` 始终按原请求顺序返回。已启动的任务拥有独立 `session_id` 和 `task_id`，可按普通任务接口查询。未派发的任务没有持久化执行记录。
- 只有所有任务均为 `succeeded` 才返回 `ok=true`。有任一任务未成功则顶层 `status=incomplete`。已成功的独立分支仍会保留。`result_id` 指定的任务成功时会复制其答复，不能仅凭存在顶层 `reply` 判断整组成功。
- 任一前置任务失败、待核验、暂停或等待审批，下游会标记为 `skipped` 和 `dependency_failed`，`blocked_by` 给出未成功的直接依赖。已返回的审批票据只能单独处理对应任务。后续不会自动恢复整张依赖图。
- 达到整组时限时，正在运行的任务被取消，未派发的任务被跳过，错误码为 `team_deadline`。尚未交给调用者的该组待审批和暂停任务会撤销。丢弃 SDK Future 也会取消其仍在运行的子任务。
- `usage` 只汇总已返回的模型轮数和工具尝试次数。超时取消的任务可能没有完整使用量，不能据此核算账单。每次请求对应一次编排，进程重启不会自动重放整组任务。

在源码目录执行 `cargo test --locked --test daemon teams::`，可用真实守护进程与回环模拟模型验证并发执行、依赖传递、权限、审批、验收和超时行为。过滤 `teams::edit::` 可检查实际补丁、授权撤销和中断后的防重放。过滤 `teams::durable::` 可检查后台任务，包括强制结束进程后的恢复、重复恢复竞争、旧票据失效和停机期间超时。过滤 `teams::pause::` 可检查按批暂停、命令行请求、SDK 并发控制和暂停期间的截止时间。过滤 `teams::wake::` 可检查自动重启、延迟与预算、工作区变化、撤销票据和人工暂停。
