# 由目标生成多 Agent 计划

宿主指定目标、可用角色和权限边界。模型只负责拆分任务、分配角色、声明依赖和选择最终回答节点。需要支持函数调用的模型。只需要运行已有的固定任务图时，继续用 [后台团队调度](teams.md)。

## 试运行

预编译包内运行 `./bin/clavis-auto-team`。它在临时目录生成两个计数文件。脚本化模型第一次提出循环依赖，Rust 拒绝整张图，第二次返回两条独立的读取任务和一个汇总任务。每次读取必须满足宿主声明的内容检查。汇总角色看不到工具，只能从直接前置节点接收文本。成功时 `reply` 为 `42`，含 2 轮规划、2 次文件读取。可用 `./bin/clavis-auto-team --provider ./agent.json` 改用配置中的模型。示例只复制 `models` 配置，目标、只读权限和验收条件保持不变。模型实际轮数可以不同。

守护进程配置了模型后，可以直接运行

```bash
./bin/clavisctl team-auto "从测试与部署两个方向评审这个升级计划，汇总三项风险"
./bin/clavisctl team-status 团队ID
```

默认只提供 `discuss` 角色，不授予任何工具。要让团队读取工作区，需配置角色。以下请求只允许读文件，并要求至少一个节点实际读到 `status.txt` 中的 `ready`。运行前请在实例的文件工作区准备内容为 `ready` 且不带换行的文件。预览仅调用规划模型，不会访问目标文件或创建团队。

```bash
request='{
  "goal": "读取 status.txt，说明能否发布。由 report 汇总。",
  "allowed_tools": ["read_file"],
  "max_agents": 3,
  "max_parallel": 2,
  "planning_timeout_ms": 30000,
  "timeout_ms": 120000,
  "roles": [
    {
      "id": "check", "mode": "read_only", "description": "读取 status.txt",
      "allowed_tools": ["read_file"], "planning": true,
      "required_checks": [
        {"tool":"read_file","arguments":{"path":"status.txt"},"expect":{"/text":"ready"}}
      ]
    },
    {"id":"report","mode":"discussion","required":true,"description":"根据检查结果报告"}
  ]
}'
./bin/clavisctl team-plan "$request" > proposal.json
cat proposal.json
```

审阅返回的 `team` 对象，确认工具、角色、文件和任务。例如，装有 jq 的主机可用以下命令提交审阅过的精确任务图，执行前会重新验证权限。

```bash
./bin/clavisctl team-submit "$(jq -c '.team' proposal.json)"
```

若要直接规划并调度，单独使用 `./bin/clavisctl team-auto-json "$request"`。该入口会重新调用规划模型。请勿对同一目标重复提交两种命令。`read_file` 的读取范围是宿主文件工作区，验收条件只约束必须完成的检查，不是路径读取白名单。

## 协议

| 操作 | HTTP | Rust |
| --- | --- | --- |
| 只预览 | `POST /v1/harness/teams/plan` | `Harness::plan_team` |
| 规划并提交 | `POST /v1/harness/teams/auto` | `Harness::auto_team` |
| 提交已核准的显式任务图 | `POST /v1/harness/teams` | `Harness::submit_team` |
| 查看状态 | `GET /v1/harness/teams/{id}` | `Harness::team_status` |
| 请求暂停 | `POST /v1/harness/teams/{id}/pause` | `Harness::pause_team` |
| 暂停或中断后恢复 | `POST /v1/harness/teams/{id}/resume` | `Harness::resume_team` |
| 取消 | `POST /v1/harness/teams/{id}/cancel` | `Harness::cancel_team` |

自动提交先同步等待一份有效提案，再返回 `accepted`、`team_id` 和 `decomposition`。只有此时团队才已持久化。`decomposition.plan` 记录模型分配的任务、角色、依赖和结果节点，`attempts` 为规划轮数。团队状态的 `usage.model_rounds` 已含 `planning_rounds`，重启时复用已通过校验的图。手工提交预览中的 `team` 属于显式任务图，不会声称包含此前模型调用的用量。

## 调度与约束

- 目标最多 16 KiB，请求序列化上限 64 KiB。允许 1 至 8 个角色和 1 至 8 个任务。`max_agents` 限制单次规划大小，分层模式可按[阶段](Clavis-Harness-0.24.0.zh-CN.md)追加到同一张图，`max_parallel` 限制并行度，最多 4。每个实例同时最多有 4 个团队规划请求和 16 个执行中的团队。
- 规划模型只收到目标、角色简介、工具名称、编辑路径、节点上限及可选的前次结果。每轮只能调用一次 `submit_team_plan`。新增权限字段、未知角色、重复 ID、环、缺少必要角色、结果节点未覆盖所有分支均会整图拒绝。验证失败只反馈固定类别，最多尝试 `min(3, harness.max_rounds, 1 + harness.max_replans)` 次。连接故障不会触发本层格式重试。
- 讨论、本地只读和受限编辑角色（编辑时需授权 `read_file`）可以设置 [交叉复核和一次接替](teams.md#交叉复核和一次接替)。例如可在角色上设置 `"review":{"criteria":"明确列出证据与不确定项","alternate":{"task":"按复核意见重做"}}`。该角色自动成为必要角色，使用它的每个节点都要通过复核。只有宿主能配置复核和接替策略，规划模型无权调整。预览的 `team` 会保留相应配置。启用 `adapt` 的团队不能同时使用 `review`，不兼容请求在模型调用前拒绝。
- 只读团队可[自动续跑](teams.md#只读团队自动续跑)。在宿主请求中提供 `"auto_continue":{"delay_ms":60000,"max_resumes":8}`，可在批次之间等待一分钟，最多自动恢复八次。所有候选角色须符合只读限制，自动修订沿用宿主策略。
- 可设置 `yield_after_waves`，每执行指定批数后暂停或等待定时续跑，接受 1 至 8 的整数。恢复时继续使用原计划和修订记录。已完成工作的用量、已消耗的修订次数和原截止时间保持不变。预览结果中的这一参数需通过后台提交生效。参见[分批执行与人工检查](teams.md#分批执行与人工检查)。
- `planning_timeout_ms` 覆盖全部提案尝试，默认取实例任务时限与 120 秒中较小者，只能调低。`timeout_ms` 从团队入库时开始计算，包含等待审批的时间。常规团队可选最长一小时的期限，默认不设额外总时限。自动续跑时最长 24 小时，默认 24 小时。子任务仍有独立预算。
- 角色可绑定已注册的 `agent_id`。`required:true` 表示必须使用该角色。`discussion` 没有工具。`read_only` 需要父子双方显式授权，不能委托记忆工具。`edit` 需授权 `preview_patch_set`、`apply_patch_set` 和具体文件，全部分配文件都必须实际更改。每个编辑角色以及声明了 `required_checks` 的角色都自动成为必要角色。子 Agent 不得执行命令。补丁仍需逐次审批。对验收顺序有硬性要求时，先审阅任务图或使用显式任务图。
- 可在新请求中指定 `source_team_id`。仅同工作区、相同父 Agent 且状态为 `succeeded` 或 `incomplete` 的团队可供分析。上一轮每个成功节点最多提供 2 KiB 序列化文本摘要，失败节点只提供 ID 和状态。数据会随规划请求发送给配置的模型，可能包含敏感回复。不会继承工具、审批或会话，后续分析禁用编辑角色。宿主须显式发起本次规划。
- 没有传入 `adapt` 时，运行中的图保持固定。子任务内部可根据工具结果修订计划，团队不会自行扩容或重试已经执行的写入。完成状态只证明声明的验收条件通过，不能保证自然语言总结正确。

## 运行中的计划调整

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

常规修订只接受 `keep_team_plan` 或 `revise_team_plan`。它会看到目标、角色信息、当前分工、执行状态、失败代码及每个成功节点最多 2 KiB 的交接数据。修订提案只写剩余节点，允许增加、删除、换角色和修改依赖。成功节点由运行时自动拼回，最终节点必须覆盖所有分支，节点总数包含保留的成功节点。模型不得重用已结算节点 ID，也不能用同一个角色原样重试当前已结算任务。宿主强制角色和读回检查不能省略。

任务图的每次替换与已完成节点的映射在同一 SQLite 事务内提交。重启时保留已提交的图，正在采样的轮次视为中断，不重发同一批次的请求。过期、取消、审批拒绝、已启动但未完成的编辑和需要核查的写入都会阻止修订。存在尚未开始的编辑时，默认也不修订。已成功编辑的节点只能作为原有证据，修订不允许派生新编辑。不可用或不合规的提案不会改变原图，原有失败依赖仍然阻止下游执行。自主改派不保证一定完成目标。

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

如果尚未开始的编辑因前置读取失败而阻塞，规划模型可以选择 `keep_team_plan` 或 `replace_failed_reads`。默认只可原位替换失败分工。以下是一次替换。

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
- 即使配置 `each_wave`，只要有编辑节点尚未执行，本轮也只能修复上述失败的读取。所有编辑成功后，常规修订仅处理剩余的非编辑节点。

## 写入前先查明备用来源

当备用路径需要先读取索引才能确定时，宿主可为写入前改派预留诊断名额。以下示例在临时工作区内先读缺失的 `current.txt`，再查阅 `archive-index.txt`，根据索引找到 `archive-2027.txt`，最后由原编辑节点预览、申请写入并回读校验。使用脚本化模型和真实文件。宿主只批准示例中固定的补丁。

```bash
cargo run --locked --example adaptive_team -- --diagnose-before-edit
```

实际使用时，在自动团队请求中设置以下字段。初始图应留出空位。例如两个初始节点加一个诊断节点需要 `max_agents` 至少为 3。模型仍可直接改派，或选择保留原图。

```json
{
  "max_agents": 3,
  "adapt": {
    "when": "on_failure",
    "max_revisions": 1,
    "repair_before_edit": true,
    "max_diagnostics": 1
  }
}
```

若有可用名额，规划模型在 `replace_failed_reads` 中可为每个替代任务增加一个 `diagnostic` 对象。例如宿主已声明具有 `read_file` 权限的 `archive` 角色，规划模型可给出以下参数。

```json
{
  "replacements": [
    {
      "failed_id": "primary",
      "id": "backup",
      "role": "archive",
      "task": "根据索引返回的文件名读取备用值",
      "diagnostic": {
        "id": "index",
        "role": "archive",
        "task": "读取 archive-index.txt 并返回备用文件名"
      }
    }
  ]
}
```

- `max_diagnostics` 为单个团队累计新增的诊断节点上限，取值 0 至 3，默认 0。正值要求 `repair_before_edit=true`。诊断节点占用 `max_agents` 名额，沿用原并行度、总时限和每个子任务预算。一次提案只消耗一次修订。不合规提案整批拒绝，已消耗的修订次数不会退回。
- 诊断和替代任务都只能选择已授权的本地只读角色。诊断只接受 `id`、`role` 和 `task`。运行时创建一个无前置依赖的新节点，将其回复作为不可信文本追加给对应的替代任务。替代任务仍收到原前置结果。编辑节点只收到原有依赖位置上的结果，仍需通过原验收和逐次审批。
- 诊断失败会阻断依赖它的读取及写入，禁止继续为诊断派生诊断。后续改派仍禁止复用旧 ID 或用新 ID 重复已退役的同角色同任务。任务文本按去除首尾空白后的内容比较，无法识别语义相同的改写。
- `adapt.history[].diagnostics` 记录本轮已加入的诊断节点 ID。计划、名额和成功结果一起存入 SQLite。暂停或重启后已结算的诊断沿用原任务 ID 和结果。交接仍按每条 2 KiB 截断，后续若再请求规划，规划模型可见成功节点的交接摘要。
