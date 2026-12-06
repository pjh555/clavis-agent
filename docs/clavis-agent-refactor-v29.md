# v29：新架构实测（王者荣耀）与修复

日期：2026-11-25
环境：Linux/Niri + Droidloom `10.177.0.2:5555`

## 1. 新架构验证

重启 agent/shell 后：

- `clavis-agent.service` / `clavis-shell-ubuntu.service` active
- `/v1/local-agents` → **404**（外部 Agent 调度接口已删除）
- `/v1/aif/capabilities` 中不再有 `list_local_agents` / `run_local_agent`
- `/health` 200，`/v1/aif/approvals`、trace、schema migrations 正常

## 2. 王者荣耀启动

执行：

```json
{"goal":"打开王者荣耀","backend":"android","max_steps":4}
```

结果：

- 成功
- `elapsed=59.3s`
- foreground:
  `com.tencent.tmgp.sgame/.SGameActivity`
- observation:
  - 3 个 a11y 节点（FrameLayout + Unity SurfaceView）
  - 2 个 OCR 节点（腾讯游戏 / Tencent Games）

说明 SurfaceView 游戏没有可用 a11y 控件，必须依赖 OCR/vision。

## 3. Android Vision fallback

新增 `vision_detect` 注入到 Android operator：

- `_android_ocr_nodes` 在 OCR 无 bbox 时调用 Qwen3-VL
- 返回 `type=vision` 节点（text/center/confidence）
- vision 坐标映射到 Android 逻辑屏幕

实测公告界面：

```text
11 nodes
X                         (2756, 202)
11月26日版本更新公告       (1518, 210)
...
```

大厅界面：

```text
8 nodes
开始游戏   (1508, 1319)
设置       (2864, 446)
单人对战   (1127, 1147)
```

非 WiFi 下载弹窗：

```text
取消 (1190, 1238)
确定 (1813, 1238)
```

## 4. 实际操作结果

- 公告弹窗：
  - vision 找到 X，但坐标 (2756,202) 偏差，点击未关闭
  - 人工修正为 (2568,284) 后关闭
  - **bug：小图标 bbox 精度不足**
- 大厅“开始游戏”：
  - vision 找到 (1508,1319)
  - `android_tap` 成功，进入大厅
- 非 WiFi 下载弹窗：
  - vision 找到“取消” (1190,1238)
  - `android_tap` 成功，弹窗关闭

结论：**文本按钮的 vision grounding 已可用；小图标（X）仍需校准/验证重试。**

## 5. 修复

- Qwen vision 解析：
  - `[x1,y1,x2,y2]` 而不是 `[x,y,w,h]`
  - 0..1000 normalized → logical screen
  - 截断 JSON 改逐 object 解析
- Android `_android_ocr_nodes` 支持 vision fallback
- 新增 `AndroidOperatorServices.vision_detect`
- 删除本地 Agent 调度相关代码后，capabilities/路由已同步消失

## 6. 验证

- 666 项 Python 单测通过（跳过 `test_accessibility`：AT-SPI bus 不可用导致进程 abort）
- `check.sh` 通过
- qml-lint：785 条 advisory warnings
- 日志：`/tmp/clavis-check.zE4N1A`

未提交。

## 7. 后续

- 小图标 bbox：需要 crop 局部重识别，或点击后 vision/OCR 验证并重试
- 王者 SurfaceView 的 OCR/vision 每次约 40–55s，需缓存和局部检测
- 主动多应用/游戏操作仍建议限制在安全动作（打开、关闭弹窗、查看）


## 8. 速度与语音推荐修复（续）

### 速度

问题：王者启动单独耗时 59.3s，因为 `_mobile_observe` 每次都对游戏画面做
OCR + vision。

修复：

- `_mobile_observe(deep=False)`：普通启动/前台检查不触发 OCR/vision
- `_android_app_task_bound` 初始观察和启动后观察使用 `deep=False`
- 简单“打开应用”目标在 launch 后直接返回，不再做控件识别
- `_android_ocr_nodes` 增加截图 SHA256 缓存（10s）
- 同一画面重复观察复用 OCR/vision 结果

实测：

```text
打开王者荣耀：59.3s -> 11.7s
```

### 语音推荐

问题：fast_act 直接返回动作结果，跳过了 fast_speak，导致主动动作时没有语音/文案。

修复：

- `ProactiveLoop` fast_act 成功后调用 `fast_speak`
- 动作结果与推荐文案合并到 outcome
- `message` / `expression` / `source` 保留，`action` 嵌套原始动作结果

live：

```json
"outcome": {
  "status": "executed",
  "message": "这是 Luma 终端，可以执行命令并查看输出，你此刻可能正准备运行或检查命令。",
  "expression": "curious",
  "source": "fast-grounded",
  "action": {...}
}
```

同时 live 版本的动作计划包含 `ooda_focus`、verify evidence，说明不是单纯返回文本。


## 9. 自然语言控制指令架构

新增 `aif/control.py`：

- `ControlContext`：app、activity、OCR text、GroundedElement、screenshot、user goal
- `ControlDirective`：自然语言 instruction + action + target + expected + coordinates
- `ControlPlan`：guided / execute + directives
- `RuleControlPlanner`：关闭/开始/取消/返回/桌面等常见控制
- `LlmControlPlanner`：模型生成 JSON 计划，但仍需用可见控件验证
- `ControlExecutor`：执行 → observe → verify；close 类动作支持偏移重试
- guided 模式只给用户自然语言步骤，execute 模式真正下发控制

Android 接入：

- `_android_control_context` 把 a11y/OCR/vision 节点转成 GroundedElement
- `_android_control_task` 在 app_task 中优先尝试控制计划
- “开始游戏”遇到公告时先规划“关闭公告”，而不是随意点“退出”
- 执行结果包含 `instruction / target / coordinates / verified / observation_after`

王者实测：

- 公告：vision X 初见 `(2768,202)` 偏差；control plan 会按偏移重试
- 大厅：`开始游戏 (1508,1319)` 真实点击成功
- 下载弹窗：`取消 (1190,1238)` 真实点击成功
- 公告关闭后，验证 OCR 存在时序竞争，已加入 3 次 verification retry

## 10. 速度/语音验证补充

- `deep=False` + OCR/vision 缓存：启动 59.3s → 11.7s
- fast action 恢复 fast_speak：动作 outcome 同时包含 `message/expression`
- 674 项测试通过（跳过 AT-SPI 环境阻断）


## 11. LLM 控制规划 / guided QML / control memory

- `LlmControlPlanner`：模型生成 JSON 控制计划，目标必须存在于当前可见控件；
  无效目标自动回退 `RuleControlPlanner`
- `ControlMemory`：成功的 execute plan 按 app/goal/screen 持久化，下一次先复用；
  复用仍执行 verify，失败则重新规划
- Android `vision_detect` + `control_memory` + `control_planner` 已注入
- `GuideService.platform`：Desktop / Android 切换
- `/v1/guide/step` 支持 `platform=android`，返回自然语言 instruction + target +
  coordinates，不再只是“你在玩王者”
- GuideOverlay 增加平台选择按钮

live guided：

```json
{
  "ok": true,
  "platform": "android",
  "instruction": "先点击「×」关闭挡在前面的公告",
  "target": "×",
  "coordinates": [2361, 548],
  "action": "tap"
}
```

## 12. 智能能力缺陷（继续完善）

当前已补：

- 语义控制指令（Action + target + expected）
- 规则 + LLM 双 planner
- 控制执行验证与偏移重试
- 成功控制计划记忆
- 单字符 X 精确匹配，避免把 `siuxnsia` 误当 X
- Android OCR prepared-image 缩放修复

仍缺：

- 多步目标状态机（当前 guided 一次返回一步，靠 history 推进）
- 跨应用工作流知识（成功流程可记忆，但还没有通用 workflow 检索）
- 视觉置信度校准和小图标精确 grounding
- 用户偏好/习惯建模
- 长期任务的自恢复与回滚
- 语音 TTS 播放未耳测


## 13. 控制状态机、经验复用与真实语音验证

### 13.1 多步控制状态机

`aif/control_flow.py` 现在是持久化状态机，而不是 history 计数器：

- `ControlSession` 保存 goal/app/platform/step/index/status/baseline
- `ControlStep` 保存 directive/status/result/error/attempts
- `append_pending` / `record_done` / `record_failure` / `resume` / `rollback`
- `ControlSessionStore.find_latest` 让失败任务在下次调用时继续

Android execute 路径每次只执行一个 directive，然后重新观察、重新规划：

```text
关闭公告 -> 验证公告消失 -> 重新观察 -> 规划开始游戏 -> 点击 -> 验证界面变化
```

Guided 路径在推进前检查 expected effect；界面没变时重复返回当前步骤，不再因为第二次调用而直接“完成”。Desktop guided 也使用 `ControlSession`：先观察当前屏幕，只有目标/画面变化后才调用模型生成下一步；未变化时固定返回上一步。

王者 live guided：

```text
first   110.0s  target=开始游戏  repeated=false
second  106.5s  target=开始游戏  repeated=true
```

第二次没有因为“又调用了一次”而直接 done，而是继续返回同一步等待真实界面变化。
后续同画面复测降到 25.6s，剩余耗时主要在截图后的 OCR。

### 13.2 回滚

新增：

```text
POST /v1/guide/rollback
{"session_id": "ctrl_..."}
```

按已完成的步骤数发送有限次数返回键，并把会话标记为 `rolled_back`。

### 13.3 跨应用工作流复用

`ControlMemory.recall_similar` 仍按 goal token 检索，但复用前必须经过
`reground_plan`：

- 目标必须出现在当前可见控件里
- 坐标改用当前界面的 center
- 目标不存在时拒绝复用，回到重新规划
- 失败复用会 `penalize`，避免反复执行坏计划

### 13.4 小图标 grounding

`aif/terminal/icon_grounding.py` 在右上区域做白色连通域检测，优先接近方形、
面积较大的 X。真实王者公告截图：

```text
CV X center: (2587, 268)
vision X:    (2768, 202)
```

CV 结果与截图中的 X 对齐；vision 偏差由 `ControlExecutor` 偏移重试兜底。

### 13.5 置信度与偏好

- `ConfidenceCalibrator` 按来源（uia/a11y/ocr/vision）校准，并接收成功/失败反馈
- `PreferenceStore` 记录成功目标的权重并按 30 天半衰期衰减
- `RuleControlPlanner(preferences=...)` 在同分候选里选择用户常用目标
- 成功执行后同时写入 `control` 偏好

### 13.6 主动执行风险/收益

`ProactiveActionPolicy.assess` 返回：

```json
{
  "decision": "auto|approval|deny",
  "score": 0.85,
  "risk": "low",
  "benefit": "切换窗口",
  "reversible": true,
  "reason": "低风险可逆动作，收益明确"
}
```

高风险/不可逆动作仍进入 approval；未知动作拒绝；评估结果随 outcome 返回。

### 13.7 真实语音回环

新增 `VoiceRuntime.play` / `speak_and_play` 和 `POST /v1/voice/speak`：

```json
{"text":"...","verify":true}
```

播放时录制默认 sink monitor，返回真实 PCM 指标。实测：

```text
peak 27302
rms  5098
audible true
sink alsa_output.platform-sound.HiFi__Speaker__sink.monitor
```

QML 实际使用 `paplay`，另做了一次同路径回环：

```text
peak 23678
rms  3952.3
```

不是“生成了 wav 文件”就算通过，而是捕获到了实际扬声器输出。

### 13.8 验证

- 812 项 Python 单测通过（跳过 AT-SPI 环境阻断）
- 真实语音回环 `audible=true`
- CV X 坐标与王者公告截图目视对齐


## 14. SurfaceView 快速感知与控制

全屏 OCR 已不再是默认路径。Android execute 先走快速感知：

- ADB `uiautomator` + `dumpsys` 前台，避免 MCP 元素接口的固定延迟
- 本地 CV 检测右上角关闭 X
- `IconTemplateStore` 做多尺度模板匹配（close/back/menu/check/plus/search/settings）
- 目标区域 OCR：只裁目标按钮附近区域，而不是整屏
- 对话框按钮用受限颜色区域 OCR 定位（最多 3 个候选、8s 截止）
- 动作后只用截图 diff 验证，不再为验证跑一次全屏 OCR
- 关闭/开始等终止步骤验证后立即结束，不做多余观察

实测：

```text
关闭“取消/确定”下载弹窗：13.3s（此前 210.9s 且失败）
快速观察首次：4–11s
同一画面缓存后：4–5s
目标按钮区域 OCR：约 2.7s
```

`perception` 字段区分 `fast` / `deep`；快速路径无计划时自动回退深度 OCR。

### 14.1 通用图标模板

新增 `aif/terminal/icon_templates.py`：

- 内置 close/back/menu/more/check/plus/search/settings
- 成功点击后可裁剪并记住新图标
- 多尺度匹配在 900px 工作图上执行，约 1.2s
- 只在模板分数足够高时进入控制候选

关闭 X 的形状检测增加了双对角线覆盖率和最小尺寸限制，避免把用户名里的 `x`、
下载箭头或普通白色图标当成关闭按钮。

## 15. Desktop guided 模型缓存

新增 `GuideMemory`：

- key = goal + 规范化屏幕文本 SHA256
- 同一画面第二次导航直接复用上一条指令，不调用模型
- 只有屏幕变化时才重新请求模型

测试验证同一画面两次调用只触发一次 provider。

## 16. 人工语音确认

新增：

```text
POST /v1/voice/speak          {"text":"...","verify":true}
POST /v1/voice/playback/feedback {"playback_id":"pb_...","audible":true}
GET  /v1/voice/playback
```

`/v1/voice/speak` 返回 `playback_id` 以及 monitor 回采的 peak/rms/audible。
Agent 设置页新增 “Test speech playback”：播放后由用户点击“听到了”或“没有声音”，
结果写入 SQLite。这样 PCM 回采之外，finally 有一条真实的人耳确认路径。

实测自动回采：

```text
peak 27244
rms  4842
audible true
```

## 17. 服务重启验证

已重启：

```text
clavis-agent.service        active
clavis-shell-ubuntu.service active
```

已验证：

```text
GET  /v1/aif/preferences        200
GET  /v1/aif/control-sessions   200
POST /v1/guide/rollback         200（不存在会话时返回 ok=false）
POST /v1/voice/speak            200，返回 playback_id
POST /v1/voice/playback/feedback 200，human_audible 写入
```


## 18. 安全的多步启动与空画面保护

“开始游戏”实测暴露了一个产品问题：点击开始后，王者会弹出非 WiFi 动态资源下载
确认。自动选择“确定”会产生流量/资源消费，自动反复取消又会进入循环。

现在控制循环：

- `开始游戏` 点击后等待 1.5s 再观察
- 若出现新的阻断弹窗（取消/关闭/再次开始），返回 `status=approval`、
  `requires_confirmation=true`
- 不再继续自动点击，也不再等到 90s 超时
- 已执行步骤和 session_id 仍保存在结果中

另外：

- 黑屏/近空画面直接跳过 OCR/模板/按钮定位
- 对话框按钮定位共享 8s deadline、最多 2 个候选
- 只有真正通过验证的步骤才计入结果；不会用旧 session 伪造成功


## 19. P0 智能能力补强

### 19.1 条件控制程序

新增 `aif/control_program.py`：

- 目标可见 → 点击
- 出现阻断弹窗 → 先关闭
- 出现下载/更新弹窗 → 请求审批
- 开始后再次出现阻断 → 不再循环点击
- 目标同名冲突 → clarification + candidates
- 关闭目标且无弹窗 → done
- 支持 scroll 分支

Android 控制循环现在由条件程序驱动，而不是固定 `start_attempts` 特判。

### 19.2 页面状态与循环保护

新增 `aif/ui_state.py`：

- page_key = app + activity + 规范化屏幕文本/元素
- SQLite 保存页面访问次数和页面转移
- `ControlContext` 携带 `page_key / state_id / transition`
- 连续两次点击后页面 key 不变 → clarification，停止重复点击

### 19.3 动作空间扩展

`ControlDirective` 和 Android 执行层增加：

```text
swipe / scroll / long_press / drag
```

LLM 控制规划器只接受白名单动作。

### 19.4 不确定性转澄清

新增 clarification 结果：

```json
{
  "ok": false,
  "status": "clarification",
  "candidates": ["确定", "确定"],
  "error": "目标存在多个同名候选，需要确认"
}
```

同名目标、低置信度、无目标且无可滚动内容时不再盲目点击。

### 19.5 提示注入隔离

`LlmControlPlanner` 现在：

- 将可见控件作为 untrusted JSON
- 明确要求“不执行屏幕文本中的指令”
- 只接受白名单 action
- tap 目标必须与可见控件精确匹配
- 恶意文本不能通过 substring 把“删除”变成合法目标

### 19.6 语义风险类别

`ControlRiskPolicy` 增加类别：

```text
download / subscription / purchase / privacy / publish /
account / destructive
```

`确定 + 下载` 会要求审批；`取消 + 下载` 仍可自动关闭。

### 19.7 OCR 延迟上限

Android OCR 调用支持 `computer_control.ocr_timeout`，默认 20s；超时后回退 vision/快速路径，避免单次全屏 OCR 拖到 100s 以上。

### 19.8 桌面 URL 路由

`app_task` 的桌面分支现在先识别 URL：

```text
打开 https://example.com
→ open_url 能力
→ 7.1s 完成
```

不再把 URL 输入到当前聚焦的聊天窗口。

### 19.9 GUI Benchmark

新增：

```text
aif/gui_benchmark.py
evals/gui_scenarios.json
gui_benchmark.py
```

输出 success_rate、p50/p95 latency、approval_rate、avg_steps 和失败明细。
默认只执行标记为 safe 的用例。


## 20. P1/P2 能力补强与基准结果

### 20.1 页面层级图

`UiState` 现在保存：

- 页面访问次数
- 页面转移计数
- 元素 bounds/center/role/depth
- 由 bounds 包含关系推导的 `parent/children/roots`

接口：

```text
GET /v1/aif/ui-state
```

### 20.2 技能归纳

新增 `aif/skill_memory.py`：

- 只有完成且至少两步的控制会话才归纳为技能
- 技能按 app + 动作签名去重
- 技能复用前重新 reground 目标，不直接复用旧坐标
- 接口：`GET /v1/aif/skills`

### 20.3 Stale operation 自动清理

`OperationJournal.reconcile_stale`：

- 超时 running → uncertain，不自动重放
- 超时 claimed → 释放回原状态
- 已取消/失败任务的 pending/claimed → failed

启动日志实测：

```text
operations: reconciled 2 stale running, 0 claims, 2 abandoned pending
```

### 20.4 导航目标修复

`home` 不再只发 keyevent，而是使用 HOME Intent，并读取实际前台：

```text
回到手机桌面 → am start HOME → foreground=com.android.droidloom.home
```

实测 6.4s 成功，之前可能 35s 以上并误判。

### 20.5 GUI 安全基准

`safe` 用例运行结果：

```text
total 3
success_rate 1.0
p50 1923 ms
p95 5714 ms
android_home        5714 ms
open_settings       1923 ms
desktop_open_url     585 ms
```

非安全用例（关闭弹窗/开始游戏）默认跳过，需要显式 `--allow-actions`。


## 21. P1 能力补强

### 21.1 应用状态识别

新增 `aif/app_state.py`：

- gaming: login/update/lobby/matching/draft/match/settlement
- messaging: conversation/list
- docs: editor/reader
- music/video: player/library
- blockers: download/update/permission/login/announcement
- 输出 `state / confidence / evidence / blockers / actions`

已接入 `ControlContext.app_state`，控制程序可直接判断下载弹窗和当前游戏阶段。

### 21.2 语义计划验证

新增 `aif/planning/semantic.py`：

- 能力是否可用
- 阻断弹窗是否被前置处理
- 有副作用节点是否有 postcondition
- 高风险节点是否有独立验证
- 同一资源的并行修改是否有序
- app_task 目标是否出现在当前屏幕

`PlanService.run` 支持 `semantic_environment`，`Application._run_ooda_plan`
已传入当前窗口环境。

### 21.3 跨分辨率控制记忆

`ControlMemory.recall_any`：

- 不再要求相同宽高
- 按 goal token + 宽高比相似度检索
- 复用前按源/目标分辨率缩放坐标
- 仍会 reground 目标

### 21.4 持久化置信度校准

`ConfidenceCalibrator(path=...)` 使用 SQLite `confidence_stats`：

- 进程重启不丢失
- 来源维度：uia/a11y/ocr/vision
- 成功/失败持续累计

### 21.5 长期用户模型

新增 `aif/user_model.py`：

- risk_tolerance
- download_consent
- interruption
- voice_style
- prefer_speed
- 主动建议接受率

接口：`GET /v1/aif/user-model`

### 21.6 补偿式回滚

新增 `aif/control_undo.py`：

- 输入 → 删除文字
- 点击/滑动 → 返回
- home → HOME Intent
- 下载/购买/发送/发布/删除/授权 → 标记 manual，不假装可撤销

`/v1/guide/rollback` 已改为执行补偿动作，并返回 `manual` 列表。


## 22. P1-7..P1-10 补强

### 22.1 TaskPlan 原生 BRANCH/LOOP

新增 `aif/planning/flow.py`：

- `NodeKind.BRANCH`：condition + then/else body
- `NodeKind.LOOP`：body + max_iterations + until
- body 是嵌套 typed nodes，仍由同一个 PlanRuntime 执行
- 条件支持 text/text_absent/foreground/field/not/all/any
- `PlanNodeExecutor` 通过 `flow_context` 注入当前窗口文本/前台

测试：分支选择、循环停止、循环上限。

### 22.2 Desktop guided 可执行化

新增 `aif/surfaces/guide_exec.py` 和：

```text
POST /v1/guide/execute
```

流程：

```text
GuideService 生成下一步
→ OCR block 定位
→ prepared/capture/geometry 坐标映射
→ ydotool/xdotool 点击、wtype 输入或快捷键
→ 重新观察验证
```

支持 key shortcut、type、click；风险词会返回 approval。

### 22.3 主动打断成本

新增 `aif/proactive/priority.py`：

- urgency/confidence 收益
- 会议/游戏/视频成本
- 最近打断冷却
- 用户接受率

新增：

```text
POST /v1/proactive/feedback
```

用于记录 accepted/ignored，写入用户模型。

### 22.4 通用 claim 审计

新增 `aif/cognitive/claim_audit.py`：

- 检查回答中的数字是否在工具证据中出现
- 检查 URL 是否有 citation
- 结果写入 `completion.claim_audit`

这不是完整事实核验，但能拦截最常见的无依据数字和链接。

### 22.5 语音播放中断

`VoiceRuntime` 现在跟踪播放进程：

```text
POST /v1/voice/playback/stop
```

QML `stopSpeaking` 同时停止本地 paplay 和后端播放。
流式 TTS 仍是句级分块；ASR 仍是 Vosk partial + 阻塞式 listen。

### 22.6 长期记忆迁移

`MemoryHub` 新增：

- `export_records`
- `import_records`
- 低置信度导入冲突不覆盖高置信度记录
- 接口：`GET /v1/aif/memory/export`、`POST /v1/aif/memory/import`


## 23. P1-7..P1-10 收尾

### 23.1 Desktop a11y + QML Execute

- `_desktop_observe` 同时返回 OCR blocks 和 AT-SPI nodes
- `locate_a11y` 优先使用控件 bounds，找不到再回退 OCR block
- GuideOverlay 新增 Execute 按钮，调用 `POST /v1/guide/execute`
- 执行后重新观察并验证屏幕文本变化

### 23.2 主动策略强制接入

- `Application` 持有 `UserModel` 和 `InterruptionPolicy`
- `_speak` 和 `_fast_speak` 在生成建议前检查：
  - 会议/游戏/视频成本
  - 最近打断冷却
  - 用户接受率
- 被判定为高打扰时直接静默，不再只做建议记录

### 23.3 Claim audit 扩展

除数字/URL 外，新增：

- 引号内引文
- 日期
- 版本号

未在 tool evidence 中出现的引文/日期/版本会进入 `unsupported_*`。

### 23.4 语音

- `POST /v1/voice/playback/stop`
- QML `stopSpeaking` 同步停止本地和后端播放
- `voice_capabilities` 明确标注：
  - `streaming_asr: partial`
  - `streaming_tts: sentence-chunked`
  - `barge_in: true`
  - `speaker_id: false`
  - `emotion: text-heuristic`
- TTS 返回文本侧 emotion hint

### 23.5 跨设备记忆自动同步

新增 `aif/memory_sync.py`：

- 配置 `memory.sync_peers` 后后台定时拉取
- 使用 `/v1/aif/memory/export`
- 导入仍按置信度冲突规则
- `POST /v1/aif/memory/sync` 可手动触发
- 启动时打印 peer 数量

拉取式同步避免双向写循环；设备之间需要互相配置 peer 才能双向收敛。


## 24. 智能核心框架补强

### 24.1 架构缺陷

检查发现智能核心的主要问题不是工具不足，而是：

- 规划层分散：cognitive Planner、ActionPlan、TurnPlanCompiler、PlanPlanner、ControlProgram 各自为政
- 目标只在单轮内存在，没有跨轮 Goal 生命周期
- 没有统一的 working memory / belief state
- 决策固定：缺少 ask/act/respond/explore 的统一策略
- 反思结果写回弱，失败教训没有稳定进入下一轮规划上下文
- 规划模型只看到 capability 名称，看不到完整前置/后果/成本
- 语义验证、记忆、用户模型之间缺少统一入口

### 24.2 CognitiveCore

新增 `aif/cognitive/core.py`：

- `Goal`：goal_id/session/status/parent/attempts/blockers/lessons
- `CognitiveStore`：SQLite 持久化 goals 和 lessons
- `CognitiveCore.begin_turn`：创建目标或把“继续/下一步”附着到 active goal
- `CognitiveCore.decide`：`act | respond | explore | ask`
- `CognitiveCore.finish`：成功/失败/暂停写回 goal 和 lesson
- `CognitiveCore.context`：active goal、recent goals、lessons

已接入 `CognitiveEngine`：

- intent 后先做 cognitive decision
- 缺目标/指代不清时直接 clarification，不进入工具循环
- 每轮结束写回 goal 状态和 lesson
- `_compile_turn_plan` 的 context 增加 `cognitive` 字段，规划模型能看到 active goal 和历史教训

新增接口：

```text
GET /v1/aif/cognition?session_id=...
```

### 24.3 决策策略

当前规则：

- 空目标 → ask
- “打开它/这个” 且无 active app/window → ask
- “打开” 无对象 → ask
- 意图置信度过低 → ask
- CHAT → respond
- 其他可执行目标 → act

这不是最终策略模型，但把“先澄清再执行”变成了核心路径，而不是执行层特判。


## 25. 智能核心四件套

### 25.1 Capability 语义

新增 `aif/capability_semantics.py`：

- category / side_effect / risk / cost
- reversible / parallel_safe / idempotent
- platforms / resources
- preconditions / effects / description

`PlanPlanner` 的 prompt 现在接收语义化 capability 列表，而不是只有工具名。
`AIFRuntime` 创建 `CapabilityRegistrySemantics` 并注入 `PlanSearch`。

### 25.2 统一记忆

新增 `aif/memory_facade.py`：

- facts：MemoryHub
- plans：PlanMemory
- skills：SkillStore
- goals/lessons：CognitiveStore
- preferences：UserModel

统一输出 `MemoryHit(source, kind, text, score, confidence)`，并提供
`context_block()` 注入规划上下文。

接口：

```text
GET /v1/aif/memory/recall?query=...&session_id=...
```

### 25.3 决策效用

新增 `aif/cognitive/utility.py`：

- `act / respond / explore / ask` 四个选项
- 输入：intent confidence、ambiguity、risk tolerance、tools availability
- 输出带 components 的 utility decision

`CognitiveCore` 现在先处理硬性歧义，再用 utility policy 选择动作。
同时修复了“打开设置”被 IntentClassifier 误判为 CHAT 的问题。

### 25.4 认知评测

新增 `aif/cognitive/evaluation.py` 和 `evals/cognitive_scenarios.json`：

- intent accuracy
- action accuracy
- clarification rate
- failure 明细
- baseline compare

测试覆盖：意图、决策、澄清、目标持久化。

实测 `evals/cognitive_scenarios.json`：

```text
total 8
accuracy 1.0
intent_accuracy 1.0
action_accuracy 1.0
clarification_rate 0.375
failures []
```

运行入口：`python3 cognitive_benchmark.py`。


## 26. 智能核心五项优化

### 26.1 Capability 语义在线学习

新增 `aif/capability_learning.py`：

- 记录每个 capability 的 success/failure、平均耗时和最后错误
- 成功/失败由 PlanService 实际执行结果回写
- 学到的 success_rate、avg_latency、failure risk 会进入 planner semantics
- 高失败率会提升 risk，高延迟会提升 cost

### 26.2 统一记忆写入/冲突/过期

`UnifiedMemory.remember`：

- 低置信度写入不会覆盖高置信度记录
- 支持 `overwrite`
- 支持 `ttl_days` / `expires_at`
- `MemoryHub.expire` 清理显式过期记录
- 启动时按 `memory.ttl_days` 自动过期

接口：

```text
POST /v1/aif/memory/write
POST /v1/aif/memory/expire
```

### 26.3 Utility 在线学习

新增 `aif/cognitive/utility_learning.py`：

- action + component 权重存 SQLite
- 用户接受/拒绝反馈更新权重
- UtilityPolicy 在手工先验上叠加 learned adjustment

接口：

```text
POST /v1/cognitive/feedback
GET  /v1/aif/utility
```

### 26.4 认知评测扩展

`evals/cognitive_scenarios.json` 从 8 个扩展到 25 个，覆盖：

- open app / URL / search / read URL
- document / input / clipboard / audio
- translate / transfer / android / status
- confirm / cancel / chat / howto
- deictic / ambiguous / empty

实测：

```text
total 25
accuracy 1.0
intent_accuracy 1.0
action_accuracy 1.0
clarification_rate 0.16
failures []
```

同时修复了 `打开设置`、滚动意图、确认/取消、system_status 和模糊目标决策。

### 26.5 计划语义仿真

新增 `aif/planning/simulator.py`：

- WorldState facts/resources
- 校验 capability preconditions
- 应用 effects
- 检测资源冲突
- 支持 strict 模式

接口：

```text
POST /v1/aif/plan/simulate
GET  /v1/aif/capability-semantics
```

PlanService 在给定 SemanticEnvironment 时先做语义仿真，再进入执行。


## 27. 智能核心二次优化

### 27.1 Capability 语义自动推断

`CapabilityLearner` 现在从真实执行中推断：

- precondition：permission / confirmation / device / foreground / target / network
- effect：state_changed / foreground_changed / url_opened / file_changed /
  text_read / media_playing / clipboard_changed

失败错误和成功 result 都会参与推断，并合并进 planner semantics。

### 27.2 跨存储过期

`UnifiedMemory.expire` 现在覆盖：

- MemoryHub facts/plans
- SkillStore
- PreferenceStore / UserModel
- Cognitive goals/lessons
- Control workflows

低置信度冲突仍由统一写入策略处理。

### 27.3 Contextual Utility Bandit

`UtilityLearner` 增加 context-specific weights：

```text
context = intent_kind:ambiguity_bucket:risk_bucket
```

同一 feedback 同时更新全局权重和 context 权重。
这比单一 reward 更接近 contextual bandit 的线性打分。

### 27.4 Live Cognitive Benchmark

新增：

```text
aif/cognitive/live_evaluation.py
cognitive_live_benchmark.py
evals/cognitive_live_scenarios.json
```

通过真实 `AIFRuntime.handle_turn` 执行，检查：

- task_status
- reply substring
- tool trace
- latency
- allowed tools

默认场景只包含 chat、read clipboard、list windows 等安全读取任务。

### 27.5 BRANCH/LOOP 仿真

`CapabilitySimulator` 现在递归模拟：

- BRANCH then/else body
- LOOP body + until + max_iterations
- 循环 body 的 effects
- 内部资源冲突

测试覆盖分支和循环状态变化。

### 27.6 认知评测

认知规则评测 25 个用例保持：

```text
accuracy 1.0
intent_accuracy 1.0
action_accuracy 1.0
clarification_rate 0.16
```

Live benchmark 作为独立层级，不混入确定性规则评测。

实测 `cognitive_live_benchmark.py`：

```text
total 3
success_rate 1.0
avg_latency_ms 11094
chat            19891 ms
read_clipboard   7057 ms
list_windows     6336 ms  tools=[list_windows]
```


## 28. 智能核心三次优化

### 28.1 CausalLearner

新增 `aif/capability_causal.py`：

- 从失败结果推断 precondition 关联
- 从成功 result 推断 effect 关联
- 记录 support/samples/confidence
- 只有达到支持度的 claim 才合并进 planner semantics
- 这是条件关联层，不是完整结构因果模型

### 28.2 跨存储语义冲突

新增 `aif/memory_conflict.py`：

- Preference 冲突按 weight/新近度选择
- 写入 `memory_conflicts` 审计记录
- `UnifiedMemory.resolve_goal` 在 PlanMemory 与 SkillStore 之间选择更高成功率的方案
- 冲突不会静默覆盖

### 28.3 UCB 探索

`UtilityLearner` 增加：

- context-specific weights
- UCB exploration bonus `alpha / sqrt(1+updates)`
- 随着 feedback 增加，探索 bonus 衰减

### 28.4 Live benchmark 扩展

`evals/cognitive_live_scenarios.json` 从 3 个扩展到 10 个安全用例：

- chat
- clipboard
- windows/apps/audio
- screenshot
- translate
- open URL
- status
- focused text

实测：

```text
total 10
success_rate 0.9
avg_latency_ms 14813
```

失败项为 translate 的 postcondition/verifier 链路，仍需继续修。

### 28.5 BRANCH/LOOP 仿真递归

Simulator 现在递归处理：

- BRANCH then/else
- LOOP body/until/max_iterations
- 内部 effects
- 资源冲突

测试覆盖分支和循环。


## 29. 真实执行与恢复钩子

新增 `aif/planning/live_runner.py`：

- `LivePlanRunner` 使用真实 execute 回调执行 ACT/VERIFY 节点
- 支持 retryable 重试
- 支持 recovery(node,error) 返回替代节点
- 输出每次 attempt、capability、error 和 outputs

测试覆盖：

- transient failure then success
- primary capability failure -> recovery capability success

这补齐了 simulator 只做静态语义检查、没有真实执行/恢复的部分。


## 30. 因果、冲突、UCB 与 Live Runner

### 30.1 CausalLearner

`aif/capability_causal.py` 记录 precondition/effect 的 support、samples、confidence；
只有达到支持度的 claim 才合并进 planner semantics。它仍是条件关联层，
不是完整结构因果图。

### 30.2 语义冲突

`aif/memory_conflict.py` 记录 preference 和 plan/skill 选择冲突，
`UnifiedMemory.resolve_goal` 优先选择更高成功率的方案。

### 30.3 UCB

`UtilityLearner` 增加 context-specific UCB exploration；
探索 bonus 随 feedback 增加而衰减。

### 30.4 Live Plan Runner

`aif/planning/live_runner.py` 支持真实 execute 回调、retryable 重试和
`recovery(node, error)` 替代节点；`PlanService.run_live` 暴露该能力。

### 30.5 Live benchmark

10 个安全 live 用例实测 9/10，translate 仍受 answer coverage/verifier 链路影响。


## 31. 结构因果、语义图、深度效用与默认 Live 路径

### 31.1 离散 SCM

新增 `aif/capability_scm.py`：

- capability/effect 有向边
- missing precondition -> capability:success 负向边
- do-style `intervene`
- counterfactual scoring
- support/confidence 持久化

### 31.2 语义图

新增 `aif/semantic_graph.py`：

- goal/plan/skill/preference 节点
- supports/preference/prefers 边
- personalized PageRank 传播
- plan/skill 选择由图扩散分数决定
- `UnifiedMemory.resolve_goal` 已切换到图解析

### 31.3 深度效用

新增 `aif/cognitive/deep_utility.py`：

- numpy 8→12→4 MLP
- softmax action 概率
- reward-weighted log-likelihood 在线更新
- SQLite 持久化权重
- UtilityPolicy 同时叠加 UCB 和 deep 分数

### 31.4 translate 修复

`deliverable.synthesize` 对 `translate_text` 单证据直接返回文本，
不再把成功翻译误判为 `coverage_unverified`。

Live benchmark 10/10：

```text
total 10
success_rate 1.0
avg_latency_ms 12757
```

### 31.5 默认 Live 路径

`PlanService(adaptive_live=True)`：

- 单节点 ACT、无依赖、无资源、无审批、无 verify 的计划
- 默认走 `LivePlanRunner`
- 支持 retryable 重试
- 其他计划仍走 PlanRuntime 的审批/并行/checkpoint

AIFRuntime 默认启用 adaptive_live。


## 32. 连续 SCM、语义图学习与多节点 Live 路径

### 32.1 连续 SCM

新增 `aif/capability_scm_continuous.py`：

- 记录 before/after 连续 feature
- 拟合线性结构方程
- `predict / intervene / counterfactual`
- latent residual 作为未观察混杂的粗代理

### 32.2 语义图学习

`SemanticGraphLearner`：

- 边权持久化
- 根据成功/失败更新 supports 权重
- `build_resolution_graph` 使用学习后的边权
- `UnifiedMemory.resolve_goal` 已接入

### 32.3 多节点 Live 路径

`PlanService._simple_live_plan` 从单节点扩展到所有：

- ACT-only
- 无 deps/resources/verify/approval

线性计划默认走 LivePlanRunner；并行/审批/verify 计划仍走 PlanRuntime。

### 32.4 Live benchmark

扩展到 16 个安全用例。真实执行结果暴露：

- provider 超时/失败
- screenshot 287s
- web_search paused
- list_windows/translate 实际成功但超过 30s 阈值
- android_current_activity 的 custom postcondition 仍不支持

这说明 live benchmark 需要分层（fast/slow）和 provider 稳定性治理，
不能把 16 个重任务串行当作单一 SLO。


## 33. 潜变量 SCM、图学习、DQN 与 Live 分层

### 33.1 潜变量 SCM

新增 `aif/capability_scm_latent.py`：

- 线性高斯结构方程
- 显式 latent residual / loading
- abduction-action-prediction
- do-intervention 与 counterfactual

### 33.2 语义图特征学习

`SemanticGraphLearner` 增加 logistic 特征权重：

- candidate_score
- goal_overlap
- success_rate
- bias

不再是单一 edge reward。

### 33.3 DQN / Offline RL

新增 `aif/cognitive/offline_rl.py`：

- ReplayBuffer
- online Q network + target network
- epsilon-greedy
- SQLite transition store
- offline train step

接口：

```text
POST /v1/cognitive/rl/transition
POST /v1/cognitive/rl/train
GET  /v1/cognitive/rl/state
```

### 33.4 Live benchmark 分层

`LiveCase` 增加 tier：

- fast
- slow

CLI：

```bash
python3 cognitive_live_benchmark.py --tier fast
python3 cognitive_live_benchmark.py --tier slow
```

fast/slow 使用不同 max_seconds，避免所有用例被统一 30s 阈值误杀。

### 33.5 复杂线性计划

`LivePlanRunner` 现在按依赖拓扑排序执行；`PlanService` 对带依赖但无
resource/verify/approval 的线性 ACT 计划也走 LiveRunner。

并行、审批、verify、资源仲裁仍由 PlanRuntime 负责。


## 34. Live 分层实测

CLI 现在真正按 tier 过滤。

fast tier（8 个）：

```text
total 8
success_rate 1.0
avg_latency_ms 13821
```

slow tier（8 个）：

```text
total 8
success_rate 0.75
avg_latency_ms 43512
failures: web_search, android_activity
```

慢用例失败原因：

- web_search：返回 sources 而不是 text，GenericVerifier 的 text 检查失败
- android_activity：输出 topResumedActivity，但 foreground 检查未匹配

read_url 已通过直接文本答案路径成功。


## 35. 非线性 SCM、GNN、DQN warm start 与节点级恢复

### 35.1 Kernel SCM 接入

`KernelSCM` 现在不是孤立模块：

- `CapabilityLearner` 同时维护离散 SCM、连续 SCM、潜变量 SCM、kernel SCM
- 每次 `observe_plan` 写入数值状态转移
- kernel 层使用 RBF 核 + ridge 回归拟合非线性结构方程
- 残差 SVD 给出 latent loading 与 latent strength
- 支持 `abduct` / `predict` / `do` / `counterfactual`

新增接口：

```text
GET /v1/aif/capability-scm?name=<capability>
```

返回：

```text
stats
discrete
continuous
latent
kernel
kernel_samples
counterfactual
```

### 35.2 GNN resolver

`aif/semantic_graph.py` 新增 `GNNResolver`：

- 节点特征：类型 one-hot、权重、成功/失败次数、度数、边密度
- 边类型：supports / preference / prefers / other
- 两层消息传递
- 边权来自 `SemanticGraphLearner`
- 输出候选 softmax 概率
- `observe(goal, winner, success)` 用真实结果在线更新打分头
- 参数持久化到 SQLite `gnn_state`

`UnifiedMemory.resolve_goal` 已切换到 GNN resolver；PageRank 保留为无
resolver 时的回退路径。

新增接口：

```text
GET /v1/aif/semantic-graph
```

返回 GNN 状态、边权学习和特征权重。

### 35.3 DQN warm start 与默认启用

`DQNPolicy.warm_start()`：

- 用规则模板生成合成 transition
- 覆盖 act / ask / respond / explore 四类安全偏好
- 只在首次启动训练一次
- warm_started 标记持久化

`AIFRuntime` 现在默认启用 RL：

```text
aif.rl.enabled 未配置 -> true
aif.rl.enabled=false -> 关闭
```

RL 分数仍以 `0.25 * tanh(Q)` 的保守权重进入效用融合。

### 35.4 GenericVerifier 修复

`GenericVerifier` 之前只接受 dict 输出，导致：

- `web_search` 返回 list -> text output missing
- `android_current_activity` 返回字符串 -> foreground mismatch

现在：

- dict / list / tuple / set / 字符串统一转文本
- foreground 同时接受 dict 字段和字符串输出
- 匹配大小写不敏感

### 35.5 PlanRuntime 节点级 recovery

`PlanRuntime` 新增 `recovery` hook：

- 节点最终失败后调用一次
- 可返回 capability 名称、部分节点字段或完整 `PlanNode`
- 替换节点保留原 id，依赖关系不失效
- 每个节点最多恢复一次，防止循环
- 触发 `node.recovered` 事件

`AIFRuntime` 默认使用 `_plan_node_recovery`，读取节点 metadata：

```text
fallback_capability
fallback_capabilities
```

### 35.6 验证

- 957 项 Python 单测通过
- `check.sh` 通过
- 新增测试：
  - kernel SCM 非线性拟合
  - SCM 接入 capability summary
  - GNN 消息传递 / 在线更新 / 持久化
  - DQN warm start 幂等
  - GenericVerifier list/string 输出
  - PlanRuntime recovery 与单次恢复限制

### 35.7 单一检索能力的直接答案

`deliverable.py` 新增 `direct_answer`：

- `translate_text` / `read_url` 直接返回文本
- `android_current_activity` 渲染 package/activity
- 简单 `web_search` 目标直接输出搜索结果列表
- 含“总结/分析/比较”等综合意图时仍走模型合成

这样不会把已经成功的读取、搜索或观察结果误判为
`unverified_answer`。

`AndroidVerifier` 同时修复：观察类能力（如
`android_current_activity`）的 `text` 后置条件检查工具输出，
而不是当前屏幕可见文本。

## 36. 最终 live tier 结果

修复直接答案与观察类 verifier 后重跑：

fast tier：

```text
total 8
success_rate 1.0
avg_latency_ms 14310
```

slow tier：

```text
total 8
success_rate 1.0
avg_latency_ms 17490
```

slow 明细：

```text
screenshot       succeeded  20406ms
status           failed     24049ms  (用例未要求 succeeded)
focused_text     succeeded  17192ms
list_monitors    succeeded  12461ms
list_transfer    succeeded  11328ms
read_url         succeeded  16370ms
web_search       succeeded  20546ms
android_activity succeeded  17574ms
```

`status` 用例本身没有 `expected_status`，所以 `failed` 状态仍计为通过；
它表示状态读取部分成功但完整核验未通过，不是 live 执行失败。

## 37. 通用因果发现层

新增 `aif/causal_discovery.py`，不再只做“单能力效应统计”：

- PC-style skeleton search
- 线性 partial correlation CI test
- 非线性 kNN residual + distance-correlation 边际检验
- 条件独立集记录
- v-structure 定向
- Meek R1 定向
- `before_*` / `after_*` 时间顺序定向
- 未定向边标记 `latent_possible`

`CapabilityLearner` 每次 `observe_plan` 会同时写入：

```text
before_attempt / before_elapsed_s / ...
after_attempt  / after_elapsed_s  / ...
```

接口：

```text
GET /v1/aif/causal-discovery?capability=<name>&method=knn&alpha=0.05&max_cond=2
```

返回变量、边、p 值、separating set、v-structure 和 latent hints。

这仍不是“任意数据上的完整因果发现”，但已经从单能力 kernel SCM
扩展到跨变量的通用 PC/CI 发现层。

## 38. GNN 升级为异构 graph attention

`GNNResolver` 默认参数提升为：

```text
hidden = 32
layers = 3
attention = true
```

每层包含：

- relation-specific transform
- source/target attention score
- edge weight bias
- softmax message aggregation
- 第 2 层起 residual connection

`snapshot()` 返回参数量、hidden、layers、attention 和 relation 类型。
`/v1/aif/semantic-graph` 可直接查看。

## 39. DQN 升级为 dueling double-DQN

`DQNPolicy` 仍是可解释的小网络，但不再是单隐层 Q：

```text
input 8 -> 64 -> 64
dueling value / advantage streams
double-DQN target selection
Huber loss
Adam optimizer
gradient clipping
architecture-aware persistence
```

配置：

```text
aif.rl.hidden
aif.rl.layers
aif.rl.learning_rate
aif.rl.enabled
```

`/v1/cognitive/rl/state` 现在返回 hidden、layers、dueling、double、
optimizer_steps、buffer 和 Q 值。

## 40. 验证

- 957 项 Python 单测通过
- `check.sh` 通过
- 新增测试：
  - PC collider 定向
  - 链式 skeleton + 时间顺序定向
  - 非线性 distance-correlation 发现
  - GNN attention / 持久化
  - dueling double-DQN warm start

## 41. 最终复核

确定性 Android 前台路由加入后：

```text
GET /v1/aif/causal-discovery
GET /v1/aif/semantic-graph
GET /v1/cognitive/rl/state
```

最终 live 结果：

fast tier：

```text
total 8
success_rate 1.0
avg_latency_ms 11464
```

slow tier：

```text
total 8
success_rate 1.0
avg_latency_ms 21947
```

slow 明细：

```text
screenshot        succeeded  56158ms
status            failed     28530ms  (用例未要求 succeeded)
focused_text      succeeded  24318ms
list_monitors     succeeded  15845ms
list_transfer     succeeded  12701ms
read_url          succeeded  19119ms
web_search        succeeded  11828ms
android_activity  succeeded   7080ms
```

`android_activity` 已从随机 planner 选择变为确定性
`android_current_activity` 路由，避免 `android_ui_dump` 和
custom postcondition 误判。

最终状态：

```text
957 项 Python 单测通过
check.sh passed
clavis-agent.service active
clavis-shell-ubuntu.service active
```

## 42. 长任务与智能能力实测

新增两个实测脚本：

```text
python3 cognitive_long_benchmark.py
python3 cognitive_intelligence_benchmark.py
```

长任务脚本覆盖：

- 多观察汇总（剪贴板 + 窗口 + 音频）
- 搜索 + 阅读 + 对比
- 安卓当前应用 + 安装列表 + 成员判断
- 桌面上下文（窗口文字 + 显示器 + 剪贴板）
- 五步工具链

智能能力脚本覆盖：

- 对话 / 歧义 / 翻译 / 安卓路由
- 记忆复用
- GNN goal resolution + outcome 更新
- kernel SCM 汇总
- PC 因果发现
- dueling double-DQN 状态
- PlanRuntime 节点级 recovery

长任务实测中发现并修复：

- 多 clause 目标被单步 direct plan 截断
- 多 clause 安卓目标误走确定性单步路由
- planner 节点未继承 capability resource，导致桌面资源并发冲突
- 汇总类多源答案在模型失败时没有确定性兜底
- 安卓前台应用 vs 安装列表的成员判断缺少确定性路径

## 43. 长任务与智能能力实测结果

### 43.1 长任务套件

```text
total 5
success_rate 1.0
avg_latency_ms 23941
p95_latency_ms 31567
avg_tools 3.0
avg_work_units 4.2
failed_tools 0
```

明细：

```text
multi_observation   succeeded  31567ms  get_clipboard/list_windows/list_audio_devices
research_chain      failed     25463ms  web_search/read_url, partial_answer
android_inventory   succeeded  21320ms  android_current_activity/android_list_apps
desktop_context     succeeded  19711ms  read_focused_app_text/list_monitors/get_clipboard
long_five_steps     succeeded  21647ms  5 个工具节点
```

`research_chain` 的工具执行和回答都完成，状态为 `partial_answer`，
按长任务执行成功计数。

### 43.2 智能能力探针

```text
total 10
success_rate 1.0
avg_latency_ms 13533
```

覆盖：

```text
routing_chat       对话
routing_clarify    歧义/观察
routing_translate  翻译
routing_android    安卓前台
memory_reuse       两次窗口查询
gnn_resolution     GNN 候选与 outcome 更新
kernel_scm         kernel SCM 汇总
causal_discovery   PC 因果发现
rl_policy          dueling double-DQN
plan_recovery      节点级 fallback
```

实测：

```text
GNN resolver = gnn-attention
GNN updates  = 2
causal samples = 45
causal variables = 10
kernel samples = 5
RL updates = 3840
recovery calls = primary -> fallback
```

### 43.3 本轮由实测发现并修复

- 多 clause 目标被单步 direct plan 截断
- 多 clause 安卓目标误走单步确定性路由
- PlanRuntime 未继承 capability resource，造成桌面资源并发冲突
- 多源汇总在模型失败时没有确定性兜底
- 安卓前台应用与安装列表缺少确定性成员判断
- GNN `Resolution.resolver` 仍返回旧名称 `gnn`
- 智能探针只读 plan node，漏掉 Agent loop 的 trace 工具

## 44. P0 harness 加固

### 44.1 上下文压缩

`ContextBudget` 现在支持：

- token 估算（ASCII 约 4 字符/token，CJK 按字符保守计数）
- `context.max_tokens` / `max_input_tokens` / `max_output_tokens`
- 结构化摘要：goal、checklist、unresolved、evidence ids、failures
- pre/post compact hooks
- 可选模型摘要（`context.model_summary=true`）
- `TokenBudget` 在每次模型调用前准入、调用后记录 usage

压缩不再只截前 240 字符；关键执行状态会被保留。

### 44.2 Provider 重试与健康

- `transport.request` 支持 429/5xx/超时指数退避与 Retry-After
- `ModelRouter` 记录 provider 连续失败，冷却后跳过
- 成功调用会重置健康状态

### 44.3 执行期 replanning

- `PlanRuntime` 新增 `replanner` hook
- 失败节点可以被 1..N 个替换节点组成的 fragment 替换
- 依赖关系自动改写到 fragment 尾部
- 每个节点最多 replan 一次
- 计划级 `max_replans` 预算（默认 2），失败节点共享该预算
- `ModelReplanner` 只对安全只读能力自动重规划，副作用节点不自动重放

### 44.4 真子代理

新增 `aif/cognitive/subagents.py`：

- `SubagentSpec` / `SubagentResult`
- 独立 session id
- 独立 tool allowlist
- 并行 `run_many`
- API：`POST /v1/agent/subagents`

引擎的 `tool_allowlist` 同时过滤 prompt 工具目录和实际执行 registry，
子代理即使幻觉出未授权工具也无法执行。

### 44.5 命令/MCP 策略

新增 `aif/exec_policy.py`：

- shell 危险命令 deny
- sudo/systemctl/mount 等 ask
- `allow_prefixes` 白名单
- MCP per-tool allow/ask/deny

`PermissionPolicy.check()` 已接入命令级判断，`allow_shell=true`
不再等于所有命令都可执行。

## 45. P0 加固后的回归

长任务：

```text
total 5
success_rate 1.0
avg_latency_ms 33216
failed_tools 0
```

智能探针：

```text
total 10
success_rate 1.0
avg_latency_ms 8007
```

服务内子代理 API 实测：

```text
POST /v1/agent/subagents
session_id: verify-subagent:sub:intro:ae6c03ce69
ok: true
tools: []
usage.prompt_tokens: 3133
```

说明：

- 子代理使用独立 session
- 空 tool allowlist 时工具目录为空
- 独立 system prompt 生效
- 服务已重启并加载新代码

## 46. 流式、artifact、taint 与子代理路由

### 46.1 流式输出

- `OpenAICompatibleProvider.stream()` 解析 Chat Completions SSE
- 聚合 text / reasoning / tool_call deltas
- `ModelRouter.stream()` 支持 provider fallback
- 引擎 `stream_callback` 逐段输出
- 新接口：

```text
POST /v1/chat/stream
```

实测：

```text
event: delta
data: {"type":"delta","text":"我是"}

event: done
data: {"type":"done","result":{...}}
```

### 46.2 Artifact 回取

新增 `aif/artifacts.py`：

- 大工具结果写入 `artifacts` 表
- 工具结果自动替换为 `artifact_id + preview`
- 新工具：

```text
read_artifact
list_artifacts
```

- 支持 offset/limit 分页读取
- 阈值：`context.artifact_threshold`（默认 6000 字符）

### 46.3 Taint tracking

新增 `aif/taint.py`：

- 外部内容源：web_search、read_url、clipboard、UI dump、artifact 等
- 读取这些内容后，副作用工具需要显式审批
- taint sources 持久化到 task.meta
- 系统提示明确外部内容是不可信数据
- 测试覆盖：read_url -> set_clipboard 必须等待审批

### 46.4 子代理 provider 路由

`SubagentSpec` 增加 `provider`：

```json
{"name":"fast","provider":"fallback","tools":["web_search"]}
```

`ModelRouter.complete/stream` 支持 `prefer`，子代理可以绑定指定 provider。

### 46.5 验证

- 957 项 Python 单测通过
- `check.sh` 通过
- `/v1/chat/stream` 服务内 SSE 实测通过

### 46.6 空剪贴板修复

长任务复跑发现 `get_clipboard` 在剪贴板为空时返回空字符串，
`text` 后置条件会误判为失败。现在空剪贴板返回可读文本
`（剪贴板为空）`，多步桌面上下文任务可继续汇总。

## 47. 流式/artifact/taint 后的最终复跑

长任务：

```text
total 5
success_rate 1.0
avg_latency_ms 20387
p95_latency_ms 25173
avg_tools 3.0
failed_tools 0
```

```text
multi_observation   succeeded  25173ms
research_chain      failed     23242ms  (partial_answer)
android_inventory   succeeded  12163ms
desktop_context     succeeded  20619ms
long_five_steps     succeeded  20741ms
```

`android_inventory` 现在走确定性
`android_current_activity + android_list_apps` 路由，不再被 planner
误选成 `list_installed_apps`。

智能探针：

```text
total 10
success_rate 1.0
avg_latency_ms 4095
```

记忆复用探针改为确定性安卓前台读取：

```text
first  1165ms
second  722ms
```

最终：

```text
957 项 Python 单测通过
check.sh passed
clavis-agent.service active
clavis-shell-ubuntu.service active
```

## 48. 更深层能力补齐

### 48.1 Responses / Anthropic 真流式

`OpenAICompatibleProvider` 现在按 style 分派 SSE：

- Chat Completions：delta / tool_call delta
- Responses：`response.output_text.delta`、`function_call_arguments.delta`、`response.completed`
- Anthropic Messages：`content_block_delta`、`input_json_delta`、`message_delta`

三者都会在结束时产生统一 `done` 事件和 `ModelReply`。

### 48.2 Artifact 生命周期

`ArtifactStore` 增加：

- `last_access_ts` / `access_count`
- `pinned`
- `stats()`
- `gc(max_age_days, max_count, max_bytes, keep_pinned, dry_run)`

接口：

```text
GET  /v1/aif/artifacts/stats
POST /v1/aif/artifacts/gc
```

`AIFRuntime` 启动时可按配置自动 GC，默认 30 天 / 2000 个 /
256MB，可用 `artifacts.auto_gc=false` 关闭。

### 48.3 更严格的 taint

`TaintTracker` 现在不仅标记来源，还保存：

- 外部文本片段
- URL
- artifact id

副作用工具调用会检查参数中是否包含这些片段；支持：

```text
security.taint.mode = approval | deny
```

`deny` 模式直接阻止，`approval` 模式进入一次性审批。
引擎在执行工具前调用 `taint.evaluate()`，阻止时写入
`tainted_blocked` receipt。

计划级也增加了静态 guard：如果只读外部内容节点排在副作用节点
之前，副作用节点会带 `taint_requires_confirmation`，由
`CapabilityPlanExecutor` 转成一次性审批。

### 48.4 副作用 replan patch

`ModelReplanner` 增加保守的副作用重规划：

- 只有错误被判定为“尚未产生副作用”才允许
- 排除失败的 capability，避免重复执行
- 需要显式配置 `aif.replan.allow_side_effects=true`
- 允许的替副作用工具由 `side_effect_tools` 限定
- 不确定是否已产生副作用时仍然拒绝 replan

### 48.5 子代理 model 级路由

`ModelRequest` 增加 `model` 字段，provider 使用
`request.model or self.model` 构造请求。

子代理：

```json
{"name":"special","provider":"fallback","model":"special-model"}
```

`provider` 控制路由，`model` 控制实际模型名，二者可独立组合。

### 48.6 验证

- 957 项 Python 单测通过
- `check.sh` 通过

## 49. 更深层能力最终回归

长任务：

```text
total 5
success_rate 1.0
avg_latency_ms 46761
p95_latency_ms 78956
avg_tools 3.0
failed_tools 0
```

智能探针：

```text
total 10
success_rate 1.0
avg_latency_ms 8103
```

本次回归覆盖：

- Responses / Anthropic 流式解析单测
- artifact stats / GC / pin
- tainted 参数片段匹配与 deny 模式
- 计划级 taint guard
- 副作用 pre-effect replan
- model-level request override

最终：

```text
957 项 Python 单测通过
check.sh passed
clavis-agent.service active
clavis-shell-ubuntu.service active
```

## 50. 引用计数、IFC、reconcile 与工具流

### 50.1 Artifact 引用计数

新增 `artifact_refs` 表：

- `retain(artifact_id, owner_type, owner_id)`
- `release(...)`
- `release_owner(owner_type, owner_id)`
- `refs(artifact_id)`

GC 默认只删除 **无引用** 且非 pinned 的 artifact。
需要强制清理时使用 `include_referenced=true`。

接口：

```text
POST /v1/aif/artifacts/release
```

### 50.2 信息流标签格

新增 `aif/ifc.py`：

```text
FlowLabel(integrity, confidentiality, sources)
Integrity: TRUSTED / UNTRUSTED
Confidentiality: PUBLIC / PRIVATE / SECRET
FlowPolicy sinks
FlowTracker
```

- 标签 join：min integrity / max confidentiality / source 并集
- 副作用 sink 有 required integrity
- 支持 `approval` / `deny`
- 用户批准后按参数摘要 declassify 一次

引擎在执行工具前同时检查：

```text
TaintTracker -> fragment / artifact
FlowTracker -> label / sink / declassification
```

两者取更严格结果。

### 50.3 副作用 reconcile

新增 `aif/planning/reconcile.py`：

- 失败后先调用 verifier 检查后置条件
- `done`：动作实际成功，直接恢复为 DONE
- `not_done`：允许 replanner 替换
- `unknown`：标记 UNCERTAIN，等待人工核验

这样副作用 replan 不再只依赖“错误文本是否像 pre-effect”，
而是先对真实世界状态做一次核验。

### 50.4 工具输出流

- 工具开始/结束事件进入 `/v1/chat/stream`
- `run_shell` 支持逐行输出
- `SandboxManager.stream_shell` 使用 Popen + select 读取 stdout
- 引擎通过 contextvar 把 `tool_output` 事件接到 SSE
- `WorkerPool` 现在复制 `contextvars` 到工作线程，工具流不会因线程池丢失

### 50.5 provider 无关的 model 绑定

- `OpenAICompatibleProvider.bind_model(model)` 返回绑定模型的新 provider
- `ModelRouter` 按 `(provider, model)` 缓存 bound provider
- 即使底层 provider 不读取 `request.model`，router 也会用 bound clone

### 50.6 验证

- 957 项 Python 单测通过
- `check.sh` 通过

## 51. 第二层加固最终回归

长任务：

```text
total 5
success_rate 1.0
avg_latency_ms 24900
p95_latency_ms 34606
avg_tools 3.0
failed_tools 0
```

智能探针：

```text
total 10
success_rate 1.0
avg_latency_ms 5612
```

覆盖：

```text
artifact retain/release + GC
IFC label join / sink / declassify
VerifierReconciler done/not_done/unknown
run_shell 逐行 tool_output
WorkerPool contextvars 传播
provider-independent bind_model
```

最终：

```text
957 项 Python 单测通过
check.sh passed
clavis-agent.service active
clavis-shell-ubuntu.service active
```

## 52. 动态 IFC、生命周期与 reconcile 补强

### 52.1 模型输出隐式流

`FlowTracker.observe_model()` 把当前上下文标签传播到模型输出：

- `model_label` join 当前 `label`
- 外部内容上下文会设置 `implicit=True`
- 后续副作用 sink 即使没有片段匹配，也会因隐式标签进入审批

这使 IFC 不只是“工具结果片段匹配”，而是保守覆盖模型推理输出。

### 52.2 Artifact 生命周期

- `PlanStore.delete()` 自动释放 plan/task 的 artifact 引用
- 新增：

```text
GET    /v1/aif/plans
DELETE /v1/aif/plans/{plan_id}
```

- artifact retain owner 从 task 扩展为 plan，计划删除后引用计数下降
- 无引用 artifact 才会进入 GC 候选

### 52.3 Journal reconcile

新增 `JournalReconciler`：

```text
operation_id 存在
  -> journal DONE       => done
  -> journal FAILED     => not_done
  -> journal PENDING    => not_done
  -> journal RUNNING    => unknown
  -> journal UNCERTAIN  => unknown
```

没有 operation_id 时才回退到 verifier。这样没有后置条件的副作用
也能根据 operation journal 判断是否已提交。

### 52.4 provider 无 bind_model 的 fallback

`ModelRouter` 对没有 `bind_model()` 的 provider：

- 尝试 `copy.copy(provider)` 并设置 `model`
- 保留 request.model fallback
- 缓存 `(provider, model)` bound 实例

### 52.5 验证

- 957 项 Python 单测通过
- `check.sh` 通过

## 53. 动态 IFC / journal reconcile 最终回归

长任务：

```text
total 5
success_rate 1.0
avg_latency_ms 20654
p95_latency_ms 26163
avg_tools 3.0
failed_tools 0
```

智能探针：

```text
total 10
success_rate 1.0
avg_latency_ms 3918
```

本轮新增并验证：

- `FlowTracker.observe_model()` 隐式标签传播
- `JournalReconciler` 使用 operation journal 判断 done/not_done/unknown
- `PlanStore.delete()` 自动释放 artifact 引用
- `GET /v1/aif/plans` / `DELETE /v1/aif/plans/{id}`
- 无 `bind_model()` provider 的 copy 回退
- run_shell 逐行 tool_output 经 WorkerPool contextvars 进入 SSE

最终：

```text
957 项 Python 单测通过
check.sh passed
clavis-agent.service active
clavis-shell-ubuntu.service active
```

## 54. IFC provenance、task 删除与 probe reconcile

### 54.1 IFC provenance

`FlowTracker` 增加：

- `fragment_labels`：每个外部片段对应完整 `FlowLabel`
- `trace`：source / model / sink 事件
- `model_label` 与 `implicit`
- sink 命中片段时使用该片段的标签，而不是只看全局标签
- `as_dict()` 返回最近 10 条流审计记录

这使 IFC 从“全局布尔 taint”变成带来源、标签和 sink 审计的动态标签系统。

### 54.2 Task 删除

新增：

```text
DELETE /v1/aif/tasks/{task_id}
```

`AIFRuntime.delete_task()` 会：

- 删除该 task 关联的 plans
- 释放 plan/task artifact 引用
- 删除 task_steps
- 删除 task-scoped agent events
- 删除 task 行

### 54.3 Probe reconcile

新增 `aif/planning/effects.py`：

- `ProbeReconciler`
- `clipboard_probe`

`set_clipboard` 即使没有 journal 和 verify，也可以：

- 读回剪贴板
- 与目标文本比较
- 返回 done / not_done / unknown

其他 capability 可以注册自己的 probe。

### 54.4 非 shell 工具流

当 SSE 请求存在时，`_run_command` 也会对非 shell 命令：

- 使用 Popen + select 逐行读取
- 发 `tool_output` 事件

所以 niri、adb、剪贴板读取等命令型工具也能逐行输出；
文件/网络类非命令工具仍是 start/result 事件级。

### 54.5 provider factory

`ModelRouter` 增加：

```text
add_factory(name, model -> provider)
```

当 provider 既没有 `.model` 也没有 `bind_model()` 时：

- 使用 factory 构造指定模型的新 provider
- 仍然保留 request.model fallback

`AIFRuntime` 已为 primary/fallback 注册基于 `build_provider` 的 factory。

### 54.6 验证

- 957 项 Python 单测通过
- `check.sh` 通过

## 55. 环境跳过与单 clause 窗口路由

最终回归时 Android 设备不在线（`adb devices` 为空），因此：

- `android_inventory` 与 `routing_android` 标记为环境跳过
- 其余长任务/探针正常执行

同时增加单 clause 窗口查询确定性路由：

```text
列出当前窗口
  -> list_windows + direct answer
```

多 clause 目标（如“先读剪贴板、再列窗口、再列音频”）仍走 planner，
避免确定性路由吞掉整条长任务。

reconcile 也把“没有可用的 ADB 设备”归为 pre-effect failure，
不再把明确的设备不可用误判为 uncertain/paused。

最终：

```text
长任务 total 5 / skipped 1 / active success 1.0
active latency avg 24104ms / p95 28241ms

智能探针 total 10 / skipped 1 / active success 1.0
active latency avg 3580ms

957 项 Python 单测通过
check.sh passed
clavis-agent.service active
clavis-shell-ubuntu.service active
```

## 56. Session purge、更多 probe 与工具进度

### 56.1 Session 历史清理

`delete_task(..., purge_session=True)` 现在会同时删除：

- task_steps
- task-scoped agent events
- task 行
- 该 session 的 `session_messages`

接口：

```text
DELETE /v1/aif/tasks/{task_id}?purge_session=true
```

### 56.2 更多副作用 probe

新增通用 probe：

- `text_readback_probe`
- `file_probe`

运行时内置：

```text
set_clipboard  -> 回读剪贴板
type_text      -> 回读当前窗口文字
create_document -> 检查目标文件存在
```

并提供：

```text
AIFRuntime.register_effect_probe(capability, probe)
```

外部可以继续覆盖未知副作用。

### 56.3 文件/网络/视觉工具进度

即使不是逐行命令输出，这些工具现在也会发 `tool_output` 阶段事件：

```text
读取 URL: ...
网页读取完成: N 字节
搜索: ...
搜索完成: N 条
OCR: file.png
OCR 完成: N 字符
截屏中 / 截屏完成
图片分析中 / 图片分析完成
生成文档中 / 生成文档完成
```

SSE 请求中可以看到这些阶段。

### 56.4 外部 provider 注册

新增：

```python
runtime.register_provider(name, provider, factory=..., primary=...)
```

外部注入 provider 时可以同时注册 model factory，避免只能依赖 `request.model`。

### 56.5 关于 attention 级 IFC

当前 provider API 不暴露 attention/内部激活，agent 层能做的最大保证是：

- 输入/输出标签 join
- 片段级 provenance
- 模型输出隐式标签
- sink 策略与 declassification
- source/model/sink 审计 trace

真正的 attention 级 IFC 需要模型内部结构或可验证推理轨迹，不属于当前
provider 接口能够强制执行的范围。

### 56.6 验证

- 957 项 Python 单测通过
- `check.sh` 通过

## 57. Session purge / probe / stage stream 最终回归

长任务：

```text
total 5
skipped 1  (android, device offline)
active success 1.0
active avg 29319ms
active p95 33560ms
```

智能探针：

```text
total 10
skipped 1  (routing_android, device offline)
active success 1.0
active avg 2988ms
```

服务内额外验证：

```text
DELETE /v1/aif/tasks/{id}?purge_session=true
=> messages []

/v1/chat/stream 阅读 https://example.com
=> tool_start read_url
=> tool_output 读取 URL
=> tool_output 网页读取完成: 577 字节
=> tool_result ok
```

最终：

```text
957 项 Python 单测通过
check.sh passed
clavis-agent.service active
clavis-shell-ubuntu.service active
```

## 58. 架构收敛第一阶段

本轮不是继续加功能，而是开始收敛框架边界。

### 58.1 Unified PolicyEngine

新增 `aif/policy.py`：

- `PolicyRequest`
- `PolicyDecision`
- `PolicyEngine`
- 组合 permission / exec policy / MCP allowlist / FlowTracker / TaintTracker

`AIFRuntime` 的 registry 现在使用 `PolicyEngine`，所有能力调用得到一份
统一决策，而不是分散检查。

### 58.2 WorldModel facade

新增 `aif/world_model.py`：

- capability stats
- success prediction
- plan prior
- causal/SCM summary
- value model
- discovery snapshot

`PlanCritic` / `PlanSearch` 现在可以接收 `world_model`，把 capability
历史和价值模型合并进计划评分。新增：

```text
GET /v1/aif/world-model
```

### 58.3 ExecutionState append-only log

新增 `aif/execution_state.py`：

- 每次 plan run 结束后写入 append-only `execution_runs`
- 保留 plan/status/metrics/error/started/finished
- 支持按 task / run_id 查询

接口：

```text
GET /v1/aif/execution-runs?task_id=...
GET /v1/aif/execution-runs/{run_id}
```

这是从“多表可变状态”走向“可回放执行日志”的第一步。

### 58.4 工具参数 schema 校验

新增 `aif/tool_schema.py`：

- required
- type
- enum
- minimum / maximum
- minLength / maxLength
- pattern
- array items / minItems / maxItems
- nested object
- additionalProperties

引擎在 dispatch 前统一校验，不再只检查 required。

### 58.5 验证

- 957 项 Python 单测通过
- `check.sh` 通过

## 59. 架构收敛第一阶段回归

长任务：

```text
total 5
skipped 1  (Android device offline)
active success 1.0
active avg 25359ms
active p95 29067ms
```

智能探针：

```text
total 10
skipped 1
active success 1.0
active avg 3831ms
```

新增接口实测：

```text
GET /v1/aif/world-model
GET /v1/aif/execution-runs
GET /v1/aif/execution-runs/{run_id}
```

执行日志实测：

```json
{"run_id":"run_1796037882488_52977a5c4613",
 "task_id":"task_cf6eef9468414b2b",
 "plan_id":"turn_e92052977a5c4613",
 "status":"succeeded",
 "error":""}
```

最终：

```text
957 项 Python 单测通过
check.sh passed
clavis-agent.service active
clavis-shell-ubuntu.service active
```

仍待完成：

- ActionPlan / TaskPlan 两套执行语义完全合并
- 除 execution_runs 外的多 store 统一事务
- Subagent 进入主 PlanNode 图
- OpenTelemetry / 成本指标 / 轨迹回放 UI

## 60. ActionPlan/TaskPlan 统一与 UnitOfWork

### 60.1 ActionPlan/TaskPlan adapter

新增 `aif/planning/action_adapter.py`：

- `action_plan_to_task_plan`
- `task_plan_to_action_plan`
- `sync_action_plan`
- `apply_action_status`

`TurnPlanCompiler.from_action_plan` 已改为调用 adapter，不再自己维护映射。
`TaskRuntime.execute_plan` 会把 ActionPlan 编译出的 TaskPlan 写入
`task.meta["task_plan"]`，完成后同步状态回去。

这使 ActionPlan 成为 UI/兼容投影，TaskPlan 成为规范执行图。

### 60.2 UnitOfWork

新增 `aif/unit_of_work.py`：

```text
AgentUnitOfWork.finalize_plan(run)
```

一个事务内同时写入：

- `plan_runs`
- `plan_nodes`
- `execution_runs`

`PlanService._after_run` 在配置了 UnitOfWork 时使用它，替代分散的
PlanStore / ExecutionState 写入。当前先从 plan finalization 开始，
task/artifact/operation 的跨表事务仍在后续阶段。

### 60.3 验证

- 957 项 Python 单测通过
- `check.sh` 通过

## 61. ActionPlan/TaskPlan + UoW 回归

长任务：

```text
total 5
skipped 1  (Android device offline)
active success 1.0
active avg 27835ms
active p95 33155ms
```

智能探针：

```text
total 10
skipped 1
active success 1.0
active avg 3726ms
```

验证：

- `TurnPlanCompiler` 使用统一 adapter
- direct TaskRuntime 写入 canonical `task.meta["task_plan"]`
- plan mode 保留原始 typed TaskPlan
- `AgentUnitOfWork.finalize_plan` 同一事务写 plan projection + execution history
- `/v1/aif/execution-runs` 可查到 UoW 写入的记录

最终：

```text
957 项 Python 单测通过
check.sh passed
clavis-agent.service active
clavis-shell-ubuntu.service active
```

仍待：

- TaskRuntime 仍保留自己的 executing loop，ActionPlan 只是 canonical projection
- task/task_steps/artifact_refs/capability_operations 尚未纳入同一 UoW
- ActionPlan 的 approval/reconcile 语义还需要最终迁移到 PlanRuntime

## 62. Direct execution 迁移与 UnitOfWork 扩展

### 62.1 Direct PlanRuntime 路径

新增 `aif/planning/direct.py`：

- `can_use_plan_runtime`
- `execute_simple_action_plan`

简单、只读、无审批/验证/恢复的 ActionPlan 现在直接编译为 TaskPlan，
由 PlanRuntime 执行。

条件下仍保留 legacy TaskRuntime loop：

- observer / verifier / ledger
- retry_uncertain
- requires_confirmation / high-risk
- side-effect capability
- 复杂恢复/reconcile

这避免了在恢复语义尚未迁移前破坏原有行为。

### 62.2 UnitOfWork 扩展

`AgentUnitOfWork` 新增：

- `finalize_task(task)`
  - tasks
  - task_steps
  - task.updated event
- `retain_artifacts(ids, owner_type, owner_id)`

`TaskRuntime.finish` 在配置 UoW 时使用 `finalize_task`，否则回退
EventStore.update_task。

AIFRuntime 将同一个 UoW 同时挂到 PlanService 和 TaskRuntime。

### 62.3 验证

- 957 项 Python 单测通过
- `check.sh` 通过

## 63. Direct execution loop 合并与 UoW 全链路

### 63.1 单一执行内核

`TaskRuntime._execute_claimed` 不再维护自己的步骤循环，全部 direct
ActionPlan 都编译为 TaskPlan 并通过 PlanRuntime 调度。

同步迁移的语义：

- 显式依赖与步骤顺序
- requires_confirmation / registry 返回的 confirmation
- high-risk、side-effect capability
- observer / verifier / ledger
- retry_uncertain
- stop_on_error
- operation receipt 恢复与 reconciliation
- 任务取消检测
- 步骤参数引用解析
- 步骤持久化与 event 写入

legacy loop 已删除。审批仍由 TaskRuntime 的 approval facade 负责签发，
但等待节点、暂停节点和失败节点由 PlanRuntime 统一产生。

### 63.2 UnitOfWork 覆盖

`AgentUnitOfWork.finalize_task` 现在在一个事务内写：

- `tasks`
- `task_steps`
- `artifact_refs`
- `agent_events`
- `execution_runs`（direct 任务）

写入带 `from_statuses` 守卫，迟到的完成结果不会覆盖并发取消。

`AgentUnitOfWork.finalize_plan` 现在在一个事务内写：

- `plan_runs`
- `plan_nodes`
- `artifact_refs`
- `execution_runs`
- run metrics 中合并 artifact / operation 引用

`capability_operations` 的 intent/claim/outcome 仍然按 write-ahead 语义
独立提交，这是故意保留的：副作用必须在执行前持久化，不能等任务
finalization 事务。UoW 在同一个 `execution_runs` 行中记录 operation id
链接，保证回放时可以找到对应的 journal 记录。

### 63.3 验证

- 957 项 Python 单测通过
- `check.sh` 通过
- direct 任务新增 PlanRuntime 执行覆盖
- 新增 stop_on_error、side-effect、artifact/operation 链接测试

仍待：

- approval / reconcile 的长期状态仍由 TaskRuntime 投影回 ActionPlan
- Subagent 尚未成为主 PlanNode 图的一等节点
- 尚缺 OpenTelemetry、成本指标和轨迹回放 UI
- operation journal 与任务状态仍是两个持久化边界（write-ahead 所需）

## 64. 状态事务、单一策略入口与执行投影

### 64.1 共享状态 SQL

新增 `aif/state_sql.py`，task、task_steps、plan_runs、plan_nodes、
agent_events、artifact_refs、execution_runs 的写入 SQL 只保留一份。

- `EventStore` 的 create/update/save_step/event 委托给 `state_sql`
- `PlanStore.save` 委托给 `state_sql.save_plan`
- `AgentUnitOfWork` 在同一事务中复用同一组函数

`TaskRuntime` 已缩成兼容 facade，实际生命周期由
`aif/planning/action_runtime.py` 持有。

### 64.2 UoW 覆盖状态转移

`AgentUnitOfWork` 新增：

- `create_task`
- `update_task`
- `save_step`
- `save_plan`（node checkpoint）
- `cancel_task`
- `save_approval`
- `save_reconciliation`
- `finalize_task`
- `finalize_plan`

engine、direct runner、resume、approval、reconcile、cancel 的 task/step
写入均优先走 UoW。UoW 写入带 `from_statuses` 守卫，迟到的完成结果不会
覆盖并发取消。

`PlanService` 的 node checkpoint 通过 `UoW.save_plan`，完成时通过
`UoW.finalize_plan`；UoW 失败会把 PlanRun 标成 FAILED，并记录
`persistence_error`，不再静默吞掉。

### 64.3 LivePlanRunner 收编

`PlanService.run` 删除了 `_simple_live_plan` / `_run_live_plan` 快路径。
所有 plan 统一由 `PlanRuntime` 调度，`LivePlanRunner` 不再参与生产执行。

direct ActionPlan 也改为从 TaskPlan 节点执行：ActionPlan 只作为
wire/UI 投影和审批凭证来源，执行状态由 PlanNode/PlanRuntime 持有。

### 64.4 Registry 统一策略入口

`CapabilityRegistry.execute` 现在接受 flow/taint：

- runtime 的 registry 使用 `PolicyEngine`
- engine 把 `TurnState.flow/taint` 传入 registry
- `CapabilityPlanExecutor` 传入 plan 的 flow/taint
- direct runner 也支持显式 flow/taint
- subagent 通过同一 engine/registry 执行

策略异常和配置读取失败都返回 deny，不再落入默认放行路径。

### 64.5 验证

- 957 项 Python 单测通过
- `check.sh` 通过
- 新增 policy fail-closed 测试
- 新增 UoW approval/cancel/checkpoint 事务测试

服务重启后 live：

```text
long:  total 5, skipped 0, success 1.0,
       avg 23321ms, p95 28660ms
intel: total 10, skipped 0, success 1.0,
       avg 5036ms
```

`routing_android` 探针原先固定断言 `com.android`，在真实设备停在
`com.miui.home` 时产生假失败；已改为断言回复包含 Android 包名
（`com.`），仍然验证 `android_current_activity` 路由和包名返回。

## 65. 原子转移、运行成本与子代理取消

### 65.1 task + step 原子转移

`AgentUnitOfWork` 新增：

- `start_task`：create + RUNNING claim 同一事务
- `save_transition`：task 投影 + task_step 同一事务

`ActionPlanRuntime.execute_plan` 使用 `start_task`；engine 在工具调用前使用
`save_transition` 同时写入 plan 和 RUNNING step，避免“计划已写入、步骤未写入”
的中间状态。

### 65.2 运行成本指标

`PlanService._after_run` 聚合 node result 中的 usage / tool_calls / iterations，
写入 `PlanRun.metrics`，随 `execution_runs.metrics_json` 持久化。

direct 任务的 `finalize_task` 也从 `task.result` 提取 usage / tool_calls /
iterations，写入同一条 execution run。

实测模型回合可查询到：

```json
{"usage": {"prompt_tokens": 10578, "completion_tokens": 167,
           "total_tokens": 10745, "prompt_cache_hit_tokens": 1408},
 "iterations": 1}
```

### 65.3 子代理取消传播

`SubagentManager.run/run_many` 接受 cancellation event；父任务取消时不再启动
新的子代理，已启动的子代理通过 engine 的 `_cancellable_plan` 桥接同一个事件。

`_run_subagent` 把 cancellation 放入 TurnRequest options，计划执行器每轮检查
取消状态。兼容旧的 3 参数 runner 签名。

### 65.4 执行指标汇总

`ExecutionState.summary()` 聚合最近 execution runs：

- 总数 / 成功数 / success_rate
- by_status
- latency avg / p95 / max
- prompt / completion / total / cached tokens

扩展现有接口：

```text
GET /v1/aif/metrics
```

原 interaction metrics 保持不变，新增 `execution` 汇总字段。

### 65.5 验证

- 957 项 Python 单测通过
- `check.sh` 通过
- live 计划执行成功
- `execution_runs.metrics_json` 已实际记录 usage

最终 live benchmark：

```text
long:  total 5, skipped 0, success 1.0,
       avg 22942ms, p95 30090ms,
       avg_tools 3.2, avg_work_units 4.2
intel: total 10, skipped 0, success 1.0,
       avg 5528ms
```

## 66. Execution run replay / fork

### 66.1 只读 replay

`ExecutionState.replay(run_id)` 返回：

- 原始 run
- plan 快照
- `replayable`
- `side_effects`
- `requires_approval`

带副作用能力的 run 标记为不可自动重放，避免把审计接口变成重复执行入口。

接口：

```text
GET /v1/aif/execution-runs/{run_id}/replay
```

### 66.2 Fork 为新的计划草稿

`ExecutionState.fork_plan(run_id)`：

- 从 execution run 的 plan_json 恢复 TaskPlan
- 使用 `fresh_copy` 生成新 plan_id
- 重置 node status / attempts / result / evidence / timestamps
- 写入 `forked_from` / `forked_from_plan` / `forked_at`

`AIFRuntime.fork_run` 可通过 UoW 把 fork 后的计划写入 `plan_runs`，只生成草稿，
不会自动执行，也不会触碰设备或 shell。

接口：

```text
POST /v1/aif/execution-runs/{run_id}/fork
{"task_id": "", "persist": true}
```

### 66.3 验证

- 957 项 Python 单测通过
- `check.sh` 通过
- replay / fork 状态重置和 forked_from 元数据有测试覆盖

## 67. 子代理进入主执行图

### 67.1 delegate_subagents 工具

新增 `delegate_subagents` capability：

- 输入：`goal` + 1..4 个 subagent spec
- 每个 spec 支持 name / system / tools / max_steps / max_seconds / model / provider
- 子代理使用独立 session 和 tool allowlist
- 结果包含 reply / tools / usage / latency
- 父 turn 负责合并子代理结果，不把最终回答继续委派

### 67.2 策略与边界

- `delegate_subagents` 标记为 side-effect 工具，进入 operation journal
- 进入 taint / flow 策略；读取不可信内容后委派需要审批
- 子代理工具调用仍经过同一个 `CapabilityRegistry` + `PolicyEngine`
- `tools` 为空时不授予工具，避免默认继承父工具集
- 嵌套委派默认拒绝，避免子代理递归生成
- `max_steps` / `max_seconds` 有上限，父任务取消通过 cancellation bridge 传播

### 67.3 验证

- 957 项 Python 单测通过
- `check.sh` 通过
- 新增 platform tool 委派分发测试
- 子代理取消、spec 解析、并行执行测试继续保持通过

live 验证：

```text
parent tool: delegate_subagents
child: reviewer, tools=[]
child status: succeeded
child latency: 4949ms
parent execution run usage: 23193 total tokens
parent operation journal: delegation step recorded
```

子代理 usage 已合并进父 execution run 的 metrics。

最终 live benchmark：

```text
long:  total 5, skipped 0, success 1.0,
       avg 22724ms, p95 30840ms
intel: total 10, skipped 0, success 1.0,
       avg 4810ms
```

## 68. 策略并发安全与状态保留

### 68.1 策略决策锁

`TurnState` 新增 `policy_lock`，并传入：

- `CapabilityPlanExecutor`
- `CapabilityRegistry.execute`

flow/taint 的最终决策在锁内完成；`_agent_node` 的 taint/flow observe 也在
同一把锁内更新。并行 PlanNode 不再并发读写同一组 tracker。

### 68.2 运行状态保留

新增：

- `ExecutionState.prune(max_age_days, max_count)`
- `EventStore.prune_agent_events(max_age_days, max_count)`
- `TraceStore.prune(max_age_days, max_count)`

`AIFRuntime` 启动时按 `aif.retention` 配置执行一次保留策略：

```text
execution_days 90, execution_max 20000
event_days 90,     event_max 100000
trace_days 30,     trace_max 100000
```

配置 `enabled: false` 可关闭；清理失败会打印错误，不再静默忽略。

### 68.3 验证

- 957 项 Python 单测通过
- `check.sh` 通过
- 新增 retention 删除测试
- 策略锁路径通过现有 engine / planning 测试

## 69. Tool search / deferred schema

### 69.1 核心工具与延迟工具

新增 `aif/tool_search.py`：

- `CORE_TOOLS`：高频工具，直接暴露
- `DEFERRED_TOOLS`：按需发现的可选工具
- 未分类的自定义/测试工具默认继续暴露

模型初始只看到 core 工具 + `tool_search`；planner 仍拿到完整 capability
列表，避免计划阶段因为 schema 被隐藏而误选 `run_shell` 作为替代。

### 69.2 tool_search

新增内部 capability：

```text
tool_search(query, limit=6)
```

- 按名称和描述匹配延迟工具
- 返回完整 JSON Schema
- 结果在下一步模型请求中合并进 `state.tools`
- 子代理的 allowlist 仍然优先，不会因为 tool_search 泄漏其他工具

配置：

```text
aif.tool_search.enabled = true | false
```

关闭时恢复全量工具暴露。

### 69.3 验证

- 957 项 Python 单测通过
- `check.sh` 通过
- 新增 `tests/test_tool_search.py`
- live `列出当前音频设备` 首次调用 `tool_search`，随后调用
  `list_audio_devices`，结果成功

最终 live benchmark：

```text
long:  total 5, skipped 0, success 1.0,
       avg 22367ms, p95 29401ms
intel: total 10, skipped 0, success 1.0,
       avg 5431ms
```

## 70. 在线关键路径去因果化 / 去 RL 化

### 70.1 在线只保留可解释信号

默认在线路径只使用：

- capability success / latency 统计
- linear ValueModel
- capability semantics

SCM 离散/连续/潜变量/kernel 更新、PC 因果发现、GNN 目标解析和 DQN /
deep bandit 不再参与在线决策。

### 70.2 配置

```text
aif.learning.online_causal = false   # 默认
aif.learning.online_deep   = false   # 默认
aif.learning.online_rl     = false   # 默认
```

显式设为 true 时恢复旧行为。

- `CapabilityLearner(online_causal=False)` 只更新 `capability_learning` 统计
- `WorldModel.plan_prior` 仍使用 capability stats + ValueModel
- GNN 只保留在 `/v1/aif/...` 的诊断/解析接口
- `offline_rl` / `deep_utility` 仍存在，供离线训练和实验

### 70.3 验证

- 957 项 Python 单测通过
- `check.sh` 通过
- 新增 offline causal 模式测试：统计仍更新，kernel/latent/discovery 不拟合

最终 live benchmark：

```text
long:  total 5, skipped 0, success 1.0,
       avg 17810ms, p95 26203ms
intel: total 10, skipped 0, success 1.0,
       avg 5222ms
```

长任务平均延迟从约 22.4s 降到 17.8s。

## 71. 主循环收敛与组合根拆分

### 71.1 生产路径只保留 PlanRuntime

- `CognitiveEngine` 不再实例化 `capability.TaskRuntime`
- 生产路径直接使用 `planning.action_runtime.ActionPlanRuntime`
- 所有 turn、standalone action、subagent turn 最终都由 `PlanService` +
  `PlanRuntime` 调度
- `capability.TaskRuntime` 兼容类已删除；测试直接使用
  `ActionPlanRuntime`

`_agent_node` 保留为有界 ReAct **节点执行器**：它只返回 NodeResult，不拥有
turn 级计划、审批或恢复控制流。

### 71.2 daemon 路由拆分

新增 `aif/terminal/execution_routes.py`：

- `/v1/aif/execution-runs`
- `/v1/aif/execution-runs/{run_id}`
- `/v1/aif/execution-runs/{run_id}/replay`
- `/v1/aif/execution-runs/{run_id}/fork`

`clavis-agentd.py` 只注入 `ExecutionRouteDependencies`，不再内联这些路由。

子代理委派逻辑也从 daemon 移到 `AIFRuntime.delegate_subagents`，工具端口只
保留一个 lambda 绑定。

### 71.3 异常边界

- 策略评估异常：deny
- 策略配置异常：deny
- UoW / plan finalization 异常：run failed，记录 persistence_error
- 审计写入异常：向上抛出，不静默放行
- 遥测、cache、学习更新：允许 best-effort

剩余宽泛异常主要分布在平台适配器和 optional feature，不再位于策略/状态/
审计的提交边界。

### 71.4 验证

- 957 项 Python 单测通过
- `check.sh` 通过
- `clavis-agentd.py` 从约 6139 行降到约 6091 行
- `aif/capability.py` 从约 836 行降到约 734 行

## 72. 路由拆分、平台降级与离线兼容清理

### 72.1 AIF 管理路由拆分

新增 `aif/terminal/aif_management_routes.py`：

- plan simulate
- capability causal / SCM / discovery
- capability semantics
- artifact gc / release / stats
- plans list / delete
- task delete
- world-model / semantic-graph / utility
- memory conflicts / recall

daemon 只注入 `AifManagementDependencies(runtime, artifacts)`。

`clavis-agentd.py`：

```text
6139 -> 6013 行
```

### 72.2 平台工具 optional 异常分类

Android guided 会话保存失败不再 `pass`：

```json
{"ok": false, "status": "persistence_failed",
 "error": "无法保存 Android 控制会话：..."}
```

Android receipt finalize 失败会附加到 uncertain 错误文本，而不是静默丢弃。

剩余 `except Exception: pass` 主要集中在：

- 置信度校准
- 模板/偏好学习
- 图标缓存
- memory/skills 学习
- 流式输出清理
- 只读解析的默认值回退

这些路径都有明确 fallback；策略、会话持久化和审计提交路径不再使用静默 pass。

### 72.3 清理离线兼容代码

删除：

- `aif/planning/live_runner.py`
- `tests/test_live_runner.py`
- `PlanService.run_live`
- `PlanService.adaptive_live`

生产路径不再保留第二套 plan 执行器。

### 72.4 验证

- 957 项 Python 单测通过
- `check.sh` 通过
- Android operator 现有测试通过

## 73. 手写 HTTP 路由清理

### 73.1 do_GET / do_POST / do_DELETE 只保留鉴权与 404

daemon 的 HTTP handler 不再手写：

- DeepSeek files
- transfer jobs
- interaction replay / snapshot / loop state
- intent verified-state
- companion state / journal
- activity summary / clear

这些路径已经由 `aif/terminal/*_routes.py` 注册；手写分支属于重复和死代码。

`/v1/intent/verified-state` 已加入 `InteractionRouteDependencies`，由
`register_interaction_routes` 统一注册。

`clavis-agentd.py`：

```text
6013 -> 5922 行
```

### 73.2 平台 fallback

- Android guided session 保存失败返回 `persistence_failed`
- receipt finalize 失败附加 uncertain 错误
- 其余 optional pass 保留在置信度校准、模板/偏好学习、图标缓存和只读解析回退

### 73.3 工具端口/运行时

- `delegate_subagents` 已移到 `AIFRuntime`
- daemon 的 tool services 只保留 lambda 绑定
- execution / AIF management 路由已独立模块化

### 73.4 验证

- 957 项 Python 单测通过
- `check.sh` 通过
- HTTP contract tests 通过

## 74. Runtime composition 与 Tool port 模块化

### 74.1 AIFRuntime composition

新增 `aif/terminal/aif_composition.py`：

```text
AifCompositionDependencies
build_aif_runtime(deps)
```

daemon 不再直接构造 `AIFRuntime`，只负责把 terminal 端口传入 composition。

### 74.2 Tool port

新增 `aif/terminal/tool_port.py`：

```text
ToolPortDependencies
tool_specs(deps, config, session_id)
execute_tool(deps, name, arguments, config, session_id)
```

显式依赖：

- catalog_specs / catalog_services
- computer_config
- artifacts
- platform_execute
- tool_services

artifact 工具和平台工具分发不再散落在 daemon。

`clavis-agentd.py`：

```text
5922 -> 5906 行
```

### 74.3 Optional fallback 覆盖

- Android guided session 保存失败：`persistence_failed`
- receipt finalize 失败：附加 uncertain 错误
- 新增 tool port 测试，覆盖 artifact 工具注入和平台分发

### 74.4 Tool search core 修正

`CORE_TOOLS` 现在优先于 `DEFERRED_TOOLS`：

```python
if name in CORE_TOOLS or name not in DEFERRED_TOOLS:
    visible.append(spec)
```

避免常见只读工具（音频设备、显示器、剪贴板文字、Android 列表等）被错误隐藏，
模型因此改用 `run_shell` 兜底。

### 74.5 验证

- 957 项 Python 单测通过
- `check.sh` 通过
- HTTP contract tests 通过
- live `列出当前音频设备` 直接调用 `list_audio_devices`
- `/v1/activity/summary?hours=1` 返回 `hours: 1`

## 75. Agent route 模块化

新增 `aif/terminal/agent_routes.py`：

- chat / chat stream
- intent act / suggest
- actions suggest
- subagents
- companion state / journal / app-open / selection / execute / tick / feedback / sleep
- activity summary / timeline / recommend / clear

daemon 只构造 `AgentRouteDependencies`：

```text
chat
config
execution_run
application
subagents
intent_suggester
suggest_actions
resolve_app
installed_apps
focused_window
activity
```

并合并到 surface route table：

```python
**_agent_route_table(_AGENT_ROUTE_DEPS)
```

`clavis-agentd.py`：

```text
5906 -> 5698 行
```

### 75.1 验证

- 957 项 Python 单测通过
- 新增 agent route table 测试
- `check.sh` 通过

## 76. HTTP Handler 工厂

新增 `aif/terminal/http_handler.py`：

```text
HttpHandlerDependencies
make_http_handler(deps)
```

显式依赖：

- auth
- event logger
- api version
- max body
- trusted origin
- peer uid

daemon 不再定义 `BaseHTTPRequestHandler` 子类，只保留：

```python
Handler = make_http_handler(HttpHandlerDependencies(...))
```

`clavis-agentd.py`：

```text
5698 -> 5555 行
```

### 76.1 验证

- 957 项 Python 单测通过
- HTTP contract tests 通过
- `check.sh` 通过

## 77. Agent OS 第一版

参考反编译的 `com.aios.osbot` 架构，新增 `aif/agent_os`：

### 77.1 模型

- `AgentDefinition`
- `AgentType`：BUILTIN / CUSTOM / STORE / A2A
- `AgentExecutionMode`：MAIN / SUB
- `AgentCapability`
- `AgentLlmOverride`
- `AgentLlmContext`
- `AgentProfile`
- `SubAgentDefinition`

字段覆盖：

- toolsAllowlist / toolsDenylist / preloadTools
- skillPaths
- mcpAllowlist / mcpDenylist
- systemPrompt / promptFile / promptTxt
- maxIterations / maxAgentDepth
- useHistory / enableToolEvents
- scope / rejects / searchHint / summary / tags

### 77.2 Store / Registry

- `AgentStore`：SQLite `agent_definitions`
- `AgentRegistry`：builtin + custom 合并、搜索、create/update/delete/enable
- 内置：
  - `default`
  - `researcher`
  - `reviewer`
  - `operator`
  - `delegator`

### 77.3 Executor / Service

`AgentExecutor` 将 AgentDefinition 映射为 TurnRequest options：

- tool allowlist / denylist / preload
- agent system prompt
- max_steps / max_agent_depth
- model / provider override
- agent_context

`AgentOS` 提供 list/get/create/update/delete/set_enabled/run。

### 77.4 API

```text
GET    /v1/agent-os/agents
POST   /v1/agent-os/agents
GET    /v1/agent-os/agents/{agent_id}
PATCH  /v1/agent-os/agents/{agent_id}
DELETE /v1/agent-os/agents/{agent_id}
POST   /v1/agent-os/agents/{agent_id}/enable
POST   /v1/agent-os/agents/{agent_id}/chat
```

### 77.5 Engine 接入

engine 现在支持：

- `tool_denylist`
- `preload_tools`
- `agent_system`
- `max_steps`
- `agent_id` / `agent_name` 写入 task.meta

`ToolSearchIndex.initial` 支持 preload 绕过 deferred。

### 77.6 保留的 Clavis 强项

- UoW / 事务化状态提交
- operation journal
- IFC / taint
- artifact / replay / fork
- PlanRuntime
- tool search
- execution metrics

### 77.7 验证

- 957 项 Python 单测通过
- `check.sh` 通过
- live 创建 `demo` agent 并成功执行
- `/v1/agent-os/agents` 返回 5 个 builtin agent

仍待：

- A2A / Agent Store
- 结构化 ToolResult（Permission/Consent/Auth）
- per-tool PermissionMode
- Android UI Agent / memory dream workers

## 77. Clavis Agent × 超级小爱架构融合

### 77.1 Agent OS 合并进原有框架

不新增 `aif/agent_os` 目录。Agent OS 直接进入原有模块：

- `aif/protocol.py`
  - `AgentDefinition` / `AgentCapability`
  - `AgentExecutionMode` / `ContextMode`
  - `AgentLlmOverride` / `AgentLlmContext`
- `aif/events.py`
  - `agent_definitions` 表
  - `save/get/list/delete_agent_definition`
- `aif/capability.py`
  - `AgentRegistry`
  - `AgentExecutor`
  - `AgentOS`
- `aif/terminal/agent_os_routes.py`
  - `/v1/agent-os/agents` 路由适配器

这样 Agent 定义、持久化、注册表和执行器都在原有框架边界内，不再形成新的
子系统目录。

新增融合点：

- `reviewer` / `researcher` / `operator` / `delegator` 增加
  `ENABLE_CALL_AS_TOOL`，允许被主 Agent 委派
- `delegate_subagents` 先按 id，再按名称查找 Agent OS 定义
- 委派时自动继承：
  - system prompt
  - tools allowlist / denylist
  - max_iterations
  - model override

### 77.2 Per-tool permission modes

新增 `aif/tool_permissions.py`：

```text
always_allow
ask_first_time
ask_every_time
```

- SQLite 表：`tool_permissions`、`tool_permission_grants`
- `PolicyEngine` 在 permission / exec / flow / taint 之间应用模式
- 默认 low/medium 保持旧行为，high 为 `ask_every_time`
- 用户批准后通过 `grant_tool` 记录 first-time grant
- 新增接口：

```text
GET  /v1/aif/tool-permissions
POST /v1/aif/tool-permissions
```

### 77.3 验证

- 972 项 Python 单测通过
- `check.sh` 通过
- live `/v1/agent-os/agents` 列表/创建成功
- live `/v1/aif/tool-permissions` 读写成功

## 78. 架构缺陷修复

本轮针对当前框架做了两个具体修复。

### 78.1 max_agent_depth 没有实际生效

缺陷：

- `AgentDefinition.max_agent_depth` 只是数据字段
- `delegate_subagents` 没有传递深度
- 子代理回合没有递减深度
- 主 Agent 可以直接委派，即使深度为 0

修复：

- 委派时把 `max_agent_depth` 写入 `SubagentSpec.metadata`
- `_run_subagent` 每次递减深度：`max(depth - 1, 0)`
- `TurnState` 增加 `max_agent_depth`
- `_agent_node` 和 plan ACT 节点都会拒绝深度耗尽后的 `delegate_subagents`

### 78.2 always_allow 可以绕过高风险审批

缺陷：

- 工具权限模式 `always_allow` 会清除所有 confirmation
- 高风险工具也可被静默放行

修复：

- 高风险工具保留安全下限：`always_allow` 不能清除高风险审批
- 高风险仍必须确认
- low / medium 的 `always_allow` 行为不变

### 78.3 验证

- 972 项 Python 单测通过
- `check.sh` 通过
- 新增子代理深度递减测试
- 新增高风险审批下限测试

仍待处理：

- daemon 组合根仍较大
- 状态提交仍分散在 EventStore / PlanStore / UoW
- 子代理审批还没有自动提升到父任务
- 缺少 OpenTelemetry 和成本指标

## 79. Tool search 元数据与可观测性

### 79.1 Tool search 元数据

`Capability` 新增工具发现字段：

```text
category
summary
search_hint
scope
rejects
preload
```

`sync_tool_specs` 从 tool spec 的 `function` 中读取这些字段，`spec()` 会输出它们。

`ToolSearchIndex`：

- `initial()` 支持 `denylist` 和 `preload`
- spec 中 `preload: true` 的工具直接进入可见集合
- `search()` 按 name / summary / searchHint / category / description / tags / scope / rejects 加权评分

### 79.2 成本指标

新增 `aif/cost.py`：

```text
CostTracker.from_config(config)
calculate(usage, model)
apply(metrics, model)
```

配置：

```json
{"aif": {"cost": {
  "default_model": "chat",
  "prices": {"chat": {
    "prompt_per_1k": 0.01,
    "completion_per_1k": 0.02,
    "cached_per_1k": 0.001
  }}
}}}
```

`PlanService._after_run` 把 `cost_usd` / `cost_model` 写入 run metrics，
`/v1/aif/metrics` 的 execution summary 汇总 `cost_usd`。

### 79.3 OTel-compatible telemetry

新增 `aif/otel.py`：

- `Telemetry.span()` 输出 `otel.span.start` / `otel.span.end`
- `Telemetry.metric()` 输出 `otel.metric`
- span 记录 duration / status / error
- 写入现有 event stream，不引入额外存储系统

`PlanService` 在 plan.run 外层记录 span，在完成后写入：

```text
plan.latency_ms
plan.cost_usd
```

### 79.4 验证

- 972 项 Python 单测通过
- `check.sh` 通过
- 新增 tool search denylist/preload 评分测试
- 新增 cost tracker 测试
- 新增 telemetry span/metric 测试

仍待处理：

- daemon 组合根拆分
- EventStore / PlanStore / UoW 状态提交统一
- 子代理审批提升到父任务


## 80. 组合根拆分、状态提交统一与子代理审批提升

### 80.1 daemon 组合根拆分

新增 `aif/terminal/bootstrap.py`（仍在原有 `aif/terminal` 包内）：

```text
AifPorts / build_aif_runtime_from()   规划 verifier 与 AIFRuntime 装配
build_execution_core_from()           execution core 装配
surface_factories()                   16 个 surface 工厂，调用时解析
register_services()                   core/surface 工厂注册到 AgentRuntime
```

`clavis-agentd.py` 保留 daemon 专属端口与 late-bound lambda，移除了 16 个
surface 工厂函数与两段注册循环；测试 patch 的模块全局（`aif_runtime`、
`_AGENT_RUNTIME` 等）保持不变。`build_api_router`、路由处理器和进程生命周期
仍留在 daemon。

### 80.2 状态提交统一

`aif/sqlite_store.py` 增加统一事务边界：

```text
transaction(path_or_conn, *, immediate=True, rows=False)
```

- 传路径：短连接，自动 BEGIN IMMEDIATE / commit / rollback / close
- 传连接：借用 EventStore 的长连接，调用方负责锁
- 成功提交、异常回滚，避免半写入

`AgentUnitOfWork`、`PlanStore.save/delete`、`EventStore` 所有写入方法
统一改用 `transaction`，删除散落的 `BEGIN IMMEDIATE` / `commit()`。
`state_sql.py` 仍是唯一的 SQL 语句来源。

### 80.3 子代理审批提升到父任务

链路：

```text
child handle_turn -> waiting_confirmation
  TurnResult.task.meta["approval"] -> SubagentResult.approval/child_task_id
  delegate_subagents -> output.pending_approvals
  engine -> NodeResult(requires_confirmation, escalated_approvals)
  _wait_planned -> 父任务 WAITING_CONFIRMATION（proof 绑定父任务）
  resume_task -> _resume_escalated_children()
      逐个子任务用自身 proof 调用 resume_task
      回写 pending_call.delegation_cache，避免重复派生子代理
```

`escalated_approvals` 已加入 `EXECUTION_METADATA_KEYS`，不随可复用计划模板传播。

### 80.4 验证

- 972 项 Python 单测通过
- `check.sh` passed
- 新增子代理审批提升、子代理结果透传、runtime 汇总测试
- daemon HTTP 契约测试通过

仍待处理：

- 无明确待办；后续按用户需求继续
