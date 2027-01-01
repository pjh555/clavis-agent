# 0.22.0 多 Agent 长任务

## 架构判断

0.21 把图执行、后台恢复和审核放在 surfaces 下，嵌入式宿主也要经由这一层。0.22 将它们整体迁至 src/agent，删除原位置的实现。HTTP、CLI、Rust SDK 共享同一份图和检查点。保留已有的模型调用、线程管理、SQLite 事务及工具授权，不增设另一个任务队列。

对照 openai/codex 源码快照 cfbdbdcc，按职责选择复用方式。

| 对照点 | Clavis 的选择和差异 |
| --- | --- |
| [Agent 控制](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/agent/control.rs) | 生命周期与传输层分开。团队节点沿用自己的会话和权限检查，仍依赖 App，未实现 Codex 的全部线程控制接口。 |
| [图存储](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/agent-graph-store/src/store.rs) | Codex 记录线程派生关系。Clavis 的依赖允许多父节点汇合，保留独立的依赖语义。graph::link 复用工具计划校验，自动重规划与暂停改图共用 remap_team 原子提交。 |
| [独立审核](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/tasks/review.rs) | 新审核请求只带审核所需输入，不继承工作会话的完整历史。支持独立推理端点，无常驻 Reviewer 线程。 |
| [记忆读写](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/memories/README.md) | 读写分开，沿用版本化存储。由宿主显式提升经验，未实现 Codex 两阶段自动提取和合并。 |

## 修订与恢复

先用 team-submit 提交带 goal、yield_after_waves=1 的讨论图，根节点 root 完成后在 team-status 读取 generation。下例假定其值为 1。

```sh
clavisctl team-revise "$ID" '{"generation":1,"pending":[{"id":"a","task":"检查成本","depends_on":["root"]},{"id":"b","task":"检查工期","depends_on":["root"]},{"id":"final","task":"综合风险","depends_on":["a","b"]}],"result_id":"final"}'
clavisctl team-resume "$ID"
```

每波暂停时再次 resume。旧版本、环、未知依赖、未结清失败和工作区变化均拒绝。只替换全部待执行节点，成功节点、会话及证据保留。原图须为本版手工提交、无审核、无自动续跑的暂停讨论图。新节点可设 review，加入审核后不能再手工改图。初始最多 8 个节点，修订后总数最多 24，每节点最多 7 个直接依赖，单图并发 1–4。多个分支可并行，依赖成功后再汇合。自动规划仍受 8 节点限制。

自动规划通过 adapt.when 的 on_failure 或 each_wave 选择时机。diagnosis 将工具派发前失败、证据不足、依赖阻塞、上下文、预算、宿主控制和需核对副作用等状态反馈给规划器。具体能否重试仍受执行策略约束。未知写入结果需要核对，不能据诊断自动重放。

## 审核与分层记忆

以下配置置于顶层，指定独立审核服务。未设置时沿用原模型。配置后审核端失败不会静默转回工作模型。团队可用 JSON 格式，默认使用限定的审核函数。目标审核保留其原有响应协议。

```json
{"reviewer":{"base_url":"http://127.0.0.1:18834/v1","model":"clavis-judge","stream":false,"format":"json","max_tokens":192}}
```

讨论节点可加 `"review":{"criteria":"核对数量","expected_json":42,"alternate":{"task":"根据原始证据重新计算"}}`。非空 JSON 期望值用于宿主精确比较。失败时不会消耗审核模型轮次。配置了备用任务时最多换新会话重算一次。通过比较仍需模型接受。没有确定性条件时，模型可能误判。

工作记忆只传递有界依赖结果。对已成功且指定 result_id 的团队，先归档所选答复，再由宿主核实内容并使用返回的 record.version 提升。成功状态本身不能证明内容正确。

```sh
clavisctl team-memory "$ID" '{"action":"archive"}'
clavisctl team-memory "$ID" '{"action":"promote","version":"替换为归档版本"}'
```

情节记忆 team_episodes 保留 30 天，每条最多 4096 字节。提升后 knowledge 固定保存并记录来源，禁止覆盖。后续同一所有者的无审核讨论节点用 `"experience":[{"key":"提升返回的键","version":"提升返回的版本"}]` 引用至多 3 条。提交与执行前均核对版本。将经验视为不可信资料。

HTTP 的两个操作均为 POST，路径分别为 /v1/harness/teams/{id}/revise 和 /v1/harness/teams/{id}/memory。Rust 接口为 Harness::revise_team 和 Harness::team_memory。见 tests/graph_runtime.rs。

## 本地模型压力测试

Intel Xeon Platinum 8573C CPU，llama.cpp b6500，Qwen2.5-1.5B-Instruct Q4_K_M GGUF。工作服务使用 4 个并行槽、12288 总上下文、温度 0、最多 96 个生成 token。测试只访问回环地址。模型和 llama.cpp 需另备。

```sh
cargo build --locked --bin clavis-agentd
export LLAMA_SERVER=/path/to/llama-server
export CLAVIS_GGUF=/path/to/qwen2.5-1.5b-instruct-q4_k_m.gguf
python3 scripts/long_graph_stress.py stock-run 4
```

脚本只负责启动服务、调用 API 和独立计分，调度与持久化由 Rust 守护进程完成。每图四条并行库存链，首波完成后宿主把剩余任务替换为 20 个节点。第 12 个节点后在暂停检查点强制终止守护进程，复用状态目录重启。六波共 24 个唯一任务，按图节点 ID 逐一核对去除首尾空白后的数字。输出前缀必须是新路径，JSONL 保留每个答案和用量。Linux 开发包可设置 CLAVIS_AGENTD 指向 bin/clavis-agentd。

- 早期英文探针完成 96 个节点，仅 5 个输出符合期望。缩短讨论提示后以 48 token 上限复测，有未结清节点，改图被拒绝。该轮未完成。中文任务同时改变了问题和长度限制，不能据此推断提示词本身带来多少提升。
- 首轮中文测试四图分别答对 19、18、18、24 题，合计 79/96，耗时合计 75.37 秒。复测脚本开发中有一次按运行时任务 ID 检索图节点的统计错误，该次未计分。
- 另用两个 llama-server 进程分别监听 18832 和 18834，权重相同。正例要求原样返回 10 至 17，宿主先核对 JSON，审核服务接受 8/8。负例关闭宿主比较，故意要求审核值分别为 110 至 117，模型对 8 个不匹配样本全部返回 retry。两组各有 8 次独立审核 HTTP 请求。此测试只涉及数字匹配。
- 测试未覆盖多日运行、真实代码修改、外部 MCP 服务故障或写入中途杀进程。备用会话纠错、并发屏障和拒绝错误结果的回归用例使用受控模型，见 tests/graph_runtime.rs。

### 最终构建复测

| 初始库存 | 完成节点 | 正确答案 | 含重启耗时 |
| --- | ---: | ---: | ---: |
| 10–13 | 24 | 19 | 47.90 秒 |
| 20–23 | 24 | 18 | 63.00 秒 |
| 30–33 | 24 | 18 | 21.33 秒 |
| 40–43 | 24 | 24 | 10.63 秒 |

四次动态修订和四次重启均完成。工作服务收到 96 次推理请求，工具调用为 0。总计 142.86 秒，期间有其他 CPU 测试并行运行。仅 1/4 图全对。第二图中 23 被答成 25，后续五次加一沿用错值。没有额外验收的讨论节点可能把错误传给下游。涉及关键数值时应在汇合前独立验算。

Rust 工作区测试通过 488 项，忽略 38 项。两个示例测试套件再通过 8 项。格式检查与全目标 Clippy 严格检查通过。
