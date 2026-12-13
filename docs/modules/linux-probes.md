# Primary Linux 用户态微基准

[探针源码](../../probes/linux/) 在被测的 Linux 用户态执行。工作机发送一次命令，收到执行状态和一行 JSON 后，才交由[用例定义与解析器](../../xhyper_bench/workloads/probes.py)核对。操作时长使用被测 Linux 的 `CLOCK_MONOTONIC`，子进程 CPU 时间由 `wait4` 独立取得。串口传输时间单独留在工作机记录中。

## 构建与交付

在仓库根目录交叉编译，并将静态程序放入测试用的 Host initrd。部署端事先准备 `HOST_UAPI` 和 `HOST_ROOT`，分别指向此次 Host Linux 导出的用户态头文件目录和 initrd 的暂存根目录。

```sh
make -C probes/linux CC=aarch64-linux-gnu-gcc XHYPER_UAPI="$HOST_UAPI"
install -Dm755 probes/linux/xhb-probe "$HOST_ROOT/usr/bin/xhb-probe"
sha256sum "$HOST_UAPI/linux/xhyper.h" "$HOST_ROOT/usr/bin/xhb-probe"
```

构建记录还需保存编译器版本、选项、探针源码版本、BusyBox 和最终 initrd 摘要。使用相同产物做配对。只做 CPU、内存和线程类实验时，可省略 `XHYPER_UAPI`，此时虚拟化设备用例会明确报错。正式镜像需提供 `/bin/busybox` 的 `sha256sum` 小程序。使用 `XHB_NATIVE_SHA256` 的测试构建改用 `/usr/bin/sha256sum`，仅供本机回归。

## 共同约定

脚本调用 `invocation(case_id, parameters)` 生成参数数组。通用参数为 `cpu`、`warmup`、`repetitions`，默认分别为 0、1、5。IPC 和定时器默认预热 10 次并记录 1000 次，最少记录 100 次。CPU 编号属于 Primary Linux，线程绑定后重新读取掩码。预热不参与汇总。下例测量 16 MiB 匿名内存的首次逐页写入。

```sh
/usr/bin/xhb-probe host.memory.first-touch 0 1 5 16384
```

格式版本 1 的回执记录 `case`、有序数字参数 `args`、系统页大小、时钟分辨率、1000 对读时钟的平均耗时、1000 次空循环总耗时、完成次数和逐轮原始样本。探针在测量结束后统一输出结果。校准开销保留原值，分析时不直接扣减。操作时长小于时钟分辨率的样本不计分。定时器迟到量允许为零。原始文件保存为 `stdout.txt`。必须同时满足命令成功和解析校验通过，才能生成指标。

## 工作负载和端点

| 用例 | 计时范围与校验 |
| --- | --- |
| `host.cpu.fixed` | 在测量前准备 1 MiB 全零内存文件。计时覆盖从创建子进程前到父进程取得退出状态，包含工具启动和读取输入。用 `wait4` 记录子进程用户与内核时间之和，检查完整读取、退出码和 SHA-256。完成字节数为每轮输入量。 |
| `host.memory.first-touch` | 每轮创建新的匿名私有映射，逐个基础页写入一个字节，计时后逐页读回。输出首次写入总耗时和每个基础页的平均耗时。 |
| `host.memory.mapping` | 使用相同负载，将 `mmap`、逐页写入和 `munmap` 分成三个观察窗口。中间的读回校验在窗口外。 |
| `host.memory.page-stride` | 在指定步长的位置构建有序索引环，预先走完一圈校验闭合。默认步长 4096 B，另支持 64 B、64 KiB、2 MiB。 |
| `host.memory.random` | 使用固定种子将 64 B 节点依次插入随机位置形成单环，默认种子 42。两种索引环都串行依赖前一次读出的索引，每个样本测量至少 65536 次访问并取整圈。输出每次访问耗时。 |
| `host.ipc.pipe`、`host.ipc.futex` | 固定两个线程的 CPU，默认对端 `peer_cpu=1`。两条管道或一枚原子序号传递带顺序校验的令牌。从请求方发送前到同一请求方确认回复计算一次往返。允许对端与请求方同核。 |
| `host.timer.event` | 定时器按绝对单调时刻启动，默认周期 `interval_us=1000`。每次阻塞读取后记录相对最早未处理截止点的迟到量，按实际过期次数推进下一截止点。额外过期数计入 `missed_periods`。 |
| `host.vm.open`、`host.vm.create`、`host.vm.close` | 分别计时打开 `/dev/xhyper`、以 `XHYPER_CREATE_VM` 创建 VM 文件描述符、关闭未启动的 VM 文件描述符。每轮均检查返回值和清理结果。 |
| `host.vm.memory-register` | 预先写入对齐的用户态内存，在新 VM 文件描述符上计时 `XHYPER_VM_SET_USER_MEM_REGION`，使用可读写区域，随后关闭描述符并在最后释放映射。只评价注册请求返回的成本。 |

内存类参数 `size_kib` 采用 64 至 131072 之间的 2 的幂。默认值 16384。步长测试至少需要 16 个节点。页大小取自实际 Linux 配置，页描述符粒度未知时不作推断。匿名映射首次写入可能触发透明大页，应在计划中冻结并核对相关环境设置。

## 统计分母与时钟

SHA-256 的 `host.cpu.sha256_elapsed_ns` 统计一次完整的 fork、exec、读取、计算和 wait4 的墙钟时长，时钟类型为 `host.monotonic`，分辨率记录在 `resolution_ns`。`host.cpu.sha256_process_cpu_ns` 取子进程 `ru_utime + ru_stime`，标为 `host.wait4`，每轮的微秒字段换算为纳秒后必须是 1000 的倍数。父进程的 CPU 开销不计入该值。两列分别求格内中位数。完成字节数与计数使用 `host.count`。

定时器每次读取生成一条原始样本，首列为迟到纳秒数，次列为合并过期数。去除预热后，`host.timer.event.reads` 等于实际读取次数，`missed_periods` 为合并过期数之和。`expirations = reads + missed_periods`，`missed_ratio = missed_periods / expirations`。例如 1000 次读取覆盖 1014 次到期时，漏期率为 14 / 1014，分位数总体仍为 1000 次读取。合并的到期没有独立时间戳，不插值生成额外时延。

常规时延取各轮中位数。IPC 和定时器还保留最近秩法的 P95、P99 及最大值，样本都是同一次启动内的观测，不能用于增加独立重复数。定时器分位数统计实际读取，合并过期的遗漏情况另列。唤醒延迟包含定时器和调度路径，通知往返也包含用户态协议处理。VM 文件描述符的创建或关闭均不能单独证明 Guest 已经可用或内存已经归还。

## 参考与回归

- [lmbench lat_mem_rd](https://lmbench.sourceforge.net/man/lat_mem_rd.8.html) 提供依赖式访问和工作集扫描思路。此处的随机单环和固定步长版本使用自己的指标名称和参数。
- [Linux perf sched pipe](https://github.com/torvalds/linux/blob/master/tools/perf/bench/sched-pipe.c) 提供双向管道的往返设计。另一个用例依照 [Linux futex 接口](https://man7.org/linux/man-pages/man2/futex.2.html) 使用进程内等待和唤醒。
- [Linux timerfd 接口](https://man7.org/linux/man-pages/man2/timerfd_create.2.html) 定义绝对起点及每次读取的过期次数。
- [测试](../../tests/workloads/test_probes.py) 覆盖参数错配、错误摘要、未完成的样本、无效计数、分位数、同核及跨核往返和无设备接口时的拒绝路径。
