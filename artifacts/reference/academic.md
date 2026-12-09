# 虚拟化与内存论文

## Android AVF

- **Hao-Jung Wei 等，Measuring and Optimizing the Performance of the Android Virtualization Framework，ACM SAC 2024。** 第 2 节是在两代 Pixel 上控制 Guest 内核、crosvm、虚拟块设备和网络后，分别测底层操作与应用工作负载。他们用 I/O 现象和组件分析验证了受保护 Guest 的缓冲区复制开销。可借用对照构造与分层测试；本项目首个桌面 Guest 的 `protected=false`，论文的保护 Guest 性能数字对应其设备和配置。 [原始 PDF](https://liswei.sh/files/sac24wei.pdf) · [本地 PDF](papers/wei-2024-android-avf.pdf) · [论文记录](https://doi.org/10.1145/3605098.3636097)
- **AOSP AVF 架构。** 区分宿主通过 pKVM 运行与创建受保护 Guest；同时说明虚拟设备、宿主内核和 EL2 各自的角色。试验记录应分别记录实际后端、Guest 保护状态和 VMM。 [官方文档](https://source.android.com/docs/core/virtualization/architecture)

## ARM 虚拟化

- **Christoffer Dall、Jason Nieh，KVM/ARM: The Design and Implementation of the Linux ARM Hypervisor，ASPLOS 2014。** 同时使用底层基准和实际应用，并设置原生运行作为参照。可用于设计 CPU、内存、磁盘和网络的互补工作负载。原生参照适用于具备可比平台和软件条件的实验。 [原始 PDF](https://www.cs.columbia.edu/~cdall/pubs/asplos019-dall.pdf) · [本地 PDF](papers/dall-2014-kvm-arm.pdf) · [论文记录](https://doi.org/10.1145/2541940.2541946)
- **Christoffer Dall 等，ARM Virtualization: Performance and Architectural Implications，ISCA 2016。** 第 IV 节和 Table I/II 分拆空 hypercall、虚拟中断、VM 切换和 I/O 请求与完成通知，第 V 节用网络与其他应用验证。其 ARM 平台上 Xen 的空 hypercall 更快，KVM 在多个真实 I/O 场景更快。适合借用单项操作配应用结果的诊断方法。 [原始 PDF](https://www.cs.columbia.edu/~nieh/pubs/isca2016_armvirt.pdf) · [本地 PDF](papers/dall-2016-arm-virtualization.pdf) · [论文记录](https://doi.org/10.1109/ISCA.2016.35)
- **Christoffer Dall、Shih-Wei Li、Jason Nieh，Optimizing the Design and Implementation of the Linux ARM Hypervisor，USENIX ATC 2017。** Table 2 在同一研究中分阶段比较架构设计与实现优化。空 hypercall 和涉及用户态的 I/O 路径受同一优化的程度不同。适合参考怎样按路径评估一次 XHyper 改动。 [原始 PDF](https://www.usenix.org/system/files/conference/atc17/atc17-dall.pdf) · [本地 PDF](papers/dall-2017-optimizing-arm-hypervisor.pdf)
- **José Martins、Sandro Pinto，Shedding Light on Static Partitioning Hypervisors for Arm-based Mixed-Criticality Systems，RTAS 2023。** 在相同 Arm 硬件上做隔离、延迟、资源干扰与二阶段大页控制实验。可借用正常配置与单因素诊断分开的方法。静态分区及其实时工作负载与桌面 Guest 场景不同。 [预印本](https://arxiv.org/abs/2303.11186) · [原始 PDF](https://arxiv.org/pdf/2303.11186) · [本地 PDF](papers/martins-pinto-2023-arm-partitioning.pdf)

## 内存与大页

- **Youngjin Kwon 等，Coordinated and Efficient Huge Page Management with Ingens，OSDI 2016。** 第 3 节讨论大页首次触页、清零、碎片和后台整理带来的时延。适合设计相同工作集的首次触页和稳态两类基准，也支持记录实际页组成。 [原始 PDF](https://files.usenix.org/s3fs-public/cdn/osdi16-kwon.pdf) · [本地 PDF](papers/kwon-2016-ingens.pdf)

## 启动和生命周期

- **Alexandru Agache 等，Firecracker: Lightweight Virtualization for Serverless Applications，NSDI 2020。** 第 5 节分别报告创建时间、内存开销和 I/O。其性能规格从 `InstanceStart` 量到最小 Guest 的 `/sbin/init`。适合参考怎样声明测量端点和资源开销；桌面 Guest 需要记录到画面可操作。 [USENIX 论文](https://www.usenix.org/conference/nsdi20/presentation/agache) · [原始 PDF](https://files.usenix.org/s3fs-public/cdn/nsdi20-paper-agache.pdf) · [本地 PDF](papers/agache-2020-firecracker.pdf) · [Firecracker 性能规格](https://github.com/firecracker-microvm/firecracker/blob/main/SPECIFICATION.md#performance)
- **Mark Kuhne 等，Bringing Confidential Computing to Android（Aster），MobiSys 2026。** 第 8 节把 Android 启动、VM 准备、证明、Guest 初始化和应用运行分阶段报告，也区分模拟器指令计数与物理机器计时。适合参考拆分生命周期的方式。该 PDF 按 CC BY 4.0 公开，保留作者及原始版本。 [原始 PDF](https://www.shwetashinde.com/publications/aster_mobisys26.pdf) · [本地 PDF](papers/kuhne-2026-aster.pdf) · [论文记录](https://doi.org/10.1145/3745756.3809250)
