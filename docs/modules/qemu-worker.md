# QEMU 工作机与 Primary 控制程序

工作机在一台已经确认的 Linux 机器上执行一次操作。每次创建新的 QEMU 和 Primary Linux。测量使用标准输入输出、Linux 公共进程接口以及用户态探针，正常构建可以关闭所有非必要的虚拟化层日志。计分主体是 Primary。

## 工作机

[工作机入口](../../xhyper_bench/qemu/worker.py) 接收适配器核实过的请求及本次操作的独占输出目录。请求中的命令由已登记的可信用例生成。工作机没有通用的网络命令入口。每份请求携带操作标识、载荷摘要、冻结计划格、工作机身份、实际产物身份、启动参数和工作量。辅助文件均只属于本次尝试。

| 记录 | 归属与含义 |
| --- | --- |
| `qemu-process/worker.json` | 放行前同步登记的 PID、进程组、工作机启动身份和进程启动刻度。 |
| `console.log` | QEMU 标准输出和标准错误的原始字节，含串口回显。 |
| `events.jsonl` | 工作机单调时钟、串口收发方向及接收偏移、进程位置、命令状态和停止结果。 |
| `stdout.txt` | 可交给用例分析器的已核对输出。文本换行转换为 LF。 |
| `result.json` | 只有工作机已经完成处理时才发布。回显请求身份、测量事实及独立清理状态。 |

启动器在新的进程会话中先等待授权管道，设定父进程退出时由内核终止自身。工作机按可选 `cpus` 配置设置并回读子进程的 CPU 亲和性，持久化身份后才放行。收尾复用[本地进程监督](../../xhyper_bench/local/supervisor.py)的会话成员扫描和 pidfd 核验。若工作机在测量中消失，恢复按持久化身份重新确认停止，不重新启动负载。停止证明不足时为 `held_unknown`。模拟器被监督程序停止与 Guest 主动关机是两个独立事件。

工作机在正式窗口前后保存 /proc 中的进程所属 cgroup、可见的 cgroup v2 祖先限制和线程亲和性。要求绑核时，任一已观测线程的实际 CPU 掩码偏离指定集合即拒绝成绩。这些是边界快照，无法证明窗口内每一时刻的外部负载。

## Host 启动与命令

[串口协议](../../xhyper_bench/qemu/console.py) 面向 `-nographic` 标准输入输出和 BusyBox 的 `askfirst` 根 shell。等待控制台提示后发送换行，再发随机挑战。有效帧须完整包含本次随机标识、现场求得的运算结果、Boot ID、内核版本及在线 CPU 列表。提示符、旧日志、命令原文均不足以结束启动测量。

`host.boot.exec_to_response_ns` 从首次核对实际 QEMU 的可执行文件身份和参数开始，至工作机读到完整响应结束。它包括控制台激活、挑战和串口传输。实际 exec 系统调用至工作机观察到进程之间存在采样延迟，不将此指标解释为精确的内核执行时刻。启动单独受 `boot_s` 控制，默认 240 秒，正式命令使用用例的 `timeout_s`。任一时限耗尽均保留原始文件并执行有界清理。

每条命令分片发送，Primary 按字节重组并核对工作机提供的命令 SHA-256。摘要不符时禁止启动。合并标准输出和标准错误后，Primary 在随机边界内返回文本和退出状态。工作机分别复核命令与输出的摘要。运行期间的其他串口消息留在原始日志中。若内核日志恰好插入结果传输的帧内，摘要不符时拒绝本次观测。工具须输出 UTF-8 文本和 LF 换行，最长单行 8 MiB，总量不超过 16 MiB。原始串口会记录命令和输出，只允许公开的测试参数。

## Guest 生命周期与干扰

[Primary 和 Guest 共用的静态工具](../../probes/guest-control/main.c) 复用现有 Linux 生命周期验证路径中的 crosvm 参数、Guest 就绪协议及关机方式。使用下面的命令编译，将二进制安装到两个 initrd 的 `/sbin/bench-guest-control`。

```sh
aarch64-linux-gnu-gcc -std=c11 -O2 -Wall -Wextra -Werror -static -pthread \
    probes/guest-control/main.c -o bench-guest-control
```

Primary 需提供 `/sbin/crosvm`、`/guest/Image`、`/guest/initrd-shell.img` 和 `/dev/xhyper` 驱动。Guest 的 init 在挂载 proc、sysfs 并打开控制台后发出完整的 `XHYPER_D42_SHELL_READY` 行，随后进入 shell。Guest 只需原有 Linux 接口。工作机先核对 Primary 不存在其他 crosvm，并在用例结束后再次核实同一 Host Boot ID 和 VMM 已退出。

| 口径 | 计时端点 |
| --- | --- |
| 创建至就绪 | Primary 发起 fork 到收到新 Guest 控制程序返回本次令牌及 Boot ID。Guest 检查在线 CPU 数量，随后才触页。 |
| 关机至退出 | Primary 向 Guest 发送关机命令到回收该 crosvm 子进程并取得退出状态。Guest 执行 `poweroff -f`。 |
| 周转 | 第一次发出关机到下一台同配置 Guest 通过独立应答。要求新 Boot ID 和两次 VMM 正常退出。 |

三个时段均使用 Primary 的 `CLOCK_MONOTONIC`。程序按系统页大小写入和读回指定私有工作集，保持映射至关机。触页完成量不代表返还的物理页数，周转时间也不代表某条内部回收路径耗时。

[干扰条件](../../xhyper_bench/qemu/lifecycle.py)包括无 Guest、空闲、单线程计算、64 MiB 内存遍历和持续启停。Primary 主线程等待 Host 命令退出，独立的观察线程在命令执行期间采样。以成功 exec 的管道确认作为起点，以主线程收到子进程退出状态作为终点。计时与核验都使用 Primary 的单调时钟，Guest 活性计数没有跨域时间戳。

- 空闲、计算、内存三种条件在命令运行时固定进行两次 Guest 控制台握手。第一次返回后等待 100 ms 才发第二次，第二次返回后须确认 Host 子进程仍然存活。握手会消耗少量执行时间，选择同样协议和足够长的工作量做比较。过短用例不能证明干扰进展，本格按未完成处理。
- 计算和内存负载由 Guest 工作线程独立更新计数，控制命令只读取。4096 次整数递推或在 4096 字节范围内每隔 64 字节读写一次算一批。两次握手之间至少增加两批，排除只随采样命令递增一次的响应。两次观测只能证明期间有进展，不能排除短时停顿。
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
tools/benchmarks/prepare-initrd.sh --base "$BASE_INITRD" \
    --probe probes/linux/xhb-probe --tools "$OUT/tools" \
    --guest-control "$OUT/bench-guest-control" --out "$OUT/host-initrd.img"
```

- `--probe` 安装为 `/usr/bin/xhb-probe`，详见[微基准说明](linux-probes.md)。
- `--tools` 可省略。传入[构建脚本](../../tools/benchmarks/build.sh)的输出根目录时，工具核验并安装 `opt/xhyper-bench/SHA256SUMS` 列出的程序。保存构建脚本的源文件锁和编译器记录以供复验。
- `--guest-control` 可省略。提供时，原始归档须自带静态 crosvm、`guest/Image` 和 `guest/initrd-shell.img`。打包工具同时更新两层 initrd，检查新增程序和 crosvm 均为静态 AArch64 小端 ELF 可执行文件。仅做 Host 测试可省略此选项，原有 Guest 内容保持不变。

同一组有无 Guest 对照应使用同一份完整的测试 initrd，只有启动条件变化。将输出及其 SHA-256 纳入对应构建清单。更新任意工具后重新生成清单并展开计划。


## 控制通道调试

排查缺失的应答时可用 `-DXHB_GUEST_DEBUG` 重新编译控制程序，并重新打包测试 initrd。双向 VMM 控制台诊断字节通过文件描述符 9 单独写入串口。标准输出和标准错误仍交给工作量摘要校验。此构建会增加控制台流量，须单独生成清单并使用 `analysis_set=diagnostic`。不得把调试轮次替换进正常构建的成绩。
