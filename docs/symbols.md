# 查询 Rust 符号与调用关系

在 Git 仓库根目录指定一个提交快照，就能从函数定义追到受影响的调用方。命令读取启动时的 `HEAD`，不调用语言模型、Cargo 或构建脚本，也不会创建索引文件。工作树中未提交的编辑、暂存区和未跟踪的源文件不会进入结果。

```bash
# 使用预编译包。将路径替换为本机 Git 工作树根目录
repo=/path/to/checkout
./bin/clavis-repo --index "$repo"
./bin/clavis-repo --query "$repo" '{"action":"definitions","query":"service_fee"}'
./bin/clavis-repo --query "$repo" '{"action":"impact","query":"fees::service_fee","depth":3}'
```

例如，收据函数 `checkout::receipt` 调用了 `fees::service_fee`，测试 `penny` 调用了 `receipt`。影响查询会把收据函数列为第 1 层，把该测试列为第 2 层。每项包含调用所在的文件、行列和被调符号。循环调用按最短距离去重。

| action | 查询结果 |
| --- | --- |
| `search` | 以区分大小写的子串匹配限定名称 |
| `definitions` | 精确名称或以模块分段的后缀，返回符号类别、文件和起止行 |
| `references` | 路径、导入、宏和调用位置，包括匹配的未解析候选 |
| `callers` | 直接调用位置，保留调用写法和解析程度 |
| `callees` | 指定定义内出现的直接调用，包含未解析目标 |
| `impact` | 要求唯一的起始定义，沿可解析的调用关系反向遍历，默认 3 层，最多 5 层 |

`query` 为 1 至 256 字节的非空文字。可选的 `path` 精确过滤结果所在文件，不会读取新路径或收窄影响遍历的起点。`limit` 默认为 16，范围 1 至 50。条目合计另受 24,000 字节限制。若 `truncated=true`，请指定更完整的名称或缩小返回文件范围。行、列均从 1 开始。

## 编程会话

在 `--stdio` 或 `--provider` 模式中，规划器可将 `rust_symbols` 作为只读步骤。其参数与 `--query` 的 JSON 一致。以下为 `submit_plan` 的参数。

```json
{
  "steps": [
    {
      "id": "trace",
      "tool": "rust_symbols",
      "arguments": {"action": "impact", "query": "fees::service_fee", "depth": 3}
    }
  ]
}
```

会话只索引任务选中的源码和清单。第一次调用时建立内存索引。后续查询检查私有副本中宿主允许修改的文件，重新解析内容变化的 Rust 文件。清单变化时重建模块信息。`parsed` 和 `reused` 显示本次解析与复用的文件数。会话结束后索引释放。`snapshot=session` 时 `commit` 始终标识起始提交，结果包含已批准的修改。预览本身不会修改索引。独立命令每次从头解析，返回 `snapshot=git`。

若需分辨接收者类型，可以启用 [rust-analyzer 语义查询](semantic.md)。

## 判断证据是否充分

- `syn` 解析函数、方法、结构体、枚举、模块、常量、类型及部分宏。模块名采用邻近 Cargo 清单和常规目录约定。解析显式模块限定、分组导入、别名、部分再导出和 `self` 调用。常见断言和格式化宏会尝试按表达式列表读取参数。
- `resolution=syntax` 表示出现唯一匹配的语法路径。接收者类型未知的 `value.method()` 等只作为 `candidate` 返回，`target` 为空，不用于递推。名称相同的多个定义需要用更完整的路径区分。影响结果按每个调用者给出一条最短路径中的直接边。
- 语法索引没有类型推导、完整的作用域遮蔽分析、条件编译筛选、通配符导入、动态分派、过程宏展开和自定义模块路径解析。多个编译目标共享源码、重命名依赖或同名 trait 实现都可能导致漏报或误报。先读相关源文件，再用实际编译或测试验收。
- 单个语法错误不会阻断其他文件的查询。查看 `parse_errors` 和前 8 项 `errors`。独立命令只接受常规 UTF-8 Git 文本，跳过隐藏目录、隐藏文件、符号链接和 target 目录。最多 4,096 个源码和清单文件，单文件至多 2 MiB，总计至多 48 MiB。编程会话另受原任务范围和大小限制。
