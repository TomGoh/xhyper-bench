# xhyper-bench

[![CI](https://github.com/TomGoh/xhyper-bench/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/TomGoh/xhyper-bench/actions/workflows/ci.yml)

xhyper-bench 用同一份实验计划测量一个或多个系统版本。计划声明哪些条件必须一致，后端在运行时回读目标、产物和配置，报告把每个差值关联到实际观测、尝试与原始证据。参考版本在生成报告时选择，同一次采集可以回答不同的比较问题。

项目为多种实机平台和 QEMU 建立可复现的性能基线，分别测量 XHyper、PrimaryVM 与 SecondaryVM。跨平台共享工作量和指标定义，先在相同平台和条件内比较版本与共存开销。完整目标覆盖计算、内存、图形、存储、网络、调度、虚拟化接口和生命周期。可按[平台 Profile](docs/profiles/README.md)查找手册，或按[测试领域](docs/workload-catalog.md)查找公共工作量。

已有 Linux 本地进程和 QEMU AArch64 执行路径。实验性的 [Android 后端](docs/android.md)支持离线规划、D52 配置、双向内存测量协议及三版内核与三种运行状态的交叉实验。D52 已在一次 Android 宿主启动中验证最小 Linux Guest 的双向测量。完整 OpenHarmony 系统和多次独立启动的基线仍待验证。PD2508 的控制仍在设计中。[PD2508 方案](docs/pd2508-baseline.md) · [QEMU 方案](docs/qemu-xhyper-baseline.md)

[海信 D52 测试手册](docs/profiles/d52.md)汇总各角色的实机覆盖、未接入的测试设计、全场景规划和测量边界。[OpenHarmony Guest 测试手册](docs/profiles/openharmony.md)说明完整系统内和跨系统的测试设计。

## 测量 Primary VM

使用 `--plugin builtin:qemu` 加载随包的 QEMU 适配器。以原始 XHyper 和 Manager 构建运行测试，通过工作机和 Linux 用户态测量 Host 启动、CPU、内存、调度、定时唤醒及虚拟化接口的开销。Primary 与 Secondary 使用同一份内建 XHyper 驱动的 Klinux 内核。按镜像字节、启动身份和运行期应答核验被测对象，用相同计时窗口对比有无 Guest 时的 Host 开销。报告区分同镜像校准、提交对照和 Guest 干扰。正式性能结论需要在计划中预先声明容忍量。

[本机运行与隔离要求](docs/modules/qemu.md) · [构建测试 initrd](docs/modules/qemu-worker.md) · [实验设计与对照](docs/qemu-xhyper-baseline.md) · [示例计划](examples/qemu/)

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
uv run --locked python -B -W error -m unittest discover -s tests
```

[GitHub Actions](.github/workflows/ci.yml) 在每次推送和拉取请求更新时运行，也可以手动触发。工作流在 Ubuntu 上分别使用 Python 3.10 和 3.14 安装项目，从源码目录外检查命令行入口并运行全量测试。两种 Python 环境都会冻结 Android 与 QEMU 示例，并用[本机双进程测试](tests/android/ci_matrix.py)验证已安装的命令行、三版九格、反向干扰、时钟校准和结果复算。独立任务交叉编译 Android 与 Linux ARM64 节点、专用串口转发程序，并检查目标架构和节点静态链接。测试使用合成设备身份，不连接手机或 QEMU 工作机，不部署镜像，也不以共享运行器的性能数值作为回归阈值。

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
| `inspect` | 运行前查看目标 | 对相同的目标、后端、变体、产物、用例、参数和 Profile 复用只读探测。可用 `--inventory` 提供本地绑定。 |
| `run` | 登记并推进计划 | 读冻结文件并校验插件（可选 `--inventory`），在 `--state-root` 建立账本，写入尝试、漂移事件和回执。 |
| `resume` | 继续原实验 | 用同一状态根、原计划 ID 和对应的插件（可选 `--inventory`），从账本恢复，再推进仍可执行的格。已结束的计划保持原修订不变。 |
| `export` | 归档当前修订 | 以账本的一致快照为准，核对原始文件，归档修订并写入指定导出目录。 |
| `report` | 离线查看结果或选择新的参考版本 | 读一个或多个完整导出目录，向标准输出写 JSON。可以把整个导出目录复制到装有本包的另一台机器。 |
| `trend` | 跨计划/跨提交趋势对比 | 读多份导出目录，按语义签名与时间排序生成趋势 JSON 或 CI Markdown 表格（`--format markdown`）。 |

共享状态根中的 `state.sqlite3` 管理资源、会话和操作，`locks/` 负责计划互斥。本地后端将恢复材料保留在 `receivers/<operation_id>/`。归档时请使用 `export` 生成的独立快照。直接共享状态目录会一并分享私有文件。 [执行存储](docs/modules/engine.md) · [快照格式](docs/modules/export.md)

## 中断后如何恢复（Slot 边界安全清理）

![恢复时序：控制端先登记操作意图再交付；恢复时五阶段后端在 Slot 边界清理残留并还原预设，兼容后端按原操作 ID 查询回执，随后落盘证据并更新资源占用。](docs/figures/recovery.svg)

一个计划格可以重试，每次尝试独立保留自己的证据。五阶段适配器依次探测、应用预设、执行用例、采集和清理。修改设备前要先提交恢复记录。引擎在清理前接管原始文件。[后端协议](docs/design/adapters.md) · [本地插件](docs/extensions.md)

控制端退出后，用原来的 `--state-root` 和插件运行 `resume <plan_id>`。

- 尚未发出的操作可以再次探测，继续使用原尝试。
- 已发出但没有有效回执的五阶段操作只做清理和取证。引擎将该次尝试记为 `interrupted`，按剩余预算决定是否另起一次尝试。
- 已收到测量回执的操作保留原值，恢复只补齐清理结论。无法确认时，`held_unknown` 会阻止资源移交。跨格会话还须确认关闭。

## 如何判断结果可比与单机统计口径

先看 `plans[].coverage` 和 `variant_coverage`。首试完成率和重试后完成率都以全部计划格为分母，前者数获准首试完成的格，后者数至少有一次获准尝试完成的格。全部尝试完成率以实际尝试次数为分母。每格还列出预期指标实际记录了多少。只看成功产生数值的格，会漏掉未启动或超时的样本。

再看 `observations`。每行保留原值、实测目标、证据引用、`eligibility` 和 `exclusions`。Profile 设置支持 `required`（硬门槛）、`best_effort`（软预设，无法满足时记 `degraded` 继续运行并按实际条件分组）和 `record_only`（只读记录）。身份或硬约束冲突、必需条件缺少证据、观测不完整、来自重试等情况，都会留下可追踪的原因。

最后看 `groups[].comparisons`。计划的顶层独立单元 `independent_unit` 默认为 `block`，也可选 `target`、`host_boot` 或 `guest_instance`。对可比较的点值，区间门槛取决于实验设计。

| 比较方式 | 探索性区间 | 正式 95% 主区间 |
| --- | --- | --- |
| 同目标区组配对 | 3 至 5 个独立配对单元 | 至少 6 个独立配对单元 |
| 独立两组 | 较小组有 3 至 6 个独立单元 | 两组各至少 7 个独立单元 |

报告同时给出适用范围 `inference_scope`、目标数量及实测波动 `noise_floor`。清理待定的尝试保留原值，正式汇总排除该次成绩。持续集成应检查 `finalized`、覆盖率和指标资格。跨提交使用 `trend`，参考变体有歧义时指定 `计划标识/变体名`。 [测量与统计](docs/modules/reporting.md)

## 从哪里扩展

| 目标 | 入口 |
| --- | --- |
| 接入新平台、OS、测试用例或套件 | 在插件的 `register` 中登记描述，同计划内可用 `instance_id` 实例化同一用例的不同参数组合，用 `plan` 检查展开结果。[扩展指南](docs/extensions.md) · [规划模块](docs/modules/planning.md) |
| 实现设备或 QEMU 后端 | 实现五阶段 `StagedAdapter`（`probe`、`apply_preset`、`run_case`、`collect`、`cleanup_and_restore`），保证进程与预设还原闭环。[后端协议](docs/modules/core.md) · [本地实现](docs/modules/local.md) |
| 调整数值或比较算法 | 实时回执和快照共用数值形态规则；可比性、覆盖率、分层自助法与跨计划趋势分别有独立模块。[共享数值约束](docs/modules/core.md) · [分析模块](docs/modules/reporting.md) |
| 查找设计决策、平台路线或文献 | 当前代码行为见[实现索引](xhyper_bench/README.md)；规划中的平台与负载见[总体设计](docs/design/README.md)、[平台 Profile](docs/platform-profiles.md) 和[负载目录](docs/workload-catalog.md)。资料出处见[研究与工业参考](artifacts/reference/README.md)。 |

插件清单记录入口、依赖摘要、可选的名称与版本及目录 Git 状态。兼容变动默认记录 `extension_drift`，严格内容校验使用 `--strict-plugins`。已导出的快照可独立分析。[插件升级规则](docs/extensions.md#扩展身份与升级)
