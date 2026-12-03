# Time Planner · 时间规划助手

一个在 Mac 上运行的时间规划 skill。以滴答清单保留长期任务，将背景、偏好和规划草稿保存在本机；汇总苹果日程与授权健康摘要，提供今日／本周建议。采纳建议只更新本机计划，加入滴答、日历或提醒事项须有明确指令。

AI 宿主负责通过已连接工具读取来源，并在明确指令下操作滴答；Python CLI 负责私有规划状态、汇总与排程。只读建议不会修改应用，健康始终只读。单独的 Swift EventKit 连接器负责托管的苹果提醒事项和关联日历块，经 iCloud 同步后由 iPhone 原生应用提醒。

无需为本工具另建服务器或配置模型 API 密钥。宿主必须提供所需连接器；下载仓库不会自动获得滴答或健康账户权限，独立 CLI 只消费授权导出的 JSON。

## 功能

- 保存有有效期的规划背景；只有明确说“记住”或同意保存时，才保存长期偏好。值得记住但尚未确认的内容可以先建议保存。
- 管理草稿、稳定编号与采纳集合，支持“只采纳第 2 项”“撤回刚才的安排”“这个建议今天别再提”。本机操作不产生应用写入。
- 汇总今日／本周的固定安排、真实任务、临时提醒、未定日期任务、已采纳计划和待选建议；保留来源、范围和时效。
- 用户明确要求时，通过宿主工具保存或更新滴答任务；含义不清或助手建议保存时先询问。
- 读取所选滴答清单的未完成任务，保留源日期、优先级、全天语义和任务身份，输出排序与时间安排建议。
- 使用必要的睡眠、步数和活动摘要作为可选择的规划参考；明确标记数据时间、缺失、范围不完整和超过 48 小时的旧数据。
- 收集任务的真实截止时间、估时、剩余工作量、优先级和可拆分性。
- 按明确给定的可用时间安排任务；有日历快照时检查冲突，没有时说明尚未核对。未给可用时间时先提供排序，不编造时间表。
- 默认采用 45–60 分钟专注块、10 分钟间隔和 25% 机动时间。
- 在独立的苹果原生流程中，将任务写入「时间规划·任务」，将时间块写入「时间规划·安排」。其他日历只用于判断忙闲。
- 时间块默认提前 5 分钟提醒；任务在真实截止时间提醒，不给仅日期的截止时间编造时刻。
- 回读手机已同步的修改，保留手动移动或锁定的安排；支持完成任务与清理未来安排。
- 写入前检查指纹和归属，保存执行回执；超时结果未知时停止新的写入，避免重复创建。

## 环境要求

- macOS 14 或更新版本。
- Python 3.11 或更新版本。
- 可用的 Xcode Command Line Tools（`xcrun swiftc` 和 `codesign`）。
- Mac 与 iPhone 使用同一 Apple 账户，两端均开启 iCloud 日历和提醒事项。
- iPhone 允许日历和提醒事项发送通知。

以上 Mac 及 Xcode 要求用于构建苹果连接器。`advise`、`workspace` 和 `overview` 入口不启动该连接器，也不需要日历或提醒事项权限；滴答和健康读取依赖当前宿主中的对应连接。苹果原生流程使用 EventKit 完整访问权限，但实现只修改专属清单和带有本工具元数据的专属日历条目。首次连接由用户在系统弹窗中授权。

## 安装

```sh
git clone https://github.com/zjyu1712-zjy/time-planner.git
cd time-planner
bash scripts/build_bridge.sh
python3 scripts/install.py
```

安装位置：

- Skill：`~/.codex/skills/time-planner`
- 原生连接器：`~/Applications/TimePlannerBridge.app`
- 本机运行数据：`~/Library/Application Support/TimePlanner`

构建脚本在本机编译并进行 ad-hoc 签名；仓库不提供预编译或 Apple 公证的应用。安装器只替换可识别的本工具安装，先备份旧版本，保留运行数据。

首次连接苹果应用（仅使用滴答与健康建议时可跳过）：

```sh
~/.codex/skills/time-planner/scripts/planner doctor
~/.codex/skills/time-planner/scripts/planner authorize
~/.codex/skills/time-planner/scripts/planner setup
```

在权限弹窗中允许访问日历和提醒事项。`setup` 会创建或复用专属 iCloud 清单和日历；找不到 iCloud 时会报错，不会悄悄改用本机日历。

## 使用

在支持 skill 的宿主里加载 [SKILL.md](skill/SKILL.md)，例如在 Codex 中说：

> 用 time-planner，读取我的滴答待办和可用健康摘要，先给今天的规划建议，不修改应用数据。

宿主按 [接入说明](skill/references/integrations.md) 发现读取工具、处理数据完整性，再准备私有输入。不要把真实任务或健康摘要放进仓库。`advise` 只输出 JSON，不联网、不调用原生应用、不创建运行状态目录，也不产生可交给 `apply` 的写入计划：

```sh
~/.codex/skills/time-planner/scripts/planner advise --input /PRIVATE/PATH/advice-input.json
~/.codex/skills/time-planner/scripts/planner advise --input /PRIVATE/PATH/advice-input.json --window 2030-06-03T09:00:00+08:00 2030-06-03T12:00:00+08:00
```

不提供窗口时返回排序和 `needs_availability:true`；具体时间表需提供真实可用时间。已有原生日历快照可通过 `--calendar-snapshot PATH` 传入，覆盖窗口及前后 10 分钟。未提供时会标明日历冲突未核对。

滴答的计划日期不自动等于硬截止；只有任务说明或用户已明确期限时，才在私有输入中设置 `deadline_confirmed:true`。健康摘要只提供上下文，不自动改变工作容量或真实截止。

无需连接账户即可用合成数据验证新入口：

```sh
skill/scripts/planner advise --input skill/references/advice-example.json --now 2030-06-03T08:00:00+08:00
```

### 私有规划记录和总览

对话里可以继续说：

> 今天下午可能出门，先作为今天的背景。
> 记住，我上午优先安排写作。
> 只采纳第 2 项，不加入任何应用。
> 撤回刚才的安排。
> 这个建议今天别再提，但保留原待办。
> 汇总本周固定安排、任务和已采纳计划。

宿主使用 [私有记录说明](skill/references/workspace.md) 准备命令和来源输入：

```sh
~/.codex/skills/time-planner/scripts/planner workspace --input /PRIVATE/PATH/workspace-command.json
~/.codex/skills/time-planner/scripts/planner overview --input /PRIVATE/PATH/overview-input.json --period today
~/.codex/skills/time-planner/scripts/planner overview --input /PRIVATE/PATH/overview-input.json --period week
```

背景和草稿过期后退出有效规划，未采纳建议不变成逾期任务。当天不再推荐仅影响建议展示，不抹去真实截止或已采纳安排。`undo` 撤回本机草稿操作；应用记录需要明确撤回指令与单独处理。

这些记录在本机私有目录，文件 0600、目录 0700，不跨设备同步、不发送通知。`advise` 仍为纯输入入口，宿主先读取有效记录，再把确定占用和已采纳时段落实到可用窗口中。

### 明确保存到应用

“采纳”与“保存到应用”分别处理。用户可说“把第 2 项加入滴答清单”；宿主按 [滴答写入说明](skill/references/integrations.md) 调用当前连接器，回读真实结果并保存私有回执。建议的时间段不会自动成为任务截止，健康数据不会被写回。未指定去向的“记下来”先澄清，不默认创建应用记录。

### 苹果原生操作

只有用户明确要求苹果应用操作时才使用这条流程，例如：

> 用 time-planner，把苹果提醒事项中的这三个任务安排到今天 14:00–18:00，并写入日历。

也可以直接调用 CLI。下面的日期仅为格式示例，执行时替换成实际日期和时区：

```sh
~/.codex/skills/time-planner/scripts/planner add "读完论文" --due 2030-06-04 --estimate 90
~/.codex/skills/time-planner/scripts/planner plan --window 2030-06-03T09:00:00+08:00 2030-06-03T12:00:00+08:00
~/.codex/skills/time-planner/scripts/planner apply /ABSOLUTE/PATH/TO/GENERATED-PLAN.json
```

`add` 直接创建苹果提醒事项；`plan` 只生成苹果任务的计划文件；`apply` 使用返回的真实计划路径写入安排。滴答只读建议不能用于该写入流程，也不会自动复制为苹果任务。当前原生桥的日历块必须关联托管提醒事项任务，独立会议及滴答任务直接写入日历尚未实现。没有配置或提供可用时间时，不会假定朝九晚五。其他本机 agent 也可调用相同的 JSON CLI；本仓库的默认安装目标是 Codex。

完整命令、配置、任务修改和同步排查见 [使用说明](skill/references/usage.md)。

## 验证 iPhone 提醒

```sh
~/.codex/skills/time-planner/scripts/planner test-notification --mode both --minutes 5
```

命令创建明确标注为测试的提醒事项和日历事件，返回各自实际通知时间以及本机保存结果。两种通道的通知时间至少相隔两分钟。

1. 先在 iPhone 确认两项记录都已同步；必要时在日历列表下拉刷新，重新打开提醒事项。
2. 确认两款应用允许锁定屏幕通知，并检查专注模式是否会静音。
3. 锁定手机，按返回时间观察通知。要验证 Mac 离线场景，应在记录已同步后再让 Mac 休眠。

本机保存成功不代表手机已同步或通知已送达，需以手机实际观察为准。测试记录保留供复核，不自动删除其他内容。

## 运行边界

- 滴答读写依赖当前宿主连接器；CLI 自身不登录滴答或管理账户凭证。写入须有明确指令；健康只读，没有自动跨应用任务镜像或完成状态同步。
- 到期记录立即退出有效规划；`prune` 或下一次成功的本机变更会清理过期背景、草稿、抑制及对应撤回原文。只读查询不改盘，没有后台定时清理，也不自动删除应用记录或进行磁盘安全擦除。
- 苹果提醒事项读取范围限于专属清单，普通日历提供忙闲；来源不可用或读取不全会在总览标明。
- 连接成功与数据同步是不同阶段。睡眠附件不可读取、指标缺失或数据过期时，明确报告限制并继续普通任务规划，不推断医学结论或“精力分”。
- 已同步到手机的原生提醒由 iPhone 执行；AI 重新规划和本机自动化仍需要 Mac 在线。
- Skill 本身不会定时运行。需要每日复盘或定时重排时，应在所用宿主中另行配置自动化。
- 在手机完成提醒事项不会立即取消日历中的独立提醒；需要在连接器运行时执行 `reconcile`，或手动处理相关日历块。
- 冲突检查只针对本机已经收到的状态，无法发现另一台设备尚未同步的修改。
- 计划和回执可能含私人日程，请留在本机；仓库不包含实际账户信息、用户日程或测试回执。

## 开发与测试

Python 测试只使用临时目录和模拟桥接，不访问真实苹果数据：

```sh
python3 -m unittest discover -s tests -q
```

Swift 核心验证不访问 EventKit：

```sh
mkdir -p .build/module-cache
xcrun swiftc -warnings-as-errors -module-cache-path .build/module-cache native/Core.swift tests/native_validation.swift -o .build/native-validation
.build/native-validation
```

再运行 `bash scripts/build_bridge.sh` 验证完整应用构建和签名。手机通知需要上述独立实测。

目录说明：`skill/` 是技能与 CLI，`native/` 是 EventKit 连接器，`scripts/` 是构建与安装工具，`tests/` 是自动化测试。只读建议接口见 [advice contract](docs/advice-contract.md)，私有记录与总览约定见 [workspace contract](docs/workspace-contract.md)，原生 JSON 接口见 [bridge contract](docs/bridge-contract.md)。
