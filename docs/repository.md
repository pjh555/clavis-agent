# 在现有 Git 仓库里做受控编程

可为作业设置 `"semantic":true` 启用 [语义查询](semantic.md)。如需查找定义、引用或追踪跨包影响，请参阅 [Rust 符号检索](symbols.md)。独立查询读取 Git 提交，任务内的 `rust_symbols` 可见已批准的会话修改。

`clavis-repo` 在私有临时目录里放置选中的 Git 文件。模型负责计划、定位、修改和根据失败诊断重试。宿主分别审批文件修改和命令。最终输出经过实际回放的 Git 补丁，保留原工作区、暂存区和分支。

## Cargo 工作区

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

此模式会执行构建脚本、宏和测试。要求非 root 的 Linux x86-64 账户、用户及网络命名空间、Bubblewrap、seccomp 和兼容的 GCC 链接环境。源码和依赖以只读方式提供。临时构建空间为 256 MiB，适合中小型离线工程。具体条件见[命令限制](execution.md)。无法安装限制时拒绝执行。请仅使用可信的编译器、依赖和经审查的输入。

## 独立模块的元数据检查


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
- 先阅读[命令限制](execution.md)。优先选 `landlock_rustc`，宿主不支持时会失败。只有在信任所有选中输入、工具链并能审查每次变更时，才可显式选择 `seccomp_rustc`。后者限制系统调用和写入，但编译器仍可能通过宏读取主机可读文件。禁止对不受信任的仓库和未审查的补丁使用它。

## 只执行重命名

需要跨文件修改同一个 Rust 标识符时，可以使用 [`clavis-repo --rename`](semantic.md)。该入口无需模型，要求修改前后检查都通过，并反向核对引用位置。普通故障修复仍使用以下自主入口。

## 启动与审批

```bash
./bin/clavis-repo --inspect job.json
./bin/clavis-repo --provider agent.json job.json
```

`--inspect` 只检查选择范围并返回提交号，不请求模型，也不会探测编译器或沙箱是否可用。第二条命令仅采用配置中的 `models`。模型服务可能收到目标、文件名、源代码、诊断和修改内容。这个入口不加载技能、外部 MCP 或仓库内的指令配置。请检查输出中的实际提交号。

每行标准输出是一个 JSON 事件。在 `approval.request` 中逐项核对 `action`，包括原文、新内容、命令和快照。只有输入一行 `{"approve":"本次事件中的完整ticket"}` 才会放行。输入 `{}` 拒绝并停止本次会话。票据仅用于本次操作，不能让模型自动回复审批。

也可运行 `./bin/clavis-repo --stdio job.json`。宿主收到 `model.request` 时，把 `messages` 和 `tools` 交给规划模型，并将单条 `role=assistant` 消息原样写回。审批仍需由可信宿主独立处理。每条输入最多 1 MiB。

## 验收与应用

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
