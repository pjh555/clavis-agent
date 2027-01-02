# 0.25.0 自动选择修复范围

本地开发基线由 0.23.0 源码快照和 0.24.0 邮件补丁恢复。没有连接远端分支。提交历史只包含恢复的基线和后续本地修改。

## 使用

沿用 [0.24 工作树模式](Clavis-Harness-0.24.0.zh-CN.md) 的完整任务文件、固定 commit、isolated_cargo 和离线依赖设置。以下为替换的字段。

```json
{
  "goal": "修复 answer 对有效输入返回错误结果的问题",
  "editable": ["src/lib.rs", "src/other.rs"],
  "worktree": {"select_functions": true, "repairs": 1}
}
```

1. 宿主在最多八个授权文件中解析 Rust 函数与方法，按目标中出现的函数名优先排列。只展示能放进 8192 字节选择提示的候选。单个函数最多 2048 字节。
2. 模型以数字数组返回执行顺序。宿主只接受已展示的编号，拒绝空集、重复文件、无效编号、非唯一锚点和混用 targets。edit_plan 事件列出选中文件。自动模式每个文件最多替换一个函数。测试放在首个选中文件所属包。
3. 自动模式要求新增测试在基线上实际运行并报告 clavis_acceptance 失败。编译失败会触发重新设计。固定锚点模式继续允许新接口缺失导致的编译失败。验收依赖标准 Cargo 测试输出，不能证明断言完整覆盖目标。
4. 修复首轮遵循选择顺序，重试优先处理诊断中先出现的路径。按字节截取证据并保留首尾。8192 字节是工程提示正文预算，目标另行附加。最终验收始终运行完整测试。补丁导出逐文件核验授权、选中范围和实际差异，并在原始副本上复验补丁。
5. 未开启 select_functions 时仍要求修改所有 editable 文件。使用固定锚点增加新接口，或省略锚点并在目标中写明唯一函数名。

## 与 Codex 源码的对照

下表记录此次读取的 openai/codex 文件和 Git blob 短哈希，可用 git hash-object 核对。比较范围限于这些模块。

| Codex 模块 | Clavis 已有能力与本次处理 | 剩余差距 |
| --- | --- | --- |
| codex-rs/core/src/tools/router.rs · d1593d485f3a | src/tools.rs 已有工具注册和权限路由。工程模式复用原有 Rust 索引，在工作树宿主内解析模型选项 | 候选列表只生成一次，超出预算的符号不可选，无法按需继续查询 |
| codex-rs/core/src/compact.rs · d86fac478863 | src/context.rs 负责消息投影。对工作树独立调用加入诊断、测试和草稿的提示预算 | 工作树轮次未共享长期会话摘要，固定字节预算不能预测各模型 token 开销 |
| codex-rs/worktree/src/lib.rs · c52bb559ff54 | Git 宿主将文件授权与必改范围分离。继续使用一次性工作树和补丁复验 | 缺少持久工作树列表、线程归属和进程重启恢复 |
| codex-rs/core/src/tools/parallel.rs · 3d1a6018196e | src/turn.rs 对连续只读操作分组，写入及审批是屏障 | join_all 等待整组完成，缺少逐工具的取消后收尾策略 |
| codex-rs/core/src/tasks/admission.rs · 6ca2628560b7 | src/agent.rs 已有任务图间 FIFO 准入和团队检查点 | 独立 clavis-repo 进程没有与守护进程共享准入队列 |

## 验证方式

```sh
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --offline --locked -- -D warnings
cargo test --workspace --offline --locked
CLAVIS_RUST_ANALYZER="$(rustup which rust-analyzer)" cargo test --offline --locked --test repository -- --ignored --test-threads=2
```

仓库集成测试使用真实 Git、隔离 Cargo 和脚本化模型回复。自动选择用例在两个候选文件中选择一个，先提交无法编译的测试，再生成可复现缺陷的测试，随后修复实现并验证补丁不包含未选择文件。未重新运行 7B 模型，不能据此估计实际模型选对函数的概率。

本次默认回归 498 项通过、39 项默认忽略。另行启用其中 17 项仓库测试，全部通过。共计 515 项通过，其余 22 项未运行。格式检查与全目标 Clippy 严格检查通过。
