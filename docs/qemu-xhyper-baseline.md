# 用 QEMU 评价 Primary VM 的功能开销

[本机运行](modules/qemu.md) · [Host 探针](modules/linux-probes.md) · [成熟工具](modules/benchmark-tools.md) · [环境核验](modules/environment.md)

Primary Linux 是计分主体。第一个问题是同一工作量在 XHyper 父提交与候选提交上的成本差异。第二个问题是同一构建下启动或运行 Secondary Guest 给 Primary 增加的成本。两者分别形成配对实验。要估计启用虚拟化的绝对开销，还需要条件匹配的原生系统对照。

## 固定输入与实际执行

构建端使用正常提交的产物。以自带 XHyper 驱动的 Klinux 作为两层 Linux 的共同内核，记录源提交、内嵌配置和 Image 摘要，并分别核实运行中的版本和启动身份。历史上内嵌了其他 Guest 内核的测试环境须重新打包，旧数据仅供复核。比较 XHyper 单项改动时，固定 Manager、Host 内核、Host initrd、Guest、测试工具、编译选项和 QEMU 配置。所有用例均可在关闭非必要的虚拟化层日志时执行。Stage-2 内部计数、回收追踪和性能归因不参与本套件的准入或评分。

每格始于一次新的 QEMU 和 Primary 启动，使用同一台 Linux 工作机。默认采用串行独占。运行环境在测量前后复核，工作机队列、镜像准备和清理时间留在测量窗口外。工作机观测的墙钟时间受模拟速度影响。Host 用户态工具使用自己的时钟。跨域只关联操作，不减时间戳。模拟器上的相对结果仅适用于当前模拟环境。

## 首批测量

| 场景和计划 | 受控变量 | 端点及验收 |
| --- | --- | --- |
| [Host 基线](../examples/qemu/host-only.json) | `qemu.host-only` 两个变体轮换。 | 冷启动首次挑战响应、Linux 内存与在线 CPU 快照、固定 1 MiB SHA-256 负载。三项各自冷启动，两个区组共 12 格。 |
| [内存扫描](../examples/qemu/memory-sweep.json) | 固定种子扫描 64 KiB 至 128 MiB 随机链，另在 64 MiB 工作集上改变步长。 | 单独记录每个参数实例；128 MiB 的访问成本不能和较小工作集直接合并。 |
| [虚拟化生命周期](../examples/qemu/secondary-linux.json) | `qemu.secondary-linux` 在两版 Host 上进行相同创建、驻留和关机操作。 | 同一 Primary 观察 crosvm 父进程事件，先后创建两台 Guest 并核实均已退出。 |
| [Guest 干扰](../examples/qemu/interference.json) | `qemu.host-interference` 在相同产物上改变 `guest.mode`。 | 相同 Host 命令、参数和超时。实测模式符合各自计划且具备窗口证明才能配对。 |

套件 `qemu.cpu` 使用 UnixBench 和 lmbench 的分项结果。套件 `qemu.memory` 分开测首次触页、稳态带宽、映射及依赖读。套件 `qemu.scheduling` 使用 schbench、hackbench、cyclictest、futex、pipe 和 timerfd。用户态唤醒延迟包含定时器、调度和线程响应。套件 `qemu.vm-api` 测打开设备、创建或关闭 VM 文件描述符、注册内存的调用时间。接口返回时间与完整启动时间分别报告。

## Secondary Linux 生命周期与内存回收

Primary 通过现有驱动、crosvm 和 Manager 创建 Guest。默认 2 个 vCPU、256 MiB 内存。Guest 按页写入并核验 64 MiB 工作集，驻留至 `poweroff -f`。触页量支持 0、16、64、128 MiB 等取值。0 表示无额外工作集。内存扫描时固定 Guest 配置，另做配置扫描时固定工作集。

| 指标 | Primary 单调时钟上的端点 |
| --- | --- |
| `host.vm.create_to_ready_ns` | 发起第一轮创建到首个有效 Guest 应答。 |
| `host.vm.poweroff_to_exit_ns` | 发送关机指令到父进程确认第一轮 crosvm 正常退出。 |
| `host.vm.turnaround_ns` | 同一关机请求到下一台同配置 Guest 可用。 |

重新创建和触页成功证明被测条件下资源可继续使用。禁止由上述时间、Host 全局内存变化或 Guest 触页量换算 EL2 回收带宽。内核异步清理可延续到进程退出之后。

## 干扰与版本对照

以 `absent` 为无 Guest 基准，对照单一模式 `idle`、`cpu`、`memory` 或 `cycle`。固定 Guest 为 256 MiB、2 个 vCPU。内存模式持续访问 64 MiB。循环创建模式只有在 Host 负载足够长时才能取得完整的重建证据。先做同一镜像的干扰对照。需要交叉评价时，在同一计划中给父、候选两份镜像各准备无 Guest 和相同干扰模式两个变体，交替轮转顺序。依次指定不同的参考名得到组内和同负载跨版本差值。分别报告四个组合的原值与覆盖率。

## 重复与判断

先分别检查功能、数据质量和性能证据。生命周期事件可以定位中断点，计分仍要求同一尝试完成两轮。Guest 干扰使用统一控制程序，在 Host 窗口前、中、后段均需有采样证据。CPU 和内存负载还要验证每段持续取得进展。它只能证明采样所覆盖的工作量，不能推断 Guest 满载。循环启停单独核验完整的窗口内周转。

先用同一成品轮换两次确认量程，再安排 6 至 10 个配对区组估计噪声。之后用相同顺序比较父提交和候选提交。微基准内部循环不增加独立样本数。单机结果只覆盖该工作机配置。重试、未启动、未验证清理、观测不完整或环境漂移必须在报告中可见。正式比较还要核对每个指标的可用配对数。阈值由重复 A/A 数据和业务要求决定。

设计依据见[虚拟化论文](../artifacts/reference/academic.md)、[实验方法](../artifacts/reference/methodology.md)及[工具选择](../artifacts/reference/industry-and-tools.md)。借鉴 Dall 和 Wei 的分层负载，Firecracker 对可用端点的界定，Ingens 对首次缺页的区分，Aster 对模拟运行和板上测量的区分，以及 Kalibera 与 Jones 的分层重复方法。
