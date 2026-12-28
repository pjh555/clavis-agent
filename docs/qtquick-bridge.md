# 在 Quickshell 中操作 Qt Quick 控件

桥接器只遍历宿主指定的可视子树。它需要运行在目标进程中，不能附加到其他 Qt 应用。示例使用 Qt 6.8 以上版本的 [AbstractButton.click()](https://doc.qt.io/qt-6/qml-qtquick-controls-abstractbutton.html#click-method) 和 Quickshell 的 [IpcHandler](https://quickshell.org/docs/v0.2.1/types/Quickshell.Io/IpcHandler/)。

## 运行示例

从仓库根目录启动演示窗口。脚本会把桥接器和演示窗口复制到同一个临时配置目录，退出时自动清理。演示期间请保持此终端运行。

```sh
bash examples/qtquick/run.sh
```

在同一桌面会话的另一个 Bash 终端中，进入仓库根目录，复制执行脚本打印的整行 `export CLAVIS_QS_PATH=…`，再检查只读树。每次启动都会生成新的目录。

```sh
qs ipc -p "$CLAVIS_QS_PATH" call clavisAgent request '{"version":1,"op":"capture","target":"settings"}'
```

点击窗口里的“允许操作 30 秒”，再运行下面的代码。程序按控件名称定位复选框，切换一次，并重新读取状态。

```python
from aif.desktop.runtime import DesktopRuntime

desktop = DesktopRuntime.linux()
view = desktop.observe("demo", backend="qtquick", target="settings")
if not view["ok"]:
    raise RuntimeError(view["error"])
tree = view["output"]
if not tree["writable"]:
    raise RuntimeError("请在演示窗口中开启临时授权后重新读取")
node = next(n for n in tree["nodes"] if n["object_name"] == "blur")
print(desktop.act("demo", snapshot_id=tree["snapshot_id"], node_id=node["id"], action="toggle"))
```

正常情况下，返回的 `dispatched` 和 `verified` 均为 `true`。每次执行动作前都要重新观察。普通按钮点击可能没有可观测的状态变化，此时 `verified` 为 `null`。超时后先观察最新状态，避免重复点击。

## 接入已有界面

将 `aif/desktop/qml` 中两个 QML 文件放进配置的 `agent` 目录。以下代码中，`settingsRoot` 是已存在的布局或控件 ID。为需要操作的控件设置易识别的 `objectName`。

```qml
import "./agent" as Agent

// 放在窗口内，每个 Quickshell 实例只注册一个 clavisAgent。
Agent.ClavisAgentBridge {
    id: bridge
    scene: settingsRoot
    targetName: "settings"
}
```

在受控子树外放置本地授权按钮，调用 `bridge.allowFor(30)`，或调用 `bridge.revoke()` 立即撤销。授权允许 1 至 120 秒，默认只读。隐藏场景或窗口、替换根控件和修改目标名会撤销授权。能访问此 Quickshell 实例 IPC 的本地进程均可读取公开节点，授权期间均能执行支持的动作。请仅导出允许这些进程操作的区域，排除授权按钮、付款、凭据和其他敏感界面。

| 控件 | 可用动作 |
| --- | --- |
| 按钮和可勾选控件 | `click`、`focus`，可勾选时还支持 `toggle` |
| 普通输入框和纯文本编辑区 | `focus`、`set_text`。只读、有校验器或输入掩码的控件仅允许聚焦 |
| Slider | `focus`、`set_value`，数值需在 `minimum` 和 `maximum` 之间 |
| 可纵向滚动的 Flickable | `scroll`，正数向下、负数向上，单位为 Qt 逻辑像素 |

输入框默认不返回正文。只有显式设置 `property bool agentExposeText: true` 的非敏感输入框才返回正文。密码模式、隐藏或敏感输入提示、`Accessible.passwordEdit` 和 `property bool agentPrivate: true` 标记的子树都会被跳过。普通标签和按钮文字可读，请自行标记包含隐私的标签。快照按窗口、父级裁剪和可见性过滤，不检测其他窗口遮挡。坐标相对 `scene`，只包含当前已实例化的控件。默认返回 300 个节点，上限为 1000，达到遍历预算时 `truncated` 会为 `true`。

## 复跑测试

```sh
QT_QPA_PLATFORM=offscreen QT_QUICK_BACKEND=software qmltestrunner -input tests/qtquick
```

测试使用实际 Qt Quick 控件，覆盖节点身份替换、临时授权、过期拒绝、敏感字段过滤、重放拒绝和六种动作。性能采样记录 25 次 300 节点的进程内捕获及 JSON 往返耗时。该测试不启动 Quickshell，要验证跨进程 IPC，请运行上面的演示。
