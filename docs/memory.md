# 受控长期记忆

长期记忆把用户明确指定的事实保存在状态目录的 SQLite 数据库中。一次聊天不会自动写入事实。每条记录由 `agent_id`、`namespace` 和 `key` 共同定位，跨会话保留。默认所有者为空，默认命名空间为 `knowledge`。多个不互信的用户应使用不同的状态目录和服务凭据。

## 离线试用

服务启动后，在同一环境运行以下命令，无需模型或外部检索服务。

```bash
./bin/clavisctl memory write '{"namespace":"build","key":"构建命令","value":"cargo build --locked","expected_version":"absent","ttl_days":30}'
./bin/clavisctl memory recall '{"namespace":"build","query":"这个项目的构建命令是什么？","limit":3}'
./bin/clavisctl memory pin '{"namespace":"build","key":"构建命令"}'
./bin/clavisctl memory unpin '{"namespace":"build","key":"构建命令"}'
./bin/clavisctl memory forget '{"namespace":"build","key":"构建命令"}'
```

对应的宿主接口为 `POST /v1/memory/{action}` 和 Rust SDK 的 `Harness::memory(action, json!(...))`。这两类接口由受信任的宿主直接管理记录。服务令牌允许宿主指定所有者，不能交给模型或其他租户。

| 操作 | 行为 |
| --- | --- |
| `write` | `value` 为非空文本，最多 32768 字节。省略 `key` 会生成新键。可设置 `kind`、`source`、`confidence`（0 到 1）、`pinned` 和过期时间。 |
| `recall` | 返回 `items` 和兼容字段 `hits`。空查询列出当前命名空间内的有效记录。默认上限 50，最大 1000。 |
| `pin`、`unpin` | 更改排序权重及按年龄清理时的保留策略。显式到期时间始终生效。 |
| `forget` | 删除指定记录和同一所有者、命名空间、键下的冲突候选。重复删除返回 `removed: 0`。 |

### 并发编辑与过期

写入结果的 `record.version` 是不透明的版本标记。修改、固定、取消固定或删除时，将上一次读取到的 `version` 放进 `expected_version`。SQLite 在同一事务内核对版本和执行变更。旧版本失效时返回 `{"ok":false,"conflict":true,"current_version":"…"}`，此时应重新读取后再决定如何修改。即使删除后重建同名记录，之前的标记也无法继续使用。旧版记录在首次修改前返回 `legacy`。

- `expected_version: "absent"` 可用于仅当记录不存在或已经过期时才创建。
- 没有版本条件时，重复写入相同内容和元数据保持原记录。不同内容进入冲突列表。仅受信任的宿主可传 `overwrite: true` 允许覆盖，显式版本条件仍优先。
- `ttl_days` 接受 0 到 36500 天，允许小数，按整秒计算，0 表示立即到期。`expires_at` 使用 Unix 秒，0 表示永久保留。两者互斥。修改时省略过期时间会保留原值。
- `GET /v1/aif/memory/conflicts` 查询冲突，`GET /v1/aif/memory/export?namespaces=build,notes` 导出至多 1000 条。两者通过查询参数 `agent_id` 选择所有者。导出会先过滤命名空间再限制条数。
- `POST /v1/aif/memory/import` 按条校验 `records`，返回成功数和失败下标。导入文件无法指定其他所有者或自行提升覆盖权限。每条新写入的记录都会取得本地版本标记。
- `POST /v1/aif/memory/expire` 清理指定所有者的到期记录。可另传 `ttl_days` 清理超过该年龄且未固定、未设置过期时间的记录。两项 POST 操作的 `agent_id` 均放在请求体顶层。

## 控制模型可见范围

默认关闭自动召回。以下配置打开服务端开关，宿主还须逐次指定命名空间。

```json
{
  "memory": {
    "enabled": true,
    "auto_recall": true,
    "max_items": 4,
    "max_bytes": 2048
  }
}
```

CLI 可运行 `./bin/clavisctl chat-memory build "这个项目的构建命令是什么？"`，它只开放 `recall_memory` 工具。普通 `chat` 不会自动传入该命名空间。HTTP 和实时文本回合使用 `memory_namespace`，App Server 的 `turn/start` 使用 `memoryNamespace`。任务创建时即绑定当前命名空间，后续策略变更不能重定向已经申请的写入。

例子中的请求仅允许模型读取 `build` 命名空间。应先在该命名空间写入一条测试事实。

```json
{
  "message": "这个项目的构建命令是什么？",
  "memory_namespace": "build",
  "allowed_tools": ["recall_memory"]
}
```

- 自动召回同时要求 `auto_recall`、请求显式传入的 `memory_namespace` 以及 `recall_memory` 的即时读取权限。仅配置 agent 默认命名空间不会触发自动召回。讨论模式、禁用记忆工具、需要用户审批或 agent 当前策略禁止读取时均跳过。工具审批及自动召回使用同一套范围检查。
- 显式的 `recall_memory` 工具最多返回 8 条。模型和直接工具调用都不能在工具参数中另选所有者或跳出当前命名空间。未设置范围时仅可操作 `knowledge`。委派给子 agent 的工具中不允许 `recall_memory`。
- 模型提出的 `remember` 写入逐次审批，即使已给工具设置长期授权。模型无法通过该工具直接覆盖、固定或删除记录。`permissions.memory=false` 关闭模型记忆工具和自动召回。若要同时关闭宿主管理接口，设 `memory.enabled=false`。
- 搜索使用 Unicode 小写、短语匹配、单词匹配和中日韩相邻字符对。键名和完整短语优先，相关性相近时固定状态、可信度和写入先后影响排名。无关的固定记录不会自动入选。本地词法检索扫描所选命名空间，适合小型本地记忆库。
- 默认的自动召回从词项排名前 32 的候选中按顺序选择可完整容纳的记录。只把键和值作为不可信数据附加到当前模型请求的用户消息副本。条数限 1 到 16 条，字节限 128 到 8192 字节。预算包含提示头、换行和 JSON 转义，并受剩余 `context.max_bytes` 限制。空间不足时跳过超长记录，不挤占用户消息或工具证据。
- 自动附加的文本不会写回会话历史、验证上下文和审批检查点。模型仍可能在回复中引用事实，显式工具结果也遵循普通工具的持久化规则。`forget` 不会删除既往聊天、外部日志或数据库备份。
- 对常见令牌、口令、认证头和带登录信息的 URL 做启发式过滤。新写入会被拒绝，旧记录在查询和导出时跳过。过滤无法识别所有秘密，数据库也没有单独加密。请勿保存凭据，启用自动召回前确认模型服务可接收这些数据。

## 两阶段提炼与合并

预编译包运行 `./bin/clavis-memory-lab`，从源码运行 `cargo run --locked --example memory_lab`。示例在临时目录用脚本化模型和真实 SQLite 验证提炼、去重、合并、审批前后读回和重复审批拦截。只自动确认与示例完全一致的测试改动。

后台提炼默认关闭。需要配置支持函数调用的模型，并在配置文件的 `memory` 对象中开启 `enabled` 和 `consolidation`。自动召回可以保持关闭。只建议对授权传给该模型的对话和已有记忆开启此功能。宿主必须显式指定一次会话，不会自动分析所有对话。

在同一台机器上启动守护进程后，用新的会话 ID 测试。以下命令将用户提供的构建偏好作为候选输入。启动前请按实际环境替换示例偏好。

```bash
export CLAVIS_SESSION_ID=project-demo
./bin/clavisctl chat-memory build "项目使用 Rust，约定的构建命令是 cargo build --locked。"
./bin/clavisctl memory-job start '{"namespace":"build","session_id":"project-demo"}'
./bin/clavisctl memory-job list '{"namespace":"build"}'
```

把返回的 `job_id` 填入下面的查询命令。

```bash
./bin/clavisctl memory-job status '{"namespace":"build","job_id":"JOB_ID"}'
```

当任务进入 `pending_review`，审阅完整的 `proposals` 数组，核对来源任务、旧值、新值、过期时间和拟执行操作。用户原话可能只引用了一条错误建议，也可能有后续纠正。请确认上下文和适用条件。以下两个命令只选一个，接受时需填入此次审阅的 `review_id`。拒绝后可重新提炼。

```bash
./bin/clavisctl memory-job accept '{"namespace":"build","job_id":"JOB_ID","review_id":"REVIEW_ID"}'
./bin/clavisctl memory-job reject '{"namespace":"build","job_id":"JOB_ID"}'
```

同一操作也可通过认证后的 `POST /v1/memory/jobs/{action}` 或 `Harness::memory_job(action, request).await` 调用。所有操作都要求 `namespace`。若使用了 `agent_id`，每次查询、决策或取消均须使用同一 Agent。宿主必须持有该命名空间下即时读取和提议记忆写入的权限。失去权限后不能继续查询或提交。

| 操作 | 行为 |
| --- | --- |
| `start` | 需要 `session_id`。返回 `job_id` 后后台执行。同一所有者和命名空间最多一个未结算任务，实例最多同时运行 4 个提炼任务。 |
| `list` | 按创建顺序倒序返回最多 100 项元数据，不含原文、提案和审批凭据。 |
| `status` | 需要 `job_id`。只有等待审批时返回提案和审批凭据。 |
| `accept` | 需要 `job_id` 和 `review_id`。整批检查版本并在同一事务提交，成功后变为 `accepted`，凭据立即失效。 |
| `reject` | 需要 `job_id`。丢弃待批提案，状态变为 `rejected`。 |
| `cancel` | 需要 `job_id`。取消 `extracting` 或 `merging` 中的任务，状态变为 `cancelled`。不能撤销已经提交的记忆。 |

### 输入和写入边界

1. 提炼从 `extracting` 开始。仅选择显式指定 `memory_namespace`、允许读取记忆并已成功完成的用户模型回合。按会话、Agent 和命名空间隔离。旧版没有范围记录的回合、工具结果、助手回答、附件内容和团队节点不作为提炼输入。查询最近 32 条候选，单条最多 4096 字节，排除带常见凭据标记和斜杠命令的消息，再取最多 16 条、总计 16 KiB 的原文。没有合格输入时不创建任务。
2. 第一轮只接受 `submit_memory_facts`，最多 8 条，每条必须提供来源编号和用户输入中精确出现的单行引文，最多 512 字节。无法核实的引文、未知字段或冒充其他工具的响应会使任务失败。键名由模型概括。对引文做大小写、空白和句末标点归一化，在当前批次和当前命名空间已有记录的各行中去重。
3. 还有候选时进入 `merging`。第二轮只接受 `submit_memory_edits`，模型可引用候选索引并选择创建、追加或替换。每个候选键检索最多 4 条相关旧记录，旧记录选取预算 8192 字节。模型只看到旧记录的键、值和固定标志。新值由运行时拼接已核验的引文，追加时保留原文。禁止删除、修改固定记录、另选所有者或更改过期时间。没有有效改动时为 `no_change`。
4. 提案必须整批审批。任意同范围记忆变动都会使未提交的任务变为 `conflict`，避免写回已删除的旧记忆。审批最长有效 24 小时，已有目标记录的到期时间可能进一步缩短期限。提案失效或完成后清除其正文和票据。重启保留有效待批提案，正在推理的任务标为 `interrupted`，不会自行重发请求。超过服务任务时限或 120 秒中较短者为 `expired`，模型或校验错误为 `failed`。

## 参考范围和回归测试

参考 Codex 的 `ext/memories/src/local/search.rs` 和 `memories/write/src/start.rs`、`phase1.rs`、`phase2.rs` 中的检索、后台提炼和合并分工，以及 Freefall `protocol/freefall-protocol.v1.json` 中 `memory.set` 的临时上下文。Clavis 使用明确选择的对话、受限提议、SQLite 记录以及宿主审批，未实现 Codex 的全局记忆工作目录和定时扫描。

```bash
cargo test --offline --locked --lib memory
cargo test --offline --locked --test memory
cargo test --offline --locked --test memory_jobs
```

## 可选的语义检索

默认使用本地词法匹配。需要跨语言或同义表达的检索时，配置 `memory.semantic_search=true`，启用可调用函数的模型，在受信任宿主上单独发起以下请求。`auto_recall` 与 `consolidation` 不需要同时启用。该功能不会改变普通会话的自动召回过程。

```bash
./bin/clavisctl memory semantic '{"namespace":"build","query":"How do I compile the project?","limit":2}'
```

对应 `POST /v1/memory/semantic` 和 `Harness::semantic_memory`。必须显式给出 `namespace` 和非空 `query`，可传 `agent_id`，最多返回 `min(memory.max_items,8)` 条。查询最多 1024 字节。可用权限由宿主、当前 Agent 和 `recall_memory` 的即时读取权限共同决定。

运行时按相关性从所选范围取最多 12 条词法结果，再用该范围内最近或已固定的记录补充，去重后最多 24 条。只发送能完整放进 `memory.max_bytes` 预算的键和值，整体请求仍受上下文预算限制。模型服务将看到查询和候选内容，可能包括与查询不相关的记录。请确认选择的服务有权处理这些内容。

模型只可调用 `select_memories`，返回零起始的候选编号。重复编号、越界编号、模型自造正文和权限变化均会使查询失败。返回前重读数据，若已选记录在推理期间被修改、过期或删除，旧值不能返回。空候选集不调用模型。最多 4 个并发检索，每次耗时上限取实例任务时限与 45 秒中的较小值。

该方式在有限的候选集内用语言模型排序。此命令独立于向量索引，早期或超长记录可能未进入候选集。可用 `cargo test --locked --test semantic` 复验跨语言选择、无效编号和并发遗忘。

需要搜索整个已编码的命名空间时，参见[记忆向量索引](vectors.md)。索引生命周期、数据发送范围和聊天中的混合召回均可独立配置。
