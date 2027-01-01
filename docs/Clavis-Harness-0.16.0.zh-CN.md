# Clavis 0.16.0 开发说明与源码对照

本版关注无图形界面的 Rust 运行时。对照范围限定在下面列出的提交和代码路径，未做产品整体等价认证。

| 对照源码 | Clavis 对应实现 | 仍有的差距 |
| --- | --- | --- |
| Codex 的 [计划工具](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/tools/handlers/plan.rs) 与同目录 plan_spec.rs | [规划器](../src/planner.rs) 支持可选的进度清单、分批提案、错误后重试。审批和证据检查由运行时控制 | Clavis 把清单放在自主执行流程里，模式和事件协议与 Codex 不同。未移植交互式计划界面 |
| Codex 的 [资源模板发现](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/tools/handlers/mcp_resource/list_mcp_resource_templates.rs) | [MCP 客户端](../crates/local/src/mcp.rs) 在已有工具、提示和固定 URI 基础上，增加按服务分页发现和模板约束读取 | 仅支持单个末尾路径参数。没有跨环境聚合或完整 URI 模板语法 |
| Codex 的 [技能引用识别](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/skills/src/mentions.rs) | [技能索引](../src/skills.rs) 支持显式 $name、受限的隐式目录、名称和描述搜索、按版本加载及资料读取 | 搜索使用子串匹配。未实现完整的路径消歧、插件市场、自动安装或声明依赖的自动授权 |
| AmphionLive 的 [前端音频调度](https://github.com/AmphionTeam/AmphionLive/blob/d6449ca0e294faed218eaa26c7e5897a77f2cc08/harness/provider/amphionlive1/src/frontend.ts)、[任务记录](https://github.com/AmphionTeam/AmphionLive/blob/d6449ca0e294faed218eaa26c7e5897a77f2cc08/harness/provider/amphionlive1/src/task-ledger.ts) 和 [委派路由](https://github.com/AmphionTeam/AmphionLive/blob/d6449ca0e294faed218eaa26c7e5897a77f2cc08/harness/provider/amphionlive1/src/delegation-route.ts) | [实时会话](../src/realtime.rs) 独立控制播报、前台推理和后台任务。客户端可在录音时选定任务，最后一次识别结果才能改变任务 | 当前使用 ASR、语言模型和 TTS 串联。没有训练或移植其原生全双工模型、基于置信度的自动路由、受保护的语音结尾或跨设备真实声学评测 |

AmphionLive 将自身定位为 SkyDive 全双工语音的研究预览。[OpenSkydive 社区项目](https://github.com/openskydive/skydive/tree/8050420ea75d7b5515e9187decbaf9e8e4dfdc2b) 的该快照只有说明和素材。没有据此推断任何未公开的产品实现。此次仍不涉及屏幕、键鼠和桌面 shell。

## 在实时会话中改指令

连接已鉴权的 /v1/realtime 后先发送第一条消息。把第二条中的占位符替换为 task.delegated 返回的 task_id，把后两条中的 1 替换为 speech.started 给出的 utterance。

```jsonl
{"type":"task.delegate","text":"检查工程的构建失败原因","planning":true}
{"type":"speech.start","steer_task_id":"TASK_ID"}
{"type":"speech.partial","utterance":1,"text":"先看"}
{"type":"speech.final","utterance":1,"text":"先看测试日志，保留原来的文件"}
```

- 也可在 audio.start 上绑定同一字段。任务继承原授权范围，录音请求不能传入新的工具权限。识别结束时再核对一次任务。目标已结束时返回错误，不转给另一个任务。
- 绑定任务时，停止口令只停止该任务。普通语音维持原有的打断逻辑。指定任务的录音不触发前台草稿推理。正常接收后返回 task.steered。
- 单独发送 `{"type":"playback.stop"}` 可静音当前前台回合。客户端收到 playback.stopped 应清空已缓冲的声音。已经播放的音频无法收回。推理结果仍通过 response.done 返回，下个回合恢复声音。

## 计划、工具与技能

在配置文件 harness 对象中设置 `"update_plan": true`，并对请求设置 `"planning": true`。模型可单独调用 update_plan，参数如下。

```json
{"explanation":"已确认构建环境","plan":[{"step":"读取测试日志","status":"in_progress"},{"step":"复测","status":"pending"}]}
```

每次整体替换 plan.checklist，最多 24 项、一个进行中项。每次调用消耗模型轮数，非法清单消耗重试预算。宿主应单独显示模型自报清单和执行器维护的 steps，只有后者及验收证据参与完成判断。清单会持久化，不要写入密钥。

在已启用的 MCP 服务内添加 `"resource_templates":["memo://notes/{key}"]`。先对该服务调用 mcp_list_resource_templates，再用 mcp_read_resource 读取 memo://notes/test-1。目录和读取各自走审批流程。服务返回的模板不会扩展本地白名单。key 仅允许 1 到 128 个 ASCII 字母、数字、下划线或连字符。

调用 search_skills 时传入 `{"query":"周报"}`。每页最多 10 个候选，续页携带相同查询、after 和 expected_generation，分别取上一页的 next_after 和 generation。再将名称和版本交给 load_skill。搜索覆盖未进入提示词的已启用隐式文件技能，不返回正文、显式专用包或历史数据库模板。

## 回归测试入口

- [计划与验收](../tests/harness.rs) 检查非法进度的修正和没有执行证据时的完成判定。另用确定性模型、磁盘技能和真实 stdio 子进程串联搜索、加载、审批、重启和结果验收。
- [MCP stdio](../crates/local/tests/mcp.rs) 用真实子进程返回两页目录，验证未授权模板过滤、路径限制和正文读取。
- [技能](../tests/skills.rs) 检查检索、加载、版本刷新、权限限制。
- [实时 WebSocket](../tests/duplex/mod.rs) 检查播报卡住、推理期间静音、下一轮恢复、语音修改后台目标以及过期任务。
