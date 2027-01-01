# 工作区、文档和本地扩展

守护进程统一决定工具是否可见、是否需要批准。这里的适配器负责工作区边界、文档格式、子进程生命周期和协议校验。调用者必须经过宿主的权限检查。所有会话共用一个工作区，只有受信任的单用户环境适合这种部署。

## 启用文件操作

可把以下字段合并到守护进程配置。默认工作区位于状态目录的 `files/` 子目录。指定 `workspace` 时，请使用专用目录，将配置、令牌、可执行程序和启动脚本放在外面。

```json
{
  "permissions": {"files_read": true, "files_write": true}
}
```

| 工具 | 权限 | 输入和结果 |
| --- | --- | --- |
| `list_files` | files_read | 可传相对目录 `path`、文件名片段 `query` 和 `recursive`。返回文件列表和截断标志 |
| `search_files` | files_read | 按 `query` 递归搜索文件名，忽略大小写 |
| `read_file`、`read_attachment` | files_read | 传 `path` 和可选字符数 `limit`。返回 `path`、`text`、原始 `bytes` 和 `truncated`。附件需已在工作区内 |
| `write_file` | files_write | 在已有目录内按 `path` 写入 UTF-8 字符串 `content` |
| `create_document` | files_write | 必填 `format`、`content`，可传 `filename`、`title`。自动匹配扩展名，返回相对路径、格式和字节数 |
| `office_get_status` | files_read | 检查可用格式和文档转换器 |
| `ocr_image` | files_read | 传工作区 PNG 或 JPEG 相对路径 `path`。可指定已安装的 Tesseract `language`，如 `eng`、`chi_sim+eng` |

文件操作要求 Linux 5.6+ 的 `openat2`。工作区目录描述符固定，拒绝绝对路径、上级目录、符号链接和跨挂载点访问。仅读写单链接普通文件。写入在已打开的目录中创建权限为 0600 的临时文件，完成同步后原子发布。默认不覆盖，同名更新必须明确设置 `overwrite: true`。实际提交的写入在客户端取消后仍可能完成，重试前应重新查看目标。

待审批的本地工具调用和首次确认后保存的授权都绑定到已打开目录的设备号与 inode。同一工作区可在重启后继续审批。切换工作区、用新目录替换同名路径，或恢复缺少目录标识的旧授权时，需要重新确认。

每个文件最多 8 MiB，文本返回最多 200,000 个字符。目录搜索最多检查 5,000 项、深入 12 层并返回 200 项。Office 包只在内存中解析，最多 4,096 项，选定 XML 解压总量最多 16 MiB，禁用 DTD。单个转换进程限时 15 秒。

## 受控命令

`run_command` 只接受宿主配置的任务名。小型 Rust 工作区可用 `isolated_cargo` 执行离线测试。单文件检查可以使用 `seccomp_stdin`，把一个文件的快照交给固定的静态 Rust 检查器。各模式的读取权限、运行前提和验证方法见[文件补丁与受控命令](../../docs/execution.md)。

## 格式与环境

| 格式 | 读取 | 创建 |
| --- | --- | --- |
| UTF-8、Markdown | Rust | `write_file` |
| HTML | 返回源码 | Rust 生成独立页面，转义原文中的标签 |
| DOCX、PPTX | Rust 解析正文与幻灯片文本 | `/usr/bin/pandoc` |
| XLSX | Rust 读取共享字符串、内联文本和缓存值 | 未提供 |
| ODT、ODP、ODS | Rust 提取正文段落 | 未提供 |
| PDF | `/usr/bin/pdftotext`，需文本层 | `/usr/bin/inkscape` 1.2+，中文建议安装 Noto Sans CJK SC |
| PNG、JPEG | `/usr/bin/tesseract` 及对应语言包，最长边 8192 像素，总计最多 1600 万像素 | 未提供 |

文档输入支持段落、标题、列表和引用。HTML、DOCX 和 PPTX 还支持简单的加粗、斜体。一级标题在 PPTX 中分隔幻灯片。文档内容最多 256 KiB 或 5,000 行，PDF 最多 100 页。这里不控制前台 Office 光标、选区或图片，不自动启动应用，不解析旧版二进制 Office 文件。读取结果适合文本处理，复杂表格、排版和公式不保证还原。

```json
{"name":"create_document","arguments":{"filename":"周报.docx","format":"docx","content":"# 进度\n- 完成接口联调\n- 等待设备验收"}}
```

## MCP 工具与资源

本地适配器支持 stdio 和 Streamable HTTP 的 POST 请求。配置中的服务、工具及资源 URI 白名单决定可用范围。宿主运行时对主动发现、读资源和调用工具逐次审批。第三方服务具备自身环境的权限，请仅接入可信服务。

本地服务的最小配置如下。将示例可执行文件换成真实程序。对可以持续接收请求的 stdio 服务，启用 `persistent` 后可在同一 Clavis 会话内复用进程。旧的一次性服务可以省略该选项。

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
        "tools": ["find_note"]
      }
    }
  }
}
```

连接协议、远端认证、输入结构、资源读写边界及超时行为见 [MCP 工具与资源](../../docs/mcp.md)。`Local::validate_mcp_call` 可以在整批计划执行前检查目标与请求大小，无需启动子进程或访问网络。静态输入声明由宿主的工具路由校验。
