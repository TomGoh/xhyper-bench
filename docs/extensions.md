# 扩展 xhyper-bench

项目把实验定义、目标操作和离线分析放在三个接口上。控制端通过显式的 `--plugin FILE` 加载本地 Python 扩展，可以多次指定。注册函数的签名为 `register(registry, *, state_root)`。计划冻结时记录入口文件的名称、顺序与 SHA-256；run、inspect 和 resume 核对这些输入。可移动入口文件，仍须使用相同文件名和内容。扩展依赖的外部可执行程序、库、被测镜像与数据由扩展或部署清单标识并在现场核验。

## 增加项目、Profile 或用例

| 想增加什么 | 注册什么 |
| --- | --- |
| 项目/拓扑 | 在 `registry.scenarios[id]` 声明执行角色与条件策略。平台或部署的本地绑定放在 inventory 的 `targets`、`artifact_sets`，多个别名通过稳定目标 ID 或资源别名归并。计划可以选一版或多版。 |
| 平台 + OS Profile | 在 `registry.profiles[id]` 提供版本、角色、OS/平台匹配器和带类型设置。角色可选默认、自动或显式 Profile。框架冻结每个设置的有效值和来源。新平台使用相同的设置接口时可直接复用已有适配器。遇到新的可写设置，还需在适配器中实现它的读取、应用与核验。 |
| 用例 | 在 `registry.cases[case_id, version]` 登记角色、适用场景、适配器、参数类型、能力、独占资源、超时和指标定义。至少声明要比较的指标版本与单位，使用同一套比较规则的用例可复用适配器和报告器。声明 `ratio_scale: true` 表示允许对正参考值报告相对变化。 |
| 套件 | 在 `registry.suites[suite_id, version]` 登记有序的用例版本与参数。计划用 `suite` 选择，展开后可看到每个计划格。 |
| 执行后端 | 在 `registry.adapters[name]` 注册适配器。它负责平台独有的设置、读回、有效操作、时限、目标身份、采集和收尾。控制端拥有区组、操作意图、资源归属、尝试、证据归档与恢复调度。 |

完整的注册示例含一个 Profile、一个用例和一个套件。新增扩展可以使用同样的入口从仓库外加载。 [示例扩展](../examples/local/plugin.py) · [可用输入格式](design/plan-v1.schema.json)

## 修改框架机制时从哪里入手

| 要修改的行为 | 代码入口 | 用什么验证 |
| --- | --- | --- |
| 匹配平台与 OS、选择 Profile 或合并设置 | [profiles.py](../xhyper_bench/planning/profiles.py) 选择 Profile，[inventory.py](../xhyper_bench/planning/inventory.py) 提取目标各角色的事实。 | `tests/test_planning.py` |
| 修改用例参数、套件展开或区组顺序 | [cases.py](../xhyper_bench/planning/cases.py) 解析用例及指标定义，[slots.py](../xhyper_bench/planning/slots.py) 将同一批用例绑定到变体，按区组排程。 | `tests/test_planning.py` |
| 接入新的目标或虚拟机后端 | 后端实现 [OperationAdapter](../xhyper_bench/adapters.py) 的 `apply` 和 `inspect`，通过 `register` 加入注册表。可选的 `probe` 提供只读检查。现有本地后端将[工作进程](../xhyper_bench/local/worker.py)与负责时限和清理的[监督进程](../xhyper_bench/local/supervisor.py)分开。 | `tests/test_cli.py` 验证插件接入、超时与恢复。 |
| 改变重试、资源占用、恢复或证据入账 | [scheduler.py](../xhyper_bench/engine/scheduler.py) 决定下一次运行或恢复哪个操作，[attempts.py](../xhyper_bench/engine/attempts.py) 管理尝试和占用，[operations.py](../xhyper_bench/engine/operations.py) 负责交付操作及收取回执。 | `tests/test_engine.py` 包含强制终止控制端的恢复测试。 |
| 修改数值形态、快照或报告算法 | [measurements.py](../xhyper_bench/measurements.py) 定义实时回执与历史快照共用的数值规则。[export](../xhyper_bench/export/) 管理磁盘格式和完整性校验。离线分析读取通过校验的快照，[observations.py](../xhyper_bench/reporting/observations.py) 判定可比性，[coverage.py](../xhyper_bench/reporting/coverage.py) 计算覆盖率，[estimators.py](../xhyper_bench/reporting/estimators.py) 计算差值与区间。 | `tests/test_reporting.py` |

在仓库根目录可以用 `uv run --locked python -m unittest discover -s tests -p test_engine.py` 单独验证执行引擎。外部插件从 `xhyper_bench.planning`、`xhyper_bench.engine` 或 `xhyper_bench.local` 导入所需的公开类型，包内部的文件分工可以继续演进。

## 本地适配器与目标回执

内置 `LocalAdapter(state_root, __file__)` 适用于前台程序和**只影响本次工作进程**的预设。该适配器使用 Linux 的 pidfd 接口监控子进程，每次尝试分配私有工作目录。扩展按以下顺序提供回调：

1. `probe(slot)` 只读返回 `actual_target_id`、`artifact_sha256`、`facts`（字段名到实际值）与 `capabilities`。CLI 的 inspect 可独立调用它。已知身份应从目标或实际输入读取。
2. 可选的 `prepare(slot)` 在独立子进程中应用预设。控制端再次执行 probe，核对每个设置及适用能力、目标、产物；回读与预期不符会保存有原因的未启动记录。可将来自短测的实际条件作为 facts，按计划声明哪些条件必须一致。修改跨进程持续生效的系统设置时，应由能对账和恢复该设置的专用适配器持有资源。
3. 可选的 `calibrate(slot)` 在核验设置之后、计时之前执行主动短测。它返回带唯一 `key`、实际 `value` 和 `status` 的检查行，状态为 `verified`、`mismatch` 或 `unknown`。将会消耗首次状态的刺激安排在正式用例内；短测使用其他实例时须能证明初态独立。校准失败的数据仍留存，报告根据本计划的必需条件判定可比性。
4. `exercise(operation)` 根据 `operation["slot"]` 中的用例版本与参数执行。返回 `completed`、`metrics` 和可选的 `reason_code`，标准输出与错误输出作为原始证据保存。准备和正式观察各有超时；正式测量的端点、时钟与原值由用例选择。框架在进程结束后收回其进程组。需要启动脱离进程组的后台服务时应使用具备相应所有权检查的适配器。

独立监督进程按操作 ID 认领本地调用，在控制端中断后仍可保存最终回执。定制后端实现 `apply(operation)`、只读 `inspect(operation)`。后者返回同一操作的已知回执，尚无法确认时返回 `None`。控制端先持久化操作再发送；恢复时查询已发出的操作，确认之前保留相关资源。计划声明的最大尝试次数限制授权重试。同一块内尊重冻结顺序，彼此独立且资源不冲突的块可以在其他格待对账时继续。

回执至少含 `start_state`、`observation_end`、`target_state`、`target_exit`、`cleanup_state`、`completed`、`checks`、`metrics` 和原始字节映射 `evidence`。可比指标须有受核验的实际身份、`actual_artifact_sha256` 和适用的公平性证据；对照中采用哪个版本在报告时指定。 [执行契约](design/execution.md) · [观测形式与计算口径](design/measurement.md)

## 当前实现的边界

首版以一台 Linux 控制机上的共享状态目录为协调范围。每格执行一个可对账的适配器操作，产出多个指标。自定义适配器若包含多阶段、有持久副作用的远程操作，需在接收端记录各阶段、按实例恢复。原始证据在一次回执中交付；长时间 trace 的流式游标与多控制机协调留待相应后端接入。资源冲突和未知尝试有明确状态，可用 resume 重新检查。

离线报告在每个计划内按真实条件分组，以实测目标作为当前支持的独立单元。它展示未观测、部分结果、区间和删失信息，分项差值使用符合条件的授权首试。不同计划的导出可以一起读取、去重和并列展示。跨计划等价映射、按任意层级推断和实机/QEMU 的具体执行器尚待实现。 [完整设计](design/README.md)
