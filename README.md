# Clavis Agent

从 Clavis Shell 拆出的本地桌面 Agent 后端，包含 AIF 运行时、能力注册表、
规划/执行引擎、工具权限、HTTP daemon 与全部单元测试。

## 全双工实时会话

[启动和使用说明](docs/realtime.md) 包含语音插话、实时文字、窗口和控件树订阅、权限及验收步骤。服务默认关闭。将 `"realtime": {"enabled": true}` 合并到已有的 `~/.config/clavis/agent.json` 后重启守护进程，再运行 `python3 -m aif.realtime.client`。

输入 `/watch` 观察窗口，`/audio.start` 开始收音，`/stop` 中断本轮，`/quit` 断开。麦克风和桌面观察都需要主动开启。

## 桌面控件树

通过 `desktop_ui_tree` 观察应用，再用 `desktop_ui_action` 操作当前节点。支持接入桥的 Qt Quick 子树和 Linux AT-SPI 无障碍树，可按控件能力执行点击、聚焦、切换、编辑文本、设置数值和滚动。

- [桌面运行时、权限与测试](docs/desktop-runtime.md)
- [Qt Quick 接入示例](docs/qtquick-bridge.md)

在 Quickshell 桌面中执行 `bash examples/qtquick/run.sh` 启动独立示例。示例默认只读，点击窗口内的授权按钮可临时开放操作。

## 目录

```text
aif/          核心运行时（protocol、capability、cognitive、planning、terminal 等）
tests/        Python 单元测试
docs/         架构与重构记录
clavis-agentd.py  HTTP/daemon 入口
config_store.py   配置存取与迁移
*.py             评测与维护脚本
```

## 运行

```bash
python3 clavis-agentd.py
```

默认监听 `127.0.0.1:8765`，状态目录由环境变量或配置决定。API 需要
`X-Clavis-Token`（token 文件位于状态目录）。

## 测试

```bash
python3 -m unittest discover -s tests
bash scripts/check.sh
bash scripts/check-realtime.sh
```

## 依赖

Python 3.11+；依赖见 `pyproject.toml`。可选功能（文档/图像/Office）需要
`Pillow`、`opencv-python-headless`、`pypdf`、`reportlab`、`xlrd`、
`websockets`。
