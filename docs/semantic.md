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

同一任务的查询串行复用一个分析进程。获批文件内容变化后，下次查询用新的私有快照重新启动分析器。会话结果的 `editable` 只标记目标文件是否在宿主原始可写清单中。需要修改时仍须先读源文件，准备 `preview_patch_set`，再用相同编辑和预览基准申请 `apply_patch_set`，最后复测。语义工具不会直接把偏移量转换为可写补丁。

## 范围与限制

- Rust 代码在本地读取选定的清单，生成独立的 `rust-project.json`，只向分析器挂载选定的 Rust 源码和生成的项目描述。进程使用单独的网络、PID、IPC 和挂载环境，项目只读。不会加载仓库的分析器配置、执行 Cargo、构建脚本或过程宏。每次调用超时 30 秒，取消后丢弃该进程及未完成的响应。
- 支持常规 Cargo 库、程序和测试入口，基本的本地路径依赖、依赖别名和根工作区依赖。独立非 Cargo 作业使用宿主指定入口。没有 Cargo 清单的只读命令可识别常见的 `lib.rs` 或 `main.rs` 入口。最多 512 个目标。
- 仅分析本地选定源码。未加载标准库源码、注册表依赖、构建输出及完整的 Cargo feature 和目标条件。宏中的引用、自定义编译环境或外部类型可能解析不全。重命名预览也受此范围约束。需要用编译和测试确认完整性。环境不支持隔离时语义查询失败，可继续单独使用语法查询。

在已配置工具链的源码目录中运行专项测试。

```bash
cargo test --locked --test repository semantic:: -- --include-ignored
```
