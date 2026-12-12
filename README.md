# xhyper-bench

xhyper-bench 用同一份实验计划测量一个或多个系统版本。计划声明哪些条件必须一致，后端在运行时回读目标、产物和配置，报告把每个差值关联到实际观测、尝试与原始证据。参考版本在生成报告时选择，同一次采集可以回答不同的比较问题。

项目服务于两类实验。实机实验要比较麒麟 100 上 pKVM 和 XHyper 运行同配置 Guest 的表现；提交实验要在受控 QEMU 环境中比较多个 XHyper 构建，包括从 Primary Linux Host 启停 Secondary Guest 的路径。**目前可直接运行的是 Linux 本地进程后端和 A/A 示例**。实机与 QEMU 的执行后端仍处于设计阶段。冻结 ISO 可以作为某份实机清单的输入，其他实验可以绑定各自的产物。 [实机方案](docs/pd2508-baseline.md) · [QEMU 方案](docs/qemu-xhyper-baseline.md)

## 架构与实验单位

![实验数据流：计划与清单通过规划器冻结；引擎调用后端并保存账本和证据；导出目录供报告器离线分析。](docs/figures/architecture.svg)

| 概念 | 在一次实验中代表什么 |
| --- | --- |
| 变体（variant） | 要测的一版系统或一组产物。inventory 将其逻辑名称绑定到稳定目标身份和预期产物 SHA-256。 |
| 场景、角色与 Profile | 场景声明参与者及条件策略。每个角色按机型、平台族、OS 或基础 Profile 选择配置，记录有效设置与来源。 |
| 用例与套件 | 用例声明适配器、参数、指标版本、单位与观察时限。套件收集一组有序的用例版本。 |
| 区组（block）和计划格（slot） | 区组规定本轮的变体顺序。每个被列入的变体与每个选定用例生成一个计划格。 |
| 尝试、操作与回执 | 一个格可以有多次获准的尝试。当前每次尝试登记一个独立操作 ID；回执保存身份、起点、终点、清理结果、指标及证据。 |

控制端分三步处理数据。规划器在访问目标前展开整个计划，把区组顺序、参数、Profile、预期身份和插件摘要写入冻结文件。执行引擎依据该文件安排操作，由后端实施设置、回读条件并产生实测值。导出器将同一账本修订的表和原始证据写成可移走的快照，报告器随后按实际条件形成比较组。各模块的职责、输入输出、失败路径和对应测试均有独立说明。 [包架构与模块设计索引](xhyper_bench/README.md)

## 用 uv 跑一次可核对的实验

控制端使用 Linux；本地进程监督需要内核和 Python 提供 `pidfd_open`。项目声明 Python 3.10 及以上，仓库的 `.python-version` 选择 3.14。安装 uv 后，可在仓库根目录同步环境并运行测试。

```sh
uv sync --locked
uv run --locked python -m unittest discover -s tests
```

本地 A/A 示例把 `reference` 和 `repeat` 绑定到同一目标、同一产物和同一用例，第二轮交换顺序。指标 `payload.bytes` 取自已知字节串的长度，预期四次都是 **21 B**。准备阶段另外写入并读回一个探测文件，为 `host.io_smoke` 条件提供证据。 [作者计划](examples/local/plan.json) · [本地清单](examples/local/inventory.json) · [插件实现](examples/local/plugin.py)

```sh
run_dir=$(mktemp -d)
bench() {
  uv run --locked xhyper-bench --state-root "$run_dir/state" --plugin examples/local/plugin.py "$@"
}
bench plan examples/local/plan.json --inventory examples/local/inventory.json --out "$run_dir/plan.json"
bench inspect "$run_dir/plan.json"
bench run "$run_dir/plan.json"
plan_id=$(uv run --locked python -c 'import json,sys; print(json.load(open(sys.argv[1]))["plan_id"])' "$run_dir/plan.json")
bench resume "$plan_id"
bench export "$plan_id" --out "$run_dir/export"
uv run --locked xhyper-bench report "$run_dir/export" --reference reference > "$run_dir/report.json"
uv run --locked python - "$run_dir/report.json" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as stream:
    plan = json.load(stream)["plans"][0]
print([row["value"] for row in plan["observations"]])
print(plan["groups"][0]["comparisons"]["repeat"]["difference"])
PY
```

预期打印 `[21, 21, 21, 21]` 和点差值 `0.0`。两轮来自同一个实际目标，所以这次运行只有一个独立目标。它验证了采集和比较链路；报告中的目标数量也说明了这一结论适用的范围。

## 命令与持久化数据

| 命令 | 何时使用 | 从哪里读、向哪里写 |
| --- | --- | --- |
| `plan` | 准备新实验 | 读作者 JSON、inventory 和插件，向 `--out` 写新计划。再次展开会产生新的计划 ID。 |
| `inspect` | 运行前查看目标 | 读冻结文件（可选 `--inventory` 传给插件），按 `(adapter, target_id)` 去重调用可选 `probe(slot)` 并列出预期与实际身份。 |
| `run` | 登记并推进计划 | 读冻结文件并校验插件（可选 `--inventory`），在 `--state-root` 建立账本，写入尝试、漂移事件和回执。 |
| `resume` | 继续原实验 | 用同一状态根、原计划 ID 和对应的插件（可选 `--inventory`），从账本恢复，再推进仍可执行的格。已结束的计划保持原修订不变。 |
| `export` | 归档当前修订 | 以账本的一致快照为准，核对原始文件，归档修订并写入指定导出目录。 |
| `report` | 离线查看结果或选择新的参考版本 | 读一个或多个完整导出目录，向标准输出写 JSON。可以把整个导出目录复制到装有本包的另一台机器。 |
| `trend` | 跨计划/跨提交趋势对比 | 读多份导出目录，按语义签名与时间排序生成趋势 JSON 或 CI Markdown 表格（`--format markdown`）。 |

共享状态根下，`state.sqlite3` 存放计划、操作、资源占用和事件；`locks/` 用于同计划控制端互斥；本地后端的 `receivers/<operation_id>/` 保存接收端请求、回执、写前日志 `preset_state.json` 以及仅限本机 `0o600` 读取的环境变量还原记录 `private_env.json`（不进入导出或报告）。引擎在 `runs/<plan_id>/` 内保留冻结计划与 `attempts/<attempt_id>/raw/` 原始字节。导出时 `exports/<revision>/` 保存已核验的修订，`CURRENT` 指向最新发布的修订号。 [执行存储设计](docs/modules/engine.md) · [快照格式与发布顺序](docs/modules/export.md)

## 中断后如何恢复（Slot 边界安全清理）

![恢复时序：控制端先登记操作意图再交付；恢复时五阶段后端在 Slot 边界清理残留并还原预设，兼容后端按原操作 ID 查询回执，随后落盘证据并更新资源占用。](docs/figures/recovery.svg)

性能评测中，一次尝试（Slot / Attempt）是不可分割的计分原子。推荐使用五阶段生命周期适配器 `StagedAdapter`：`probe → apply_preset → run_case → collect → cleanup_and_restore`。`apply_preset` 在调用 `prepare` 执行外部写入前即把写前日志落盘到 `preset_state.json` 与账本检查点（环境变量原值仅留在本地 `0o600` 文件中，绝不泄漏到导出与报告）；无论正常结束、超时还是异常，`cleanup_and_restore` 都在 `finally` 中执行。 [五阶段协议](xhyper_bench/adapters.py) · [操作交付](xhyper_bench/engine/operations.py) · [本地后端分工](docs/modules/local.md)

控制端在尝试中途退出后，使用原来的 `--state-root` 和插件执行 `resume <plan_id>`。恢复只发生在 **Slot 与 Slot 之间**：引擎调用 `cleanup_and_restore` 核对进程身份并终止残留进程组、把持久化记录的预设还原为前值，再把该次受污染的尝试记为 `interrupted`（不计入有效成绩）并释放资源，随后按重试预算重跑或直接推进下一格。若清理本身仍无法确认（如非空预设缺少 `restore`、`/proc` 权限受限或准备阶段硬崩溃后未获确认还原），引擎保留占用并记录 `held_unknown`。 [恢复测试场景](docs/modules/fixtures.md)

## 如何判断结果可比与单机统计口径

先看 `plans[].coverage` 和 `variant_coverage`。首试完成率和重试后完成率都以全部计划格为分母，前者数获准首试完成的格，后者数至少有一次获准尝试完成的格。全部尝试完成率以实际尝试次数为分母。每格还列出预期指标实际记录了多少。只看成功产生数值的格，会漏掉未启动或超时的样本。

再看 `observations`。每行保留原值、实测目标、证据引用、`eligibility` 和 `exclusions`。Profile 设置支持 `required`（硬门槛）、`best_effort`（软预设，无法满足时记 `degraded` 继续运行并按实际条件分组）和 `record_only`（只读记录）。身份或硬约束冲突、必需条件缺少证据、观测不完整、来自重试等情况，都会留下可追踪的原因。

最后看 `groups[].comparisons`。计划可显式声明顶层独立重复单元 `independent_unit`（默认 `block`，另支持 `target`、`host_boot`、`guest_instance`）。单机配对与双机独立场景使用确定性多层分层非参数自助法（Hierarchical Bootstrap，独立单元数不少于 6 时输出 95% 区间，3 到 5 个单元输出探索性区间与欠覆盖提示），并显式标注 `inference_scope`（如 `within_machine`、`within_device_pair_confounded`、`across_machines`）、`distinct_targets` 及实测噪声地板 `noise_floor`；样本数足够时同时保留精确符号区间。跨多次 CI 导出的趋势对比使用 `trend` 子命令。 [可比条件、分母与估计量](docs/modules/reporting.md)

## 从哪里扩展

| 目标 | 入口 |
| --- | --- |
| 接入新平台、OS、测试用例或套件 | 在插件的 `register` 中登记描述，同计划内可用 `instance_id` 实例化同一用例的不同参数组合，用 `plan` 检查展开结果。[扩展指南](docs/extensions.md) · [规划模块](docs/modules/planning.md) |
| 实现设备或 QEMU 后端 | 实现五阶段 `StagedAdapter`（`probe`、`apply_preset`、`run_case`、`collect`、`cleanup_and_restore`），保证进程与预设还原闭环。[后端协议](docs/modules/core.md) · [本地实现](docs/modules/local.md) |
| 调整数值或比较算法 | 实时回执和快照共用数值形态规则；可比性、覆盖率、分层自助法与跨计划趋势分别有独立模块。[共享数值约束](docs/modules/core.md) · [分析模块](docs/modules/reporting.md) |
| 查找设计决策、平台路线或文献 | 当前代码行为见[实现索引](xhyper_bench/README.md)；规划中的平台与负载见[总体设计](docs/design/README.md)、[平台 Profile](docs/platform-profiles.md) 和[负载目录](docs/workload-catalog.md)。资料出处见[研究与工业参考](artifacts/reference/README.md)。 |

插件入口记录可选的语义版本号（`EXTENSION_NAME` / `EXTENSION_VERSION`）、所在 git 提交及字节摘要。默认情况下，修改注释或修复小缺陷会在账本中写入 `extension_drift` 审计事件而不阻塞 `resume`；主版本号不兼容或显式传入 `--strict-plugins` 时才拒绝加载。已导出的快照可以直接离线分析。
