# Time Planner · 时间规划助手

一个在 Mac 上运行的时间规划 skill。新版可结合滴答清单任务、授权的苹果健康摘要和已有日程，先提供只读规划建议；原有的苹果提醒事项与日历流程仍可用于用户明确要求的安排和提醒。

AI 宿主负责通过已连接的工具读取滴答和 Health，Python CLI 负责整理与排程。只读建议不会创建任务、修改日历或写入健康数据。单独的 Swift EventKit 连接器负责原有苹果应用流程，经 iCloud 同步后由 iPhone 原生应用提醒。

无需为本工具另建服务器或配置模型 API 密钥。宿主必须提供所需连接器；下载仓库不会自动获得滴答或健康账户权限，独立 CLI 只消费授权导出的 JSON。

## 功能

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

以上 Mac 及 Xcode 要求用于构建苹果连接器。`advise` 入口不启动该连接器，也不需要日历或提醒事项权限；滴答和健康读取依赖当前宿主中的对应连接。苹果原生流程使用 EventKit 完整访问权限，但实现只修改专属清单和带有本工具元数据的专属日历条目。首次连接由用户在系统弹窗中授权。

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

### 苹果原生操作

只有用户明确要求苹果应用操作时才使用这条流程，例如：

> 用 time-planner，把苹果提醒事项中的这三个任务安排到今天 14:00–18:00，并写入日历。

也可以直接调用 CLI。下面的日期仅为格式示例，执行时替换成实际日期和时区：

```sh
~/.codex/skills/time-planner/scripts/planner add "读完论文" --due 2030-06-04 --estimate 90
~/.codex/skills/time-planner/scripts/planner plan --window 2030-06-03T09:00:00+08:00 2030-06-03T12:00:00+08:00
~/.codex/skills/time-planner/scripts/planner apply /ABSOLUTE/PATH/TO/GENERATED-PLAN.json
```

`add` 直接创建苹果提醒事项；`plan` 只生成苹果任务的计划文件；`apply` 使用返回的真实计划路径写入安排。滴答只读建议不能用于该写入流程，也不会自动复制为苹果任务。没有配置或提供可用时间时，不会假定朝九晚五。其他本机 agent 也可调用相同的 JSON CLI；本仓库的默认安装目标是 Codex。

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

- 滴答与健康联动目前是只读建议；没有跨应用任务写回、完成状态同步或账户凭证管理。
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

目录说明：`skill/` 是技能与 CLI，`native/` 是 EventKit 连接器，`scripts/` 是构建与安装工具，`tests/` 是自动化测试。只读输入输出接口见 [advice contract](docs/advice-contract.md)，原生 JSON 接口见 [bridge contract](docs/bridge-contract.md)。
