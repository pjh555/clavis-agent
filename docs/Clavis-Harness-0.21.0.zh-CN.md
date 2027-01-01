# 0.21 滚动规划与澄清恢复

本版适合前一步的发现会改变下一步做法的长任务。例如，先清点项目，依据实际目录选择要读的文档，再核对启动命令。程序仍按顺序完成里程碑。每次滚动审核最多提出当前及后三个阶段的执行建议。后面阶段的建议仅供下一轮审核参考，不会预先调度工具。

## 提交一个只读任务

沿用[长任务使用指南](Clavis-Harness-0.20.0.zh-CN.md)中的模型与工作区配置。启用 scheduler.enabled 和 recovery.auto_resume。嵌入 Rust 的宿主需要定期调用 Harness::tick_scheduler。升级前备份状态目录，SQLite 数据库会由版本 16 升至 17。已有任务保持原有执行模式。

```sh
clavisctl mission '{
  "goal":"给出有文件依据的项目启动步骤",
  "rolling":true,
  "allowed_tools":["list_files","read_file"],
  "max_steps":36,
  "max_rounds":36,
  "milestones":[
    {"title":"清点","objective":"列出工作区文件","acceptance":"识别实际存在的项目说明和构建清单"},
    {"title":"读取","objective":"阅读实际存在的说明和清单","acceptance":"列出启动命令及依据文件"},
    {"title":"复核","objective":"重新核对启动步骤","acceptance":"标明所需条件和未能实际运行的部分"}
  ]
}'
```

也可以省略 milestones 让模型生成路线图。使用 mission-plan 预览，然后提交返回的 proposal，可避免再次生成。滚动模式要求 2 至 32 个阶段，每段至少分配 5 轮模型调用。每段限额等于总限额除以阶段数向下取整，仍受配置上限约束。若只有一个阶段，请省略 rolling。只读示例没有执行启动命令的权限。

## 如何处理等待输入

先运行 `clavisctl mission-status ID`。当 status 为 needs_input、paused 为 true 时，阅读 reviews 中 state 为 blocked 的原因或 questions 中尚未回答的问题。核实信息后按当前 revision 提交修订。下例假定当前 revision 为 0，且已确认工作区内有 README.md。

```sh
clavisctl mission-revise ID '{"expected_revision":0,"instruction":"以工作区根目录的 README.md 为依据，缺少的依赖标记为未确认。"}'
clavisctl mission-resume ID
clavisctl mission-status ID
```

- 未回答时直接恢复会被拒绝。修订会同时传给尚未启动的阶段，所以应只填写适用于后续工作的指令。每个任务最多有 8 次宿主修订，单条至多 1024 字节。修订次数耗尽时，需取消无法继续的任务，核对已完成的工作后单独提交剩余目标。
- 阶段交接处的策略审核没有可用工具。它只能提交理由、引用的上一阶段序号和连续阶段的执行建议。审核结果不能改变里程碑、验收条件、授权、依赖或预算。审核失败最多再请求一次。两次失败或需要澄清会暂停。宿主明确修订后，由原执行器继续规划，审批和验收照常进行。
- 阶段执行器在未完成计划时向用户提问，若还剩至少 3 轮且有修订额度，会保存原任务和后继队列。答案在恢复事务内写入原会话一次。已执行操作保留原记录。审核未通过、未知副作用、拒绝授权等终态不会自动重试。
- 每次策略请求发出前，先持久化轮数和尝试次数。崩溃后最多重新请求一次。保存策略与更新检查点在同一事务中完成。模型服务可能收到两次请求。此机制不保证外部工具操作恰好一次。
- reviews 给出审核状态、尝试次数和建议。questions 记录阶段问题和宿主答案。它们及阶段摘要属于私有数据，请避免输入凭据。默认仍用已配置的模型做独立无工具请求，并未另外部署独立审核模型。

## 复现验证

```sh
cargo test --locked --test mission_sdk
cargo test --locked --test daemon missions::
```

SDK 测试使用 24 个阶段、288 次实际文件读取和 23 次滚动审核，在第 42 次操作后重开运行时。守护进程测试在第二阶段审核时杀掉进程，重启后验证计费轮数和工具记录，并测试越权字段、输入澄清和版本冲突。两类测试都使用确定性模型替身，不能据此推断真实模型的规划质量或多天运行可靠性。
