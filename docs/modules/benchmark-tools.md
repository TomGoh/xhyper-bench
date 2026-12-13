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
| `host.cpu.integer` | [UnixBench 6.0.0](https://github.com/kdlucas/byte-unixbench/tree/v6.0.0) Dhrystone 2 register，10 秒 | COUNT 循环数除以请求时长，单位 loops/s。 |
| `host.cpu.float` | 同一套件的双精度 Whetstone，自校准 | MWIPS。核对计时字段与末尾摘要。 |
| `host.syscall`、`host.process`、`host.pipe` | [lmbench](https://github.com/intel/lmbench/tree/106eafd753226d10bfe5b542392bce44c06f3adb) 的 lat_syscall null、lat_proc fork、lat_pipe | getppid、fork 至退出、管道往返的每次耗时，单位 µs。 |
| `host.context-switch` | lat_ctx 的双进程环，附加工作集为 0 KiB | 工具扣除基准开销后估计的每次切换耗时，单位 µs。 |
| `host.memory.latency` | lat_mem_rd，默认 16 MiB、步长 64 B、5 次重复 | 固定步长的依赖读，工具取最佳轮次的 ns/access。限制单个工作集，至少 8 个访问点。 |
| `host.memory.bandwidth` | [STREAM 5.10](https://www.cs.virginia.edu/stream/ref.html)，单线程，3 个 64 MiB 数组，10 轮 | 验证三数组结果和固定规模。记录 Copy、Scale、Add、Triad 各自最佳 MB/s。使用项目配置，不申报官方成绩。 |
| `host.scheduler.wakeup` | [schbench](https://git.kernel.org/pub/scm/linux/kernel/git/mason/schbench.git/)，1 个消息线程、2 个工作线程、256 KiB、30 秒 | 分别报告唤醒和请求的样本数、P50、P90、P99、最大值及整体平均请求率。 |
| `host.scheduler.contention` | [rt-tests 2.10](https://git.kernel.org/pub/scm/utils/rt-tests/rt-tests.git/) hackbench 线程模式，1 组 16 个任务，100 次循环，每条消息 100 B | 完成规定通信量的总耗时，单位秒。 |
| `host.timer.latency` | 同一 rt-tests 的 [cyclictest](https://manpages.debian.org/unstable/rt-tests/cyclictest.8.en.html)，单线程、绝对定时、普通调度、1 ms 周期、10000 次 | 用微秒直方图计算最近秩 P50、P95、P99 和最大值。表示从定时目标到线程实际唤醒的延迟。 |

UnixBench 以 `copies=1` 或 `2` 启动独立进程，双进程各自保存输出并检查退出状态后再汇总速率。两个进程不提供硬件级同步，结果用于同条件的吞吐对照。lmbench 使用未修改的锁定源码，报告需附提交号和版本信息。lat_mem_rd 的 `size_kib` 取 64、256、1024、4096、16384、65536 或 131072，`stride_bytes` 取 64、4096、65536 或 2097152。测试参数可用 `instance_id` 分开扫描。

调度工具沿用 Starry Test Harness 的固定来源、独立程序交付和最终摘要解析方式。schbench 固定提交原生提供 P90，桶中心给出近似分位值。运行不足 30 秒时该版本会关闭预热，达到 30 秒时使用 1 秒预热。为避免混入中间输出，将输出间隔设为大于测试时长。任一延迟分布不足 1000 个样本时，该用例只保留原始记录。cyclictest 使用 `--laptop` 避免写入 CPU 电源延迟设置。上游程序即使选择普通线程策略也会先检查实时调度权限。权限不足、周期不匹配、超过直方图容量或循环不完整都不能产生正式成绩。调度结果仅描述该 Host 环境中的可见响应时间。

[解析回归测试](../../tests/workloads/test_tools.py)涵盖输出截断、重复、参数错配、统计单位、样本预算和工作量校验。
