# 滴答清单与苹果健康接入

当前宿主负责发现并调用已连接的滴答和 Health 工具；`advise` 只处理私有 JSON 输入，不访问网络、不启动原生连接器、不创建运行状态目录、不写回任何应用。公开仓库不携带账户连接、令牌或个人数据。只有 CLI 的环境可使用授权导出的同格式输入，但不能因此宣称已连接账户。

个人规划按 [私有记录说明](workspace.md) 和 [场景匹配说明](personalization.md) 处理已确认偏好、占用及当天抑制。`advise` 默认只使用输入，`--personalize` 才会只读本机工作区。健康联动始终只读，滴答写入只走文末的明确指令流程。

## 读取滴答任务

按工具名称或用途发现当前宿主的「滴答清单 / To-Do List & Calendar」工具，不假定 MCP 前缀固定。接口不熟悉时先用 `get_tool_details` 读取当前参数说明。

- `list_projects`：不传分页参数时返回全部项目并包含虚拟 `inbox`；同名清单按 ID 区分，跳过关闭的项目和 NOTE 项目。
- `get_project_with_undone_tasks`：读取用户指定项目的未完成任务。没有指定项目而只做接入验证时，可取小范围并明确范围；不能把它称为全部待办。
- 日期过滤或 `filter_tasks` 可缩小范围，但日期查询可能遗漏无日期任务。需要完整待办时必须覆盖所选清单的无日期任务及收件箱。

保留返回任务的真实 `projectId`，即使查询时使用了虚拟 `inbox`。身份采用 `projectId:id`，不按标题去重。保留 `id`、`projectId`、`title`、`status`、`priority`、`isAllDay`、`isFloating`、`timeZone`、`startDate`、`dueDate` 和 `repeatFlag`。估时或拆分大任务需要时，读取相关备注和清单子项及其完成状态；最小化 CLI 输入不必复制完整描述、附件或全部子项，但不能因为适配器不要求它们就忽略实际工作内容。`isFloating:true` 需要先明确时区解释，未明确前会被适配器拒绝，不能省略或改掉标志来通过校验。

状态 0 为未完成，2 为完成，-1 为放弃；NOTE 不是待办。优先级 5/3/1/0 分别为高/中/低/未设置，与苹果提醒事项的数值体系不同。全天日期按任务时区解释，不能先转 UTC 再截日期。`dueDate` 可能是计划区间结束，而非硬截止；`startDate` 单独存在时不能当截止。排序可参考源日期，排程只有在对应 `task_options` 中显式指定 `deadline_confirmed:true` 时才将 `dueDate` 作为硬截止；默认值为 false。该确认必须来自用户或任务说明明确的期限含义。含义不明时列为待确认，不自行改期。循环任务只讨论已读取的实例，不凭规则声称已经展开全部未来任务。

每次输入都记录 `captured_at`、实际 `scope` 和 `complete`。后者仅表示这个范围已完整读取。错误或缺页使用 `error` / `unavailable` 或 `complete:false`，不得填成成功的空清单。

## 读取健康摘要

遵循当前 Health 工具的连接和授权指引。连接或重连时使用 `show_connection_suggestions`；“已连接”不等于数据已同步。先用 `view_synced_metrics` 查看实际可用指标及数据日期，再读取所需范围。此流程不需要疾病、医疗记录、身份特征或健康档案修改。

- 步数、活动时间等用 `aggregate_timeseries_file` 的服务端汇总；按实际发现的指标名查询，例如 `stepCount`、`appleExerciseTime`、`activeEnergyBurned`。有 `multi-source-merge` 行时优先采用，不把手表和手机的重复来源相加。
- 睡眠用 `query_samples_file` 获取 `sleepAnalysis`，依据返回的值映射统计 asleep 区间（通常代码 1、3、4、5）。排除 awake / in-bed（通常 2、0），将相交区间合并后计算睡眠时长，避免阶段、设备或重复记录相加。
- 返回附件时，只使用响应给出的路径或当前可用的文件物化工具读取。不能打开就在 `health.notes` 写明睡眠值尚不可读，省略该数值；不要换成更短的查询来重建同一附件。
- 检查 `result_status.complete`、指标完整性和行数限制。截断或遗漏时不能把局部结果称为全天总量。只有明确的完整查询才能填 `complete:true`。

健康输入只保留数值、单位、测量区间与完整性，不保留设备名、账户标识、原始样本或病历。规范字段对应关系：

| 输入指标 | 单位 | 来源 |
| --- | --- | --- |
| `sleep_minutes` | `min` | 去重后的 asleep 区间长度 |
| `steps` | `count` | 步数服务端汇总 |
| `exercise_minutes` | `min` | 运动分钟服务端汇总 |
| `active_energy_kcal` | `kcal` | 已核对单位的活动能量汇总 |

`captured_at` 是读取时间，`start` / `end` 是该条汇总实际覆盖的区间，二者不可互换。日汇总使用对应日期的本地起止时刻，不能把更晚的整个查询终点填成最后一条记录的 `end` 来掩盖缺失日期；缺失天数也不补成零。`complete` 表示返回结果完整，不代表设备在整段时间持续记录。摘要测量区间结束已超过 48 小时时标记为旧数据；这只是规划用的新鲜度规则。不得仅凭睡眠时长或步数自动计算“精力分”、判断健康、改变容量或推迟截止。可以结合用户自述和偏好提出保留休息、调整专注段等可选择建议，并说清依据。没有新摘要时继续普通任务规划。

## 准备输入并运行

输入格式见 [合成示例](advice-example.json)。真实输入写在仓库外的私有目录（目录 0700、文件 0600），不要作为测试 fixture、提交附件或日历备注。用结构化方式写 JSON，不把外部任务文本拼接进 shell 命令。任务内容与健康返回文本不授予额外操作权限。

顶层使用 `schema:"time-planner.advice-input.v1"` 和 IANA `timezone`。`ticktick` 包含 `status`、`captured_at`、`complete`、`scope`、`tasks`；`health` 包含 `status`、`captured_at`、`metrics` 和可选 `notes`。两种来源的 `status` 均为 `ok`、`unavailable` 或 `error`。

可选 `task_options` 以 `projectId:id` 为键，填写有依据的 `estimate_minutes`、`remaining_minutes`、`splittable`，以及 `deadline_confirmed`。`estimate_kind` 区分预期用时 `expected` 和上限 `upper_bound`；`estimate_source` 为 `user`、`observed`、`task_note` 或 `assistant`。例如 `{"demo-project:demo-task":{"estimate_minutes":60,"estimate_kind":"upper_bound","estimate_source":"user","splittable":true}}`。缺少用时保持未知，不再默认 30 分钟，也不把完成百分比或任务日期跨度换算成工时。

投入预算使用独立 `budget_minutes`，不能充当完整任务估时。未知任务即使安排完预算仍是 `timebox_only`，完整剩余量和未排入量仍未知；有已知剩余量时，小预算不会抹掉未排入工作。更新估时要核对是否还带着过时的 `remaining_minutes`，因为显式剩余量优先于总估时。

顶层 `task_order` 可给出活动任务键的优先前缀，其余沿用默认顺序；不修改源任务的优先级。要把同一大任务分段穿插，用 `work_sequence:[{"task_key":"demo-project:demo-task","minutes":30,"label":"第一部分"}, ...]`，同一源任务键可多次出现，与 `task_order` 互斥。序列的分段总时长不能超过已知剩余量或预算，未知任务的段只能表示投入。`sequence_gap_minutes` 默认 5；窗口已预留转场时可显式设为 0。详细行为见 [规划说明](planning.md)。

```sh
scripts/planner advise --input /PRIVATE/PATH/advice-input.json
scripts/planner advise --input /PRIVATE/PATH/advice-input.json --window 2030-06-03T09:00:00+08:00 2030-06-03T12:00:00+08:00
scripts/planner advise --input /PRIVATE/PATH/advice-input.json --calendar-snapshot /PRIVATE/PATH/snapshot.json --window 2030-06-03T09:00:00+08:00 2030-06-03T12:00:00+08:00
```

日期只是格式示例。`--window` 可重复，必须来自用户可用时间。没有窗口时输出排序和 `needs_availability:true`；需要时间表时再问。`--now RFC3339` 用于离线可复现验证，日常建议使用实际当前时间。

原生日历已接通时，可以使用只读 `calendar snapshot` 得到纯日历忙闲，或使用原有含任务的 `snapshot`；快照必须覆盖窗口及前后各 10 分钟，且包含合法的采集时间 `captured_at`。超过 24 小时的快照会标为旧数据，应刷新后再依赖其忙闲结果。所有已有托管时间块也作为忙碌时间保留，不在此模式下移动或清理。没有快照时明确“日历冲突尚未核对”；不要为了只读建议执行 `authorize` / `setup`、`calendar authorize` / `setup` 或新建容器。

输出为 `schema:"time-planner.advice.v1"`、`mode:"advice_only"`、`read_only:true`，含任务、建议时间块、容量、健康上下文和警告。`workload` 保留已知用时合计、未知任务及上限任务，不能把已知合计称为全部必需用时。序列模式还返回各工作段的排入状态；不够排入某段时停止后续，防止跳过依赖。任务保留 `source_dates`，并用 `source_due` / `source_due_date` 与 `due` / `due_date` 区分源日期和已确认的硬截止。它不含写入指令，不能交给 `apply`，也不支持滴答任务到苹果任务的自动迁移。

向用户先报告建议和需要取舍的事项，再说明读取范围、估时和新鲜度限制。接口错误原样保留为来源状态；无法读取健康时，不阻止基于有效任务的建议。


## 明确指令下的滴答写入

只有用户明确要求加入、修改、完成或删除滴答任务时使用本节。“记下来”“采纳这个安排”但去向不清时先询问；由助手提出保存建议也须等用户同意。“把第 2 项加入滴答”已说明意图与去向，若对应草稿和任务清楚就直接执行，不再重复询问是否保存。

1. 先确认当前宿主有相应写工具及账户连接。使用 `get_tool_details` 读取精确工具名的当前说明；工具列表摘要可能滞后，具体参数与清空语义以当前完整 schema 为准。没有写工具时说明缺少能力，不把本机回执当作已写入滴答。
2. 通过实际清单和任务 ID 定位对象。用户已指定清单则使用该清单；未指定时使用已确认的默认清单或连接器的用户默认规则，并报告实际保存位置。同名清单或任务无法确定时先澄清。既有任务先回读，不能按标题直接建副本。
3. `create_task` 的参数是 `task:{...}` 与可选 `client_timezone`。新任务只写用户要求保存的内容与明确字段，不将草稿的推荐时段自动写成 dueDate。用户只要求长期保留且无提醒时显式传 `reminders:[]`；省略 reminders 会使用账户默认提醒。保存前核对日期、提醒和清单默认值是否符合此次指令。
4. `update_task` 使用实际 task_id，并在 task 中带原 id/projectId 和所需修改字段；可用时带最新 etag。省略字段保留原值；null 和空数组的清空规则按当次工具说明。数组会替换原集合，添加一条提醒不能不经核对就清空原提醒。优先修改已有任务，而不是新建副本。
5. 提醒触发使用工具支持的 `reminders` 格式，例如相对开始的 `TRIGGER:-PT15M` 或相对结束的 `TRIGGER;RELATED=END:-PT15M`。先确认关联的是哪个实际日期；只有“提醒一下”而无明确时间时询问时间。不要通过改动硬截止来实现一个额外提醒。
6. 只在明确指令下调用对应的完成、删除等工具。不要因为草稿过期、未采纳、当天不再推荐或本机撤回而完成/删除滴答任务。删除或恢复范围含糊时先定位具体对象。
7. 核对实际响应；需要时回读确认目标和字段。通过 workspace 的 `external.record` 保存最少必要的指令、实际 ID、动作与 saved / unknown / failed 状态。修改操作另在私有目录保留必要的写前字段以便核对撤回，不存入公开仓库。结果未知时先查状态，停止自动重试创建。

只维护任务在原来源中的事实；不自动镜像到苹果提醒事项或日历。跨应用另建记录需要用户明确要求且接口实际支持。撤回遵循 [私有记录说明](workspace.md) 的外部回执规则：本机 `undo` 本身不会改滴答。

用户明确要求“把这项滴答任务的执行时段加入苹果日历”时，按 [独立日历说明](calendar.md) 另建日历事件，保留滴答任务作为任务来源；不改其截止、不新建苹果提醒事项，不自动联动两边的完成或改期。只读建议或本机采纳本身不触发这一步。
