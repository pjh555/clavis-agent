# Clavis 模型适配器

支持 OpenAI 兼容的 Chat Completions、Responses 和 Messages 三种基础文本与函数调用协议。适配器只负责 HTTP 收发、流式组装、路由和健康状态。工具权限、审批和执行由宿主管理。

## 配置

将下列对象合并到守护进程配置。第一个端点是可替换的本机示例，第二个端点默认禁用。启用备用端点意味着同一请求中的对话和工具数据在首选服务不可用时可能发往该端点。

```json
{
  "models": {
    "providers": [
      {
        "model": "my-local-model",
        "base_url": "http://127.0.0.1:8000/v1",
        "api_style": "chat",
        "timeout": 30
      },
      {
        "enabled": false,
        "provider": "DeepSeek",
        "base_url": "https://api.deepseek.com/v1",
        "model": "replace-with-your-model",
        "api_key_env": "CLAVIS_DEEPSEEK_KEY",
        "api_style": "chat",
        "deepseek": {"thinking": "disabled"}
      }
    ]
  }
}
```

- 也读取旧版顶层 `model`、`base_url`、`api_key`、`provider`、`api_style`、`temperature`、`max_tokens`、`timeout` 和 `fallback.enabled`。若提供 `models.providers` 则只读取该数组。未配置模型时保持离线。
- 每个端点独立设置密钥。指定 `api_key_env` 时要求对应环境变量非空。建议仅在可信本机端点使用 HTTP，远程服务使用 HTTPS。URL 不接受用户信息、查询串或片段，也不会跟随重定向。
- `api_style` 取 `chat`、`responses` 或 `messages`。填写服务根地址，程序自动追加协议路径。默认 `stream=true`，只支持普通 JSON 的端点可设为 `false`。每次请求默认超时 120 秒，可配置 1 至 3600 秒。返回体上限 8 MiB。
- 接收到流式内容或工具调用后如果出现断流，本轮直接失败，不向下一个端点重放。连续三次失败后该端点冷却 30 秒。取消请求不会累计失败。断开本地请求无法保证上游服务已停止计算。
- DeepSeek 可指定 `thinking` 和 `reasoning_effort`。当前仅保留可见文本与客户端函数调用。未实现供应商托管的搜索、网页读取、引文、服务端多轮状态和推理签名回传。要求回传推理字段的模型应关闭推理模式或改用兼容模型。

## 验证

`cargo test -p clavis-model` 使用本地回环 HTTP 服务覆盖 UTF-8 分片、SSE 与 JSON、并行工具参数、协议转换、取消和故障转移。测试无需真实密钥。

## 独立的搜索与网页读取

`web_search` 与 `read_url` 默认关闭。它们依赖由部署者提供的搜索与正文提取服务，与模型侧的供应商扩展分开。使用时先配置可信服务，再启用 `web.enabled` 和 `permissions.allow_web`。请勿提交私密网址或带访问凭据的链接。下面的域名仅作配置示例。

```json
{
  "permissions": {"allow_web": true},
  "web": {
    "enabled": true,
    "endpoint": "https://search.example.org/gateway",
    "api_key_env": "CLAVIS_WEB_KEY"
  }
}
```

`api_key_env` 可省略。提供时读取对应环境变量作为 Bearer 密钥，拒绝明文 `web.api_key`。两个工具默认要求审批。守护进程只向配置的服务地址发出 POST 请求，不直接访问待提取的页面，不跟随重定向，不读取代理设置。服务地址要求使用 HTTPS，本机测试可以使用回环 IP 的 HTTP 地址。连接超时 4 秒，请求超时 15 秒，单次响应不超过 512 KiB。

| 工具 | 追加到服务地址的路径 | 请求 JSON | 响应 JSON |
| --- | --- | --- | --- |
| `web_search` | `/tools/search` | `{"query":"Rust","limit":6}` | `{"results":[{"title":"Rust","url":"https://example.org/","snippet":"摘要"}]}` |
| `read_url` | `/tools/fetch` | `{"url":"https://example.org/"}` | `{"title":"标题","text":"正文"}` |

搜索词最长 512 个字符，结果条数默认为 6，范围 1 至 10。网页地址要求使用 HTTP(S) 域名和默认端口，不接受 IP 地址或内嵌凭据。服务端还应在解析和跳转时限制对私有地址的访问。守护进程返回最多 16000 个正文字符，使用 `truncated` 标记截断。
