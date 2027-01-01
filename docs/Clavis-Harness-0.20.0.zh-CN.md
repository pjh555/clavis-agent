# 0.20 长任务使用指南

## 先试一次只读任务

在现有配置中启用模型、文件读取和调度。保留模型供应商及其他已有配置。守护进程每秒扫描一次。多个目标可以并发，同一目标的里程碑顺序执行。

```json
{
  "scheduler": {"enabled":true,"parallel":2},
  "recovery": {"auto_resume":true},
  "harness": {"max_steps":24,"max_rounds":12,"max_replans":2,"parallel_reads":4,"timeout_secs":180}
}
```

```sh
req='{"goal":"清点工作区文件，阅读 README.md，给出可复核的项目启动说明","allowed_tools":["list_files","read_file"]}'
clavisctl mission-plan "$req"
```

预览会调用模型生成路线图并检查字段和授权，不会创建任务。要执行原样预览的计划，请将响应中的 `proposal` 对象交给 `mission`。直接提交上面的原始请求会重新规划。也可以显式指定阶段并由宿主附加强制验收。以下示例假定工作区已有内容恰为 ready 的 status.txt 文件，末尾没有换行。

```sh
clavisctl mission '{
  "goal":"确认工作区是否准备就绪",
  "allowed_tools":["list_files","read_file"],
  "paused":true,
  "max_steps":12,
  "max_rounds":12,
  "milestones":[
    {"title":"清点","objective":"列出工作区文件","acceptance":"找到 status.txt"},
    {"title":"复核","objective":"读取 status.txt","acceptance":"内容精确等于 ready"}
  ],
  "gates":[{},{"required_checks":[{"tool":"read_file","arguments":{"path":"status.txt"},"expect":{"/text":"ready"}}]}]
}'
clavisctl missions
# 将 ID 换成返回的 mission_id
clavisctl mission-status ID
clavisctl mission-revise ID '{"expected_revision":0,"instruction":"最终报告中写出实际读取路径"}'
clavisctl mission-resume ID
clavisctl mission-pause ID
clavisctl mission-cancel ID
```

## 如何判断进度

- `completed` 统计从第一段开始连续验收成功的数量。`milestones` 给出阶段目标、验收条件、任务 ID、会话 ID、状态、检查点阶段、尝试数和轮数。用 `clavisctl task TASK_ID` 查看具体结果和操作记录。运行中数字以最近检查点为准。
- `paused` 布尔字段代表总任务的调度开关。阶段状态为 paused 且 phase 为 slice 时，若调度开关未暂停，下一轮会继续。手动暂停单个阶段需通过该任务的恢复接口单独恢复。审批通过原有审批接口处理。
- 暂停禁止新阶段、分片续跑和审批放行，已准入的执行可跑到下一个安全边界或结束。取消同时撤销未完成阶段及待审批票据，发出运行中断信号。已经发生的外部操作无法回滚。
- 暂停后可按当前 revision 追加最多 8 条指令，每条至多 1024 字节。仅在尚未启动的阶段首次准入时载入。不会修改工具授权、原有验收或历史结果。单阶段运行中调整仍使用 steer。
- 未通过验收、失败、拒绝审批等终态阻止后继执行。阶段内沿用有限次重规划。进入失败终态后需先核查实际结果，再为未完成工作提交新目标。重复提交会新建任务。

## 权限、预算和证据

路线图模型没有工具，只能输出 1 至 32 个含 title、objective、acceptance 的对象。宿主必须提供 allowed_tools，可进一步指定 allowed_commands、allowed_write_paths 和 agent_id。指定 allowed_write_paths 后只能通过 preview_patch_set 和 apply_patch_set 路径受限地预览和编辑，不能同时使用 write_file 或 run_command。权限及审批在工具调度时再次检查。显式计划可传与阶段等长的 gates，每项可含 required_checks、required_changes、required_commands。宿主检查通过时以宿主合同为准，需覆盖实际验收目标。自然语言验收依赖模型审核，不能保证事实正确。

任务和阶段依赖在一笔 SQLite 事务中创建。数据库版本升至 16，升级前备份状态目录。默认每段沿用 harness 上限。总 max_steps 与 max_rounds 按阶段均分、向下取整，余量不跨段转借。报告返回实际分配总量。默认 24 次工具尝试、12 轮模型调用每段。规划预览或自动生成路线图的单次请求另计，超时 90 秒。timeout_secs 是单次运行期限。可用 yield_after_steps 在待执行步骤之间让出调度槽。重启不重置已持久化的阶段预算。外部调用中途崩溃且结果不明时须人工核对。

每段以独立会话执行。旧回复按最近优先截断、过滤常见凭据标记并作为不可信数据传递，仍可能含敏感信息。最后一段额外获得已确认的历史文件变更凭据，只包含操作标识、工具和路径等元数据。历史凭据不能代替本阶段最新批次证据或满足本阶段 required_changes。建议最后一段使用强制读回和测试。系统不自动生成任意长的新路线图，也不提供多主机分布式执行。

## 接口与验证

HTTP 使用现有令牌认证。基路径为 /v1/harness/missions。POST 提交，POST /plan 预览，GET 查询最近 100 条，GET /{id} 查看详情，POST /{id}/pause、resume、revise、cancel 控制任务。Rust 宿主使用 Harness 的 plan_mission、submit_mission、mission_status、control_mission，定期调用 tick_scheduler 推动已启用的全局队列。

```sh
cargo test --locked --test daemon missions::
cargo test --locked --test mission_sdk
cargo test --locked --lib historical_files
```

测试模型为确定性本地替身，SQLite、审批、文件操作、守护进程和重启均走实际实现。测试用于验证执行链路，未评估真实模型面对开放需求时的规划成功率。

## 长任务回归场景

`tests/mission_sdk.rs` 覆盖两条路径。第一条在真实临时工作区写入 note.txt，验证总任务暂停时不可放行，批准一次后重开运行时，再由新阶段读取文件并联合审核历史写入和当前读回。第二条执行 24 轮，每轮 12 个文件，每 6 步让出一次调度槽。第 4 轮执行到第 42 次操作时重开运行时，最后逐轮检查操作记录，总计 288 次。每个任务的完整状态可由 mission_id 和各阶段 task_id 回查。

另在本地以真实守护进程、回环 HTTP 模型替身、临时 SQLite 数据库和 12 个文件运行 24 阶段测试。进程在安全分片时被强制结束并重启，最终 288 条操作记录全部成功。这组数据用于检查恢复行为，不能推算连续运行数天的可靠性或模型正确率。
