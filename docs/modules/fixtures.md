# 本地示例与测试模块

本地 A/A 示例给两个变体相同的输入，让开发者在接入设备前核对计划、证据和报告能否对上。自动化测试在不同边界构造输入，可独立验证调度、恢复和统计规则。以下命令可在仓库根目录运行全部测试。单独调试某一层时，可在命令末尾增加 `-p test_engine.py` 等文件名模式。

```sh
uv run --locked python -W error -m unittest discover -s tests
```

## `examples.local.plugin`

`register` 提供一套能直接运行的扩展定义。场景 `fixture` 只有 `host` 角色，`fixture-linux` Profile 将 `host.mode`（`required`）设为 `check`、将 `host.tuning`（`best_effort`）设为 `optimal`，逻辑目标 ID 为 `local-fixture`。`smoke` 套件包含版本 1 的 `fixture.read`（带正整数参数 `repeat`，默认 1）。作者计划把同一产物分别命名为 `reference` 和 `repeat`，按正反两种顺序生成四个格。这样既能检查换序和配对，也有可预先计算的正确结果。[插件源码](../../examples/local/plugin.py) · [计划](../../examples/local/plan.json) · [清单](../../examples/local/inventory.json)

| 钩子 | 从哪里取值 | 如何观察结果 |
| --- | --- | --- |
| `probe` | 读取当前进程的 `XHYPER_FIXTURE_MODE`、`XHYPER_FIXTURE_TUNING` 与主机名，计算常量 `PAYLOAD` 原始字节的 SHA-256。 | `inspect` 或执行前检查可看到目标 ID、产物身份和环境事实。 |
| `prepare` | 在控制端 `apply_preset` 内读取冻结计划格中 host 角色的 `host.mode` 设置，写入进程环境变量并返回前值字典。 | 适配器先写 WAL（`prepare_entered=True, prepare_completed=False`），再把环境变量前值与新值仅存于本机 `0o600` 的 `private_env.json`，供后续回读与工作子进程隔离透传。 |
| `calibrate` | 在临时目录（`TemporaryDirectory`）写入并读回 `smoke.bin`，随即清理临时目录。 | 在正式测量前记录 `host.io_smoke` 的布尔值和状态。 |
| `exercise` | 在独立进程组的工作子进程中计算固定字节串长度（按参数 `repeat` 乘以次数，默认 21 字节）。 | 每格获得 `payload.bytes = 21 B` 点观测和一行标准输出，A/A 配对的差值为零。 |
| `restore` | 接收 `slot` 与 `applied` 字典，在 `cleanup_and_restore` 阶段核验并确认预设还原状态。 | 返回 `cleanup_state` 与可选 `restore` 窗口检查行；环境变量已由适配器按本机私有记录自动还原。 |

示例中发生的文件读写属于校准，正式指标测量的是常量字节数。拓展到实际平台时，插件须按自己的产物、目标与工作负载定义这些钩子。产物 SHA-256 与插件入口文件 SHA-256 各有用途：插件声明 `EXTENSION_NAME` 与 `EXTENSION_VERSION` 后，默认情况下入口字节的小幅改动或注释编辑会写入 `extension_drift` 审计事件而不阻塞 `resume`，仅在主版本号不兼容、名称变更、移除版本或显式传入 `--strict-plugins` 时拒绝加载。用修改后的插件开始一份新实验时，应重新运行 `plan`。[冻结文件设计](planning.md) · [扩展开发指南](../extensions.md)

## `tests.test_planning`

该模块在内存中构造两个角色、两个变体、两个用例和带别名的资源。适配器位置放一个普通对象即可进行解析测试。一个区组的变体顺序为 B、A，另一个区组只有 A，最终必须出现按声明顺序排列的六格。测试一起核对格 ID、参数默认值、清单产物身份、独占资源去重及已知能力缺项。每次重新解析分配新的计划 ID。[规划测试源码](../../tests/test_planning.py)

验证 Profile 时，测试在同一个 fixture 上分别修改匹配器、场景设置、作者覆盖项和目标角色事实，再观察每一格的有效值与来源。对未知版本、冲突单位、非法指标和环形资源别名的测试还断言错误消息能定位具体原因。新增规划行为应通过一份最小输入展示可用路径，再改变一项声明验证拒绝条件。[计划模块设计](planning.md) · [规划器入口](../../xhyper_bench/planning/resolver.py)

## `tests.test_engine`

该模块直接向 `Engine` 提供已经展开的计划。脚本化接收端分别记录 `apply` 与 `inspect` 调用，按测试指定的顺序返回回执或异常。回执中有确定的指标、条件检查和原始二进制文件。测试因此能核对尝试、资源占用、证据和事件之间的关系，包括失去确认时继续独立区组、延迟收到清理结果、发现冲突字节后保留占用，以及已关闭计划重复恢复的行为。[引擎测试源码](../../tests/test_engine.py)

崩溃测试在独立子进程中精确停在四个位置，分别是操作已准备、已记为发出、接收端已记下开始、原始字节已发布。父进程取得同步信号后读取快照、检查锁与资源占用，再强制终止控制端，使用同一状态目录恢复。接收端把实际开始的操作 ID 写入文件，可由控制端之外的证据判断执行次数。位于已发出但尚无开始记录的路径保持 `held_unknown`，其余注入位置在恢复后只产生一条实际开始记录。[执行引擎](../../xhyper_bench/engine/controller.py) · [崩溃测试](../../tests/test_engine.py)

## `tests.test_reporting`

报告测试直接构造快照的计划、计划格、尝试、指标和检查行，再将小型原始证据写入临时目录，记录其摘要。每个断言实际经过导出及离线报告入口。使用手工给定的延迟数值能独立验算统计结果，例如 A、B、C 的区组只为存在共同观测的变体求配对差值，单一目标多次记录仍算一个独立目标。[报告测试源码](../../tests/test_reporting.py)

负例覆盖目标或产物身份不明、条件冲突、原始文件损坏、越界路径和同一修订的内容不一致。测试同时保留超时等不完整观测，核对各覆盖率的分母。另有一个子进程人为禁用 SQLite 和发布后端，只读取复制出的快照，验证离线报告的依赖边界。添加指标或统计规则时，可构造有已知效果量的最小快照，同时验证该变体的独立样本数与排除原因。[可比性分类](../../xhyper_bench/reporting/observations.py) · [估计方法](../../xhyper_bench/reporting/estimators.py)

## `tests.test_cli`

命令行测试每次建立独立临时目录、复制示例插件，再以真实 Python 子进程调用 `plan`、`inspect`、`run`、`resume`、`export` 和 `report`。测试根据退出码选择读取 JSON 或诊断文本。完整流程核对四格的观测均可比、`inspect` 后未产生状态目录，以及移除插件后仍能读取导出。将原始标准输出改写后，再次报告必须检出损坏。[命令行测试源码](../../tests/test_cli.py)

测试通过追加临时钩子制造可观察的时序差异与崩溃边界。准备超过用例时限时，短用例仍能完成；正式用例超时则留下已开始、到期结束的记录；`prepare_timeout_s` 拦截慢准备并阻断中途篡改插件的工作子进程。崩溃恢复测试覆盖两类硬中断：控制端在第一格运行中途被强制终止后，`resume` 在 Slot 边界终止残留子进程组、还原外部预设文件，将该次受污染的尝试记为 `interrupted`（不计分）并继续完成其余三格；`prepare` 写入设备文件后直接 `os._exit(37)` 绕过 `finally` 时，`resume` 依据进入前 WAL 持久化记录调用 `restore` 还原文件，或在缺少 `restore` 时保持 `held_unknown` 而绝不误判为 `not_needed`。此外还验证了 `best_effort` 降级与同用例多参数 `instance_id` 及 `trend --format markdown`、延迟 `held_unknown` 恢复、第三方改写环境变量标 `partial`、`0o600` `private_env.json` 零敏感值泄漏、非空 `applied` 缺 `restore` 或 `restore` 检查行含 `fail` 拒绝返回 `verified`、`/proc` 权限受限时 `kill_recorded_worker` 返回 `held_unknown`，以及 `--inventory` 透传与外部第二扩展注册。这些用例覆盖从扩展入口到最终结果的公共接口。[CLI 分派](../../xhyper_bench/cli.py) · [本地适配器](../../xhyper_bench/local/adapter.py)
