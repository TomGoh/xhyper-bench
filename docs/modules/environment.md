# QEMU 工作机环境核验

[环境采样器](../../xhyper_bench/qemu/environment.py) 从 Linux 只读接口取得工作机环境，在正式观察前后各执行一次 `snapshot(cpus)`。参数是本格占用的工作机逻辑 CPU 编号。两次采样均须在对应的执行域内完成。采样器读取调用线程的亲和性和当前进程可见的 cgroup，单独核对实际 QEMU 线程归属仍是执行器的职责。

## 环境记录

| 数据 | 解释 |
| --- | --- |
| `topology`、`online`、`affinity` | 记录每个逻辑 CPU 的处理器封装、核心编号及 SMT 兄弟集合，另记在线范围和调用线程可用 CPU。两条 SMT 线程可能属于同一物理核心。 |
| `architecture`、`kernel`、`cpu_model`、`virtualization` | 区分工作机架构、内核版本、所选 CPU 型号和可确认的虚拟环境。WSL 只能证明 Linux 内可见的关系，Windows 调度和物理主机状态列为未知。 |
| `frequency_policy`、`frequency_khz`、`temperature_mc` | 记录可见的[调频策略](https://docs.kernel.org/admin-guide/pm/cpufreq.html)、频率与温区读数。温区按内核编号保存，单位为千分之一摄氏度。 |
| `memory`、`swap_pages`、`pressure_us` | 读取总内存、可用内存、Swap 容量及页交换累计值。[压力统计](https://docs.kernel.org/accounting/psi.html)按 CPU、内存和 I/O 分别记录累计微秒，可由前后快照求差。 |
| `steal_ticks` | 所选 CPU 在 [proc/stat](https://man7.org/linux/man-pages/man5/proc_stat.5.html) 中被外层占用的累计时钟计数。 |
| `cgroup` | 从当前进程的 cgroup 和挂载表定位 [cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html)。每层保留可见的 CPU、内存和交换限制、使用量、CPU 限流、内存事件及压力计数。 |

`cgroup.levels` 从内向外排列，只记录层级标识与数据，不导出完整挂载路径。有效 CPU 集合和 NUMA 内存节点采用最近一级可见的有效集合。CPU 带宽按可见配额与周期之比取最低值，内存上限、高水位及交换上限分别取最小有限值。`max` 只代表可见范围内未发现更低的有限限制。受限容器可能隐藏更上层的资源控制，工作机外部竞争也可能存在。

## 测量中的采样

本机与池执行器均由同一工作机监控线程每秒检查一次 QEMU 所属 cgroup、线程掩码、资源分区和外部模拟器。只有整次检查完成才写入 `samples`，包括可读的频率、温度、压力和可用内存。首尾快照一并参与 `max_sample_gap_ns` 的计算。最大间隔超过三个采样周期即标记 `sampling_gap`，正式分析按缺证处理。这个阈值约束可观测性，不能证明短时干扰不存在。

## 解释对比结果

`assess(before, after)` 返回三个字段。

- `fingerprint` 用稳定配置生成 SHA-256。它涵盖所选 CPU、拓扑、可用集合、型号、内核、频率策略、内存规模和可见层级的限制。配置发生变化时，摘要同时覆盖两端的记录。
- `issues` 提示观察期间配置发生变化、CPU 超出可用范围、cgroup 迁移、CPU 被外层占用、可见层级发生限流或内存不足。祖先级别计数增加只表明该层级发生了事件，无法单凭计数归因到本次 QEMU 实例。
- `unknown` 列出缺失接口、计数回退及物理主机观测缺口。没有公开虚拟化标识时只记未确认。两端都未采到的计数不能假定为零。

CPU 使用量、瞬时频率、温度、可用内存、压力和页交换计数会随被测负载变化，作为解释材料保存。两端快照无法证明窗口中途没有短暂变化。需要更严格的物理隔离时，应由执行器保留相应的分配和运行证明。

[环境回归测试](../../tests/qemu/test_environment.py) 使用合成的 Linux 文件树，覆盖多层配额、不可见祖先、CPU 拓扑变化、读数缺失、限流及不应触发异常的正常负载变化。
