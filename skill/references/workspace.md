# 私有规划记录与今日／本周视图

本机记录承载背景、偏好、草稿和采纳状态；真实任务继续以来源应用为准。以下命令不调用滴答、日历或提醒事项，不发送通知。默认私有目录是 `~/Library/Application Support/TimePlanner`；目录 0700、记录 0600。工作区路径拒绝放在 Git 仓库内，包括被忽略的 `.runtime`；所有真实命令输入、来源快照和回执也应放在仓库外。记录只在这台机器上使用，不因安装 skill 自动同步到 iPhone 或其他宿主。

## 先判断意图

| 用户表达 | 本机处理 | 应用操作 |
| --- | --- | --- |
| “今天下午可能出门” | 保存到今天结束的背景；不确定情况不作为硬占用 | 无 |
| “记住，我上午更适合写作” | 明确的长期偏好，保留这条授权原话 | 无 |
| “最近总在晚上加班” | 有期限的背景；可建议保存偏好，未经同意不升级为偏好 | 无 |
| “帮我规划今天” | 生成并保存草稿 | 无 |
| “只采纳第 2 项” | 更新对应草稿的采纳集合 | 无 |
| “这个建议今天别再提” | 抑制到当地次日零点 | 不删除或隐藏真实待办 |
| “把第 2 项加入滴答” | 可记录实际保存结果 | 明确指令下写入滴答 |

若用户未提供背景期限，明确用于今天的情境按当地次日零点结束；“最近”“这段时间”等会影响更长安排时，询问期限或只作为当前讨论背景。不要借一个很远的到期时间把未确认偏好长期保存。推测出的偏好只在对话中提出保存建议；只有用户同意后才写 `kind:"preference"`。

## 命令与输入

用结构化 JSON 文件传参，真实文件放在仓库外的私有目录。不要把外部任务文字直接拼进 shell。全局 `--state-dir` 必须在子命令前。

```sh
scripts/planner workspace --input /PRIVATE/PATH/command.json
scripts/planner overview --input /PRIVATE/PATH/sources.json --period today
scripts/planner overview --input /PRIVATE/PATH/sources.json --period week
```

`--now RFC3339` 用于合成数据的离线验证，日常使用真实当前时间。下方日期与标题均为合成示例。每条 workspace 请求都包含 `schema:"time-planner.workspace-command.v1"`、`action`、IANA `timezone`。

使用本机记录规划时，可用 `prune` 维护工作区。它清理过期记录并返回当前工作区，无需紧接着再调用 `show`。只读、不留记录或跳过记忆时不用 `prune`。

```json
{"schema":"time-planner.workspace-command.v1","action":"prune","timezone":"Asia/Shanghai"}
```

维护或成功变更结果中的 `pruned` 报告实际清理的 background / drafts / suppressions / history 数量。只读查询使用 show（不创建目录、不改盘）：

```json
{"schema":"time-planner.workspace-command.v1","action":"show","timezone":"Asia/Shanghai"}
```

只供今天参考的背景：

```json
{"schema":"time-planner.workspace-command.v1","action":"context.put","timezone":"Asia/Shanghai","kind":"background","text":"今天下午可能出门","expires_at":"2030-06-04T00:00:00+08:00"}
```

只有确定占用才添加成对的 `busy_start` / `busy_end`。长期偏好不填临时到期时间，必须有 `remember:true` 及非空 `instruction`，后者只记录用户真实指令：

```json
{"schema":"time-planner.workspace-command.v1","action":"context.put","timezone":"UTC","kind":"preference","text":"优先安排写作","topic":"activity","scope":{"start_time":"08:00","end_time":"11:00"},"remember":true,"instruction":"记住，八点到十一点优先安排写作"}
```

更新已有背景或偏好时传真实 `id`；删除本机记录用 `action:"context.remove"` 和 `id`。长期偏好变更也需要明确要记住的意图，不从一条临时反馈推翻原偏好。

## 草稿、编号与采纳

`show` 和 `prune` 展示的是记录清单。根据 [记忆与个性化](personalization.md) 用 `recall` 确认当时适用的规则。同一轮修订复用仍有效的来源，跨天、状态变化或数据过期时刷新。`advise --personalize` 会避开确定的背景占用和已采纳的有效时间块，另传日历快照核对日历忙闲。宿主负责把文字偏好、当天抑制和健康参考落实到建议中。没有可用窗口时继续给排序建议，不制造具体时段。

保存草稿时，`items` 顺序必须与准备展示的编号一致；期限按所讨论的今天、本周或用户明确的规划范围设置。每项可只有标题，也可包含时间段或日期；已有应用任务使用 `source` 关联原身份，滴答来源必须带真实 `project_id`。不要为草稿项新建应用任务。

```json
{
  "schema":"time-planner.workspace-command.v1",
  "action":"draft.put",
  "timezone":"Asia/Shanghai",
  "title":"今日建议",
  "expires_at":"2030-06-04T00:00:00+08:00",
  "items":[
    {"title":"整理阅读笔记","start":"2030-06-03T09:00:00+08:00","end":"2030-06-03T09:45:00+08:00","source":{"provider":"ticktick","id":"demo-task","project_id":"demo-project"}},
    {"title":"整理桌面","date":"2030-06-03"}
  ]
}
```

创建结果的 `draft.id` 是后续请求的 `draft_id`；`draft.items` 中有真实 `item_id` 和稳定 `number`。展示这份草稿对应的编号，后续操作使用该 ID。不要在筛选、排序或刷新后把原来的第 2 项改指其他内容。若出现多份草稿或编号所指不清，先询问对象。

```json
{"schema":"time-planner.workspace-command.v1","action":"draft.select","timezone":"Asia/Shanghai","draft_id":"FROM-RESULT","numbers":[2]}
```

`draft.select` 是完整替换采纳集合：`[2]` 表示仅第 2 项采纳，其余仍为建议；`[]` 清空采纳。若用户说“再采纳第 3 项”，先读取当前集合，再把原集合与第 3 项合并后提交。过期草稿不能采纳，应先给出新的适用方案。

同一句同时要求采纳和当天不再推荐时，使用一次 `draft.select`，将抑制编号放在可选 `dismiss_numbers` 中。例如 `numbers:[2], dismiss_numbers:[3]` 同时采纳第 2 项并抑制第 3 项，作为一次原子操作和一条撤回记录。不要拆成两个调用，使撤回含义取决于调用顺序。用户明确只撤回其中一部分时，按具体对象调整对应状态；含义不清时先问。

“今天别再提第 2 项”使用同一草稿 ID、`action:"draft.dismiss"`、`numbers:[2]`。有来源时按源身份抑制，无来源时按规范化标题匹配，再生成的同项建议也在当天隐藏；不要改写标题来绕过抑制。它不取消已采纳计划，不能因此忽略真实截止或从任务总览删除原记录。翌日可再次考虑；不等于必须再次推荐。

背景和草稿到期后立即退出有效视图，未采纳建议不会变成逾期任务。`prune` 及每次成功的本机变更会移除过期背景、草稿、抑制，并清除撤回快照中的对应原文；明确保存的长期偏好和外部回执保留。show / overview 只读过滤，不改磁盘文件。没有后台定时清理，物理移除发生在下一次维护或本机变更时；这不等于磁盘安全擦除，也不会清除应用历史。

## 撤回与外部回执

```json
{"schema":"time-planner.workspace-command.v1","action":"undo","timezone":"Asia/Shanghai"}
```

只撤回最近的本机草稿创建、采纳或抑制操作，不撤回长期偏好，也不调用应用。返回涉及的外部回执时，分别说明“本机计划已撤回”和“某应用记录仍在”，不能直接宣称整体撤回成功。

外部操作必须有明确的用户指令；执行后记录真实结果：

```json
{"schema":"time-planner.workspace-command.v1","action":"external.record","timezone":"Asia/Shanghai","instruction":"把第 2 项加入滴答","provider":"ticktick","operation":"create","status":"saved","external_id":"FROM-APP-RESULT","project_id":"FROM-APP-RESULT","draft_id":"FROM-DRAFT","item_id":"FROM-DRAFT-ITEM"}
```

`provider` 为 `ticktick` / `apple_calendar` / `apple_reminders`，`operation` 为 `create` / `update` / `delete` / `complete`，`status` 为 `saved` / `unknown` / `failed`。saved 必须带实际 `external_id`；`draft_id` / `item_id` 成对填写或都省略。这里只存回执，不执行指令，也不验证应用当前状态。返回 `record` 中的真实本机回执 ID 供后续关联，不能把它当成应用 ID。超时或含糊返回记为 unknown，回读确认后再决定下一步，不能将未知创建直接重试。

用户明确要求撤回应用操作时，先确定实际记录和动作，回读当前状态，检查是否有手机或其他用户的新修改。只有原先操作的对应范围可撤回；修改的原字段需有可信的写前快照，单凭 ID 回执不能恢复旧值。对象不清、撤回会影响其他记录或能力不足时说明并询问；本机 `undo` 不能替代外部撤回。默认不会删除临时提醒的完成历史。独立苹果日历事件的创建、修改与明确删除使用 [calendar.md](calendar.md) 的专用接口，不先建提醒事项；其逻辑 event_id 与原生 id 要分别保留。本机撤回不会调用该接口。

## 今日／本周总览

宿主从已授权、已选择的来源读取数据，构造统一输入。每个 provider 合并所选清单范围后只提供一条来源状态。没有读取的来源可以省略，总览显示 unread；错误或不完整来源须保留真实状态，不能填成成功空列表。

```json
{
  "schema":"time-planner.overview-input.v1",
  "timezone":"Asia/Shanghai",
  "sources":[{"provider":"ticktick","status":"ok","captured_at":"2030-06-03T08:00:00+08:00","complete":true,"scope":"demo-project"}],
  "items":[{"provider":"ticktick","id":"demo-task","project_id":"demo-project","kind":"task","title":"整理阅读笔记","status":"open","planned_date":"2030-06-03"}]
}
```

来源条目的 provider 同上；status 为 ok / error / unavailable。成功来源必须有 `captured_at`、`complete` 和 `scope`。超过 24 小时的读取标为旧数据；complete 只表示声明范围完整。

统一记录使用 `provider`、真实 `id`、`project_id`（滴答必填，苹果可省略）、`kind`（task / event / reminder）、`title`、`status`（open / completed / cancelled）。按实际来源映射：

- 滴答任务保留实际 projectId 与 id；状态 0→open、2→completed、-1→cancelled，NOTE 不作为任务。源日期含义不明时用 `planned_date`，只有确认的截止才用 `due` / `due_date`。仅有开始日期不等于截止；全天日期按源时区解释。
- 苹果提醒事项由专属清单 snapshot 的 id 映射，kind 为 reminder，completed 映射状态，due / due_date 保留原语义。该快照未覆盖其他提醒事项清单，不得扩大读取范围。
- 苹果日历使用 `calendar snapshot` 或完整 snapshot 事件的实际 id，kind 为 event。定时事件使用成对的 start / end 且开始早于结束；全天事件使用成对的 start_date / end_date，end_date 为不包含的末日。保留跨午夜事件；不因时间已过推断取消或完成。busy:false 的事件不作为硬占用，构造固定占用列表时不要混入。

真实记录按 provider / project_id / id 区分；同标题不是重复证据。已采纳计划可以引用源任务，展示为“源任务的已采纳安排”，不能再次计为一条新待办。

输出 `schema:"time-planner.overview.v1"`、`mode:"overview_only"`、`read_only:true`，含时间区间 `period`（end 不包含）与以下分组：

| 分组 | 展示用途 |
| --- | --- |
| fixed | 期间重叠的固定日历安排 |
| tasks | 期间安排、到期或已过期的真实任务 |
| reminders | 临时提醒 |
| backlog | 未定日期的真实任务 |
| accepted / suggestions | 已采纳本机计划 / 尚未采纳建议 |
| resolved | 所关联真实任务已完成或取消的本机采纳项 |
| background / preferences | 无条件限制的有效背景和偏好，省略授权原话 |
| scoped_context_count | 附带适用条件的记录总数。用 `recall` 查询目标时刻的匹配结果 |
| sources / warnings | 实际读取范围、时效和缺失信息 |

来源已完成或取消时，关联本机采纳项展示到 resolved，不继续当作待执行；相关未采纳建议也不再推荐，仍不自动改本机历史。真实任务的计划日期已过且尚未完成时仍会保留，只有确认的硬截止才能标为 overdue。

今日从用户时区零点至次日零点，本周从周一至下周一。总览为只读展示，不自动采纳建议、顺延任务、同步完成或写入应用；这些输入输出均不能交给 `apply`。
