# 扩展 xhyper-bench

项目把实验定义、目标操作和离线分析放在三个接口上。控制端通过显式的 `--plugin FILE` 加载本地 Python 扩展，可以多次指定。注册函数的签名为 `register(registry, *, state_root)`；若接受可选关键字参数 `inventory`（或 `**kwargs`），在 `plan` 及传入 `--inventory` 的 `inspect`/`run`/`resume` 时会一并传入本地清单字典。计划冻结时按顺序记录入口文件的名称、SHA-256、可选语义版本（`EXTENSION_NAME` / `EXTENSION_VERSION`）与所在目录 git 状态；默认情况下，入口字节的小改动会去重记为账本 `extension_drift` 事件而不阻塞续跑，主版本不兼容、名称变更、移除版本或显式传入 `--strict-plugins` 时则拒绝加载。扩展依赖的外部可执行程序、库、被测镜像与数据由扩展或部署清单标识并在现场核验。

## 增加项目、Profile 或用例

| 想增加什么 | 注册什么 |
| --- | --- |
| 项目/拓扑 | 在 `registry.scenarios[id]` 声明执行角色、独立重复单元 `independent_unit`（默认 `block`，另支持 `target`、`host_boot`、`guest_instance`）与条件策略。平台或部署的本地绑定放在 inventory 的 `targets`、`artifact_sets`，多个别名通过稳定目标 ID 或资源别名归并。计划可以选一版或多版。 |
| 平台 + OS Profile | 在 `registry.profiles[id]` 提供版本、角色、OS/平台匹配器和带类型及强弱约束（`enforcement`: `required` / `best_effort` / `record_only`）的设置。角色可选默认、自动或显式 Profile。框架冻结每个设置的有效值、继承后的约束策略和来源。遇到新的可写设置，在适配器中实现它的读取、应用、核验与还原。 |
| 用例 | 在 `registry.cases[case_id, version]` 登记角色、适用场景、适配器、参数类型、能力、独占资源、超时（及可选 `stage_timeouts`: `probe_s` / `preset_s` / `collect_s` / `cleanup_s`）和指标定义。同计划内可用 `instance_id` 多次实例化同一用例模板的不同参数。声明 `ratio_scale: true` 表示允许对正参考值报告相对变化。 |
| 套件 | 在 `registry.suites[suite_id, version]` 登记有序的用例版本与参数。计划用 `suite` 选择，展开后可看到每个计划格。 |
| 执行后端 | 在 `registry.adapters[name]` 注册适配器。推荐实现五阶段 `StagedAdapter`（`probe`、`apply_preset`、`run_case`、`collect`、`cleanup_and_restore`），并按需提供 `set_checkpoint`、`open_session`/`close_session` 与 `stage_timeouts`。控制端拥有区组、操作意图、资源归属、尝试、证据归档与恢复调度。 |

完整的注册示例含一个 Profile、一个用例和一个套件。新增扩展可以使用同样的入口从仓库外加载。 [示例扩展](../examples/local/plugin.py) · [可用输入格式](design/plan-v1.schema.json)

## 修改框架机制时从哪里入手

| 要修改的行为 | 代码入口 | 用什么验证 |
| --- | --- | --- |
| 匹配平台与 OS、选择 Profile 或合并设置 | [profiles.py](../xhyper_bench/planning/profiles.py) 选择 Profile 与继承约束，[inventory.py](../xhyper_bench/planning/inventory.py) 提取目标各角色的事实。 | `tests/test_planning.py` |
| 修改用例参数、套件展开或区组顺序 | [cases.py](../xhyper_bench/planning/cases.py) 解析用例、分阶段超时及指标定义，[slots.py](../xhyper_bench/planning/slots.py) 将同一批用例绑定到变体，按区组排程。 | `tests/test_planning.py` |
| 接入新的目标或虚拟机后端 | 推荐实现 [StagedAdapter](../xhyper_bench/adapters.py) 的五阶段接口（并兼容传统 `OperationAdapter` 的 `apply`/`inspect`），通过 `register` 加入注册表。现有本地后端由 [LocalAdapter](../xhyper_bench/local/adapter.py)、[进程监督](../xhyper_bench/local/supervisor.py) 与 [工作进程](../xhyper_bench/local/worker.py) 协作。 | `tests/test_cli.py` 验证插件接入、超时、严格校验与恢复。 |
| 改变重试、资源占用、恢复或证据入账 | [scheduler.py](../xhyper_bench/engine/scheduler.py) 决定下一次运行、会话复用或恢复哪个操作，[attempts.py](../xhyper_bench/engine/attempts.py) 管理尝试和占用，[operations.py](../xhyper_bench/engine/operations.py) 负责五阶段交付、检查合并及回执入账。 | `tests/test_engine.py` 包含强制终止控制端与延迟清理恢复测试。 |
| 修改数值形态、快照或报告算法 | [measurements.py](../xhyper_bench/measurements.py) 定义实时回执与历史快照共用的数值规则。[export](../xhyper_bench/export/) 管理磁盘格式和完整性校验。离线分析读取通过校验的快照，[observations.py](../xhyper_bench/reporting/observations.py) 判定可比性，[coverage.py](../xhyper_bench/reporting/coverage.py) 计算覆盖率，[estimators.py](../xhyper_bench/reporting/estimators.py) 计算差值与区间，[trends.py](../xhyper_bench/reporting/trends.py) 计算跨计划趋势。 | `tests/test_reporting.py` |

在仓库根目录可以用 `uv run --locked python -m unittest discover -s tests -p test_engine.py` 单独验证执行引擎。外部插件从 `xhyper_bench.planning`、`xhyper_bench.engine` 或 `xhyper_bench.local` 导入所需的公开类型，包内部的文件分工可以继续演进。

## 本地适配器与目标回执

内置 `LocalAdapter(state_root, __file__)` 实现了五阶段 `StagedAdapter` 协议，适用于本机前台程序及可由 `prepare` / `restore` 闭环还原的预设。该适配器复用注册阶段校验通过的插件模块，通过 Linux `pidfd` 与启动同步管道监督独立进程组内的工作子进程（子进程以严格 SHA-256 校验重加载插件），每次尝试分配私有工作目录。扩展按以下顺序提供回调：

1. `probe(slot)` 只读返回 `actual_target_id`、`artifact_sha256`、`facts`（字段名到实际值）、`capabilities` 及可选的 `host_boot_id` / `guest_instance_id` / `actual_artifact_components`。CLI 的 `inspect` 按 `(adapter, target_id)` 去重调用它；引擎也在提交 `issued` 前先执行 `probe`，探测异常保持 `prepared`/`waiting` 而不消耗重试预算。
2. 可选的 `prepare(slot)` 在 `apply_preset` 内受 `prepare_timeout_s`（或 `stage_timeouts.preset_s`）限时执行，返回已修改项的前值字典。**在进入 `prepare(slot)` 外部写入之前**，适配器即把 `prepare_entered=True, prepare_completed=False` 同步落盘至 `receivers/<op_id>/preset_state.json` 与引擎 SQLite `set_checkpoint`，确保即使 `prepare` 中途硬崩溃（`os._exit` / `SIGKILL` 绕过 `finally`），`resume` 也能执行 `restore` 或保持 `held_unknown` 而不误判 `not_needed` 放锁。进程环境变量的前值/新值仅保存在本机 `0o600` 权限的 `receivers/<op_id>/private_env.json`，公开 `preset_state` 与导出证据只记录 `env_keys` 而不泄漏任何环境变量原始值。`prepare` 返回非空 `applied` 时必须配套定义 `restore(slot, applied)`，否则清理阶段保持 `held_unknown`。随后回读 `probe` 按 `required` / `best_effort` / `record_only` 核验设置及运行时能力。
3. 可选的 `calibrate(slot)` 在核验设置通过后、计时之前受同一阶段超时保护执行主动短测。它返回带唯一 `key`、实际 `value` 和 `status` 的检查行，状态为 `verified`、`mismatch`、`unknown` 或 `degraded`。校准失败的数据仍留存，报告根据本计划的必需条件判定可比性。
4. `exercise(operation)` 在独立进程组的工作子进程内按 `operation["slot"]` 中的用例版本与参数执行（从本机 `private_env.json` 透传环境覆盖），返回 `completed`、`metrics` 及可选的 `checks` / `reason_code` / `host_boot_id` / `guest_instance_id`。准备和正式观察各有独立超时（全整数纳秒判定）；`collect` 以本地文件 `Path` 流式发布 `stdout`、`stderr` 和 `receipt.json`。
5. 可选的 `restore(slot, applied)` 在 `cleanup_and_restore` 中调用。监督层先核对 `worker.json` 的 `start_ticks` 并扫描 `/proc` 清理同进程组/会话的全部存活后代（`/proc` 权限不足或非 `ENOENT`/`ESRCH` 读取错误一律返回 `held_unknown`，绝不误判 `verified`），再依据本机 `private_env.json` 还原未被第三方改写的环境变量（公开检查行仅记 `"restored"` / `"third_party_modified"` 符号状态，零原始值入表）并调用 `restore`。若 `applied` 非空但缺少 `restore` 返回 `held_unknown`，任意恢复检查行含 `mismatch` / `fail` 时不返回 `verified`。清理结果写入内容散列命名的 `cleanup/<sha>.json`，且仅在进程确认退出后附带输出流，支持 `held_unknown` 经 `resume` 无冲突完成延迟恢复。

定制后端也可实现单步 `OperationAdapter`（`apply(operation)` 与只读 `inspect(operation)`）。控制端先持久化操作再交付；恢复时对未确认操作进行核查或 Slot 边界清理，确认之前保留相关资源。计划声明的最大尝试次数限制授权重试。同一块内尊重冻结顺序，彼此独立且资源不冲突的块可以在其他格待对账时继续。

回执至少含 `start_state`、`observation_end`、`target_state`、`target_exit`、`cleanup_state`、`completed`、`checks`、`metrics` 和逻辑证据映射 `evidence`（支持 `bytes` 或本地文件 `Path` 流式发布），另可携带 `host_boot_id`、`guest_instance_id` 与 `actual_artifact_components`。可比指标须有受核验的实际身份、`actual_artifact_sha256` 和适用的公平性证据；对照中采用哪个版本在报告时指定。 [执行契约](design/execution.md) · [观测形式与计算口径](design/measurement.md)

## 当前实现的边界

首版以一台 Linux 控制机上的共享状态目录为协调范围。引擎已支持五阶段生命周期、增量 `checkpoint`、按 `(block_id, variant_id)` 复用的可选会话钩子、分阶段超时与本地文件 `Path` 流式证据发布；离线报告支持按声明的独立重复单元（`target` / `block` / `host_boot` / `guest_instance`）执行分层自助法与跨计划趋势（`trend`）。资源冲突和未知尝试有明确状态，可用 `resume` 重新检查。多控制机协调以及实机/QEMU 的具体执行后端留待对应后端插件接入。 [完整设计](design/README.md)
