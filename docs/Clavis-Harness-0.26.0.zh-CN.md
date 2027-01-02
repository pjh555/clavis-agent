# Clavis 0.26 工程会话与工具调度

## 恢复工程任务

沿用 [0.24 的隔离 Cargo 配置](Clavis-Harness-0.24.0.zh-CN.md)。首次运行和恢复使用相同命令。

```sh
clavis-repo --session "$HOME/repair-01" --worktree provider.json job.json
```

会话目录须位于仓库外，使用可信的私人目录。日志明文保存任务、提示、源码片段及模型回答，勿提交版本库。会话启动时输出 session 和已保存轮数。每次持久化成功输出 checkpoint 和轮次编号。进程持有目录锁，每个回答同步落盘后才执行。恢复要求任务文件逐字节相同，固定提交、索引、选定文件及每轮提示都要重新核对。提示不一致时停止。可用新目录重新尝试不同的决策。

每次启动都在新工作树中重建草稿，重跑基线、失败测试和修复验收。只复用匹配的回答，事件为 `replayed`。尚未落盘的推理会重新请求。异常强杀可能留下 Git 工作树登记。工程会话不接管已有工作树，也不缓存编译结果。

## 探索范围

在任务内设置 `"worktree":{"select_functions":true,"explore":true,"repairs":2}`。模型先请求一次字面搜索，随后可以继续搜索或按已展示的编号读取函数体，最多四次查询或选择纠错。最后返回编号数组。搜索覆盖授权文件内符合长度限制的 Rust 函数、路径与符号。每个文件最多编辑一个函数。仍受八个编辑文件、512 个 Cargo 输入和 16 MiB 输入总量限制。

设置 `"discover_rust":true` 和 `"cargo_scope":"crates/example"` 可只收集根清单、锁文件和指定包下的 Rust 输入。根工作区必须能在这一范围内独立构建，缺失的成员或依赖会使基线失败。省略范围时沿用完整发现。

## 工具控制

通过 `Harness::task(task)` 或 `GET /v1/harness/tasks/{task}` 的 `active_tools` 可查看已经进入调度、正在等待事件通道或资源锁、以及正在执行的调用。列表只含本进程仍接受取消的调用，没有工具参数。尚未进入并发窗口的步骤不在列表中。列表和持久化的 operations 分别读取，可能在查询期间发生变化。

使用列表或 `tool.start` 事件中的 task_id 和 item_id 调用 `Harness::cancel_tool(session, task, item)`，或向 `/v1/harness/tasks/{task}/tools/{item}/cancel` 发送 POST 请求，正文为 `{"session_id":"..."}`。返回值表示是否接受取消请求。如果在准入前取消，不产生工具开始事件、操作记录或可复用授权。取消与执行可能同时发生，已准入的调用以工具事件和操作记录为准。写操作中断记作 `unknown`，需核查副作用。阻塞 I/O 可继续持有资源直至退出。

独立读操作按 parallel_reads 限流，有空位即补充，结果按提案顺序合并。依赖、写入和审批仍构成屏障。可追加指令的自主计划和持久任务保持原有批次边界。单个取消不会向其他并发调用广播。失败后当前计划仍可能结束或重新规划。

## 与 Codex 的对照

对照 openai/codex 的 cfbdbdc 版本。rollout/src/recorder.rs 持久记录线程事件，Clavis 工程日志只记录推理决策。core/src/tools/parallel.rs 将取消贯穿工具准入和执行，Clavis 现在也能取消等待中的调用，但尚无针对不同工具选择中断或等待收尾的机制。worktree/src/lib.rs 的工作树管理与本项目的一次性检出仍有差距。独立工程进程尚未接入守护进程的全局调度。

当前保留 ThreadManager 管理取消、工具调度器复核权限、Store 记录已准入操作的分工。等待中的请求只存于内存，避免重启后把未执行的写入误判为结果未知。工程会话仍然从新检出重跑验收。为保持提示稳定，先移除各个 Rust panic 标题中的线程号，再截取前 1600 个字符。其他诊断差异仍可能使回放停止。

## Tokio 整字宽边界实验

从 [tokio-rs/tokio](https://github.com/tokio-rs/tokio/tree/a5f315c9d0f1b2ab1e382e5db2bcfbf680f964b7) 新克隆 900 个跟踪文件，Rust 源码共 198,498 行。模型没有访问上游补丁。宿主指定了方法、预期行为、测试入口和三个候选文件。未验证无提示定位或整个 Tokio 工作区。原版 bit.rs 未注入故障。测试把私有方法暴露给集成测试，检查完整字宽的边界，不代表上游已有调用会触发该情况。

复现时在单独的实验克隆中把根 Cargo.toml 改为仅含 tokio/src/util 一个成员的 resolver 2 工作区。在该目录新建 Cargo.toml，定义 2021 edition 的 tokio_bits 0.1.0 包，库入口设为 probe.rs。入口如下。

```rust
#![allow(dead_code, unexpected_cfgs)]
mod bit;
mod memchr;
pub fn max_for(width:u32)->usize { bit::Pack::least_significant(width).max_value() }
#[test]
fn roundtrip() {
 let field=bit::Pack::least_significant(4).then(5);
 for i in 0..32 {assert_eq!(field.unpack(field.pack(i,7)),i);}
}
```

在仓库根目录运行 cargo generate-lockfile --offline，把两个清单、入口和 Cargo.lock 提交到实验分支。将绝对路径和新提交号填入任务。使用 llama.cpp 在 CPU 上运行 Qwen2.5-Coder-7B-Instruct GGUF，元数据为 7.62B，温度 0，上下文 2048，单次生成上限 480 token。

```json
{
  "root": "/path/to/tokio",
  "commit": "<实验提交 SHA>",
  "sandbox": "isolated_cargo",
  "discover_rust": true,
  "cargo_scope": "tokio/src/util",
  "editable": [
    "tokio/src/util/memchr.rs",
    "tokio/src/util/bit.rs",
    "tokio/src/util/probe.rs"
  ],
  "worktree": {
    "select_functions": true,
    "explore": true,
    "repairs": 3
  },
  "goal": "Fix Pack::max_value for full machine word width in tokio_bits. It panics for width usize::BITS. Regression test through the public API tokio_bits::max_for(width: u32) -> usize. Full width must return usize::MAX and width 4 must return 15. Keep the const signature."
}
```

## Ruff 回放

另用此前 Qwen 7B 在 astral-sh/ruff 的 77fde8a 实验基线上的五轮记录离线回放。该实验单独构建 ruff_text_size，移除 contains_range 的上界判断并排除两个需要外部依赖的测试。基线 10 项通过，首次测试编译失败，纠正参数后触发断言，修复后 11 项通过。这次回放没有调用模型。
