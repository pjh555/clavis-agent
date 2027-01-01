# 用 rust-analyzer 查询方法和类型

当多个类型都定义了 `amount()` 时，先用 `rust_symbols` 找到调用位置，再把调用处的方法名位置交给 `rust_semantic`。语义结果来自独立的 rust-analyzer 进程。只有源码位置和项目范围有效时才查询，不会把普通字符串匹配标为类型结论。

## 运行条件

当前支持 Linux x86-64，需要宿主提供匹配的 Rust 工具链、rust-analyzer、Bubblewrap、util-linux 的 `prlimit`、`setpriv`、`unshare` 及可用的用户和网络命名空间。分析器与工具链不在发布包中。已验证 rustc 和 rust-analyzer 1.101.0。使用 rustup 的机器可执行以下命令。

```bash
rustup component add rust-analyzer
export CLAVIS_RUST_ANALYZER="$(rustup which rust-analyzer)"
```

也可以直接设置实际可执行文件的绝对路径。选用与 `rustc --print sysroot` 匹配的工具链组件。请使用可信的已安装程序，避免指定 rustup 代理或依赖宿主脚本的包装器。

## 只读查询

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

## 规划器接入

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

同一任务的查询串行复用一个分析进程。获批文件内容变化后，下次查询用新的私有快照重新启动分析器。会话结果的 `editable` 只标记目标文件是否在宿主原始可写清单中。需要修改时仍须先读源文件，准备 `preview_patch_set`，再用相同编辑和预览基准申请 `apply_patch_set`，最后复测。在会话内，普通标识符可使用下述 `rename_edits` 生成候选替换。

## 受审批的跨文件重命名

`--rename` 直接使用 rust-analyzer 和固定工具计划，无需模型。仓库清单沿用[仓库任务格式](repository.md)，必须配置 `semantic: true`。例如要把 `packing/src/lib.rs` 中第一行的 `pub fn boxes` 改成 `units`，并更新调用它的 `orders/src/lib.rs`，可以将以下清单写在仓库外。把路径改成实际的 Git 工作区根目录。此例要求已有锁文件和可离线运行的两个 Cargo 包。

```json
{
  "root": "/home/me/shipping",
  "goal": "将内部 boxes 函数改名为 units，保留订单接口",
  "sandbox": "isolated_cargo",
  "discover_rust": true,
  "semantic": true,
  "editable": ["packing/src/lib.rs", "orders/src/lib.rs"]
}
```

```bash
cli=./target/release/clavis-repo
"$cli" --inspect /tmp/rename-job.json
"$cli" --rename /tmp/rename-job.json '{"path":"packing/src/lib.rs","line":1,"column":8,"new_name":"units"}'
```

1. 检查基准提交和工作区，再计算完整的分析器返回集。此入口的 `editable` 必须恰好覆盖命中的所有文件。先用 `--semantic` 的 `rename_preview` 调查范围。只接受同一个旧名称到同一个新名称的普通标识符替换。遇到额外文件操作、混合名称、重复位置、非唯一文本或超出范围时中止。
2. 程序按原坐标分组，合并同一行和重叠的上下文。重复行向前后逐步取最多 32 行上下文。每个窗口最多 12,000 字节，整组最多 8 个文件、16 条替换、24,000 字节的编辑 JSON。查询默认最多 50 处引用，可用 `limit` 调低。超限时不输出部分改动。
3. 逐次核对三个 `approval.request`，依次为原始检查、批量补丁和改后检查。每次输入一行 `{"approve":"当前事件的 ticket"}`。拒绝、票据不匹配或原始检查不通过都会终止流程。只有临时副本会被改动。Cargo 模式执行锁定工作区测试，独立模块模式执行 rustc 元数据检查。
4. 改后检查通过后，重新启动分析器，以新标识符反向预览旧名称。将全部命中位置同预期的行列逐一核对，包括同一行中因更名产生的列偏移。若引用因同名遮蔽而指向别处，位置集合可能变化，此时停止导出。最后在独立副本上执行 Git 补丁检查和应用，逐字节复核。
5. 只采用退出码为零、`report.status=succeeded` 且 `report.rename.inverse_verified=true` 的结果。`report.rename` 还包括 `old_name`、`new_name` 与 `sites`。核对返回提交和补丁后按[验收与应用](repository.md)操作。

### 交给规划模型生成候选

在启用了 `semantic` 的 `--stdio` 或 `--provider` 任务中，模型可以调用以下只读步骤。

```json
{"id":"suggest","tool":"rust_semantic","arguments":{"action":"rename_edits","path":"packing/src/lib.rs","line":1,"column":8,"new_name":"units","limit":40}}
```

`rename_edits` 要求所有命中均可编辑，返回 `edits` 和 `sites`。为给工具结果留出空间，转义后的编辑数据超过 12,000 字节就拒绝，建议单独安排一个步骤。仍需将原样的 `edits` 交给 `preview_patch_set`，再带上预览返回的 `base` 提交 `apply_patch_set`。审批时以实际提交的内容为准。自主任务可能进行其他修复，只有固定的 `--rename` 流程强制执行反向位置核对。

## 范围与限制

- Rust 代码在本地读取选定的清单，生成独立的 `rust-project.json`，只向分析器挂载选定的 Rust 源码和生成的项目描述。进程使用单独的网络、PID、IPC 和挂载环境，项目只读。不会加载仓库的分析器配置、执行 Cargo、构建脚本或过程宏。每次调用超时 30 秒，取消后丢弃该进程及未完成的响应。
- 支持常规 Cargo 库、程序和测试入口，基本的本地路径依赖、依赖别名和根工作区依赖。独立非 Cargo 作业使用宿主指定入口。没有 Cargo 清单的只读命令可识别常见的 `lib.rs` 或 `main.rs` 入口。最多 512 个目标。
- 仅分析本地选定源码。未加载标准库源码、注册表依赖、构建输出及完整的 Cargo feature 和目标条件。宏中的引用、自定义编译环境或外部类型可能解析不全。重命名预览也受此范围约束。例如标准库宏 `assert!` 内部的使用点可能没有出现在结果中。编译或测试可发现一部分遗漏，反向位置核对也只覆盖分析器已知的引用。仍需检查外部调用方和运行时行为。环境不支持隔离时语义查询失败，可继续单独使用语法查询。

在已配置工具链的源码目录中运行专项测试。

```bash
cargo test --locked --test repository semantic:: -- --include-ignored
```
