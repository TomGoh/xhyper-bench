# 性能测试参考资料

本目录收录 2026-12-09 调研过的论文、业界基准规则、工具文档和工程资料。每项笔记给出来源、使用价值和实验边界。公开提供下载的论文保存在 `papers/`，网页和工程资料保留原始链接及中文笔记。

| 资料 | 适合回答的问题 |
| --- | --- |
| [虚拟化与内存论文](academic.md) | Android AVF 和 ARM 虚拟化研究如何区分应用差异与底层操作，怎样定义启停和大页实验。 |
| [业界基准与工具](industry-and-tools.md) | 单台桌面 Guest 可以借用哪些工作负载、指标和诊断工具。 |
| [可重复实验与提交对照](methodology.md) | 怎样交换后端做同机对照，怎样检测某个 XHyper 提交的影响，以及如何报告失败、波动和尾延迟。 |
| [论文原件校验表](papers/SHA256SUMS) | 校验本地下载的原件。 |

先读 [Wei 等人的 AVF 测量](academic.md#android-avf)，再读 [ARM KVM 与 Xen 的分层对照](academic.md#arm-虚拟化)和 [Kalibera 与 Jones 的重复实验方法](methodology.md#重复与效应大小)。设计启停和关机回收用例时，也可回看 [Firecracker 和 Aster 的计时边界](academic.md#启动和生命周期)。

论文原件是本地阅读副本，`papers/.gitignore` 将 PDF 排除在普通 Git 提交之外。各笔记保留下载地址，校验表随索引留在目录中。网页条目记录其官方版本或发布日期（如来源给出）。
