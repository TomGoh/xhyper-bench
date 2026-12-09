# 业界基准与工具

## 虚拟化平台和桌面应用

- **SPECvirt Datacenter 2021。** 以多种工作负载衡量虚拟化集群，吞吐和响应时间门槛共同决定结果，运行规则要求披露配置。用于借鉴工作负载组合、同负载下的尾延迟和运行条件记录。 [运行规则](https://open.spec.org/virt_datacenter2021/docs/runrules.html) · [设计说明](https://open.spec.org/virt_datacenter2021/docs/designoverview.html) · [结果披露规则](https://www.spec.org/products/fairuse/spec_virt_datacenter/)
- **VMware VMmark 4 与 4.1。** 将异构应用组成可重复的负载组，并统计克隆、部署等基础设施操作。4.1 扩展能效测量。适合借鉴把业务负载和生命周期操作分别量化的做法。 [VMmark 4](https://blogs.vmware.com/cloud-foundation/2024/05/09/introducing-vmmark-4/) · [VMmark 4.1](https://blogs.vmware.com/cloud-foundation/2026/05/07/introducing-vmmark-4-1-enhanced-power-efficiency-benchmarking-for-private-cloud-infrastructure/)
- **Login Enterprise 6.1 与 EUX。** 将桌面登录、应用就绪、键盘输入和磁盘操作拆开。原产品面向 Windows 桌面虚拟化，可复用用户路径的拆分和任务完成时间。 [测量方法](https://docs.loginvsi.com/login-enterprise/6.1/performance-measurements) · [EUX 维度](https://support.loginvsi.com/hc/en-us/articles/4408717958162-Login-Enterprise-EUX-score-and-VSImax)
- **Speedometer 3.1。** 可用固定浏览器版本和本地负载测网页应用的交互响应。若需要输入到实际画面的全链路延迟，另采屏幕呈现。 [版本说明](https://browserbench.org/announcements/speedometer3.1/) · [运行方法](https://browserbench.org/Speedometer3.1/instructions.html)

## 启停、输入和呈现

- **Android Macrobenchmark。** 区分首帧与完成绘制，可用于定义宿主管理程序启动、Guest 报就绪、桌面可见、首个操作完成等时间点。 [官方测量指标](https://developer.android.com/topic/performance/benchmarking/macrobenchmark-metrics)
- **Perfetto FrameTimeline 和输入数据。** 可分析预期与实际呈现、按层的掉帧和输入关联。先验证 Guest 可见画面是否覆盖在采样中，并保留输入关联率。部分 `SurfaceView` 场景的覆盖取决于实际平台和图层。 [FrameTimeline](https://perfetto.dev/docs/data-sources/frametimeline) · [PerfettoSQL 输入分析](https://perfetto.dev/docs/analysis/stdlib-docs#android-input)
- **Chrome INP 与光学延迟测量。** INP 把网页交互拆成输入排队、事件处理和呈现等待。物理点击到像素变化可作为 Android Host 到 Linux Guest 全链路的验证手段。网页内部指标的起止点单独记录。 [INP 定义](https://web.dev/articles/inp) · [屏幕光学测量示例](https://www.nvidia.com/en-us/geforce/news/reflex-latency-analyzer-360hz-g-sync-monitors/)

## 底层负载与观测

| 工具和来源 | 可复用的做法 |
| --- | --- |
| [fio 手册](https://fio.readthedocs.io/en/latest/fio_doc.html) | 用 4 KiB QD1 看延迟，用更深队列和大块看吞吐。固定引擎、并发、预写、读写比例和缓存，保留实际深度、IOPS、带宽与延迟直方图。Guest 的 `direct=1` 只约束 Guest 层。 |
| [ESnet iperf3](https://software.es.net/iperf/invoking.html) | 对同一个有线端点记录测试方向、单流或多流、预热、吞吐和 TCP 重传。实际测试再补低负载和有负载时的往返时间。 |
| [STREAM 规则](https://www.cs.virginia.edu/stream/ref.html) | 测持续主存带宽，按规则设置明显超过缓存的数组。首次触页和稳态带宽分开记录。 |
| [Linux timerlat](https://docs.kernel.org/trace/timerlat-tracer.html) | 将定时器迟到与线程等待调度拆开。分别在空闲及相同后台负载下观察。 |
| [Linux 6.6 PSI](https://docs.kernel.org/6.6/accounting/psi.html) · [各内存映射的 `/proc` 指标](https://docs.kernel.org/6.6/filesystems/proc.html) | 用 PSI 记录 CPU、内存和 I/O 停顿。用少量固定时点的 `smaps` 采样记录 Guest 主内存映射。 |
| [ARM64 perf 的事件范围](https://www.kernel.org/doc/html/v5.19/arm64/perf.html) · [KVM ARM64 虚拟 PMU](https://docs.kernel.org/6.6/virt/kvm/devices/vcpu.html) | 检查计数器在哪一层采集，记录 Guest 虚拟 PMU 是否暴露。不同范围的硬件计数分别解释。 |
| [HdrHistogram 的记录口径](https://github.com/HdrHistogram/HdrHistogram/blob/master/README.md#corrected-vs-uncorrected-recording) | 在固定到达率的压力试验中保留请求计划、实际发送、响应和超时，避免客户端在长停顿期间停止发请求而漏掉尾部。 |

## 工程扩展阅读

- **Protected KVM on Arm64: A Technical Deep Dive，Linux Foundation 2022。** 工程讲解说明 pKVM 与 nVHE 的关系，以及为什么应记录后端模式和 Guest 保护设置。技术讲解用于理解层次，性能判断使用本项目同口径测量。 [会议视频](https://www.youtube.com/watch?v=9npebeVFbFw)
