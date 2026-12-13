# Primary Linux 的现成基准工具

这些负载从 Primary Linux 用户态观察性能。同一对照组使用相同的工具程序、参数和测试 initrd。工作机或模拟器的执行时间另外记录。未取得完整输出时，保留失败现场，不用零值补齐成绩。

## 构建与交付

[构建脚本](../../tools/benchmarks/build.sh) 在 Linux 上使用 Bash、GNU 工具、curl、dpkg-deb、tar、xz 和带静态 libc 的 GNU 交叉编译器。运行前准备两个独立目录，分别保存交付文件和按摘要验证的源文件。在项目根目录执行以下命令。

```sh
CC=aarch64-linux-gnu-gcc tools/benchmarks/build.sh build/arm64 build/tool-cache
(cd build/arm64/opt/xhyper-bench && sha256sum -c SHA256SUMS)
file build/arm64/opt/xhyper-bench/bin/*
```

首次构建按[来源清单](../../tools/benchmarks/sources.lock)下载固定版本的上游源码、目标架构的 libnuma 静态库及 RPC 开发头文件。缓存齐全后可离线构建。已有文件摘要不符时构建失败。可用 `CC=gcc` 和独立输出目录在 x86_64 Linux 核对工具输出格式。不要执行未经核验的编译产物。

将 `build/arm64/opt/xhyper-bench` 原样并入 Primary 的测试 initrd，保持程序可执行。清单一并记录代码来源、编译器版本及实际二进制摘要。将最终 initrd 的 SHA-256 作为产物组件与受测构建绑定。镜像需要提供 `/bin/sh`、可写的 `/tmp`、`mktemp`、`cat`、`rm`、`/proc`、`/sys` 和 `/dev/null`。运行有权限要求的用例前，先确认目标环境具备所需能力。公开发布工具或镜像时逐一核对各上游的许可和结果披露规则。

## 用例与口径

[工作负载定义](../../xhyper_bench/workloads/tools.py)统一生成命令，解析一次完整的标准输出和标准错误合流记录。命令退出码由运行器验证。描述符包含版本化的工具身份，参数改变后独立分组。以下默认值用于试跑。

| 用例 | 固定工具与工作量 | 计分口径 |
| --- | --- | --- |
| `host.cpu.integer` | [UnixBench 6.0.0](https://github.com/kdlucas/byte-unixbench/tree/v6.0.0) Dhrystone 2 register，10 秒 | 全部进程的原始 COUNT 总和除以 Host 实测的共同运行时长，单位 loops/s。 |
| `host.cpu.float` | 同一套件的双精度 Whetstone，自校准 | MWIPS。核对实际轮数、计时字段、计算结果和末尾摘要。 |
| `host.syscall`、`host.process`、`host.pipe` | [lmbench](https://github.com/intel/lmbench/tree/106eafd753226d10bfe5b542392bce44c06f3adb) 的 lat_syscall null、lat_proc fork、lat_pipe | getppid、fork 至退出、管道往返的每次耗时，单位 µs。 |
| `host.context-switch` | lat_ctx 的双进程环，附加工作集为 0 KiB | 工具扣除基准开销后估计的每次切换耗时，单位 µs。 |
| `host.memory.latency` | lat_mem_rd，默认 16 MiB、步长 64 B、5 次重复 | 固定步长的依赖读，工具取最佳轮次的 ns/access。限制单个工作集，至少 8 个访问点。 |
| `host.memory.bandwidth` | [STREAM 5.10](https://www.cs.virginia.edu/stream/ref.html)，单线程，3 个 64 MiB 数组，10 轮 | 验证三数组结果和固定规模。记录 Copy、Scale、Add、Triad 各自最佳 MB/s。使用项目配置，不申报官方成绩。 |
| `host.scheduler.wakeup` | [schbench](https://git.kernel.org/pub/scm/linux/kernel/git/mason/schbench.git/)，1 个消息线程、2 个工作线程、256 KiB、30 秒 | 分别报告唤醒和请求的样本数、P50、P90、P99、最大值及整体平均请求率。 |
| `host.scheduler.contention` | [rt-tests 2.10](https://git.kernel.org/pub/scm/utils/rt-tests/rt-tests.git/) hackbench 线程模式，1 组 16 个任务，100 次循环，每条消息 100 B | 完成规定通信量的总耗时，单位秒。 |
| `host.timer.latency` | 同一 rt-tests 的 [cyclictest](https://manpages.debian.org/unstable/rt-tests/cyclictest.8.en.html)，单线程、绝对定时、普通调度、1 ms 周期、10000 次 | 用微秒直方图计算最近秩 P50、P95、P99 和最大值。表示从定时目标到线程实际唤醒的延迟。 |

## 时钟、分母与校验

描述符 `clock_type` 标明实际时钟来源。Dhrystone 使用 Primary 的 `host.monotonic`，cyclictest 使用同一类单调时钟。固定构建选项下，Whetstone、lmbench、STREAM、schbench 和 hackbench 的工具计时源为 `host.gettimeofday`。采样数量和循环数使用 `host.count`。各工具的原始输出保留在 `stdout.txt`，不把同一次启动内的重复解释为多次独立启动。

### UnixBench

`copies=1` 或 `2` 表示分别启动一个或两个独立进程。双进程分别保存输出并检查退出状态。Dhrystone 的 `seconds` 控制每个程序内部的闹钟。参照 [UnixBench 原版计分脚本](https://github.com/kdlucas/byte-unixbench/blob/986b674a1e50eedd944bc08d6bdc8be925b2bc65/UnixBench/Run#L1162-L1196) 采用实际耗时。此处以相同 Host 控制程序在创建工作量子进程之前和取得其退出状态之后读取的单调时钟为准。单进程和双进程都只使用这个共同窗口。窗口包含命令启动和结果合并，排除 Guest 的准备与收尾以及串口上传。

`tools.parse(case_id, parameters, stdout, *, elapsed_ns=None)` 对 Dhrystone 要求显式提交 `workload.elapsed_ns`。缺失、非整数或短于请求时长的窗口不能计分。指标 `host.cpu.dhrystone_lps` 版本 2 等于 `host.cpu.dhrystone_loops × 10⁹ / host.cpu.dhrystone_elapsed_ns`。两个分量与各份 COUNT 一同留存。旧版只按请求秒数计分，不与新结果合并。

Whetstone 已直接输出每份速率。解析时用实际轮次检查 `MWIPS × TIME = 10 × passes`，容许两个输出字段各自末位的半单位舍入误差。发现错误答案标志即拒收。双进程的 MWIPS 是各程序报告速率之和。不同进程的计时窗不具备硬件级同步，项目结果不计算完整套件的综合指数。

### 内存与基础系统调用

lmbench 使用未修改的锁定源码，报告需附提交号和版本信息。lat_mem_rd 的 `size_kib` 取 64、256、1024、4096、16384、65536 或 131072，`stride_bytes` 取 64、4096、65536 或 2097152。测试参数可用 `instance_id` 分开扫描。

STREAM 的 [5.10 源码](https://github.com/jeffhammond/STREAM/blob/6703f7504a38a8da96b353cadafa64d3c2d7a2d3/stream.c#L273-L372) 先探测时钟粒度。亚微秒结果按 1 µs 计算。校准报告的 tick 数须与校准耗时及粒度一致。校准和四种操作最短轮次都须至少覆盖 20 个 tick。解析器核对元素大小、数组长度、偏移、轮数和三数组校验结果。每种操作去掉首轮，保留其余 9 轮的平均、最短及最长耗时原文，工具没有打印的单轮原值不作推算。

Copy、Scale 每元素传输 16 B，Add、Triad 每元素传输 24 B。最佳速率与最短时间的乘积应与总传输字节数相符。采用十进制 MB/s 和微秒时，允许速率 ±0.05 MB/s、最短时间 ±0.5 µs 的打印舍入误差。检查通过后报告工具打印的速率。

### 调度与定时器

调度工具沿用 Starry Test Harness 的固定来源、独立程序交付和最终摘要解析方式。schbench 使用最终分布的桶中心估计分位值，另外保存实测最大值。低于 30 秒时上游关闭预热，达到 30 秒时要求出现统计清零回执。延迟样本不含预热，整体请求率按上游累计循环数和请求时长计算。核对分位顺序、桶范围、样本数以及整体请求率能否覆盖观测请求数。任一延迟分布不足 1000 个样本时只保留原始记录。

cyclictest 使用 `--laptop` 避免写入 CPU 电源延迟设置。上游程序即使选择普通线程策略也会先检查实时调度权限。权限不足、周期不匹配、超过直方图容量、循环不完整或直方图均值与两位小数摘要不符都不能产生正式成绩。调度结果仅描述该 Host 环境中的可见响应时间。

[解析回归测试](../../tests/workloads/test_tools.py)涵盖输出截断、重复、参数错配、统计单位、样本预算和工作量校验。
