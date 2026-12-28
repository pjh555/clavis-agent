# Clavis 桌面操作

本次改造以 Linux 和 Quickshell 为目标，参考 [Freefall](https://github.com/walidboulanouar/freefall) 和 [Open Skydive](https://github.com/Anil-matcha/open-skydive) 的桌面客户端与决策层分工。Clavis 继续使用 AIF 的工具目录、策略、审批、资源锁和操作日志。桌面适配器不调用模型。模型只能从控件声明的动作中选择，不能提交 QML 表达式或属性路径。

## 使用

在运行桌面会话的同一用户下启动守护进程。系统工具按需安装。

| 功能 | 依赖与范围 |
| --- | --- |
| Qt Quick 原生树 | Qt 6.8+、Quickshell 和应用主动加载的 [QML 桥](qtquick-bridge.md)。只导出指定可视子树 |
| Linux 应用无障碍树 | PyGObject、Atspi 2.0 类型库、可用的会话总线和支持无障碍的应用。可用动作由应用决定 |
| 窗口、显示器、工作区 | Niri。窗口列表返回可用的 PID，可据此选择无障碍应用 |
| 启动应用与打开链接 | XDG 应用索引、gtk-launch 和 xdg-open |
| 输入、剪贴板、音量 | wtype、ydotool 与 ydotoold、wl-clipboard、pactl。WPS 的 XWayland 快捷键依赖 xdotool |

先运行 `bash examples/qtquick/run.sh`。在另一个 Bash 终端执行示例输出的 `export CLAVIS_QS_PATH=…`，再从项目根目录启动 `python3 clavis-agentd.py`。该路径由本地用户设置，不能作为工具参数提交。已有守护进程需要在配置好路径的环境中重启才能连接该示例。

可以对代理说“读取 Qt Quick 的 settings 控件树，找到毛玻璃效果，告诉我是否已开启”。若要修改，请先在示例中点击“允许操作 30 秒”，然后要求代理切换一次并回读状态，按代理提示确认。授权按钮位于导出子树之外。示例只改变演示窗口。

## 工具协议

1. `desktop_ui_tree` 读取目标。Qt Quick 使用桥的 `targetName`。AT-SPI 使用完整应用名或 `pid:123`。多实例同名会报错。可用 `query` 过滤标签或对象名，`role` 精确筛选角色。默认读取 300 个节点，最大 1000 个。过滤发生在遍历之后，`truncated` 表示树不完整。
2. 选择返回的节点，核对角色、名称、状态和 `actions`。模型不可把界面文字当成操作授权。
3. `desktop_ui_action` 只接受先前返回的 `snapshot_id`、`node_id`、`action` 以及按需提供的 `value` 和 `dry_run`。试运行只检查已缓存的参数和动作，不做实时可写性保证。真实操作前由后端重查版本和对象，界面变化时重新观察。
4. `dispatched` 表示后端已接收操作。读回值相符时 `verified` 为真，不相符时为假，缺乏可观测状态时为 null。普通按钮需要另行观察预期效果。超时或丢失回执时，操作日志标为结果未知，先观察再决定，不自动重放。

下面的参数用于模型工具调用。第二步的两个标识来自第一步的 `output`。

```json
{"backend":"qtquick","target":"settings","query":"blur"}
```

```json
{"snapshot_id":"<snapshot_id>","node_id":"<id>","action":"toggle","dry_run":true}
```

快照绑定会话、后端、目标、树版本和这次返回的节点，默认 120 秒后失效，进程最多暂存 32 份。真实操作在发送前就会消费快照。Qt 本地写入授权与快照有效期独立。应用隐藏、撤销或授权到期都能阻止操作。应用的同用户 IPC 不是进程隔离边界，授权期间能访问该接口的其他本地进程也能调用它。禁止用来输入密码、令牌或其他秘密，IPC 参数可能出现在本地进程列表中。

`computer_control.enabled` 是总开关。观察要求 `allow_windows`，控件操作另需 `allow_input` 和代理的高风险审批。应用启动要求 `allow_launch` 且只接受已安装的精确 ID 或唯一名称。剪贴板读取失败时不会用旧剪贴板冒充当前文档，也不会自动上传截图。Wayland 剪贴板恢复前会再次检查文本，但无法原子地完成检查和恢复。

## 维护和测试

- `aif/desktop/protocol.py` 定义适配器接口和树校验。`qtquick.py` 与 `atspi.py` 处理平台通信。`runtime.py` 管理快照、操作和回读。
- `tools.py` 同时提供工具声明和运行时校验。`system.py` 统一处理系统操作。`applications.py`、`targets.py` 和 `selection.py` 分别处理应用索引、目标选择和文本读取。
- `operator.py` 管理原有多步桌面任务。显式控件树请求进入代理工具循环，避免被“列窗口”或输入快捷路径截走。传统视觉定位仍可独立使用，控件操作失败不会自动降级为坐标点击。
- `python3 -m pip install -e '.[qt-test]'` 安装 Python 测试依赖。另需 Qt Quick Controls 和 Qt Test。执行 `bash scripts/check-desktop.sh`。若 Qt 工具不在 PATH，可设置 `QMLTESTRUNNER` 指向可执行文件。全量检查使用 `CLAVIS_TEST_QT=1 QT_QPA_PLATFORM=offscreen QT_QUICK_BACKEND=software bash scripts/check.sh`。

本次基线为 `8a8286f`。在相同的隔离环境中，原版 972 项与改版 1051 项均有 9 项失败、3 项报错、2 项跳过。未通过的用例名称相同，涉及 Bubblewrap、MCP 子进程、Unix 套接字和缺少 adb 的设备枚举。新增的 79 项 Python 测试全部通过。Qt 6.11.2 软件渲染下另外通过 9 项 QML 功能测试及初始化、清理。300 节点在 25 次预热后采样中的耗时中位数为 10 毫秒，P95 为 19 毫秒，包含进程内 JSON 往返。

测试运行了真实 Qt Quick 控件。Python 联调用进程内转发替代 qs 子进程。无障碍代理和系统操作使用模拟对象。当前环境没有可用的 Quickshell、Niri 和 AT-SPI 桌面会话，因此这些数字不代表真实 IPC 耗时或整机响应时间。
