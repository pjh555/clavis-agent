# MCP 工具、资源和提示模板

Clavis 0.16 在 Rust 客户端中支持本地 stdio 和基于 POST 的 Streamable HTTP。只有配置文件列出的服务、工具、资源和提示模板才可使用。查询目录、获取模板、读资源和调用工具全部经过运行时权限与逐次审批。请仅配置受信任的服务。

## 资源 URI 模板

服务配置的 `resource_templates` 数组与固定的 `resources` 分开管理。运行 `mcp_list_resource_templates` 获取允许使用的模板，把末尾 `{key}` 替换为一个合法的路径段后调用 `mcp_read_resource`。只批准明确可信的前缀，该授权覆盖前缀下所有合法键。详见[示例与约束](Clavis-Harness-0.16.0.zh-CN.md)。

## 配置

将下列对象合并到守护进程配置中。请将示例可执行程序、URL、工具名和 URI 换成实际值。环境变量保存令牌，配置文件只写变量名。

```json
{
  "mcp": {
    "enabled": true,
    "servers": {
      "notes": {
        "enabled": true,
        "command": "/opt/notes/bin/notes-mcp",
        "args": ["--stdio"],
        "persistent": true,
        "tools": ["find_note"],
        "inputSchemas": {
          "find_note": {
            "type": "object",
            "properties": {"query":{"type":"string","minLength":1}},
            "required":["query"],
            "additionalProperties":false
          }
        }
      },
      "docs": {
        "enabled": true,
        "url": "https://docs.example.org/mcp",
        "bearer_token_env": "CLAVIS_DOCS_MCP_TOKEN",
        "tools": ["search"],
        "resources": ["memo://guide"],
        "prompts": {
          "review": {"required": ["code"], "optional": ["locale"]},
          "help": {}
        }
      }
    }
  }
}
```

- 本地服务使用绝对路径和单独参数。环境清空后设置受限的 PATH 和 LANG，可通过 `env` 显式补充。第三方进程具备宿主用户的权限，请勿让不受信任的进程接触私人工作区。
- HTTP 使用 HTTPS，允许回环地址使用明文 HTTP。禁用环境代理、重定向及透明重试。启用 `bearer_token_env` 后，凭据仅在创建连接时读取。HTTP 服务配置不能含有本地启动命令、子进程参数或子进程环境。
- 工具名按服务区分，允许英文字母、数字、单个下划线和连字符。服务名末尾不可带下划线，组合后的工具名最长为 64 字节。每个服务最多 64 个工具、64 个资源、64 个提示模板。资源按 URI 字符串完全匹配。只需要读资源时可省略 `tools`。
- `inputSchemas` 可为工具指定本地的封闭对象参数声明。宿主按静态声明校验，发现时服务端返回的参数定义不能放宽已有声明。未提供静态声明时，参数字段由对端校验。调用低层 `clavis-local` 接口的宿主仍需自行落实审批与参数校验。

## OAuth 机器身份

HTTP 服务可以用 `oauth` 替换 `bearer_token_env`，二者互斥。以下示例是单个服务条目。请先配置受信任的令牌服务，将客户端标识和密钥分别放入所指的环境变量中。不要把凭据放进配置、URL、提示或工具参数。

```json
{
  "enabled": true,
  "url": "https://docs.example.org/mcp",
  "tools": ["search"],
  "oauth": {
    "grant_type": "client_credentials",
    "token_endpoint": "https://auth.example.org/oauth/token",
    "client_id_env": "CLAVIS_MCP_CLIENT_ID",
    "client_secret_env": "CLAVIS_MCP_CLIENT_SECRET",
    "scope": "notes.read docs.read"
  }
}
```

- 使用已登记的机器客户端与明确配置的令牌端点。请求采用 HTTP Basic 和表单编码，`scope` 可省略。授权资源固定为该 MCP 服务 URL，不接受覆盖。令牌端点与资源端点必须不同，两者均禁止查询字符串、URL 内凭据及重定向。仅回环测试允许使用明文 HTTP。
- 客户端只接受 Bearer 访问令牌，令牌只在连接的内存中短期保存。`expires_in` 过期后，在下一次发送请求之前重新取票。未提供有效期时不缓存。令牌响应最多 64 KiB，取票共享 MCP 调用的总时限。
- 服务返回 401 时立即结束本次调用并放弃该连接，绝不自动重放可能有副作用的工具请求。下次主动调用重新取票并握手。令牌端点的响应正文不会进入错误消息。
- 支持 [MCP 客户端凭据扩展](https://modelcontextprotocol.io/extensions/auth/oauth-client-credentials) 中的共享密钥方式，按 [RFC 6749](https://www.rfc-editor.org/rfc/rfc6749) 的客户端认证规则编码凭据。当前不提供浏览器登录、授权码、动态客户端注册、私钥 JWT 或授权服务器自动发现。

## 使用

```bash
export CLAVIS_SESSION_ID=manual-session
./bin/clavisctl call mcp_list_tools '{"server":"notes"}'
./bin/clavisctl call mcp__notes__find_note '{"query":"会议"}'
./bin/clavisctl call mcp_list_resources '{"server":"docs"}'
./bin/clavisctl call mcp_read_resource '{"server":"docs","uri":"memo://guide"}'
```

逐条运行，每步遇到 `waiting_approval` 时通过 `./bin/clavisctl approve TASK_ID APPROVAL_ID` 完成确认，再运行下一条。GET /v1/mcp 查询已配置的服务，GET /v1/mcp/tools 返回本地登记的能力，这两个接口不发起远程发现。主动发现仅返回白名单中的项目，最多跟随 16 页，结果中的 `truncated` 表示还有未读项目。

## 提示模板

宿主用上面的 `prompts` 对象列出允许读取的模板。仅提供模板的服务可以省略 `tools` 和 `resources`。在同一会话依次运行下列命令，每次都需单独批准。示例中的代码会发给已配置的服务，发送前请检查内容。

```bash
./bin/clavisctl call mcp_list_prompts '{"server":"docs"}'
./bin/clavisctl call mcp_get_prompt '{"server":"docs","name":"review","arguments":{"code":"fn add(a: i32, b: i32) -> i32 { a + b }","locale":"zh"}}'
./bin/clavisctl call mcp_get_prompt '{"server":"docs","name":"help"}'
```

- `mcp_list_prompts` 和 `mcp_get_prompt` 分别调用 [MCP Prompts](https://modelcontextprotocol.io/specification/2025-11-25/server/prompts) 的 `prompts/list` 和 `prompts/get`，服务握手必须声明 `prompts`。两项工具可用各自的工具名限定权限，配置中没有模板时均不注册。
- `required` 和 `optional` 分别列出必填和可选参数名。空对象仅允许无参调用。模板与参数名逐字匹配，长度为 1 至 128 个 UTF-8 字节，不含空白或控制字符。一个模板最多 32 个参数，所有服务合计最多 128 个不同的参数名。每个值须为不含空字符的字符串，最多 4,096 个字符。
- 工具参数声明汇总宿主允许的字段，派发前再根据具体服务和模板检查。即使没查询过目录，也会拒绝缺失的必填项、多余字段、错误类型和越权目标。目录会过滤未授权模板以及未授权的可选参数。服务若要求额外必填参数、把宿主的可选项设为必填，或缺少宿主要求的参数，本次查询失败，宿主需核对双方定义。
- 两项结果均带 `untrusted: true`。模板内容仅作为工具输出，不会加入对话角色、执行调用或充当写入凭证。仅读取 1 至 32 条 `user` 或 `assistant` 的纯文本消息，正文合计最多 32 KiB，每段说明最多 2 KiB。遇到其他角色、图片、音频、嵌入资源或超限正文时整次拒绝。不会转发额外元数据或工具调用字段。模型实际可见的工具结果还受上下文预算限制。
- `GET /v1/mcp` 的 `prompt_count` 反映配置数量。持久连接的 `discovery.prompts` 只反映该连接经授权查询到的目录及其变更情况。

## 持久连接管理

宿主可使用以下操作检查和关闭连接。它们不会发起握手、执行工具或重新发现目录。服务令牌持有者可以管理本实例的全部本地会话，因此不要向模型或其他用户分发令牌。

| 操作 | CLI | HTTP | Rust SDK |
| --- | --- | --- | --- |
| 检查连接 | `clavisctl mcp-sessions` | `GET /v1/mcp/sessions` | `Harness::mcp_sessions()` |
| 关闭指定连接 | `clavisctl mcp-disconnect SERVER SESSION_ID CONNECTION_ID` | `POST /v1/mcp/disconnect` | `Harness::mcp_disconnect(request)` |

`sessions` 数组只列出启用了复用且有本地会话 ID 的连接。它包括正在握手或调用的 `busy` 连接以及等待后续调用的 `idle` 连接。空闲时 `expires_in_ms` 表示距离本地过期还有多久。端点、令牌、远端会话头、工具描述、参数和响应正文不会写入连接列表。

关闭操作要求原样提交列表中的三个标识。以下为请求示例。

```json
{
  "server": "notes",
  "session_id": "manual-session",
  "connection_id": "98433965-7b4a-4648-8f45-8d38b88ca166"
}
```

`connection_id` 在客户端为每条连接生成。切换会话、重连或重启都会更换它。先前的关闭命令不会影响后续连接。匹配时返回 `disconnected:true`，重复请求或过时标识返回 `disconnected:false`。关闭后客户端移除连接并停止本地等待，stdio 进程组会被清理。HTTP 释放本地客户端，不向远端发送 DELETE。已派发动作在对端可能仍会执行，结果应按未知处理。关闭连接不会取消尚未轮到的独立调用，下一次已获准的调用可以重新握手。

## 目录变更

`discovery.protocol` 显示最近一次已完成调用所用的协商版本。初次握手和首次调用期间该字段为空。工具、资源和提示模板目录分别有一组统计字段。

| 字段 | 含义 |
| --- | --- |
| `count` | 最近完成的列表查询中，经本地许可过滤后可见的条目数。未查询或已经失效时为 null |
| `truncated` | 达到分页上限，列表仍有后续页 |
| `changes` | 当前连接已处理的该类目录变更通知次数 |
| `stale` | 目录已经变更，需要按原权限重新查询 |

stdio 连接在空闲期间也会处理 ping 和目录变更。HTTP 仅处理当前 POST 的 SSE 响应中、匹配结果之前收到的通知。收到 `notifications/tools/list_changed`、`notifications/resources/list_changed` 或 `notifications/prompts/list_changed` 时，只让相关统计失效。若在分页查询过程中收到同类变更，该次查询返回的对象也会携带 `stale:true`。再次通过审批完成相应目录查询，且期间未再变化，才能恢复该统计。

为限制对端资源开销，一段空闲期内最多处理 64 条消息，共 512 KiB，耗尽后关闭连接。通知不能扩展工具白名单，不能自动调用发现操作，也不会修改已登记的参数校验规则。

## 生命周期和边界

- 为兼容只响应一次的程序，stdio 默认每次调用新建进程。支持持续读写的服务可显式打开 `persistent`。HTTP 默认复用，按协商结果发送 MCP-Session-Id 和 MCP-Protocol-Version。每个服务只缓存当前 Clavis 会话的一条连接。会话标识为空时不复用。切换会话、超过 120 秒未使用、取消正在通信的调用、超时、协议错误或远端身份失效时放弃旧连接。
- 每次调用共享 15 秒时限。单个出站消息和一次调用的累计响应各限制 512 KiB。收到错误或响应不完整时不重放请求。下一次主动调用会重新握手。终止 stdio 进程不能回滚已经发生的写入，HTTP 中断也不保证远端操作停止。
- HTTP 实现支持单条 JSON、分段 SSE。处理响应期间会答复 ping，并跟踪工具、资源和提示模板目录变更。SSE 收到匹配的 JSON-RPC 响应后即可继续执行。当前不支持独立 GET 事件通道、事件续传、资源订阅、服务端采样或编辑器交互请求。服务端新增工具需要更新本地白名单并重启，发现操作不会自行注册工具。
- 参考 [Streamable HTTP 传输规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) 和 [资源规范](https://modelcontextprotocol.io/specification/2025-11-25/server/resources)。可执行 `cargo test --locked -p clavis-local --test mcp` 运行本地子进程、HTTP 回环和取消测试，无需实际服务或账号。
