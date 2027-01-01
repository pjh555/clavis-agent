# Clavis 工具调用与扩展

所有执行入口共用同一份工具目录。模型只能提议调用已注册的工具。运行时检查配置、请求范围、Agent 范围、参数和审批状态，取得资源许可后再次检查权限，登记操作，再调用处理器。审批暂停时不持有资源锁。

## 注册 Rust 工具

下面的例子只用临时目录和本地 Rust 回调，直接在宿主进程内运行。它也是可执行的 Rust 文档测试。

```rust
use clavis_agent::{Harness, tools::{NativeTool, Risk}};
use serde_json::json;

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    let state = tempfile::tempdir()?;
    let count = NativeTool::new(
        "count_chars",
        "Count Unicode scalar values in text",
        Risk::Read,
        json!({
            "type":"object",
            "properties":{"text":{"type":"string","maxLength":4096}},
            "required":["text"]
        }),
        |call| async move {
            let text = call.arguments["text"].as_str().unwrap();
            Ok(json!({"count":text.chars().count()}))
        },
    )?;
    let harness = Harness::open(
        state.path().join("agent"),
        json!({"permissions":{"native":true}}),
        vec![count],
        None,
    )?;
    let reply = harness.run(json!({
        "session_id":"demo",
        "name":"count_chars",
        "arguments":{"text":"你好 Rust"}
    })).await?;
    assert_eq!(reply["output"]["count"], 7);
    Ok(())
}
```

在源码根目录运行 `cargo test --locked --doc -p clavis-agent` 可复现。宿主可通过闭包持有数据库连接池或独立的远程客户端。回调收到的 `Invocation` 包含 `session_id`、`task_id`、`operation_id`、`call_id` 和 `arguments`。操作日志使用 `operation_id`。模型的 `call_id` 在直接调用时可以为空。

- 只把无副作用、可与其他读请求并发的处理器标成 `Risk::Read`。发送数据、改变状态和不确定副作用的处理器使用 `Risk::Write`。写插件强制逐次审批。
- 进程内插件与宿主拥有相同系统权限，适用于受信任代码。取消时会丢弃回调 Future。回调需使用可取消的异步调用，避免自行启动脱离当前回合的后台写入。
- 调用处理器最长 45 秒，Rust 插件结果序列化后最多 512 KiB。插件异常或错误返回通用错误消息。返回 `{"ok":false}` 表示执行失败，返回 `{"verified":false}` 或 `{"verified":null}` 表示没有确认结果。调用方可以在计划步骤中用 `expect` 比对返回 JSON 的指定字段。
- 名称允许 1 至 64 个 ASCII 字母、数字、下划线或连字符。`submit_plan` 、可选内置工具名称和 `mcp_` 前缀为保留名称。重复名称、风险类型错误或不受支持的参数声明会在初始化时被拒绝。

## 参数与权限

参数采用限定的 JSON Schema 子集。顶层必须为 object。支持 object、array、string、integer、number、boolean 和 null。可使用 properties、required、items、enum、description、minimum、maximum、minLength、maxLength、minItems、maxItems。对象默认关闭额外属性。每份参数声明最多 32 KiB，嵌套深度最多 16。未配置静态输入声明的 MCP 白名单项保留开放对象接口，具体字段由外部服务校验。

| 能力 | 配置 | 审批与调度 |
| --- | --- | --- |
| 工作区读取和文档提取 | permissions.files_read | 默认只读。与其他工作区读取共享 4 个槽位 |
| 工作区文件或文档写入 | permissions.files_write | 默认逐次审批，独占工作区 |
| Rust 回调 | permissions.native | 只读回调共享槽位，写回调独占，写入需逐次审批 |
| 记忆与技能 | memory.enabled | SQLite 事务，记忆写入默认逐次审批 |
| 搜索与网页提取 | web.enabled、web.endpoint 和 permissions.allow_web | 联网工具每次调用需审批 |
| MCP 工具和资源 | mcp.enabled、服务开关及各自白名单 | stdio 和 Streamable HTTP 均逐次审批 |
| 文件技能和资源 | skills.enabled 和 permissions.skills | 只读，按名称和相对路径选择 |
| 精确补丁 | files_read 和 files_write | 单文件与多文件分别由 apply_patch、apply_patch_set 执行，逐次审批并回读 |
| 代码查找及预览 | files_read | search_text 和 preview_patch_set 只读，不写入工作区 |
| 受控进程 | permissions.commands 和 execution.enabled | 固定命令配置，始终逐次审批 |
| 工具检索 | permissions.catalog | 只搜索当前有效权限下的注册项 |

命令配置用 `allowed_commands` 限制可选名称，作用域取交集。代码任务的必改文件、必跑检查与审批详情见 [编程验收](coding.md)。

请求可用 `allowed_tools`、`disabled_tools` 或 `discussion_only` 收窄权限。原生插件、MCP 与联网工具的待批授权绑定当前运行实例。重启后这些待批调用需要重新确认，避免对已经替换的处理器直接执行旧授权。取消后不确定的写入会记为 unknown，请先对照外部系统的实际状态。

## 绑定 MCP 参数

下面的模板只允许名为 `find_note` 的工具。把命令路径替换为已安装且受信任的标准输入输出服务。显式声明 `inputSchemas` 后，运行时对查询字段进行预检，工具名称映射为 `mcp__notes__find_note`。

```json
{
  "mcp": {
    "enabled": true,
    "servers": {
      "notes": {
        "enabled": true,
        "command": "/opt/notes/bin/notes-mcp",
        "args": ["--stdio"],
        "tools": ["find_note"],
        "inputSchemas": {
          "find_note": {
            "type": "object",
            "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 200}},
            "required": ["query"],
            "additionalProperties": false
          }
        }
      }
    }
  }
}
```

发现工具时最多读取 16 页，只返回白名单内的工具，不自动修改注册表。循环游标、重复声明、返回 ID 错误、错误响应和无效内容均会失败。每个调用启动独立的进程组，完成初始化和操作后关闭标准输入，超时或取消时清理进程组。单次会话读取总量最多 512 KiB，单条请求最多 512 KiB，最长 15 秒。宿主的工作区权限无法约束第三方程序，请仅配置可信服务。

## 大型目录按需发现

当可见工具超过 32 个且允许使用 `search_tools` 时，模型起初只接收至多 32 份声明。调用 `search_tools` 的参数为 `{"query":"notes","offset":0}`。支持按名称、描述和多个空格分隔的词匹配，单次返回最多 8 个结果。当前任务最近检索到的 12 个名称优先进入下一轮模型工具声明。审批恢复后重新按当前权限过滤。直接调用 `clavisctl tools` 仍可查看完整的本机目录。

检索只改变发给模型的声明，不能注册新服务、扩大工具权限或绕过审批。子代理使用 `mode=read_only` 时父请求和每个子任务都须指定允许的工具名，所有名称都要属于本机只读工具。默认子代理只讨论。需要写入时使用 [edit 模式](teams.md)，父子均须指定工具及允许的文件。调用方式和限制见 [架构与示例](Clavis-Harness-0.14.0.zh-CN.md)。

## 把写入限定到指定文件

在 HTTP 请求、SDK 或 Agent 设置中传入 `allowed_write_paths`，在 App Server 的 `turn/start` 使用 `allowedWritePaths`。它只允许通过 `preview_patch_set` 与 `apply_patch_set` 修改列出的现有文件。单文件写入、普通补丁、命令和其他写工具都从可用目录移除。这个字段限制修改范围。读取其他工作区文件的权限仍由可用的读工具决定。

路径是 1 至 64 个不重复的相对文件名，不允许绝对路径、空路径分量、`.`、`..` 或控制字符。没有通配符。授权按请求、父 Agent 和子 Agent 的交集执行。交集为空时拒绝全部补丁。在最终派发前重新检查实时策略，整组内任意一个目标不符都会被拒绝。每次应用仍需新审批。团队中每个编辑节点最多 8 个文件。

将“编辑”和“运行检查”分开管理。指定文件范围的任务不能启动命令。需要编译时，在另一个经过审批的执行请求中配置专用检查，并在提交前核对项目文件与执行设置。
