# 可重复实验与提交对照

## 重复与效应大小

- **Tomas Kalibera、Richard E. Jones，Rigorous Benchmarking in Reasonable Time，ISMM 2013。** 先通过试跑找出波动最大的层级，再将重复次数分配到该层。可把测试分为 Host 启动、Guest 启停、单个负载重复三层。一次 fio 运行里的大量 I/O 适合刻画该轮延迟分布。独立 Host 或 Guest 轮次用来估计环境波动。 [作者稿](https://kar.kent.ac.uk/33611/45/p63-kaliber.pdf) · [本地 PDF](papers/kalibera-jones-2013-rigorous-benchmarking.pdf) · [论文记录](https://doi.org/10.1145/2464157.2464160)
- **Tomas Kalibera、Richard Jones，Quantifying Performance Changes with Effect Size Confidence Intervals。** 用效应大小和置信区间报告运行时间比值等结果。报告配对差值、原值和样本数，保留不同机器上的结果。技术报告版本的原件为 CC BY 4.0。 [报告记录](https://arxiv.org/abs/2007.10899) · [原始 PDF](https://arxiv.org/pdf/2007.10899) · [本地 PDF](papers/kalibera-jones-effect-size-intervals.pdf)
- **Todd Mytkowicz 等，Producing Wrong Data Without Doing Anything Obviously Wrong!，ASPLOS 2009。** 实验装载或配置的细小差异也可能改变结果。借用平衡顺序、随机化适用因素和逐一追查干扰项的方法。 [作者组页面](https://sape.inf.usi.ch/publications/asplos09.html) · [原始 PDF](https://web.eecs.umich.edu/~weimerw/2022-481F/readings/producing-wrong-data.pdf) · [本地 PDF](papers/mytkowicz-2009-measurement-bias.pdf)
- **NIST 随机区组设计。** 把机器当作区组，每台机器依平衡顺序执行基准与候选。先看同机的差异，再查看不同机器的方向和幅度。 [NIST 工程统计手册](https://www.itl.nist.gov/div898/handbook/pri/section3/pri332.htm)

## 失败、超时与观测扰动

- **NIST 删失与 Austin 等的竞争事件说明。** 到预先设定的观察截止点，仍在运行但尚未达到终点的尝试可以记录为右删失。Guest 崩溃是已观测到的失败。报告成功数和总尝试数、按时就绪比例和退出原因，再单独报告成功样本的耗时。 [NIST 删失](https://www.itl.nist.gov/div898/handbook/apr/section1/apr131.htm) · [竞争事件原文](https://pmc.ncbi.nlm.nih.gov/articles/PMC4741409/)
- **Indigo Orton、Alan Mycroft，Tracing and its observer effect on concurrency，MPLR 2021。** 跟踪会影响线程调度和并发行为。基线轮采用低开销观测，另做带详细 trace 的诊断轮，两种结果保留不同的采集条件。 [出版版本](https://doi.org/10.1145/3475738.3480940) · [作者机构记录](https://www.repository.cam.ac.uk/items/9dc1762f-b3f5-4731-bdf3-b505533731c4)
- **Linux 6.6 THP 文档。** 大页策略与实际页组成分别记录。在固定实验阶段低频读取 Guest 主内存的 `smaps`，其中 `ShmemPmdMapped` 表示宿主用户态的 PMD 映射。验证二阶段映射或回收范围时，从驱动或虚拟化层另取证据。 [THP 文档](https://docs.kernel.org/6.6/admin-guide/mm/transhuge.html) · [`/proc` 文档](https://docs.kernel.org/6.6/filesystems/proc.html)

## 用于 XHyper 提交对照

1. 明确比较对象。基准可以是候选的父提交、上一个已知稳定版本或固定长期基线。跨仓库改动记录基准和候选各自的一组提交。整套产品对照则记录实际 Hypervisor、宿主内核和 crosvm 组合。
2. 为每个运行保留代码提交、构建产物散列、工具链、构建配置、机器和固件、Guest 母盘散列、实际 vCPU 与内存配置、负载版本和数据。比较单项改动时，固定其余可控组件。先做同版本重复运行，估计该场景自身的波动。
3. 在相同机器上配对和对调顺序。记录预热、Guest 磁盘状态、温度与频率。把首次安装的启动和后续启动分组。Guest 启停失败和工作负载错误都作为结果保留。
4. 保留通用测试层和后端诊断层。端到端测试使用相同操作和计时端点，后端采样用于解释各自的内核、虚拟中断、缺页、I/O、回收等阶段。硬件计数器能力缺失时仍保留双方的耗时与吞吐。
5. 回归报告按指标方向给出原值、绝对差值、相对差值和重复结果。优先追踪能跨轮复现且有实际影响的差异。针对一个明显退化的路径，单独加测对应机制或启用诊断跟踪。

现有麒麟 100 记录提供了一个端点示例。历史的 **3.553 秒**和冻结 ISO 的 **71.198 秒**都从 crosvm 接到 Guest 关机事件计至正常退出。两轮的宿主、VMM、Guest 盘和运行条件不同，因此可作为关机回收的复现线索。下一组受控实验应保留关机前主内存页组成以及内核销毁、crosvm 退出和 TAP 释放的独立时间点。
