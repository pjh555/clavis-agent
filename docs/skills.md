# 文件技能与参考资料

Clavis 在进程启动时索引 `SKILL.md`，运行中可以显式刷新。同一个目录里的 `agents/openai.yaml` 可提供简短描述、是否参与隐式选择，以及 MCP 服务名。保留 0.3 的数据库模板作为按名称加载时的后备来源。

## 搜索后按需加载

可调用 `search_skills`，以 `query` 搜索技能名称、描述和短描述。搜索结果只包含可隐式调用的文件技能。结果按名称排序，每次最多 10 项。下一页须传入前一页的 `next_after` 作为 `after`，并将 `generation` 作为 `expected_generation`。加载正文时也应传入版本，刷新后重新搜索。

## 离线验证

从预编译包根目录执行以下命令。使用临时状态目录验证示例，无需连接任何模型。源码版先编译，再把下方 `./bin` 改为 `./target/release`。

```bash
export CLAVIS_AGENT_STATE="$(mktemp -d)"
export CLAVIS_AGENT_CONFIG="$PWD/agent.example.json"
./bin/clavis-agentd --check
mkdir -p "$CLAVIS_AGENT_STATE/files/.agents/skills"
cp -R examples/skills/weekly-brief "$CLAVIS_AGENT_STATE/files/.agents/skills/"
./bin/clavis-agentd &
agent_pid=$!
```

等待开始监听后，在同一终端执行以下命令。

```bash
./bin/clavisctl skills
./bin/clavisctl call load_skill '{"name":"weekly-brief"}'
./bin/clavisctl call list_skill_resources '{"name":"weekly-brief","directory":"references"}'
./bin/clavisctl call read_skill_resource '{"name":"weekly-brief","path":"references/format.md"}'
kill "$agent_pid"
```

第一条列出文件技能元数据。第二条返回正文。第三条列出参考资料，第四条只读取指定的文本。若要用真实模型，请先启用模型配置并重新启动服务。调用时可用单引号保留技能名中的美元符号。

```bash
./bin/clavisctl chat '$weekly-brief 本周已完成 3 项迁移，周五等待回归验收。'
```

## 配置与优先级

```json
{
  "skills": {
    "enabled": true,
    "project": true,
    "user": true,
    "roots": [],
    "disabled_names": []
  }
}
```

索引按以下顺序取同名技能中最先匹配的一项。文件技能名称来自 YAML 的 `name` 字段。相同目录下以文件夹名排序。新增、更新、删除技能后执行 `clavisctl skills-refresh`。修改配置或搜索路径需要重启。

1. 当前工作区的 `.agents/skills/`。未指定工作区时位于状态目录下的 `files/` 中。
2. `skills.roots` 配置的绝对路径，最多 8 个。允许指定单个技能包目录或包含技能的目录。显式指定的目录不存在或不安全时停止启动。
3. 用户的 `$HOME/.agents/skills/`。其他目录可以通过 `roots` 添加。
4. 开启记忆功能时保留数据库模板。使用 `POST /v1/skills/create` 管理模板内容，使用 `POST /v1/skills/set` 控制模板启停。这两个接口不会改写技能文件。

`skills.disabled_names` 对所有来源生效。`skills.project` 与 `skills.user` 分别控制两个默认路径。设置 `skills.enabled=false` 或 `permissions.skills=false` 可以关闭技能工具。`GET /v1/skills` 返回已启用的技能。技能名称与描述可能进入当前模型请求，请仅使用经过审核的目录。处理不受信任的工作区时，可关闭项目级技能。

## 运行中刷新

在原有清单上添加、替换或删除文件技能后，执行以下命令。

```bash
./bin/clavisctl skills-refresh
./bin/clavisctl skills
```

宿主可调用 `Harness::refresh_skills().await`，或向 `POST /v1/skills/refresh` 发送带认证的空 JSON 对象 `{}`。该接口不允许传入新目录或修改配置，模型也不能调用这个管理接口。刷新成功会返回以下信息。

| 字段 | 含义 |
| --- | --- |
| `generation` | 当前文件索引的不透明版本。每次刷新成功或进程重启都会更换 |
| `file_count` | 启用的文件技能数，不含数据库模板 |
| `added`、`removed` | 新增或移除的可见技能名，按名称排序 |
| `updated` | 来源、`SKILL.md` 或 `agents/openai.yaml` 文件标记发生变化的同名技能。只修改参考文件不会出现在此列表 |

`skills` 的每个文件技能，以及文件技能加载和参考资料读取结果都带有 `generation`。宿主需要保证连续读取来自同一索引时，把该值作为 `expected_generation` 传给 `load_skill` 和 `read_skill_resource`。版本不同则读取失败，请重新获取清单并核对技能。指定版本的读取不会降级到数据库模板。参考资料按需读取，版本约束只保证所属技能包和元数据版本，参考文件自身的字节没有做快照。

刷新借鉴 Codex 的 `skills/list` 强制重新加载与请求级快照设计，保留 Clavis 本地协议。扫描在后台阻塞线程完成，读取当前索引无需等待扫描结束。每实例一次只允许一个刷新请求。成功后一次性发布新索引，已获准执行的调用仍持有原索引。旧版待批票据和按首次审批复用的技能授权无法自动读取新版本。显式 `always_allow` 策略仍会生效。

启动时跳过非法技能包，显式刷新时采取严格校验。配置目录丢失、不安全的目录链接、无效元数据或超过扫描上限会使整次刷新失败，旧索引和审批版本保持不变。索引不含正文备份。若磁盘上的技能文件已被原地修改，旧索引拒绝再读取该文件。请修复文件后重新刷新。

## 元数据和调用方式

```yaml
---
name: weekly-brief
description: >-
  Summarize weekly notes, blockers and plans.
metadata:
  short-description: "整理周报"
---

将已完成、受阻及下周计划分开列出。没有依据的进度留空。
```

`name` 长度为 1 至 64 字节，以 ASCII 字母或数字开头，可包含连字符和下划线。`description` 不能为空，按空白折叠后最多 1024 个字符。支持 UTF-8、BOM、CRLF、YAML 引号、折叠与多行说明。没有正文、元数据非法或名称重复的包不会覆盖其他有效技能。

| 选择方式 | 发送给模型的内容 |
| --- | --- |
| 普通对话 | 仅附加可隐式选择的名称和描述。模型根据输入决定是否调用 `load_skill` |
| 显式提及 `$weekly-brief` | 在允许免审批读取技能的作用域内直接附加该技能正文，多次提及只展开一次 |
| 参考资料 | 需要时单独调用 `read_skill_resource`，其中 `path` 为包内相对路径 |
| 禁用或范围排除 | 不在当前模型请求内自动附加目录或正文。手工工具调用仍需通过授权检查 |

可选的 `agents/openai.yaml` 示例如下。

```yaml
interface:
  short_description: 按事实整理每周进展
policy:
  allow_implicit_invocation: false
dependencies:
  tools:
    - type: mcp
      value: example-files
```

`interface.short_description` 优先于 `metadata.short-description`，缺省时使用完整描述。`allow_implicit_invocation=false` 将技能排除在自动提供给模型的目录之外，用户仍可显式提及或按名称读取。访问权限由工具授权控制。`mcp_dependencies` 仅列出声明的服务名称。运行时不会根据技能包的内容安装程序、启动 MCP 服务或扩大工具权限。

## 限制和隔离

- 文件技能索引最多收录 128 项，最多遍历 4096 个目录条目、四层目录，跳过隐藏的子目录。目录元数据预算为 `context.max_bytes` 的八分之一，最多 16 KiB。超出目录预算的技能仍可按名称使用。
- `SKILL.md` 最大 64 KiB，YAML 头及 `agents/openai.yaml` 各最多 16 KiB。显式选择最多 4 个不同名称，整个展开内容的 JSON 总量最多 64 KiB。后续模型请求仍受整体上下文预算约束。
- 资源路径必须位于 `references/`、`assets/` 或 `scripts/` 下。单次最多读取 64 KiB UTF-8 文本。拒绝绝对路径、隐藏路径、目录回退、符号链接、硬链接、二进制内容及特殊文件。脚本只作为文本读取。
- 技能文本以不受信任的数据传给模型。文件技能的正文独立于用户输入和历史存储，普通工具返回内容仍可能进入当前回合的审批检查点。技能描述和资源中不要放入密钥或不应外发的内容。
- 运行时通过 Linux `openat2` 精确限制包目录内的文件读取。变更后的 `SKILL.md` 在重新索引前无法以旧索引加载。所关联的外部工具和命令仍需单独配置、授权及审批。

## 逐层查找资料

当正文提到“查阅本周模板”却未给出文件名时，先调用 `list_skill_resources`。默认列出 `references`，也可选择 `assets`、`scripts` 或它们的子目录。示例从已安装的 weekly-brief 读取一页元数据。

```bash
./bin/clavisctl call list_skill_resources '{"name":"weekly-brief","directory":"references","limit":8}'
```

- 每项含 `name`、`kind` 和 `bytes`。目录的大小为 null。文件名按字典序排列。一次最多检查 1,024 个子项，每页默认 16 项，上限 32 项，条目 JSON 预算为 8 KiB。
- 当 `next_after` 非空时，把它作为同一目录下一次调用的 `after`。列目录与读取正文各自检查权限。列表和读取都可用 `expected_generation` 锁定技能清单版本。资料按调用时的目录状态查询，分页期间增删的文件可能需要从头查询。
- 隐藏条目、软链接、多硬链接文件、特殊文件和超过 64 KiB 的文件不出现在列表内。列出文件不会读取正文或执行脚本。读取时仍校验 UTF-8、路径和文件状态。文件名、内容与路径均按不可信输入处理。
- `agents/openai.yaml` 可提供 `interface.display_name` 和 `interface.default_prompt`，分别最多 64 与 1,024 个字符。它们通过 `skills` 目录提供给宿主，不会自动进入选择技能的模型提示。无效的可选展示值会被忽略，权限、正文和来源优先级规则保持不变。
