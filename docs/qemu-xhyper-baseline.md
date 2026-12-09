# QEMU 中的 XHyper 提交对照

完整的 QEMU 性能 CI 调用两个独立计划，共用同一组参考/候选提交与区组设计。`qemu.host-only` 测量 XHyper、Manager 和 Primary Linux Host 的启动与 Host 工作量。`qemu.secondary-linux` 从已就绪的 Primary HLOS 再创建一台普通 Linux Guest，覆盖 Guest 的启动、运行、关机和资源返还。每个计划独立导出，CI 按提交展示两组结果。第二项缺少镜像、驱动或工作机时，应明示覆盖缺口。 [Host-only 示例](design/examples/qemu.json) · [Secondary 示例](design/examples/qemu-secondary.json)

## Secondary Linux 生命周期与内存回收

Primary HLOS 随 XHyper 的引导流程启动，持有 Host 驱动和 crosvm。Secondary Linux 有自己的内核、initrd、vCPU 和内存，由 Primary 上的 crosvm 通过 XHyper 后端与 Manager 创建。两者在同一个外层 QEMU 进程中运行。已有生命周期脚本实际发起 crosvm、检查 Guest shell 运算结果与在线 CPU、向 Guest 发送 `poweroff -f`，再由 Primary 等待该 crosvm 子进程退出。历史记录有同一 Primary 上连续三次 Guest 启停成功的结果。 [现有脚本](../../xhyper/scripts/phase-d4-2-lifecycle.sh#L322) · [历史验证和 Host initrd 依赖](../../xhyper/docs/ai/gate-status.md#L324)

2026 年 11 月 18 日的两组 QEMU 记录各完成三轮启停。诊断组观测到 11,073 次 UNMAP，各有对应 DONATE 成功返回。该记录可用于验证新采集器能否匹配同一 VM、范围和调用结果。正式计时采用轻量采集，逐范围跟踪在诊断轮重放。 [历史回收记录与原始收据](../../docs/artifacts/risotto-20261111-security-baseline/r2/teardown-profiling-20261111/range-reclaim-20261111/resume-20261118/README.md#L23)

1. **准备两版。** 除被测组件外，固定 Manager、Primary 内核与驱动、含可运行 crosvm 的 Host initrd、Guest Image/initrd、探针和 QEMU 设置。沿用 Host-only 的产物溯源、工作机校准和运行时核验。准入短测验证实际 XHyper 后端、Guest 的独立应答以及关机后的 Primary 回执。
2. **创建 Guest 并固定回收前状态。** 示例每格从一次新启动的 Primary 发起一次计时的 Guest 创建，关联 VM 实例、crosvm 的 PID/启动时刻和 Guest Boot ID。示例给 Guest 256 MiB 和 2 个 vCPU；探针逐页写入 64 MiB 私有缓冲区，校验已触页字节，持有缓冲区直到发起关机。记录实际工作集、页大小与大页策略。更大工作集或其他页策略可另作一组，两版使用同一组参数。
3. **Guest 主动关机，Primary 持续取证。** 负载完成后从 Guest 发起约定的关机方式；示例采用现有脚本的 `poweroff -f`，桌面系统的正常服务停机另分组。在同一 Primary 单调时钟上记录发出关机、收到该 VM 关机通知（可见时）、父进程取得 crosvm 退出状态。按可用的驱动或 Manager 事件关联同一 VM 的回收开始和完成，记录状态与可证字节数；异步回收可能延续到进程退出之后。输出端到端耗时、通知到退出耗时，以及有对应端点时的回收耗时。只有取得同一回收区间和去重的已返还字节才换算回收带宽。Guest 触页量、配置内存和 Host 全局空闲内存变化各自单列。底层事件缺失时保留端到端结果，并明确回收端点的证据缺口。
4. **在原 Primary 上复核。** 保留 crosvm 真实退出码，验证 Primary 响应、对应 VM 资源状态，并可在该 Primary 上再创建一台同配置 Guest 验证可复用性。该验证在正式关机计时之外。若 Guest 提前退出或整个 QEMU 意外终止，记录已达到的阶段和观察中断，不能据此宣告回收完成。报告在同机区组内逐项比较两版，同时保留每轮原值与完成数。

上述既有脚本提供功能路径；其中的轮询、固定等待及日志输出不能直接用作回收计时。`qemu.secondary-reclaim` 的触页探针、单调时钟取证与报告接口属于基准框架的待实现设计。QEMU 和 PD2508 各有自己的平台、内存规模及软件栈，使用同一指标定义可分别复核差异方向。 [实机基线](pd2508-baseline.md)

## Host-only 计划

### 固定输入与实际执行

- 用准确提交或成品散列表示每个变体。比较已合入代码时，将当时选择的上游提交解析为 SHA 并记录。保持 Manager、Host Image、initrd、构建工具链、负载和 QEMU 配置一致。需要多组件同步时显式将变体扩展为一组产物。
- 每个变体保存已验证的 AArch64 QEMU 构建 bundle、固定 Host 和 initrd。使用 `--xhyper-mode host`；显式 `--xhyper-image` 还要单独将最终文件及其中 HYP 的身份绑定到所选变体。工作节点核对实际文件和启动参数，构建及打包产物按变体隔离。 [产物与运行核验](design/adapters.md)
- 记录 QEMU 程序或容器身份、架构、machine 类型和版本、CPU 模型、GIC、vCPU 数量、内存、加速方式、线程和设备配置。记录外层工作机、容器有效 CPU/内存限制、亲和性、内存压力和争用。需要比时延的同组样本使用相同加速方式，优先同一个受控工作机。
- 仓库现有 QEMU 池可作为调度适配器，性能任务要求可确认的独占范围。池内独占仍配合工作机外部干扰检查。容器或云运行也可由另一个适配器提供进程身份、资源限制和隔离证据。当前工作区的 QEMU 池配置没有工作机，场景已有实现线索，运行资格待实测。
- 初期以 Host boot 和 Host 工作负载为主。单独的 EL2 shell 可成为另一种执行方式，使用自己的启动端点和负载清单。会创建内部测试 VM 的 vCPU smoke 归到另一个场景。

### 首批测量

| 用例 | 采集与验证 |
| --- | --- |
| 工作机同版本校准 | 固定小工作量和资源约束，采集进程 CPU 时间、单调时钟墙时、限流和压力。用 A/A 校准工作机波动。另核对实际 `-smp`、加速与 QEMU 进程参数。 |
| XHyper 与 Host 引导 | QEMU 实际启动、XHyper 可确认的引导事件、Linux Host 就绪、Host 首次独立响应分段记录。就绪证据包含本次唯一标识和期望的响应。串口或启动输出中的命令回显不计作完成。 |
| Host 固定小工作量 | 在 Host 运行有确定校验值的 CPU 工作量与固定大小触页。记录完成时间、进程 CPU 时间、实际完成量和 Host 内存。启动短测和多次稳定测量分开记录。 |
| Host 定时与调度 | 有相应能力时测固定控制条件下的定时唤醒和抖动。记录 Host 时钟来源与外层观察时间。与 QEMU 进程的调度等待和压力记录对齐。 |
| 生命周期收尾 | 保留 Host 退出事件、超时或提前退出，以及 QEMU 进程正常结束或运行器强制回收的时间和方式。QEMU 监视器退出记作模拟器收尾。 |

无额外 Guest 的场景用来比较经过的 XHyper 引导、Host 路径及现有观测能力，暂不涉及 Secondary Guest 的启动、关机回收或桌面设备体验。QEMU 的墙钟、Host 可见时间和虚拟时钟使用不同的时间域。`icount` 可作为独立受控实验，反映模拟指令推进。外层工作机的模拟耗时与实机指标各自保留。 [QEMU TCG 指令计数说明](https://www.qemu.org/docs/master/devel/tcg-icount.html)

先用同一个成品重复运行并验证短测对错绑核、限流或加速方式变化的检出，再在同一环境对调已合入版本和候选的运行顺序。采用 [通用结果格式](experiment-framework.md#事件时间与结果格式)，保留环境证据、数值、缺失原因和超时。已有直接 Host 引导和调度入口的核对位置见 [框架审计](framework-audit.md)。
