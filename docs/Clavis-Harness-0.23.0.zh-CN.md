# 0.23.0 长任务验收与局部重算

0.22 的库存压测中，一次错误的初值可连续影响六个节点。0.23 把检查放在依赖结果对其他节点可见之前。若新证据来得较晚，可以在暂停点重新检查已完成的节点，撤销相关分支。所有操作沿用同一调度循环、任务表和检查点。

## 对照 Codex 的架构取舍

本次核对的 openai/codex 快照为 cfbdbdcc4a6308425c91e70d30fca332f1bdd530。

| Codex 实现 | Clavis 对应实现和限制 |
| --- | --- |
| [任务准入](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/tasks/admission.rs) | src/agent.rs 的 execute 在开始子任务前异步等待公平信号量，等待可因暂停、截止或退出终止。前台和持久化团队共用 Runtime 的许可。 |
| [审核任务](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/tasks/review.rs) | src/agent/review.rs 保留一次性独立审核，确定性检查和模型审核共用尝试记录。配置的备用模型也纳入隔离检查。 |
| [记忆提取](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/memories/write/src/phase1.rs) 与 [记忆整合](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/memories/write/src/phase2.rs) | src/agent/experience.rs 只自动提取宿主点名的结构化字段。没有后台模型归纳、跨团队语义去重或冲突合并。 |
| [线程图](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/agent-graph-store/src/store.rs) | 保留 Clavis 多输入依赖图。src/store/teams.rs 使用同一个版本检查和事务处理运行中修订、暂停替换、分支失效。任务历史保留，当前图的用量不再包含已撤销节点。 |

## 使用

顶层配置 team_workers 取 1 至 16，默认 16。单图同时执行最多 4 个节点。许可覆盖节点的模型、工具、等待审批和审核阶段。等待审批的团队可能占用全部许可。普通聊天及规划器有自己的准入限制。这里的全局指同一个 Rust Runtime 内的团队，不提供跨主机队列。

需要跨模型复核时，分别设置工作池和审核池。require_distinct 检查所有已启用模型的标识符，包括备用提供方。不同别名仍可能指向同一份权重。生产部署应独立核实模型。

```json
{
  "team_workers": 8,
  "models": {"providers":[{"model":"worker","base_url":"http://127.0.0.1:18832/v1","stream":false}]},
  "reviewer":{"model":"judge","base_url":"http://127.0.0.1:18834/v1","require_distinct":true,"format":"json","stream":false}
}
```

### 已知验收条件

以下 team-submit 示例中，宿主预先给出准确答案。模型只见到任务信息。JSON 结构必须完全相等。contract_only 只用于有非空 expected_json 的讨论节点，通过时不再请求审核模型。首次不匹配自动换新会话，最多两次。连续失败将阻止依赖节点执行。关闭 contract_only 可保留独立模型审核，此时需显式声明 alternate 才会重试。

```json
{
  "goal":"仅返回 JSON 对象，字段 limit 是上限，字段 units 是单位。",
  "result_id":"count",
  "learn_fields":["limit"],
  "subagents":[{
    "id":"count","task":"每批 6 件，共 7 批，单位写件。",
    "review":{"criteria":"检查总量和单位","expected_json":{"limit":42,"units":"件"},"contract_only":true}
  }]
}
```

learn_fields 是可选的。团队成功后，宿主从同一所有者的已验收 result_id 自动提取最多八个指定字段，允许数值、布尔值或最多 512 字节的非空短文本。结果必须通过合同检查或专用审核服务。源答复上限 4096 字节。沿用凭据过滤、来源记录、仅当键不存在时写入和精确版本读取。固定知识键为 team- 加团队 ID。写入失败会记录告警，可用 team-memory 的 distill 操作重试。团队结算和提炼分两次写入，进程可能在两步间中断。需要宿主判断的内容仍可手工 archive 和 promote。

### 事后发现错误

在无审核、手工提交的讨论图中，配置 yield_after_waves 以获得暂停点。例如 root 生成 41，derived 已根据它计算，keep 是独立分支，finish 还在等待。宿主得到可信的 42 后，按 team-status 的实际 generation 提交以下操作。

```sh
clavisctl team-revise "$ID" '{"generation":1,"recheck":{"root":42}}'
clavisctl team-resume "$ID"
```

返回的 invalidated 列出 root、derived 和依赖它们的 finish。keep 的任务和证据不变。新的根任务附带验收条件，恢复运行后自动重算。旧版本、未知节点、无差异、带工具副作用的节点均不能重置。该操作只撤销图内结果，不会回滚磁盘、数据库外部写入或 MCP 调用。恢复后仍遵守原有的逐波暂停策略。

## 真实模型验证

环境为 Intel Xeon Platinum 8573C CPU、llama.cpp b6500、温度 0。执行模型为 Qwen2.5-Coder-3B-Instruct Q4_K_M，独立审核模型为 Qwen2.5-1.5B-Instruct Q4_K_M。两个服务均经本机 OpenAI 兼容协议访问。模型与 llama.cpp 需另备。

```sh
cargo build --locked --bin clavis-agentd
export LLAMA_SERVER=/absolute/path/llama-server
export CLAVIS_GGUF=/absolute/path/qwen2.5-coder-3b-instruct-q4_k_m.gguf
export REVIEW_GGUF=/absolute/path/qwen2.5-1.5b-instruct-q4_k_m.gguf
python3 scripts/long_graph_stress.py batch23 125 --scale
python3 scripts/long_graph_stress.py code23 1 --code
```

输出前缀必须为新路径。开发包需将 CLAVIS_AGENTD 设为 bin/clavis-agentd 的绝对路径。代码实验需要 rustup、rustc、系统链接器和 Python 3。测试脚本会启动临时守护进程，仅在该私有环境内确认已列入白名单的 rust_check_mcp 测试工具。工具只允许受限整数表达式，编译后执行本地测试。

### 代码生成和工具验证

1. 3B 通过模型工具调用向本地 stdio MCP 服务提交了 `(x+1)*(x+1)`。工具插入预定义 Rust 函数，rustc 编译后以 -25 至 25 的 51 个整数对照展开式，全部通过。发生 1 次工具调用、2 轮模型推理。模型把测试组数 51 误述为对所有整数的计算值。因此验收以实际测试结果为准。
2. 另一次跨模型审核使用两个独立样本。1.5B 接受了等价的乘法表达式，拒绝了与 x*x+1 不符的候选 1。此样本量不能说明通用代码审查准确率。审核服务没有复核前一条 MCP 总结。
3. 3B 另外生成了完整二分查找函数。宿主剥离 Markdown 标记，检查源码后用 rustc --edition 2024 -D warnings --test 编译。枚举长度 0 至 8、元素取自 i32 最小值、-2、-1、0、1、2 和 i32 最大值的全部非降序数组，分别查询九个键（元素集再加 -3、3），以线性查找比对。57,915 组全部通过。

以下为模型返回的函数。

```rust
pub fn lower_bound(xs: &[i32], key: i32) -> usize {
    let mut left = 0;
    let mut right = xs.len();
    while left < right {
        let mid = left + (right - left) / 2;
        if xs[mid] < key {
            left = mid + 1;
        } else {
            right = mid;
        }
    }
    left
}
```

### 六轮库存链与故障边界

复现命令为 `python3 scripts/long_graph_stress.py stock23 1 --compare`。两次均用 3B 执行同一库存任务，四个初始值为 10 至 13。第一波完成后，宿主把剩余任务改成 20 个讨论节点。每条链的下游只读上游答复，逐轮加一。第 12 个节点后在暂停点强制结束守护进程，用原状态目录重启。

| 条件 | 正确数 | 模型轮次 | 耗时 |
| --- | ---: | ---: | ---: |
| 不设确定性检查 | 24/24 | 24 | 162.39 秒 |
| 后续 20 个节点设独立 JSON 期望值 | 24/24 | 24 | 17.46 秒 |

两轮均未出现语义错误。前一轮与其他进程争用 CPU 和内存，不能把耗时差解释成验收带来的提速。错误分支失效与重算由受控模型回归用例验证。实测没有证明可在未知标准答案的任意任务上自动纠正错误。

### 批量测试口径

每图四个根节点各生成一位数，每个根节点有一个下游节点按依赖复制该值。宿主按图号和节点号计算 JSON 合同，外部脚本再核对一次。每批最多 6 张图，16 个全局许可，单图宽度 4、深度 2。测试单个守护进程的连续吞吐、任务身份隔离、跨图排队和验收。这里的千节点是累计规模。单图仍限 24 个节点。多日无人值守和千层依赖链未验证。

首次把压力测试、编译、库存链及双模型审核重叠运行。客户端按原先 30 秒的 HTTP 超时读取状态时中断，已保存 48 张图共 384 个通过的节点。未落盘的结果未计分。并行复测中，MCP 明确返回“51 个测试输入通过”后，模型给出了准确总结，但正例的专用审核未返回有效判定，系统保留待核验状态。没有把该次审核当成通过。复测时让各项测试分开运行，测试客户端请求上限为 180 秒。生产模型的超时策略未放宽。

### 回归检查

首次并发回归发现默认并发上限 8 不兼容既有 16 路唤醒测试，已恢复为 16。另一个状态目录重开测试偶发锁占用，后续串行全量和双线程定向复测均通过，未能确定锁竞争的根因。最终 Rust 工作区串行运行 491 项通过、38 项忽略，两个示例套件另通过 8 项。双线程重跑 harness 和 graph_runtime 两套用例，17 项通过。cargo fmt 和全目标 Clippy 严格检查通过。

### 最终构建独立复测

125 张图、1,000 个不同的任务 ID、1,000 次工作模型 HTTP 推理，全部节点通过 JSON 检查，耗时 548.94 秒，约每秒 1.82 个节点。没有跨模型审核轮次或工具调用混入此数据。复核时重新读取 JSONL，检查每张图的八个节点、依赖、返回值、任务唯一性和验收结果。复测未计入此前中断的批次。连续切换测试时还修正了端口预检对刚关闭连接的误判。

单独运行 --code 后，模型再次经 MCP 提交乘法表达式，51 组输入全部通过，模型准确转述结果。独立审核服务接受等价表达式、拒绝错误候选，符合预期。
