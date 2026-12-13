# QEMU 工作机与 Primary 控制程序

工作机在一台已经确认的 Linux 机器上执行一次操作。每次创建新的 QEMU 和 Primary Linux。测量使用标准输入输出、Linux 公共进程接口以及用户态探针，正常构建可以关闭所有非必要的虚拟化层日志。计分主体是 Primary。

## 工作机

[工作机入口](../../xhyper_bench/qemu/worker.py) 接收适配器核实过的请求及本次操作的独占输出目录。请求中的命令由已登记的可信用例生成。工作机没有通用的网络命令入口。每份请求携带操作标识、载荷摘要、冻结计划格、工作机身份、实际产物身份、启动参数和工作量。辅助文件均只属于本次尝试。

| 记录 | 归属与含义 |
| --- | --- |
| `qemu-process/worker.json` | 放行前同步登记的 PID、进程组、工作机启动身份和进程启动刻度。 |
| `console.log` | QEMU 标准输出和标准错误的原始字节，含串口回显。 |
| `events.jsonl` | 工作机单调时钟、串口收发方向及接收偏移、进程位置、命令状态和停止结果。 |
| `stdout.txt` | 可交给用例分析器的已核对输出。只移除终端传输时每个 LF 前额外插入的一层 CR，保留工作量自身的 CRLF。 |
| `result.json` | 只有工作机已经完成处理时才发布。回显请求身份、测量事实及独立清理状态。 |

启动器在新的进程会话中先等待授权管道，设定父进程退出时由内核终止自身。工作机按可选 `cpus` 配置设置并回读子进程的 CPU 亲和性，持久化身份后才放行。收尾复用[本地进程监督](../../xhyper_bench/local/supervisor.py)的会话成员扫描和 pidfd 核验。若工作机在测量中消失，恢复按持久化身份重新确认停止，不重新启动负载。停止证明不足时为 `held_unknown`。模拟器被监督程序停止与 Guest 主动关机是两个独立事件。

工作机在正式窗口前后保存 /proc 中的进程所属 cgroup、可见的 cgroup v2 祖先限制和线程亲和性。要求绑核时，任一已观测线程的实际 CPU 掩码偏离指定集合即拒绝成绩。这些是边界快照，无法证明窗口内每一时刻的外部负载。

## Host 启动与命令

[串口协议](../../xhyper_bench/qemu/console.py) 面向 `-nographic` 标准输入输出和 BusyBox 的 `askfirst` 根 shell。等待控制台提示后发送换行，再发随机挑战。有效帧须完整包含本次随机标识、现场求得的运算结果、Boot ID、内核版本及在线 CPU 列表。提示符、旧日志、命令原文均不足以结束启动测量。运行时的 `uname -r` 必须匹配作业的 `kernel_release`。启动后在 `/proc/misc` 查询唯一的 xhyper 驱动注册号，成功才记录 `host.driver.xhyper=true`。文件节点本身不能证明驱动已注册。

`host.boot.exec_to_response_ns` 从首次核对实际 QEMU 的可执行文件身份和参数开始，至工作机读到完整响应结束。它包括控制台激活、挑战和串口传输。实际 exec 系统调用至工作机观察到进程之间存在采样延迟，不将此指标解释为精确的内核执行时刻。启动单独受 `boot_s` 控制，默认 240 秒，正式命令使用用例的 `timeout_s`。任一时限耗尽均保留原始文件并执行有界清理。

每条命令分片发送，Primary 按字节重组并核对工作机提供的命令 SHA-256。摘要不符时禁止启动。合并标准输出和标准错误后，Primary 在随机边界内返回文本和退出状态。工作机分别复核命令与输出的摘要。运行期间的其他串口消息留在原始日志中。若内核日志恰好插入结果传输的帧内，摘要不符时拒绝本次观测。工具须输出 UTF-8 文本，最长单行 8 MiB，总量不超过 16 MiB。原始串口会记录命令和输出，只允许公开的测试参数。

## Guest 生命周期与干扰

[Primary 和 Guest 共用的静态工具](../../probes/guest-control/main.c) 复用现有 Linux 生命周期验证路径中的 crosvm 参数、Guest 就绪协议及关机方式。使用下面的命令编译，将二进制安装到两个 initrd 的 `/sbin/bench-guest-control`。

```sh
aarch64-linux-gnu-gcc -std=c11 -O2 -Wall -Wextra -Werror -static -pthread \
    probes/guest-control/main.c -o bench-guest-control
```

Primary 和 Secondary 共用带内建 XHyper 驱动的 Klinux Image。crosvm 为 Guest 提供四个 8250 串口和 `console=ttyS0`。由于目标 Klinux 的 `CONFIG_SERIAL_8250_RUNTIME_UARTS=0`，控制程序在 Guest 命令行显式给出 `8250.nr_uarts=4`，保留 `quiet initcall_blacklist=arm_dmi_init`。Primary 仍使用 QEMU 的 `ttyAMA0`。普通运行不加入早期串口日志。

有 Guest 的用例要求 Primary 提供 `/sbin/crosvm`、`/guest/Image`、`/guest/initrd-shell.img` 和 `/dev/xhyper` 驱动。Guest 的 init 在挂载 proc、sysfs 并打开控制台后发出完整的 `XHYPER_D42_SHELL_READY` 行，随后进入 shell。Guest 只需原有 Linux 接口。工作机先核对 Primary 不存在其他 crosvm，并在用例结束后再次核实同一 Host Boot ID 和 VMM 已退出。

| 口径 | 计时端点 |
| --- | --- |
| 创建至就绪 | Primary 发起 fork 到收到新 Guest 控制程序返回本次令牌及 Boot ID。Guest 检查在线 CPU 数量，随后才触页。 |
| 关机至退出 | Primary 向 Guest 发送关机命令到回收该 crosvm 子进程并取得退出状态。Guest 执行 `poweroff -f`。 |
| 周转 | 第一次发出关机到下一台同配置 Guest 通过独立应答。要求新 Boot ID 和两次 VMM 正常退出。 |

三个时段均使用 Primary 的 `CLOCK_MONOTONIC`。程序按系统页大小写入和读回指定私有工作集，保持映射至关机。触页完成量不代表返还的物理页数，周转时间也不代表某条内部回收路径耗时。

### 生命周期事件

普通和调试版都通过文件描述符 9 独立上报 `XHB_STAGE` 帧。工作机只接受与本次命令随机标识匹配的完整行，按操作、Primary Boot ID、Guest 轮次、crosvm PID、Guest Boot ID 和单调时钟顺序核验后写入 `events.jsonl`。每行同时保留工作机接收时间 `when_ns` 和 Primary 端 `host_ns`。两类时间不能直接相减。发送少量进展帧也有开销，因此应使用完全相同的协议比较样本。

| 已观察到的最后事件 | 到达该事件的事实 |
| --- | --- |
| `CREATE` | 已建立本轮 VMM 子进程，保存 fork 前起点。 |
| `SHELL`、`REQUEST_SENT` | 分别收到 shell 标志、完成启动探针命令的管道写入。 |
| `READY` | 令牌和新的 Guest Boot ID 已核对，Guest 报告的 `uname -r` 必须等于 Primary 的内核版本。 |
| `LOADED` | 完成逐页写入与校验，记录实际触页字节。 |
| `POWER_REQUEST`、`POWER_SENT` | 保留发起关机及向控制管道写入完成的两个时刻。 |
| `POWER_ACK` | 该 Guest 探针已收到请求，即将调用 `poweroff -f`。 |
| `EXIT` | 已取得所属 crosvm 退出状态。成功轨迹要求其为零。 |
| `EARLY_EXIT` | 预期帧到达前 VMM 退出。保存等待目标和原始等待状态，零退出状态也不能证明主动关机。 |

超时时 `result.json` 的 `last_endpoint` 保留已核实的最后进展，若未收到相关帧则无此字段。每个既有里程碑仍可用于定位最后可证的步骤。只有两轮端点与最终回执相符，才产生三项完整生命周期成绩。整条命令的超时预算不代表任何单项耗时。

### 干扰与测量窗口

[干扰条件](../../xhyper_bench/qemu/lifecycle.py)包括无 Guest、空闲、单线程计算、64 MiB 内存遍历和持续启停。干扰计划中的每个变体都由相同的 Primary 控制程序运行，包括无 Guest 对照。单独运行的 Dhrystone 也使用相同的 `absent` 包装，其他普通 Host-only 用例直接调用原程序。

`workload.elapsed_ns` 从 Primary 发起工作量 fork 前开始，到主线程收到该子进程的 waitpid 返回结束，覆盖 exec 和命令内所有副本。创建和停止 Guest、等待观察线程完成以及输出上传均在该窗口之外。

- 观察线程在命令成功执行后，前两次握手返回各等 100 ms，此后每次等 500 ms，再次确认命令仍在运行后才采样。每条 `XHB_SAMPLE` 保存序号、Primary 请求与响应时刻以及 Guest 当前计数。无 Guest 对照执行相同的观察循环，省去 Guest 通信，计数固定为零。
- 空闲、计算和内存条件至少需要三个有效样本，窗口按实际时长三等分，每段都必须有完整握手。根据每次请求和响应外界计算相邻采样及两端的最大可能间隔，超过 2 秒则拒绝计分。报告记录有效采样数、进展批次、首尾样本之间最短可证跨度和最大间隔。观察通信本身会消耗资源。满足此规则只能支持给定采样精度下的进展，不能证明持续满负载。
- 计算和内存负载由 Guest 工作线程独立更新计数。4096 次整数递推或在 4096 字节范围内每隔 64 字节读写一次算一批。每对相邻样本至少增加两批，排除开头有进展但中途停止以及每次采样只增加一次的响应。空闲模式要求计数始终为零。
- 连续启停跳过预热实例，使用第二台 Guest 的 Boot ID 标识本次干扰。至少一次关闭与重建须完整地处于 Host 命令窗口内。末次重建可能在命令结束后才完成，保留所有 `XHB_VM` 证明行，但不计越界轮次。

[工作机协议测试](../../tests/qemu/test_worker.py)运行一个假的串口子进程。[控制程序测试](../../tests/qemu/test_worker_control.py)以本机编译器构建 Primary 端并注入脚本化 VMM，验证状态和计时协议。两者均不启动真实虚拟机。

## 制作可复验的测试 initrd

[打包工具](../../tools/benchmarks/prepare-initrd.sh) 使用 Python 3 标准库和 GNU `readelf`，不需要 root。输入为可信的、经 gzip 压缩的单个 `newc` 归档。它保留既有记录的元数据和内容，按固定顺序加入工具，重新生成时间戳为零的 gzip 流。原有设备节点和符号链接均不在工作机上展开。输出路径须尚不存在。

以下命令在项目根目录执行。提前设置 `BASE_INITRD`、`HOST_UAPI` 与 `OUT`，分别指向原始 Host initrd、对应内核导出的用户态头文件和独立输出目录。

```sh
mkdir -p "$OUT"
make -C probes/linux CC=aarch64-linux-gnu-gcc XHYPER_UAPI="$HOST_UAPI"
CC=aarch64-linux-gnu-gcc tools/benchmarks/build.sh "$OUT/tools"
aarch64-linux-gnu-gcc -std=c11 -O2 -Wall -Wextra -Werror -static -pthread \
    probes/guest-control/main.c -o "$OUT/bench-guest-control"
tools/benchmarks/prepare-initrd.sh --base "$BASE_INITRD" --kernel "$BUNDLE/Image" \
    --probe probes/linux/xhb-probe --tools "$OUT/tools" \
    --guest-control "$OUT/bench-guest-control" --out "$OUT/host-initrd.img"
```

- `--kernel` 必填，指向打入 Primary 的 Klinux Image。若原始归档有 `guest/Image`，打包器用这份内核替换该记录，禁止链接或重复成员。只有纯 Host 归档可以省略 Guest 文件。
- `--probe` 安装为 `/usr/bin/xhb-probe`，详见[微基准说明](linux-probes.md)。
- `--tools` 可省略。传入[构建脚本](../../tools/benchmarks/build.sh)的输出根目录时，工具核验并安装 `opt/xhyper-bench/SHA256SUMS` 列出的程序。保存构建脚本的源文件锁和编译器记录以供复验。
- `--guest-control` 可省略。提供时，原始归档须自带静态 crosvm、`guest/Image` 和 `guest/initrd-shell.img`。打包工具同时更新两层 initrd，检查新增程序和 crosvm 均为静态 AArch64 小端 ELF 可执行文件。只运行普通 Host-only 用例且不使用 Dhrystone 时可以省略。Dhrystone 的统一计时窗口也需要控制程序。

同一组有无 Guest 对照应使用同一份完整的测试 initrd，只有启动条件变化。将输出及其 SHA-256 纳入对应构建清单。更新任意工具后重新生成清单并展开计划。


## 控制通道调试

排查缺失的应答时可用 `-DXHB_GUEST_DEBUG` 重新编译控制程序，并重新打包测试 initrd。双向 VMM 控制台诊断字节通过文件描述符 9 单独写入串口。标准输出和标准错误仍交给工作量摘要校验。此构建会增加控制台流量，须单独生成清单并使用 `analysis_set=diagnostic`。不得把调试轮次替换进正常构建的成绩。
