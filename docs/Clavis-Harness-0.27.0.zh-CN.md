# Clavis 0.27 工程运行与恢复

沿用 [0.26 的任务文件与隔离 Cargo 配置](Clavis-Harness-0.26.0.zh-CN.md)。启动和恢复使用同一条命令。

```sh
clavis-repo --session "$HOME/repair-01" --worktree provider.json job.json
```

## 一次检查如何执行

工作树模式使用同一个 Harness 处理模型推理和 Cargo 检查。宿主只为自己构造的单步 `run_command` 请求确认固定的 `cargo_test` 配置。普通模式仍须由调用方审批。模型不能借此选择任意命令。源码草稿、验收测试和补丁导出仍由仓库宿主管理。

每次调用都分配新的任务和操作 ID。按 `task_id` 关联 `tool.start`、`tool.result` 和 `cargo`，按 `item_id` 匹配一次操作的开始与结束。`stage` 表示基线、失败测试或本轮修改的文件。编译失败和断言失败都可能显示为 `unverified`。验收仍检查退出码、测试名称和基线结果。取消、超时和输出截断不能作为测试已复现的证据。

## 中断和恢复

| 场景 | 行为 |
|---|---|
| 旧版会话首次恢复 | 保留 job.json 和已落盘的推理轮次，从本次运行开始记录工具历史 |
| 正常恢复 | 检查任务和提交，取消旧检查线程未完成的审批，重新创建工作树并重跑检查 |
| SIGINT 或 SIGTERM | 在异步执行边界取消当前任务，清理临时工作树并复核原仓库。清理与复核成功后输出 rolled_back |
| 中途中断已启动的工具 | 可能没有 tool.result。未确认的操作记录为 unknown，不能据此推断验收成功 |
| SIGKILL 或系统断电 | 无法保证工作树登记已移除。再次运行仍创建新检出，不接管残留目录 |

会话目录应位于仓库外并设为 0700。决策文件和 runtime 数据库可能包含明文源码、提示与回答。不要上传或提交这些内容。不传 `--session` 时，运行记录随临时目录清理。

SDK 使用 `Harness::open_with_workspace` 分离私有状态目录和可替换的工作树。CLI 退出后，可打开该会话的 runtime 目录，通过 `Harness::thread("worktree-checks")` 读取最近 50 次检查，或用 `Harness::task(task_id)` 查询单次操作。不要并发打开同一状态目录。

## 与 Codex 的差距

参照 openai/codex 的 cfbdbdc。此次复用了 Clavis 现有的工具调度、审批、取消与 SQLite 操作记录。独立 CLI 和守护进程仍各自持有调度器，不能通过守护进程远程取消 CLI 的任务。工程恢复只重放匹配的推理决策，未实现原进程续跑、完整事件回放或跨进程工作树接管。
