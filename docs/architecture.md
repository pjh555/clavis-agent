# Clavis Agent 运行架构

文字、语音和桌面观察共享一个守护进程。HTTP 与 WebSocket 负责收发消息，AIF 负责决策、审批和执行。桌面观察只提供上下文，不能直接授权操作。

## 一次请求如何执行

```mermaid
flowchart TD
    HTTP[HTTP 或 SSE 对话] --> Core[ExecutionCore]
    WS[WebSocket 会话] --> Brain[AgentBrain]
    Brain --> Core
    Core --> AIF[AIFRuntime]
    AIF --> Engine[CognitiveEngine]
    Engine --> Router[ModelRouter]
    Engine --> Policy[CapabilityRegistry]
    Policy -->|需要确认| Wait[持久化待审批任务]
    Wait -->|恢复并重新检查| Engine
    Policy -->|获准| Tools[工具分发]
    Tools --> OS[系统适配器]
    Tools --> Tree[DesktopRuntime]
    Tree --> Qt[Qt Quick 桥]
    Tree --> AT[AT-SPI]
```

- [守护进程](../clavis-agentd.py) 在启动时注册服务、运行数据库迁移、预热 AIF 并启动监听。每个注册项返回一个惰性访问函数，构造和释放统一由 [AgentRuntime](../aif/terminal/runtime.py) 管理。工具目录、工具执行、桌面快照和语音设备各有一个明确的实例归属。
- [实时会话](../aif/realtime/session.py) 按需创建推理与音频线程。插话先取消旧回合再接收新输入。旧回合已经在执行时可启动第二个推理线程。两者都忙时只保留最新等待请求。撤销待审批操作完成后才处理下一条指令。
- [认知引擎](../aif/cognitive/engine.py) 用同一条路径构建新任务和恢复任务的状态。工具白名单、禁用列表和子代理深度随任务保存，连接回调与实时画面仅在内存中使用。恢复时还要检查现有权限和目标。已输出内容的模型请求不会从头重放，主动取消后停止切换供应商。
- [桌面工具声明](../aif/desktop/tools.py) 集中定义参数、权限、风险、副作用和互斥资源。[分发器](../aif/desktop/system.py) 重新检查参数和权限，再调用系统接口。控件写入还需要会话绑定的有效快照及目标应用授权。

## 数据与生命周期

| 数据 | 所有者 | 生存期 |
| --- | --- | --- |
| 模型回调、待播语句、取消信号 | 实时会话 | 当前连接和回合 |
| 观察上下文 | 桌面订阅 | 取消订阅或断线即清除 |
| 文字与结构化环境摘要 | 守护进程 | 最多 3 秒，相关权限或设备配置变动时刷新 |
| 可操作控件快照 | DesktopRuntime | 绑定当前会话，默认 120 秒，真实操作时消费 |
| 任务、审批、操作日志 | AIF 的 SQLite 存储 | 跨进程重启保留 |

关闭时先停止接收请求，等待实时会话、后台生产者和工具工作线程退出，再释放 MCP 和其余服务。等待超时会报告未完成的工作。停止请求无法撤回已发给操作系统的动作，遇到未知结果需要重新观察。

## 常见改动

- 增加桌面工具时，先在 `aif/desktop/tools.py` 声明，再在 `aif/desktop/system.py` 实现。同步测试禁用权限后目录、审批和直接调用的行为。
- 增加语音或文字入口时，复用现有的 `request_chat_full` 和 `ExecutionCore`。实时协议、权限和插话验收见[全双工会话](realtime.md)。
- 接入新的桌面控件时，遵循[桌面协议](desktop-runtime.md)，在目标应用中声明可用动作。Quickshell 项目可使用 [Qt Quick 示例](qtquick-bridge.md)。
- 修改本地文档读写时，格式解析和生成放在 [documents.py](../aif/terminal/documents.py)。守护进程负责选择本地或已配置的在线服务，以及是否打开文件。

## 与上一版的兼容性

原有 HTTP、SSE、WebSocket 命令和用户配置继续使用。内部装配模块 `aif.terminal.bootstrap` 和 `aif.terminal.aif_composition` 已删除。仓库外自行导入过这些内部模块的扩展需要改用 `AIFRuntime` 构造函数和 `aif.terminal.execution_composition.build_execution_core`。工具名称保持不变，目录中的桌面工具集中排列，客户端应按名称查找。

## 验证

```bash
bash scripts/check.sh
bash scripts/check-desktop.sh
CLAVIS_BENCH_ROUNDS=250 bash scripts/check-realtime.sh
```

全量检查包含需要 Linux Unix 套接字和 Bubblewrap 隔离能力的用例。桌面脚本使用 Qt 软件渲染，实时脚本使用本机 WebSocket 与可控的模型和音频替身。两者都需要在实际桌面上补测设备与合成器的联动。
