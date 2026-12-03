# 命令与使用

在技能目录执行 `scripts/planner --help`，所有命令返回 JSON。全局参数必须放在子命令前：

```
scripts/planner [--state-dir PATH] [--bridge-app PATH] COMMAND
```

苹果原生流程的默认数据目录为 `~/Library/Application Support/TimePlanner`，默认原生程序为 `~/Applications/TimePlannerBridge.app`。`advise` 不创建该目录，也不调用该应用。`workspace` 管理同目录内独立的私有规划记录；`workspace show` 和 `overview` 只读且不创建目录，均不启动原生程序。日期时间使用带时区的 RFC3339，例如 `2030-06-03T09:00:00+08:00`；仅日期使用 `2030-06-04`。下方日期仅为语法示例，执行前按用户所在地和实际日期生成。

## 背景、草稿与今日／本周

完整意图规则、JSON 示例与撤回边界见 [私有记录说明](workspace.md)。`show` 是 workspace 输入中的 action，不是 CLI 子命令：

```sh
scripts/planner workspace --input /PRIVATE/PATH/workspace-command.json
scripts/planner overview --input /PRIVATE/PATH/overview-input.json --period today
scripts/planner overview --input /PRIVATE/PATH/overview-input.json --period week
```

本机草稿与采纳状态不产生应用记录或手机通知。长期偏好需明确“记住”；临时背景需有效期。新命令的输入与输出均不能当成原生写入计划。滴答的明确写入由宿主工具完成，见 [接入说明](integrations.md)，不是 `apply` 的用途。

## 滴答与健康：只读建议

先按 [接入说明](integrations.md) 用宿主连接器读取授权数据，并在私有目录准备输入。CLI 不负责账户登录。以下命令只向标准输出返回 JSON：

```sh
scripts/planner advise --input /PRIVATE/PATH/advice-input.json
scripts/planner advise --input /PRIVATE/PATH/advice-input.json --window 2030-06-03T09:00:00+08:00 2030-06-03T12:00:00+08:00
scripts/planner advise --input /PRIVATE/PATH/advice-input.json --calendar-snapshot /PRIVATE/PATH/snapshot.json --window 2030-06-03T09:00:00+08:00 2030-06-03T12:00:00+08:00
```

没有 `--window` 时只输出任务排序与待确认信息，不编造可用时间。没有日历快照时会标明未核对日历冲突。可重复提供窗口；离线验证可提供 `--now RFC3339`。源任务日期默认只作为参考，只有明确的 `deadline_confirmed:true` 才作为硬截止。

结果标记为 `advice_only`，不包含可执行写入指令，不能交给 `apply`。健康摘要缺失、陈旧或不完整会明确标记，任务建议仍可继续；本流程不修改滴答、健康、苹果提醒事项或日历。

## 独立苹果日历

明确要求把会议或其他单次安排加入日历时，使用 [独立日历说明](calendar.md)。不需要先建提醒事项，不依赖提醒事项权限或清单。

```sh
scripts/planner calendar authorize
scripts/planner calendar setup
scripts/planner calendar snapshot --start 2030-06-03T00:00:00+08:00 --end 2030-06-04T00:00:00+08:00
scripts/planner calendar write --input /PRIVATE/PATH/calendar-command.json --preview
scripts/planner calendar write --input /PRIVATE/PATH/calendar-command.json
```

已有授权与专属日历时跳过 authorize/setup；只读建议不自动初始化。write 输入含明确 instruction、实际目标 calendar ID 与 create_event / update_event / delete_event 单个动作。默认无提醒，缺少结束时间先询问。preview 只验证格式，不调用应用，也不替代写入时的冲突与指纹检查。

## 苹果提醒事项与关联时间块连接

```
scripts/planner doctor
scripts/planner authorize
scripts/planner setup
scripts/planner snapshot --start 2030-06-03T00:00:00+08:00 --end 2030-06-10T00:00:00+08:00
```

`authorize` 会请求 macOS 原生日历与提醒事项权限。读取数据需要完整访问权限，程序仅修改专属容器。若 iCloud 来源不可用，应先解决同一 Apple 账户和系统 iCloud 同步设置；工具不会悄悄降级到「我的 Mac」本地日历。

## 任务和排程

```
scripts/planner add "读完论文" --due 2030-06-04 --estimate 90 --priority 5
scripts/planner plan --window 2030-06-03T09:00:00+08:00 2030-06-03T12:00:00+08:00
scripts/planner apply /ABSOLUTE/PATH/TO/GENERATED-PLAN.json
scripts/planner complete TASK_ID
scripts/planner reconcile --preview
scripts/planner reconcile
```

只有明确的苹果应用指令才执行写命令，采纳本机草稿不触发这些操作。`add` 直接创建专属清单中的提醒事项；`plan` 只生成计划文件；`apply` 才写入时间块。`plan` 可重复给出 `--window START END`，可用 `--snapshot PATH` 和 `--now RFC3339` 对离线快照推演。只使用工具实际返回的计划路径和标识，不臆造。

这里的 `plan` / `apply` 日历块必须关联专属提醒事项任务；独立会议或明确要求为滴答任务另外创建的执行日历事件使用 `calendar write`，不需要中间提醒事项。独立事件不是任务完成或 reconcile 的清理对象。短期一次提醒可明确使用 `--estimate 0 --remaining 0`，避免当成待排程的长期工作；到时不自动完成或删除。`complete` 还会清理该任务未来可编辑的关联时间块，不能把这种连带清理藏在仅完成提醒事项的操作中。

若上次写入超时，下次写入会先核对原请求及迟到响应，再恢复已保存条目的原生 ID。返回 `previous_write_unknown` 表示上次结果仍不确定：保留返回的回执/响应路径，先查看回执及最新快照，不删除回执、不重复创建条目来绕过保护。只读查询仍可使用。

修改既有任务或记录剩余工作量：先 snapshot 获取 task_id、id 和 fingerprint，构建 `operations` 计划文件，再 apply。原生操作格式如下，省略字段保留原值：

```json
{"operations":[{"op":"upsert_task","task_id":"FROM-SNAPSHOT","id":"FROM-SNAPSHOT","expected_fingerprint":"FROM-SNAPSHOT","remaining_minutes":30}]}
```

支持字段：title、notes、due（有时刻）、due_date（仅日期）、priority（0 无优先级，1–4 高，5 中，6–9 低）、estimate_minutes、remaining_minutes、splittable、completed。due 与 due_date 不可同时非空。不要用一条全新任务替代已有任务。

将有时刻的截止改成仅日期时，同时传 `"due":null` 与新的 `due_date`；反向修改时同时传 `"due_date":null` 与新的 `due`。省略旧字段表示保留原值，并不表示清空。

## 工作时间配置

```
scripts/planner config show
scripts/planner config set /ABSOLUTE/PATH/TO/config.json
```

配置采用显式日期窗口，避免长期把假定作息当作用户授权：

```json
{
  "timezone":"Asia/Shanghai",
  "windows":[["2030-06-03T09:00:00+08:00","2030-06-03T12:00:00+08:00"]],
  "calendar_ids":null
}
```

没有配置时用用户此次提供的窗口。过期窗口不会继续产生新安排。calendar_ids 为 null 时使用普通日历；指定 ID 时只选择用户要求的忙闲来源，始终保留本工具的计划日历。

## iPhone 通知验收

```
scripts/planner test-notification --mode both --minutes 5
```

1. 用户已要求测试后执行；工具创建明确命名的测试条目并报告实际通知时间。不同通道分开时间，便于辨认。
2. 本机回读条目及显式 alarm；记录 ID 和时间。查看 iPhone 是否已出现对应条目，尚未看到时不要关机或声称同步完成。
3. 用户确认手机同步后，可手动合盖/让 Mac 休眠并锁定 iPhone；保留日历/提醒事项通知权限和适当专注模式设置。
4. 询问实际收到哪条通知并记录。仅记录收到的通道为通过；缺失时检查手机同步、通知权限、日历提醒设置和专注模式。
5. 测试条目保留便于复核。可在用户请求下完成测试任务并清理未来且未锁定的测试安排，不删除用户其他数据。

离线提前完成 Reminders 任务不会联动取消 Calendar 独立 alarm；若用户提前结束测试，需要在手机删除对应未来时间块。测试不能自动改变系统时间、睡眠策略或通知权限。

## 已保存但手机看不到

先区分容器同步与通知：若 iPhone 连专属日历/清单名称都没有，重复创建测试任务不能解决同步问题。确认同一 Apple 账户和两端 iCloud 开关后，在 Mac 日历「显示 → 刷新日历」、iPhone「日历 → 日历列表」下拉刷新；关闭并重新打开提醒事项。参考 [苹果同步排查说明](https://support.apple.com/en-us/102543)。

容器出现后，再核对测试标题、时间及手机通知。若同步期间错过原通知时间，重新安排一个未来测试，不把迟到条目当成准时通知的证据。出现提醒事项升级提示时先核查设备兼容性，不自动升级整个账户的数据格式。
