# 长任务与重启恢复

## 先离线验证

运行二进制包内的 `./bin/clavis-resume`，或从源码运行 `cargo run --locked --release --example durable`。程序用 32 个临时文件组成一条链，每个文件指向下一个文件，最后一个文件包含 `done`。脚本化模型只看最新一次工具返回的路径。运行时每读取 8 个文件就保存进度、关闭并重新打开状态库，最后由宿主核对终点。预期结果包含 `reopened_after=[8,16,24]`、`verification=host_confirmed` 和 32 次工具尝试。程序退出后删除这次演示的临时目录。

## 让常驻服务在后台执行

服务需要配置可调用函数的模型、文件权限以及持久的私有状态目录。示例使用已有的 `harness-note.txt`。请用服务返回的值替换命令中的 ID。

```bash
./bin/clavisctl goal '读取 harness-note.txt 并总结要点'
./bin/clavisctl jobs
./bin/clavisctl task TASK_ID
./bin/clavisctl pause SESSION_ID TASK_ID
./bin/clavisctl continue SESSION_ID TASK_ID
```

- `goal` 与 `code` 会保存恢复点。`submit` 仅让执行脱离 HTTP 请求。`jobs` 列出最近 100 个活动或中断的持久任务，不含用户正文、工具参数和审批票据。可用 `task` 查看指定任务和 `recovery`。
- 收到 `pause_requested` 后等状态变为 `paused` 再使用 `continue`。恢复必须同时匹配会话和任务。并发恢复最多一次获准。`resume` 等待本次执行结果，`continue` 只等待服务接收。
- 若状态为 `waiting_approval`，用 `pending` 核对待批动作。补丁的准确内容通过 `diff TASK_ID APPROVAL_ID` 查看。确认后 `approve-background TASK_ID APPROVAL_ID` 让后续步骤在后台执行，`approve` 会在请求中等待。审批只针对一个动作，有效期为 120 秒。拒绝可用 `reject`。取消任务可用 `cancel TASK_ID`。
- `accepted` 表示服务已受理。查询 `task.status`、`plan.verification` 和 `operations` 确认实际结果。执行器只在安全边界更新进度数字，正在派发的动作可能尚未计入 `recovery.tool_attempts`。

## HTTP 与 Rust SDK

`POST /v1/harness/tasks` 可以接收以下请求。默认开启自主规划。这里把权限收敛到读取文件，要求最后一次写入后读回准确值。

```json
{
  "session_id": "readback",
  "message": "读取 harness-note.txt 并检查内容是否为 hello",
  "durable": true,
  "allowed_tools": ["read_file"],
  "required_checks": [
    {"tool":"read_file","arguments":{"path":"harness-note.txt"},"expect":{"/text":"hello"}}
  ]
}
```

| 动作 | HTTP | SDK |
| --- | --- | --- |
| 后台提交 | `POST /v1/harness/tasks` | `submit_goal(request).await` |
| 查进度 | `GET /v1/harness/goals`、`GET /v1/harness/tasks/{id}` | `goals()`、`task(id)` |
| 请求暂停 | `POST /v1/harness/tasks/{id}/pause`，提供 `session_id` | `pause(session,id)` |
| 后台继续 | `POST /v1/harness/tasks/{id}/resume`，提供 `session_id` 和 `background=true` | `continue_goal(session,id).await` |
| 后台批准 | `POST /v1/aif/approvals/{ticket}/approve`，提供 `task_id` 和 `background=true` | `approve_background(id,ticket).await` |
| 终止 | `POST /v1/harness/tasks/{id}/interrupt`，提供 `session_id` | `cancel(id)` |

SDK 的 `run` 也可同时指定 `planning=true`、`durable=true` 并等待执行结果。嵌入者要维持 Tokio 运行时，结束服务可调用 `shutdown()`。需要程序关闭后继续运行时应使用独立守护进程。同一状态库只允许一份运行时管理。实时 WebSocket 委托仍由连接拥有，持久后台工作通过独立接口提交。

## 哪些情况可以恢复

| 中断位置 | 重启后的行为 |
| --- | --- |
| 已接收、已结算工具组并保存、正在等待模型 | `paused`，可重新采样，之前发出的模型请求已计入预算，也可能已经计费 |
| 发送新指令后尚未保存修正，或开始工具派发后尚未写好新检查点 | `interrupted`，不使用旧计划。在 `operations` 里核对最后一个动作 |
| 工具仍处于 `dispatching` | 操作改记 `unknown`，任务禁止恢复。先核对文件和外部服务，必要时另建只处理剩余工作的任务 |
| 审批待决 | 保留有效的单次票据，按当前工作区和权限复核，命令、外部服务等可能需要再次确认 |
| 审批刚被消费，实际动作尚未派发 | 只保存不带授权的任务。后续按当前策略重新审批 |
| 主动暂停或分段暂停 | 保留原因为 `manual` 或 `slice` 的暂停，必须显式继续 |

服务启动后默认为手动恢复。配置 `{"recovery":{"auto_resume":true}}` 后，守护进程监听就绪时扫描最多 100 个 `restart` 或 `shutdown` 暂停的目标，在可用并发名额内尝试一次。全局最多 16 个活跃回合。未获准启动的任务仍可查询并手动恢复。SDK 不自动启动任务。团队作业需另用 `team-resume`，详见 [多 Agent 编排](teams.md)。

`yield_after_steps` 可设为 1 至 `harness.max_steps`。从每次继续执行开始计数，达到门槛且仍有已规划的动作时，在下一工具组前暂停。并行读取组一起结算，最后一组结束后允许模型直接回答。总调用预算不会因审批、暂停或重启而重置。默认 12 轮模型、24 次工具、2 次修正，最多可配置到 128、256、16。每批最多 24 步。恢复时采用创建任务时与当前配置中更严格的限制，每段执行单独计时。暂停恢复及跨重启审批会要求重新获取宿主指定的读取结果和检查命令凭证。已提交的写入记录保留。

## 存储边界与复测

SQLite 在插入操作日志的同一事务中清除旧检查点。只有已结算操作总数、任务、目标文本和会话均匹配才允许再次保存。每个检查点最多 2 MiB，可能包含私有提示、工具参数和证据。请保护状态目录、数据库日志和备份。工作区身份绑定设备号与 inode，换目录后不能直接恢复。第三方服务独立提交副作用，执行器无法替其撤销或保证全局只执行一次。

```bash
cargo test --locked --test daemon recovery::
cargo test --locked --lib store::tests::durable
cargo test --locked --test durable --test compaction
```
