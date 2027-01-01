# 自主代码修复与验收

## 用真实 Rust 编译器验证一次修改

二进制包内的 `clavis-code-lab` 在临时工作区生成一个两文件 Rust 练习和一份编译期断言。需要 PATH 中有 rustc 1.85 或更高版本。使用 `--provider` 只读取配置文件的 `models` 段，模型服务由部署者配置。使用 `--stdio` 则由可信宿主逐轮接收模型请求并提供真实决策。两种方式都不会自动批准代码改动或命令。

```bash
./bin/clavis-code-lab --provider ./configured-agent.json
# 从源码运行
cargo run --locked --example coding -- --provider ./configured-agent.json
```

检查会运行 `rustc --edition=2024 --crate-type=lib --emit=metadata checks.rs`。检查会将 `checks.rs`、`packs.rs`、`balance.rs` 复制到一次性目录中，校验源文件未变化，不将构建产物写回。它使用 `seccomp_rustc` 模式，需要支持 seccomp 过滤的 setpriv 和 prlimit。允许编译线程，禁止创建网络套接字和子进程。该模式仍能访问同账户可见的主机文件。请检查每个补丁中的完整替换文本，确保不含意料之外的文件引用、宏或其他代码。操作者批准后，编译器只做元数据编译和常量求值。示例不启动编译产物。工作区在程序正常退出后清除。

当输出 `type=approval.request` 时，核对 `action`，确认无误后在标准输入提供单行 JSON，将下方的 TICKET 替换为此次的 `ticket`。审批有效期 120 秒。发送空对象拒绝。

```json
{"approve":"TICKET"}
```

`--stdio` 还会输出 `type=model.request`，其中包含完整的 `messages` 和 `tools`。可信宿主给出一条 OpenAI 风格的助手消息。下面是请求首轮检查的示例。

```json
{"role":"assistant","content":null,"tool_calls":[{"id":"first","type":"function","function":{"name":"submit_plan","arguments":"{\"steps\":[{\"id\":\"test\",\"tool\":\"run_command\",\"arguments\":{\"name\":\"rust_check\"}}]}"}}]}
```

宿主必须区分推理请求和审批请求。不要让模型直接接管审批输入。`--stdio` 是本地验证接口，模型响应和操作者确认共用输入管道。正式集成建议用 `Harness::open` 的 `Model` 接口和单独的 `Harness::decide` 审批回调。客户端需要持续消费进度并处理断线，进程内超时不会替使用者关闭终端标准输入。

## 在常驻服务中使用

1. 配置模型和文件读写权限。把经过审核的项目副本放入工作区。预先创建名为 `rust_check` 的命令配置，设置 `check_only=true` 和固定程序、参数，详见 [受控命令](execution.md)。运行构建脚本前请先建立合适的隔离。示例配置中的 `ready` 仅检查文本。
2. 提交目标，记录返回的会话和任务 ID。`code` 默认提交[持久化任务](durable.md)。下方的 `code` 入口只暴露文件检索、读取、多文件预览、补丁和指定的那一个命令配置。
3. 查看 `pending` 和 `task`。待批补丁通过 `diff` 查看完整替换文本，决定是否执行。命令与补丁均需逐次确认。
4. 通过 `task` 核实终态及 `plan.verification`。若有多个审批，按收到的票据依次处理。`approve-background` 只等待受理，后续执行脱离当前请求。使用 `approve` 可同步等待并可能直接收到下一张票据。

```bash
./bin/clavisctl code rust_check '修复测试失败，保留测试不变，先预览改动再提交并复测'
./bin/clavisctl task TASK_ID
./bin/clavisctl pending
./bin/clavisctl diff TASK_ID APPROVAL_ID
./bin/clavisctl approve-background TASK_ID APPROVAL_ID
```

同样的控制可以通过 `POST /v1/harness/tasks` 或 SDK 提交。下面以编程练习中的文件名为例。需要提前把对应文件和测试放入工作区。

```json
{
  "message": "修复箱数计算和抵扣下溢，保持测试不变，先检查再提交修改并复测",
  "planning": true,
  "durable": true,
  "allowed_tools": ["list_files","read_file","search_text","preview_patch_set","apply_patch_set","run_command"],
  "allowed_commands": ["rust_check"],
  "required_commands": ["rust_check"],
  "required_changes": ["packs.rs","balance.rs"]
}
```

| 宿主输入 | 约束 |
| --- | --- |
| `allowed_commands` | 允许使用的预配置名称。与请求、Agent 和上级作用域求交集。不能覆盖 `run_command` 的权限或免除审批 |
| `required_commands` | 1 至 8 个不重复的 `check_only` 配置。最后一次写入后必须重新成功。省略此字段时仍跟踪任务曾经运行过的检查 |
| `required_changes` | 1 至 8 个规范相对路径，每个都要有已回读成功的文件写入凭证。用于确认发生过修改，不限制其余可写路径，也不验证内容语义 |
| `required_checks` | 最多 8 项只读返回值断言，按原始工具输出进行 JSON Pointer 比较。后续写入会使旧结果失效 |

App Server 对应字段为 `allowedCommands`、`requiredCommands`、`requiredChanges` 和 `requiredChecks`。文件写入与命令要求是必要条件，缺一项就不能成功。若没有提供只读断言，还需经过无工具的模型复核。宿主给出只读断言时，满足全部宿主条件即可通过。权限不能防止独立进程或其他任务事后修改文件，请在独占的项目副本中运行。

## 工具和异常处理

- `search_text` 逐行匹配 UTF-8 字面量，返回从 1 开始的行号、列号和截取的上下文。每行只报告首个匹配，默认 40 行，最多 100 行。目录列表最多 200 项，累计读取预算 16 MiB。检查 `truncated` 和 `skipped`，必要时缩小 `path`。
- `preview_patch_set` 按原文件计算匹配位置和 `base`。`apply_patch_set` 需要相同的 `edits` 和该 `base`。同一文件允许不重叠的多处修改。审批完成后再次比对输入和结果，逐文件原子替换并回读。整组写入不具有数据库事务的崩溃原子性。
- `POST /v1/aif/approvals/{ticket}/patch` 传入 `{"task_id":"..."}`，或调用 `Harness::patch_review`，只对仍有效、匹配任务的补丁票据显示原文和替换文本。普通审批列表只显示路径和大小。避免把审批详情写入公开日志。
- `stale` 且 `changed=0` 时，自主模式可以重新预览和规划。写入中途失败会尝试恢复已写文件。`rolled_back` 后停止。`uncertain` 会将该操作记为 `unknown`，先检查磁盘再决定如何处理。
- 复核时，先前失败的检查列在 `failed_checks` 中，仅解释诊断。成功步骤单独列在 `receipts` 中。要求补做时重新规划。仅需修正文案时，允许一次无工具重写，随后再次复核。报告修正不重放任何工具。
