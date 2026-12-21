# xhyper_bench 包架构与模块设计索引

Python 包按阶段交接三种数据：规划阶段交付冻结的计划字典，执行阶段交付含原始证据的回执，导出阶段交付可独立校验的快照目录。平台代码通过插件注册表和后端协议接入；离线分析从快照重建实测条件。命令行的完整示例和恢复时序见[仓库 README](../README.md)。

![计划、引擎、后端和离线报告之间的数据流](../docs/figures/architecture.svg)

## 按代码职责阅读

每份设计文档以完整 Python 模块名设节。阅读某一函数的参数、返回值、异常或持久化副作用时，可在源码 docstring 或 Python 的 `help()` 中查阅。

| 设计文档 | 模块及要回答的问题 |
| --- | --- |
| [控制端与共享协议](../docs/modules/core.md) | 顶层包、`__main__`、`cli`、`adapters`、`extensions`、`files`、`measurements`。哪个入口触发目标操作？插件身份、公共数值和字节格式如何定义？ |
| [计划与 Profile](../docs/modules/planning.md) | `planning` 的公开入口及 registry、schema、scenario、cases、inventory、profiles、slots、resolver、validation、frozen。描述从哪里读入，如何绑定目标，怎样得到最终配置和顺序？ |
| [执行引擎](../docs/modules/engine.md) | `engine` 的公开入口及 controller、store、scheduler、sessions、attempts、operations、stages、stage_evidence、receipts、evidence。哪一步取得资源、发出请求、保存证据和解除占用？ |
| [本地接收端](../docs/modules/local.md) | `local` 的公开入口及 `__main__`、adapter、presets、protocol、supervisor、worker。哪个进程拥有观察窗口、进程组和最终回执？ |
| [Android 实机](../docs/android.md) | android、workloads.coexistence 和可选原生节点。如何核对身份、测量双向共存、证明正式样本重叠与复算版本交互？ |
| [QEMU 平台](../docs/modules/qemu.md) | [工作机与串口](../docs/modules/qemu-worker.md)、[环境核验](../docs/modules/environment.md)、[可选池派发](../docs/modules/qemu-pool.md)。如何核实执行的程序、产物和隔离条件？ |
| [用户态微基准](../docs/modules/linux-probes.md) | `workloads` 编排 Primary Linux 探针与[现成工具](../docs/modules/benchmark-tools.md)，核验实际工作量和结果。 |
| [快照与证据导出](../docs/modules/export.md) | `export` 的公开入口及 format、links、reader、writer、publication。如何从账本修订得到可校验的文件集合？ |
| [离线报告](../docs/modules/reporting.md) | `reporting` 的公开入口及 observations、coverage、numeric、estimators、trends、analysis。哪些条件进入分组，如何计算分层自助法区间、作用域与跨计划趋势？ |
| [示例与测试设计](../docs/modules/fixtures.md) | 本地示例插件以及规划、执行、恢复、命令行、插件、导出和报告测试。如何验证插件扩展、运行恢复、快照完整性与比较口径？ |

## 供调用者使用的入口

- `from xhyper_bench.planning import Registry, resolve_plan` 用于登记描述并产生便携计划。CLI 在此基础上写入扩展清单和完整性摘要。 [规划器](planning/resolver.py) · [冻结文件](planning/frozen.py)
- `from xhyper_bench.engine import Engine` 提供 `run`、`resume`、`snapshot` 和 `evidence_root`。调用者传入以名字索引的适配器，共享状态目录承载跨计划资源占用。 [控制器](engine/controller.py)
- `from xhyper_bench.local import LocalAdapter` 提供随包运行的 Linux 后端。外部设备后端遵守相同的操作与查询协议，可以自行实现持久的远程操作身份。 [后端协议](adapters.py) · [示例插件](../examples/local/plugin.py)
- `from xhyper_bench.export import export_snapshot, read_snapshot` 提供发布与验证。`from xhyper_bench.reporting import report` 接收导出目录序列和可选参考名，在同一计划内生成比较。`trend` 从多份快照计算跨计划变化。 [快照入口](export/__init__.py) · [报告入口](reporting/analysis.py)

维护某项机制时，在同一次修改中更新模块 docstring 和上表指向的设计章节。跨模块更改还需核对上下游读取的字段、原有冻结计划或回执的恢复路径，以及对应的用例。 [扩展与验证指南](../docs/extensions.md)
