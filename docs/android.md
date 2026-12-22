# Android 双端基线实验

[N80 已驻留实验](profiles/n80.md)和 [V10 接入](profiles/v10.md)说明非生命周期控制场景的实际身份核对、双向计量与离线复算。

[公共内存负载与证据复算](memory-baseline.md)说明复制带宽、依赖访问延迟、页行为、冷启动排程和外部导入。

按机型选择用例、判断已有实测覆盖和查看待接入设计，请从[海信 D52 测试手册](profiles/d52.md)进入。[OpenHarmony Guest 测试手册](profiles/openharmony.md)说明完整系统的测试目标。本文描述 Android 通用执行接口。

D52 已完成 ADB 身份读回、同版重复和最小 Linux Guest 双向测量。板测使用独立的第二串口适配脚本。下述内建串口配置由该接入方式整理，已离线测试，仍需在新窗口复验。完整 OpenHarmony 启动失败的实例不计入性能比较。它只测已准备好的运行状态，不刷机、不启动或停止虚拟机、不改变全局设置。准备不同版本或状态时，由设备维护者负责切换并提供独立的启动记录。D52 是首个机型配置，OpenHarmony 是一种 Guest 选择。

## 先在无设备环境规划

以下命令仅使用示例身份。样例没有连接配置，不能用于正式测量。

```sh
python -m xhyper_bench --plugin builtin:android plan examples/android/kernel-matrix.json \
  --inventory examples/android/inventory.example.json --out frozen.json
python -m xhyper_bench.android.experiment examples/android/inventory.example.json phone \
  android.kernel-matrix base previous next --seed 41 --blocks 2 \
  --parameters '{"size_kib":32768,"repetitions":100}' > author.json
python -B -W error -m unittest discover -s tests -p test_android.py
```

[实验生成器](../xhyper_bench/android/experiment.py)根据成品名和场景选择变量。完整顺序写入作者计划，首轮按种子洗牌，相邻两轮逆序，之后循环移位。每个区组包含全部变体。示例中的提交、摘要、平台别名均为占位值。完整区组也可能只有一个独立样本。

| 场景 | 前台测量 | 比较因素 |
|---|---|---|
| [android.host-only](../examples/android/host-only.json) | android.host.* | 无 Guest，允许单版或多版内核，不要求 Guest 文件和能力 |
| [android.coexistence](../examples/android/coexistence.json) | android.primary.* | 固定成品，Guest 缺席、驻留空闲或持续复制 |
| [android.secondary](../examples/android/secondary.json) | android.guest.* | Guest 前台，Host 探针空闲或持续复制，按 Guest 启动身份汇总 |
| [android.kernel-matrix](../examples/android/kernel-matrix.json) | android.primary.* | 三版不同内核各自覆盖全部三种 Guest 状态，按 Host 启动身份汇总 |

[注册层](../xhyper_bench/android/design.py)从公共 probes 复制首次触页、映射、随机访问、跨步访问及固定哈希计算的定义。用例前缀区分执行环境，指标名按 host 和 guest 分开。参数和解析器与 Linux 路径共用。套件 android.host.memory、android.primary.memory、android.guest.memory 各自包含四种内存负载。peer_cpu 指定对端逻辑核，peer_mib 指定每个缓冲区的 MiB 数。空闲和复制都分配两个等长缓冲区。空闲指探针阻塞等待，不保证整台系统空闲。

公共 Android Profile 按角色和操作系统选择。android.d52 额外要求清单为 ums9632、d52，运行时核对 ro.product.device 为 ums9632_d52、页长 4096、在线核 0 至 7 和容量档。其他设备用私有配置指定 product，仍需满足同一软件接口。能力按角色声明，执行还要核验实际二进制、身份、绑核和回执。共存套件整体要求两侧能力。宿主独立实验请用 host-only。

## 原生节点

节点握手使用 HELLO2，必须成对更新两端节点，并重新绑定成品摘要。旧版 HELLO 无法提供实际落核证据，控制端会在 GO 前拒绝。普通 xhb-probe 及 QEMU 的回执格式保持不变。可选目标 [xhb-node](../probes/linux/node.c) 在同一套源文件中打开计时窗导出和一次性控制通道。下列命令在仓库根目录执行。选择与实际系统匹配的工具链和 API 级别。两次构建后分别保存文件，禁止用本机探针代替目标探针。

```sh
make -C probes/linux xhb-node CC="$ANDROID_NDK_HOME/toolchains/llvm/prebuilt/linux-x86_64/bin/aarch64-linux-android31-clang"
cp probes/linux/xhb-node node-android
make -C probes/linux xhb-node CC=aarch64-linux-gnu-gcc
cp probes/linux/xhb-node node-guest
sha256sum node-android node-guest
```

Guest 示例是静态 ARM64 Linux 用户态程序，要求 Guest 内核、文件系统、执行权限和系统调用兼容。Host 计算用例调用 /system/bin/sha256sum，Guest 计算用例调用 /bin/busybox。分别在成品清单提供 host_hash_tool 或 guest_hash_tool，并核对执行退出和固定输入的结果。内存用例不依赖上述计算路径。

## 身份与运行前提

[设备接口](../xhyper_bench/android/device.py)只在 inspect、run、resume 访问实机。私有 inventory 在示例基础上增加以下顶层字段，键使用目标 stable_id。示例仅描述接口，路径和参数由部署方填写。连接参数不进入冻结计划和公开回执。

```json
{
  "android": {
    "illustration-only": {
      "adb": "/path/to/adb",
      "serial": "LOCAL_DEVICE_SELECTOR",
      "serial_sha256": "SHA256_OF_RO_SERIALNO",
      "host_probe": "/data/local/tmp/xhb-node",
      "guest_shell": ["/path/to/guest-channel"],
      "guest_probe": "/sys_prod/xhb-node",
      "launch_record": "/private/current.json",
      "launch_evidence": "/private/current.raw"
    }
  }
}
```

Host 通道为定向 adb shell -T 加 su 0。Guest 通道是已授权的独立命令前缀，接收最后一个参数作为远端 shell 命令，要求无终端、无回显、双向透明标准流、保留退出码。例如已配置好的非交互 SSH 通道可用数组 ["ssh","-T","guest-alias"]。也可以使用下述专用第二串口。缺少已核验的双向通道时不能执行共存负载。现有 Viewer 的串口日志和输入管道不能直接代替它。两端需要 sha256sum、awk、可读的内核 notes、启动身份及进程状态。Host 还需读取活动 boot 分区和 crosvm 文件描述符。只检查软件状态，设备须处于独占使用窗口。

启动记录由可信部署方从本轮加载证据生成，按下表组织。每次换版或重启后都要更新，缺证不执行。

| 字段 | 产生和核实方法 |
|---|---|
| target_id、host_boot_id、ram_gib | 物理设备别名、本次启动 UUID 与容量档。独立比对私有序列号摘要和实际可见内存。 |
| kernel_commit、components | 完整内核提交和本次部署的组件摘要表。清单中的提交键为 commits.kernel。总摘要是 xhyper_bench.files.digest(encoded(components))，编码包含末尾换行。 |
| evidence_sha256 | 对 launch_evidence 原始字节取摘要。核对文件完整性，部署者负责验证加载链、配置、工具链和镜像提取关系。该接口不提供远程证明。 |
| guest | 明确缺席时为 null。在场时包含 boot_id、pid、start_ticks、vcpus、configuration。后者至少含 vcpus、ram_mib、page_policy，应包括实际镜像、绑核和启动选项。 |

换版时只允许 kernel、boot、kernel_notes 变化，分别标识内核成品、活动分区全量字节和 /sys/kernel/notes。运行时同时读回后两者。固定 xhyper、manager、config、toolchain、system、host_probe。system 为 ro.build.fingerprint 文本去掉行尾换行后的摘要，属于系统构建标识，不能独立证明整个系统分区。共存实验还固定 guest、guest_probe、guest_notes、crosvm、vm_config，其中 vm_config 是对 encoded(configuration) 的摘要。清单给出整套已部署成品，缺席格不会把 Guest 当作正在运行的组件。组件测量与部署证据各有范围，不能仅用计划中预填的摘要生成启动记录。

在场时核对唯一持有 xhyper-vm 描述符的 crosvm 进程、启动时刻、可执行文件摘要、vCPU 线程数以及 Guest 自身启动标识。缺席时要求部署者确认无 Guest，且可见进程中没有该持有者。当前识别器假设进程名以 crosvm 开头、线程名含 vcpu 和编号。其他管理器需要额外的识别器。记录首尾内存和迁移计数用于解释，不能据全局计数断言具体请求触发了迁移。

## 调度和故障

在授权设备窗口共享同一 state-root。该目录的占用不能阻止外部脚本操作同一手机。先根据私有清单重新生成作者计划并冻结。以下是执行命令形式，参数对应本轮私有文件。

```sh
bench() {
  python -m xhyper_bench --plugin builtin:android --strict-plugins --state-root "$STATE" "$@"
}
bench plan author.json --inventory "$INVENTORY" --out frozen.json
bench inspect frozen.json --inventory "$INVENTORY"
bench run frozen.json --inventory "$INVENTORY"
bench resume "$PLAN_ID" --inventory "$INVENTORY"
bench export "$PLAN_ID" --out snapshot
python -m xhyper_bench report snapshot --reference base-absent
python -m xhyper_bench.android.contrasts snapshot --reference base
```

[适配器](../xhyper_bench/android/adapter.py)不复用跨格会话。容量检查不符时等待维护者切换，确认目标后通过 resume 继续。领取资源后再次核实。切换竞态仍可能产生前置条件失败。只要状态满足，调度器可在一次调用内连续执行多个格。独立重复需实际新开机或新实例。

[双端协议](../xhyper_bench/android/stream.py)将操作标识、请求摘要、角色和命令绑定到同一令牌。双方返回启动标识和进程号，在检查点持久化后才放行。每个节点使用一次，传输断开时通过输入结束或原生超时退出。清理只查询原启动上相应进程是否消失，不向远端 PID 发信号。断连、PID 重用或换机无法确认时保持 held_unknown。恢复不重放已发操作，也不接管外部维护的 Guest。

## 计分与限制

[窗口核验器](../xhyper_bench/workloads/coexistence.py)在工作前后各取五组控制端往返和远端时间，假设相对单调时钟漂移不超过 500 ppm，向外扩展偏移区间。两个时钟不直接相减。时钟跳变或无法约束的漂移会使测量失去资格。每个计时窗至少要有两次确定在窗内的对端进度，含两端边界的最大允许空档为 20 毫秒。复制进度每隔至少 100 微秒在完成一个 64 KiB 分块后记录，收尾后统一传回。该判据证明窗内有进展，不代表每个周期都在执行。上限 300000 条，超过容量时拒绝测量。

不把启动和预热算进计时窗。映射用例分别核验映射、触页和解除映射。很短的映射、跨步或计算样本可能小于通道误差。协议、身份或时钟无法核实时整次不计分，只有某个子窗口缺少重叠证据时按指标处理。需要先校准实际链路并调整工作量，不能放宽为整段进程存活。时钟漂移假设、温控和外部施压条件还需在目标设备上校准。

通用 report 负责资格、覆盖和组间估计。仅 kernel-matrix 可另用 [contrasts](../xhyper_bench/android/contrasts.py) 复算完整九格。其参考参数是成品集名。对同一签名、同一区组和同一指标，分别给出空闲减缺席、施压减空闲和施压减缺席，再计算各版总差相对参考版的变化。首次触页至少 100 次时额外给出单次运行内部的第 95 和第 99 百分位数。只输出完整区组的描述量，不把区组数直接当作独立启动数。缺少有效对照时仍应报告首试失败、重试、未知和清理状态。正式性能判据须另经同成品校准。

## 时间尺度和测量资格

单次 memory.mapping 保留原指标版本。映射、触页与解除映射是三个独立的计时窗。检验器先验证全部原生样本、顺序、回读状态、时钟和对端身份，再对每个指标检查其所有迭代。若一次映射没有合格进度，整个 mmap_ns 聚合记作 unknown，保留其原始分布。不会从剩余样本中挑选较慢的重算。合格的触页和解除映射仍可比较。partial_measurement 表示工作量完成但仅部分指标合格，应检查 report 中 expected_metrics 和 exclusions。没有任何合格指标时仍按未验证处理。

[批量映射样例](../examples/android/mmap-batch.json)独立测量连续同类短操作。在同一个批次内只创建可读写的私有匿名映射，不主动触页。使用 MAP_NORESERVE，保留到批次结束后统一解除。时间戳从首个操作前到最后一个操作后连续采样，每段包含循环、存储和读钟开销，不扣除估计开销。每批需满足原有的两个进度点、最大空档和驻留条件。每次调用不单独声明重叠成立。

- 每批默认 2048 次。size_kib 是每次映射的虚拟地址长度。单批最多占用 64 GiB 虚拟地址空间，要求 64 位进程，不保证严格提交限制下能成功。2048 次 32 MiB 映射没有产生 64 GiB 驻留负载。
- 保存完整 durations_ns，每批验证长度、计时分辨率和逐次时长之和。用每批总时间除以操作数后取各批中位数。mmap_batch_ns_per_op 的版本为 2，evidence_scope 为 batch，不能拼接到原 mmap_ns 的趋势里。新的测量不进入既有套件，须显式选择。
- 首先在相同设备上以相同产物交替测量并冻结批量大小。对未来其他短操作，先检查状态依赖、资源上限、批次内是否引入无关工作以及分布是否受缓存影响。每个操作族都需独立的完成量验证。禁止用 sleep、预热、清理或其他长操作凑足进度。

## 普通迁移和长期锁页诊断

以下负载只允许在 android.host-only 和 diagnostic 下运行。[生成器](../xhyper_bench/android/experiment.py)自动选择分析集。每次操作只发出一轮请求，默认 64 页，保留原始阶段返回值和单调时钟。示例清单不预设诊断能力，授权后由设备维护者在私有清单声明。缺少能力时停在容量检查。禁止为跑通测试修改安全策略或启用设备调试接口。

| workload | 接口和能力 | 通过依据 |
|---|---|---|
| memory.move-pages | move-pages，须指定不同的可用 target_node | 核对非空目标、逐页源和目标、正式迁移返回和内容，单节点或不支持时不计分 |
| memory.pin-longterm | gup-test-exclusive。只在独占且具备相应内核自测接口的测试环境使用 | 通过 gup_test 的 PIN_LONGTERM_TEST_START 发出写锁页请求，READ 从锁定页取回数据，STOP 后逐字节核验。该内核接口使用全局状态，必须与所有其他 gup_test 使用者互斥 |
| [memory.uring-fixed](../examples/android/uring-fixed.json) | io-uring-fixed | 注册固定缓冲区，用 WRITE_FIXED 写入另一份临时内存文件，核对完成队列、字节数及独立读回，显式注销 |
| memory.memfd-concurrent | io-uring-fixed，另设置 second_cpu | 两个不同核心的线程使用各自的 ring，映射同一 memfd。屏障确保两个注册均返回后才允许注销。分别验证完整读回和释放。单列两次调用是否在时间上重叠，不推断内核内部的执行顺序 |

[节点实现](../probes/linux/pin.c)中锁页请求的 setup、pin、read、release 逐项记录，未执行的后续阶段可为 -ECANCELED。setup_unavailable 代表接口或权限条件不足，无性能分数。返回错误、内容不符、释放失败和未触发目标条件分别处理。roundtrip_ns 是整个诊断序列的时间，含读回和释放等步骤，不是单次内核锁页耗时。内存文件并发注册也不等于调用内核的 memfd_pin_folios 接口。公开快照不含追踪原文。

### 怎样证明发生了迁移

接口核验成功时只报告 api_verified。migration_triggered 默认为 null。若测试方在同一启动上独立采集了内核迁移追踪，可用下列只读命令交叉复核。

```sh
python -m xhyper_bench.android.pin_trace snapshot binding.json trace.txt
```

binding.json 由采集者提供，含 operation_id、host_boot_id、kernel_notes、sha256、trace_clock 和 lost_events。sha256 对应完整 trace.txt，trace_clock 必须为 mono，lost_events 必须为 0。使用与探针相同的进程号命名空间。核验器检查快照、操作、启动身份和摘要，只关联落在同一线程锁页调用内部的 mm_migrate_pages_start 和 mm_migrate_pages 事件对。事件必须声明 MIGRATE_SYNC 与 longterm_pin。按显示精度向外扩展时间边界，拒绝不完整配对。诊断方负责采集来源可信、时钟一致和事件覆盖完整。

迁移事件可以表明进入了相应路径，成功页、失败页和大页拆分数另列。没有证据时仍为未知。迁移事件不能证明源页来自连续内存分配器，也不能证明发生了某一轮远端归还、清理或重试。后者需要内核自测的页级证据。普通迁移对照应核实独立的非 longterm_pin 原因，不能由同一模块的普通页测试名称推断。

## 异构核心和 vCPU 归属

[拓扑读取器](../xhyper_bench/android/topology.py)从 /proc/cpuinfo 校验 D52 的处理器实现者和部件号，要求 0–5 为 Cortex-A55、6–7 为 Cortex-A78，记录系统暴露的数据和统一缓存共享集合。缺少缓存描述时不能声称不存在共享。硬件布局摘要进入比较条件。两侧节点记录实际起止逻辑核和可读的迁核计数，变化时拒绝计分。计数不可读时以 -1 表示。

对端 vCPU 与宿主逻辑核的关联还要求 crosvm_vcpuN 的线程号、启动时刻、单核亲和性和最近运行核一致，运行时间增加且迁核计数未变。控制端两次采样包围负载，无法精确定位中间迁移的时刻。静止线程、计数不可见、线程替换或多核亲和性均保留未知。该信息用来解释结果，不筛掉真实发生迁移的慢样本。要确认宿主逻辑核实际对应的物理核及缓存竞争，还需同一时间段的 XHyper 调度或固定映射证据。

## 专用第二串口

首个实机样本使用 2 个 vCPU、512 MiB 内存和最小 Linux 用户态，沿用目标 Guest 内核。系统服务和图形负载应在各自的场景下独立验证。串口探针只测当前 Guest 负载，不能代表完整操作系统的服务质量。

部署方可将[最小 Guest 入口](../probes/serial-guest/init)、目标 ARM64 静态 BusyBox 和 Guest 节点分别放到独立 initramfs 的 /init、/bin/busybox、/node，标记可执行，/bin/sh 链接到 busybox。准备 dev、proc、sys 目录，确认 Guest 支持 ttyS1。仅在本轮独立实例中使用该入口。第一串口留给启动日志，第二串口使用 crosvm 的 serial 硬件、num=2、type=file，输入为专属 FIFO，输出追加到独立文件，避免系统日志混入计时帧。

将[转发程序](../probes/serial-guest/relay.c)编译为 Android ARM64 可执行文件。使用本轮新建的私有目录，不复用其他实例的管道或工作盘。该目录下约定 relay、input、console 和控制套接字 socket，退出后由维护程序留下 exit。目录内不能轮转日志。每条请求取独占锁，从日志末尾按随机帧标识读取响应。节点回执仍须满足操作令牌、启动代次、退出及清理检查。

在私有 Android 配置中用下列字段代替 guest_shell。launcher_pid 和 launcher_start 是创建该实例的 crosvm 监督进程号和 /proc/PID/stat 第 22 字段。示例均为占位值。启动记录的 guest.pid 和 start_ticks 另指实际持有虚拟机描述符的进程。同一进程可能持有多个描述符，多个独立持有者仍会被拒绝。

```json
{
  "guest_probe": "/node",
  "guest_serial": {
    "directory": "/private/example",
    "launcher_pid": 1234,
    "launcher_start": 56789
  }
}
```

guest.configuration 须包括 relay 的文件 SHA-256，随 vm_config 冻结。通道只发送 INFO、NODE、GONE。对端的 OFF 是部署方用于关闭其自有最小 Guest 的独立生命周期操作。不要把探针协议发送到普通登录终端。当前串口适配器仅支持内存负载。完整 OpenHarmony 需独立的系统接入和可用性证据。

## 双端校准与参数冻结

同版校准先用 diagnostic 计划测一组候选参数。每个候选都要有施压格，记录所有失败和未知结果。先测时钟和覆盖，再选择规模；不能根据版本差异选择参数。对每份导出的快照运行以下离线命令。

```sh
python -m xhyper_bench.android.calibration snapshot > calibration.json
```

[分析模块](../xhyper_bench/android/calibration.py)只在校验完快照、成品、操作标识、实际回执、清理与首试覆盖后标记候选。只有校准计划能产生候选。主分析快照可复核敏感性，不能反向给自身调参。记录选用的计划摘要、回执摘要、角色、通道、成品、绑核、工作集、预热、迭代、批量和对端压力。原样复制已验证参数到正式作者计划，重新执行 plan 并在首次测量前保存冻结文件的摘要。更换目标或测量定义须重新校准。正式窗口仍逐个核验，不使用历史的合格判定。

输出时间单位为纳秒。每端独立给出往返时间、偏移包络和宽度。恒定相对频差的可行区间按前后两次交换的时间上下界求交。它假定区间内的相对频率恒定，不能证明期间没有跳时或瞬态漂移，也不替代逐窗 500 ppm 保护。extra_ns 在双端各自的偏移上下界继续向外扩展指定量，不改变原始计分。对短操作须优先调整同类操作的批次数或独立通道。更大的工作集并不保证合格，仍可能出现进度空档。

D52 首轮实测中，8 MiB 匿名映射以 1024 次为一批时三个窗口都不合格，4096 次时全部合格。这里的批次占用 32 GiB 虚拟地址空间，未逐页触碰。该参数只适用于本轮条件，不能作为其他平台、Guest 内核或通信链路的默认值。重复测量若共用一次宿主启动，只能描述该次启动中的波动。
