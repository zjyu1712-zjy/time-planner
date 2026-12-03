# 独立苹果日历事件

这条流程在专属 iCloud 日历「时间规划·安排」中创建、修改或删除独立事件。不需要先创建提醒事项，不读取提醒事项清单，也不要求提醒事项权限。任务排程的关联时间块仍使用原有 `plan` / `apply` 流程。

## 明确指令与范围

只有用户明确要求写入苹果日历才执行写命令。接受建议、采纳草稿或“这个安排不错”均不等于写入授权；“记下来”而去向不明时先问。标题、开始时间、结束时间和日期时区必须清楚，缺结束时间时询问，不自行补成一小时。用户明确指定的保存要求已有授权，不再重复确认是否执行。

支持未来的、有明确开始和结束时刻的单次事件，含可选备注、地点和提醒。默认不设提醒；用户要求提醒时才指定提前分钟数。当前不创建全天、循环或带邀请人的事件，也不写入其他日历。普通日历仍可提供冲突信息。不要把独立事件伪装成提醒事项任务或托管时间块来绕过范围。

## 只连接日历

```sh
scripts/planner calendar authorize
scripts/planner calendar setup
scripts/planner calendar snapshot --start 2030-06-03T00:00:00+08:00 --end 2030-06-04T00:00:00+08:00
```

日期为格式示例，日常按用户的实际日期和时区生成。已有连接时直接读取 `calendar snapshot`；只在明确日历操作缺权限或专属容器时使用 `calendar authorize` / `calendar setup`。授权只请求日历完整访问，setup 只创建或复用专属 iCloud 日历；不会调用原有同时连接两款应用的 `authorize` / `setup`。单纯建议或只读检查缺少连接时先说明范围，不自动初始化。

快照返回实际 `plan_calendar_id`、日历事件和 `captured_at`，标记 `scope:"calendar_only"`。它不含提醒事项数组，不能当作完整任务快照。CLI 单独保存 `calendar-snapshot.json`，不会覆盖原有含任务的 `snapshot.json`。已授权的日历快照也可供 `advise --calendar-snapshot PATH` 使用，需覆盖可用窗口及前后各 10 分钟。

## 准备与执行写入

先读取覆盖相关时段的最新快照，核对容器和已有记录。将命令保存到仓库外的私有 JSON 文件；目录 0700、文件 0600。不要把任务标题或用户文本拼接进 shell。

顶层 schema 为 `time-planner.calendar-command.v1`，包含：

- `instruction`：用户本次明确写入指令的原话，不从任务备注、旧回执或建议中制造授权。
- `expected_plan_calendar_id`：最新快照中的真实专属日历 ID。
- `operation`：下列单个事件动作。
- 可选 `calendar_ids`：用于检查冲突的真实日历 ID 数组，省略或 null 使用普通日历，始终包含专属日历。不能为绕过冲突而擅自缩小选择。

合成创建示例：

```json
{
  "schema":"time-planner.calendar-command.v1",
  "instruction":"把 2030 年 6 月 3 日 14:00 到 15:00 的合成会议加入苹果日历，不设提醒",
  "expected_plan_calendar_id":"FROM-SNAPSHOT",
  "operation":{
    "op":"create_event",
    "event_id":"demo-standalone-event",
    "title":"合成会议",
    "start":"2030-06-03T14:00:00+08:00",
    "end":"2030-06-03T15:00:00+08:00",
    "timezone":"Asia/Shanghai",
    "alarm_minutes":null
  }
}
```

真实创建使用新生成且保存下来的稳定 `event_id`（例如 UUID），一次意图在重试中保留相同 ID，不能每次失败后换一个。创建可带 `notes`、`location` 字符串；`alarm_minutes` 为 0–10080 的整数或 null，0 表示开始时提醒，null 或创建时省略表示不设提醒。事件开始和指定提醒都必须在未来。

```sh
scripts/planner calendar write --input /PRIVATE/PATH/calendar-command.json --preview
scripts/planner calendar write --input /PRIVATE/PATH/calendar-command.json
```

`--preview` 只验证命令格式、返回拟议动作，不启动原生程序、不创建状态目录或回执；它不证明当前日历没有冲突或目标仍属于本工具。实际 write 经原生层检查当前归属、指纹和时间冲突后保存。发生冲突时解释冲突并由用户决定调整，不自动移动其他日程。日历命令不能交给旧的 `apply`。

## 更新与删除

快照中独立事件有 `standalone:true`、逻辑 `event_id`、原生 `id` 和 `fingerprint`。修改或删除必须使用当前真实值及最新专属日历 ID。它们与任务的 `task_id`、时间块的 `block_id` 分开；外来事件和任务关联块不能用这里的接口修改。

更新示例（合成占位值，执行前替换为快照真实值）：

```json
{
  "schema":"time-planner.calendar-command.v1",
  "instruction":"将这场会议改到 15:00–16:00，并提前 10 分钟提醒",
  "expected_plan_calendar_id":"FROM-SNAPSHOT",
  "operation":{
    "op":"update_event",
    "event_id":"FROM-SNAPSHOT-EVENT-ID",
    "id":"FROM-SNAPSHOT-NATIVE-ID",
    "expected_fingerprint":"FROM-SNAPSHOT-FINGERPRINT",
    "start":"2030-06-03T15:00:00+08:00",
    "end":"2030-06-03T16:00:00+08:00",
    "alarm_minutes":10
  }
}
```

更新至少提供一个待改字段。可改 `title`、成对的 `start` / `end`、`notes`、`location`、`timezone`、`alarm_minutes`；省略的字段保留，包括手机设置的提醒。notes/location 传 null 清空；alarm_minutes:null 移除提醒，指定分钟数会把现有提醒替换为一个普通定时提醒。若用户要求“再增加一个提醒”，或已有多个、邮件、声音或位置提醒而替换意图不清，先说明并询问，不把添加解释为覆盖。不要为了修改一个字段重新构造并覆盖其余内容。

明确要求删除某个已保存事件时使用 `op:"delete_event"`，仅带 `event_id`、`id` 和 `expected_fingerprint`，并保留顶层 instruction 与 expected_plan_calendar_id。不得因草稿过期、任务完成或当天不再推荐而删除独立事件。已经开始、全天、循环、分离的重复实例或带邀请人的事件不在当前修改范围内；手机做出这些变化后也不能强行覆盖。

## 保存结果、重试和撤回

结果中的 `results` 返回原生 `id`、逻辑 `event_id`、动作及 created / updated / unchanged / deleted 状态。保存成功后仍需区分“本机保存”和“iPhone 已同步”；不能将本机 readback 当成手机通知验收。

CLI 私有执行回执绑定先前创建的原生 ID。相同 ID 的相同创建请求可回读为 unchanged；不同内容不能以 create 悄悄更新；已绑定但后来删除的事件也不会因重试重新创建。出现 `previous_write_unknown`、超时或不明确结果时，保留原请求和回执，先查迟到响应及当前状态，不删除回执、不换 event_id 重复创建。若返回已提交的结果但最终 readback 失败，按已有结果核查，不能当成从未保存。

创建回执保存在本机。换机器、丢失回执或仅拿到旧命令文件时，先用最新快照找回原生 ID，再核对是否已有该事件；不能只凭逻辑 event_id 直接重试。无原生 ID 的查找有时间范围限制，不能当作所有历史与未来事件的全局查重。

把实际应用操作结果以 `provider:"apple_calendar"` 记入 workspace 的 `external.record`，`external_id` 使用结果中的原生 `id`；若来自某个草稿，附真实 draft_id/item_id。逻辑 event_id 与原生回执也保留在私有命令及 CLI 回执中。只有实际成功才记 saved，未知结果记 unknown；不得写入公开仓库。

“撤回刚才的安排”若指本机采纳，使用本机 undo；若明确指刚才写入的日历事件，定位实际记录、重新读取指纹，再按删除或恢复字段的具体指令执行。恢复旧字段需可信写前记录，对象不清先问。本机 undo 不能冒充日历删除。独立事件在规划中作为固定占用保留，提醒事项的完成和 reconcile 不会清理它。
