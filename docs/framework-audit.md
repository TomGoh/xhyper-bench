# 初版框架审计与修订

本次由三个独立审计方向核对初版草稿、仓库参考资料、XHyper 的实际 QEMU 引导路径和相邻的 `starry-test-harness`。三路分别检查了架构与 Profile、QEMU 与公平性、运行数据与统计。Starry 审计使用本地提交 `8edecd333e64076cf132ed7d4af20d0642a237fd`。

## 审计结论与反馈

| 用户意见 | 审计结论与修订 |
| --- | --- |
| 支持多个可比版本，框架负责验证环境、执行并采集 | 原草稿把一对版本和 Guest 实例写进基础模型。改为单个或任意多个变体，按 Profile 与计划核验条件。报告可从运行记录独立生成，基准版本由显式选择给出。一次测量可以直接用于形成趋势。 |
| QEMU + XHyper 无额外 Guest 作为第二个首期场景 | 与 PD2508 物理机对照并列。采用现有 AArch64 QEMU direct Host 路径，固定引导所需的 Manager 和 Linux Host。从模拟器起点、到 Host 就绪、再到 Host 负载分别测量。现有 Host 验证有可复用的引导证据，串口回显和轮询间隔需要更精确的测量标记。 |
| 配置后使用有灵敏度的公平性冒烟 | 定义有效配置回读、候选外的环境校准、候选路径探测三个层次。用 A/A 和已知环境扰动验证错误是否能检出，并用单独延迟候选的对照证明真实退化仍被保留。 |
| 平台与 OS 组合的 Profile，以及默认回退 | Profile 按执行角色解析。PD2508 的两个后端共用 Android Host 预设，QEMU 有模拟机内 Linux Host 和外层 Linux 工作机的对应配置。记录最终值、来源和回退原因。默认配置和用户提供的显式条件也可以形成可核验实验。 |
| 先收集数值，性能阈值后置 | 运行终态、指标可用性与环境可比性分开记录。每项指标保存实际有限数值，或 `null` 与明确原因。超时、提前退出和外部中断分别保留。后续稳定基线支持独立的报告策略。 |
| 审计并参考同事的实现 | 借用版本化展开计划、执行环境回执、显式独占资源与有单位的分项解析。核心运行模型保留 Host-only 和独立测量。比较用声明的公平条件逐项核验，并保留局部结果与缺失项。 |

## Starry 可借鉴的实现边界

下列路径位于同事的 `starry-test-harness`。这些实现用于设计对照，框架运行可独立选择自己的执行器和数据源。

| 源码证据 | 对 xhyper-bench 的启发 |
| --- | --- |
| `README.md:26`、`src/suite_plan.rs:59`、`scripts/harness/plan.py:30` | 先一次解析套件，输出带 `schema_version` 的展开计划。运行器消费同口径计划，展开和设备运行分别执行与验证。 |
| `src/execution_plan.rs:151`、`src/scheduler.rs:120` | 显式声明 `BenchmarkHost` 等资源的独占。这里再将锁覆盖到实际工作机、设备与可能共享的网络对端、显示或存储。 |
| `scripts/vm_policy.py:146`、`:197`、`:216`、`:228` | 采用实际启动参数、资源、网络和存储的回执。Starry 的完整对象相等检查会包含机器标识等字段，并对块盘设有特定要求。本框架用计划定义的字段规则覆盖同型号双机和可以无盘的 QEMU 配置。 |
| `scripts/xkernel_qemu.py:217`、`src/manifest.rs:592` | Starry 的加速选择和 Guest runner 服务其现有测试类型。本框架固化同组实际加速方式，由场景决定 Host/Guest/工作机在哪一层执行。 |
| `tests/fio/parse_daily.py:62`、`src/results.rs:220` | 借用对实际负载选项、单位、用例身份和有限数值的校验。fio 夹具和参数随用例版本记录。 |
| `src/case_runner.rs:104`、`tests/linux-baseline/run.py:234` | 已有实现针对功能门禁收敛状态，部分非零退出路径会跳过后续解析。性能运行先保存原始退出事实与最后阶段，之后尽量解析已有数值，并继续能够独立执行的用例。 |
| `scripts/daily_results.py:49`、`scripts/extract_daily_csv.py:240`、`scripts/check_daily_performance.py:348` | 参考分项汇总和指标方向。缺项保留 `null` 与原因。计划中未运行的条目保留在报告，性能判级由以后独立策略做。 |

## QEMU 与参考文献的核对

- XHyper 工作区已有 `xhyper/docs/xhyper-single-image.md:157` 的直接 Host 引导协议、`xhyper/xtask/xkmake/src/cli.rs` 的现有成品输入，以及 `xhyper/scripts/host-auto-boot.sh:139` 的 Host 交互与收尾。旧 Host 验证脚本的完成标记和监视器退出仍适合作为原始参考，性能采集定义独立的响应和时间边界。
- 当前 `tools/qemu-pool/config.json:3` 的工作机列表为空。`tools/qemu-pool/README.md:71` 的 `alone` 范围是池内任务。正式校准补查工作机外部并发和实际资源限制。
- 重复和分组采用 Kalibera/Jones、NIST 及测量偏差资料的思路。执行器保留单轮数据、退出、超时和可比性。详细跟踪单列是为了把观测扰动和端到端数据对齐。 [方法学索引](../artifacts/reference/methodology.md) · [工具与业界资料](../artifacts/reference/industry-and-tools.md)

本次审计和修订基于源码、旧草稿和参考资料。QEMU 场景及公平性短测的执行能力需要由后续试跑验证。 [修订后的实验框架](experiment-framework.md) · [QEMU 场景](qemu-xhyper-baseline.md) · [Profile 与短测](platform-profiles.md)
