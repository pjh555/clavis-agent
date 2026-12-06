# Clavis Agent

从 Clavis Shell 拆出的本地桌面 Agent 后端，包含 AIF 运行时、能力注册表、
规划/执行引擎、工具权限、HTTP daemon 与全部单元测试。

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
```

## 依赖

Python 3.11+；依赖见 `pyproject.toml`。可选功能（文档/图像/Office）需要
`Pillow`、`opencv-python-headless`、`pypdf`、`reportlab`、`xlrd`、
`websockets`。
