# PD2508 与 QEMU 平台适配器

[Android 实机后端](../android.md)采用下述分阶段协议，首批支持外部管理生命周期的双端探针。

PD2508 通过 Android 管理入口操作桌面 Guest。QEMU 在 XHyper 引导的 Primary Linux 内运行用户态测试，使用 Secondary Linux 评价虚拟化生命周期和 Guest 对 Primary 的干扰。两条路径共用计划、操作、证据和统计机制。[Primary 实验](../qemu-xhyper-baseline.md) · [执行协议](execution.md)

## 适配器边界

本节约定当前框架调用后端的方式。PD2508 的控制流程仍在设计中。QEMU 已提供本机执行与可选工作机池。控制端通过 `register(registry, *, state_root, inventory=None)` 提供本地连接配置，后端负责在现场核实目标。示例见[扩展指南](../extensions.md)。

### 单次尝试

| 接口 | 责任与返回 |
| --- | --- |
| `probe(slot)` | 只读返回实际目标、产物身份、能力、启动标识与必要事实。目标不符时不进入预设。 |
| `apply_preset(operation, before)` | 写前登记、应用并回读设置，按 Profile 执行校准。返回布尔值 `ready`、条件检查和预设证据。目标切换或前提失败时跳过负载。 |
| `run_case(operation, preset_state)` | 执行一次工作量，返回布尔值 `completed`、起止状态和退出来源。必要时通过检查点登记本次作业。 |
| `collect(operation, run_result, preset_state)` | 读取目标日志，返回指标、检查和测量证据。若提供 `metrics`，该列表就是最终指标集合。 |
| `cleanup_and_restore(operation, preset_state, run_result)` | 终止本次作业并核实后代退出，按归属恢复设置，返回 `cleanup_state` 和检查证据。恢复时 `run_result=None`，可能没有预设记录。 |

后端接收独立副本，阶段间通过返回值和 `set_checkpoint(fn)` 传递状态。显式提供的计划、尝试、操作标识和载荷摘要必须与原请求相符。这些约束同样适用于增量检查点、检查行和指标行。目标和产物身份的矛盾会永久保留。负载和取证报告的同一启动或 Guest 实例必须一致。组件可以分阶段补充，同一组件的不同摘要构成冲突。检查点只接收可公开的 JSON，私有恢复记录由后端保存。每次改变设备前都须等待相应前值持久化。

引擎在清理前接管测量证据。取证失败也会尝试清理。后端须能重复执行恢复，在没有可靠依据时返回 `held_unknown`。原始日志若没有操作标识，须记录原生实例、启动身份、序号或文件偏移与操作的对应关系。

### 跨格会话

同一适配器、区组和变体的连续计划格可实现 `open_session(context)` 与 `close_session(context, handle)`。引擎先取得整段资源并集，登记 `session_id` 后才调用打开钩子。后端应在创建外部对象时就绑定此标识。上下文包含会话标识、计划、区组、变体、后端、目标、首格和整段资源列表。使用可往返 JSON 的公开句柄，连接凭据保存在本机。

关闭成功可返回 `True` 或 `{"closed": True, "session_id": context["session_id"]}`。正常持有句柄的旧实现也可无返回值。明确失败、异常、超时和矛盾回执均保持占用。打开期间中断、句柄为空或无法序列化时，恢复端须按 `session_id` 重查外部对象，返回包含相同标识的明确关闭证明。无法重查时不得放锁。关闭钩子和一次尝试的恢复钩子必须能各自独立重入。

### 时间预算

用例默认值、作者计划和单项选择按顺序覆盖 `stage_timeouts` 的同名字段。各项为正整数秒，未配置时使用后端默认值。会话预算取首格。后端应同时设置底层传输和作业超时。

| 字段 | 执行责任 |
| --- | --- |
| `queue_s` | 可选 `wait_for_capacity(slot)` 只读等待外部容量，返回 `True` 才继续。首次等待发生在申请资源前。未就绪时格进入 `waiting`，既有的 `prepared` 操作保持原占用。 |
| `open_session_s`、`close_session_s` | 分别限制打开和关闭钩子，恢复关闭也遵守同一预算。 |
| `probe_s`、`preset_s` | 限制探测和预设。检查点提交期间推迟超时异常，提交后检查剩余时间。 |
| `boot_s` | 由负责进程的后端限制工作进程启动。本地缺省使用 `prepare_timeout_s`。 |
| `timeout_s` | 用例的独立字段。默认限制 `run_case`。声明 `manages_case_timeout=True` 的后端自行监督正式观察，本地后端以此区分启动和测量时间。 |
| `collect_s` | 限制采集钩子。原始文件应在交接期间保持稳定。 |
| `stop_s`、`cleanup_s` | 后端限制进程停止与后代核实，本地停止预算默认 2 秒。引擎另对整个清理钩子计时。 |

控制端通过主线程计时器限制同步钩子，非主线程不执行带有限时的调用。底层阻塞调用可能延迟返回。超时只能证明观察预算已耗尽，不能证明外部作业已经退出。远端部署需要额外实现稳定作业身份、查询、停止和终态证明。

## PD2508 的输入和有效配置

本地清单把逻辑目标绑定到经确认的 ADB 连接、稳定设备标识、Android 用户、管理入口以及可用的 Guest 交互方式。连接地址可变化。一个变体引用一份部署清单。安装 ISO、单独交付的 Host 与 Guest 产物、已有安装的可追溯交付记录都可登记。若要比较同内核、同 Guest，清单须证明共享输入与正在运行的实例之间的联系。两个同型号设备上的固有差异随各设备的结果保留。 [实机输入示例](examples/pd2508.json) · [已安装系统的交付记录](../../../docs/artifacts/kylin100-compare-20261208-baseline/build-info/BUILD-IDENTITY.txt)

| 能力与时间 | 执行器实际读取什么 | 本次产品栈对照怎样使用 |
| --- | --- | --- |
| Host 身份，启动 Guest 之前 | 读取产品、机型、固件、Android 构建指纹、在线 CPU、Boot ID、内核版本、`/sys/kernel/notes`、启动项及内核命令行。核对部署清单中 Host Image 的散列与运行内核 build ID/notes 的映射。若从组合镜像启动，再核对其 Host 段散列。 | 两个后端应使用同一 Host 内核。安装包或内核版本字符串单独出现时，只能证明其中一环。显示模式、刷新率、输入设备、供电、温度及后台负载按用例采集。 |
| 运行后端与 crosvm 身份，启动后 | 读取实际 VM 主进程的 `/proc/<pid>/exe` 散列、NUL 分隔的 `cmdline`、VM/设备文件描述符与进程启动时刻。pKVM 侧关联 protected nVHE 启动证据、`/dev/kvm` 和 KVM VM 文件描述符，XHyper 侧关联所选 XHyper 镜像、启动标记、`/dev/xhyper` 和 XHyper VM 文件描述符。 | `host.crosvm.sha256`、后端和配套启动参数按变体核对。Host 的 `ro.boot.hypervisor.memory_reclaim.supported` 与 `hypervisor.memory_reclaim.supported` 分别保留。Host 的保护模式和 VM 的 `protected` 属性各自验证。 |
| Guest 磁盘与系统身份，启动前及启动后 | 记录共同只读母盘 SHA-256、每台设备的可写副本或快照来源、创建/重置时间、已知写入状态、配置原文和散列。运行时将 VM 名称、实际打开的磁盘/后端文件与这份副本关联，进入 Guest 后读取 Boot ID、系统/内核构建标识和探针散列。 | 同一母盘派生出的工作副本可独立写入。正式比较需要满足用例约定的初态、数据版本与实际负载。同一文件名或两个已写盘的版本字符串不能补全来历。管理软件会从 Guest 同步配置版本，应保存前后两份和字段差异。 |
| 内存与 vCPU，启动后 | 保存有效 `--mem`、`--cpus`、实际主内存映射大小、Guest 在线 CPU、Host 进程/线程亲和性及 Guest 可见内存。保存配置中的 `protected`、`auto_memory_balloon` 和 `balloon` 子项。查实际 crosvm 的 `--no-balloon` 或具体启用参数，结合完整 Guest virtio 设备枚举验证气球，启用时再探测统计、当前目标及变更回执。 | 此示例约定普通 Guest、6,144 MiB、8 vCPU，`guest.balloon.enabled=false`。Host 回收属性在两个产品栈上允许不同。Guest 配置中遗留的气球大小、全局内存余量、枚举失败各自保留原义。 |
| 透明大页（THP），启动前、固定触页/驻留后及关机前 | 记录 Host 页大小、`/sys/kernel/mm/transparent_hugepage/` 下的 `enabled`、`shmem_enabled` 和内核提供的按尺寸共享大页策略，取各文件方括号内的生效值。保存 Guest 大页请求、实际 `--hugepages` 和主 RAM 的 VMA 身份。对 `/proc/<pid>/smaps` 中经设备号、inode、偏移和范围关联的主 RAM VMA，取 `Size`、`Rss`、`Pss`、`ShmemPmdMapped`、`AnonHugePages`、`Swap`、`THPeligible` 及 `VmFlags`，写明页种、字段单位与缺项。 | Host 策略和 Guest 请求可以要求一致。驻留字节与实际大页映射是结果。文件报告的 `ShmemPmdMapped` 是 Host 侧共享映射的观测。二阶段页表粒度需要单独的后端证据。执行器按相同工作量及窗口读取，正式轮记录采样开销。 |

PD2508 的候选外短测可在控制端用带已知响应与时间的原始图像/事件夹具校验识别器、游标和控制端时钟。测外部网络时，可从独立控制端对同一外部对端验证固定包的回执、负载和可达性。控制端回放不能证明设备可见帧，实际桌面动作仍要在本轮设备上取证。在 Android Host 上跑的 CPU 短测本身会经过被测虚拟化栈，其速度可作为候选观测，外部环境资格应取独立证据。

历史记录提供了可回放的样本。pKVM 主进程同时持有 KVM VM 和 vCPU 描述符。XHyper 主进程持有 XHyper VM 描述符。两者均保存了 `--no-balloon`、`--hugepages` 和主 RAM 的单独映射。设计要求在下一次尝试重新取值。 [pKVM 运行样本](../../../docs/artifacts/kylin100-compare-20261208-board16/vm-runtime.txt) · [XHyper 运行样本](../../../docs/artifacts/kylin100-compare-20261208-board18/second-start-vm-runtime.txt)

### 启停、交互与退出归属

1. **布置观测。** 取得本次设备、屏幕/输入和可写 Guest 的独占，记录当前 VM 清单、网络命名空间及 TAP、进程、Host Boot ID、日志起始游标与时钟。探测显示、电源状态和所需权限。能设置的项目先保存前值、应用并回读。现有安装的内核、后端、只读属性等作为部署条件验证。首次启动要求的初态凭准备记录和连续的 VM 历史确认。
2. **从原管理软件启动。** 在已核对的管理界面选择本轮 VM，保存窗口标识、VM 名称、控件或已校准的输入位置。操作意图落盘后发一次启动并记录实际发送边界。只能用界面动作时，保留操作前后截图与事件。跟随申请本轮 VM 的管理进程/CID、子进程关系和前置快照，关联 crosvm 主进程。其身份为设备、Host Boot ID、PID 与 `/proc/<pid>/stat` 的 starttime。读取真实进程参数。只抓到第一次轮询时，进程创建时间按区间或有明确单位的内核启动 tick 表示。
3. **分别验证系统、桌面与动作。** 原管理应用的 `VM ready detected` 来自轮询 `systemctl is-system-running` 收到 `running` 或 `degraded`，多个调用者可重复报告。保存同一实例首次可归属的就绪提示与所有重复提示。桌面呈现用当前显示图层/帧或截图验证。首次可操作可经目标桌面的终端输入一次性挑战，再读到该挑战的正确摘要。保留操作前后的图层、输入时间和输出图像，要求结果行含输入中没有的正确值。也可用已验证的 Guest 控制通道进行命令测量。这种应答对应命令通道。现有管理应用的 `CommandHandler` 属于应用内的 VM 连接，使用它需有实际可调用的入口。 [原管理应用的就绪检测](../../../../kylin100/kylin100-pt-pd2508-starkylin2.0_dev/packages/modules/Virtualization/android/VmLauncherApp/java/com/android/virtualization/vmlauncher/MainActivity.java#L2289) · [应用内 Guest 请求](../../../../kylin100/kylin100-pt-pd2508-starkylin2.0_dev/packages/modules/Virtualization/android/VmLauncherApp/java/com/android/virtualization/vmlauncher/CommandHandler.java#L77)
4. **驻留并关机。** 按用例指定从 `desktop_action_ack` 或 crosvm 创建起算，记录锚点、计划时长、实际驻留时长、预触页/空闲状态、主 RAM 快照与关机发起者。示例由 Guest 终端执行正常关机，两台使用同一动作。管理软件的正常关机是另一种可复测入口。Guest 串口关机通知、crosvm 主进程收到的 `vcpu requested shutdown`、管理服务对该子进程的 `wait` 返回、管理界面停止回调依次按实际观测入账。仅有 PID 消失时保存最后在场与首次缺失的观测，退出码和信号留空。 [管理服务回收子进程的位置](../../../../kylin100/kylin100-pt-pd2508-starkylin2.0_dev/packages/modules/Virtualization/android/virtmgr/src/crosvm.rs#L1748) · [pKVM 正常启停记录](../../../docs/artifacts/kylin100-compare-20261208-board16/lifecycle.log)
5. **回收与恢复。** 用创建时的网络命名空间、ifindex、接口名、创建/删除序列与 VM 网络后端关联 TAP。不能证明归属的同名事件标记为未知。分别回读 VM 主进程和确属该 VM 的辅助进程、TAP、主 RAM 映射及 Host 压力。全机可用内存另作环境时间序列。管理应用的清理消息和控制端兜底各自有操作主体和结果。恢复所改设置前，校验设备身份、代次及当前值仍属于这次操作，再恢复并回读。ADB 断线后先检查原 Boot ID 和进程实例，再决定是否有可确认的状态可继续采集。 [管理应用清理与 VM 退出样本](../../../docs/artifacts/kylin100-compare-20261208-board18/guest-poweroff-logcat.txt#L10)

**首次启动与计时。** 计划区分首装 Guest 的首次写盘、这次 Host Boot ID 下第一次启动指定 VM、已知重复启动，以及 Guest 内部重启。用于证明某种首次的镜像、实例、Boot ID 和已消费的操作单独登记。只有当前未运行且历史不完整时，初态为未知。提前进行一次同设备真实启停会消耗某些首次资格，采集器应在启动前就位，让正式的首次有效回执也验证通道，或在另一个独立初态预演。产品内部主动发送的就绪查询按实际记录。“基准首次桌面响应”指本轮定义的那次外部动作。若两版分别花 20 秒、120 秒就绪，从 crosvm 创建后第 600 秒关机，实际就绪驻留为 580 秒、480 秒。以首次桌面动作完成为起点的 600 秒计划应在各自锚点后分别等待。未到锚点就退出时，保留早期分段和退出事实。

**实例与时钟。** Host 事件应在同一 Boot ID 的指定单调时钟上记录，注明是否计入挂起。日志仅有墙钟时保留原戳。控制端请求到接收的往返用自己的单调时钟，屏幕轮询用最后未呈现到首次呈现的区间。Guest 内计时要带 Guest Boot ID。跨端对齐需要多次往返锚点及误差界。证据不足时分别报告各域的时长。`virtmgr` 针对指定子进程返回的退出状态和日志时刻可验证“管理服务报告退出”这一端点。精确到内核进程退出事件的指标需要另外采集该次进程事件。

### PD2508 的一个完整计划格

示例第一轮在 `pd-unit-a` 上执行 `pkvm`，在 `pd-unit-b` 上执行 `xhyper`，第二轮反序，共四格。以第一轮 XHyper 格为例，执行器核对部署清单和共享内核/母盘，证实是重复启动，布置采集后从管理界面启动，取得主进程及 VM 身份，确认气球与大页请求。第一次通过桌面动作返回本轮摘要时记 `desktop_action_ack`。在同一实例保持 600 秒后，Guest 发起关机。报告分别给出请求至桌面回执、实际驻留、crosvm 收到关机至管理服务报告退出、TAP 释放及各端点证据。能重放的历史反例中，管理器三次打印 ready 后 crosvm 以 33 退出。本格若遇到相同情况，保留已经观察到的阶段、退出码来源和无法完成的后段。历史另一次正常退出后出现应用清理字样，两条事实各归其主。 [实机计划](examples/pd2508.json) · [退出码 33 的历史原文](../../../docs/artifacts/kylin100-compare-20261208-board18/first-start.log#L5)

## QEMU 的构建输入与执行回执

当前适配器采用下面的第二种交付方式。构建端对来自正常提交的成品做独立验证，工作机消费成品、打包回执和参数流。其他交付方式列作后续设计。比较两次提交时还应归档源提交、补丁状态、配置、工具链、打包工具、依赖与构建回执。[输入契约](../modules/qemu.md#准备输入)

| 交付路径 | 适配器必须取得的证据 |
| --- | --- |
| **工作机消费完整 bundle** | 准备匹配的 XHyper 工作树/配置、按变体隔离的 target 目录和合法 bundle。用 `xkmake run --no-build --no-pack --xhyper-mode host --host-initrd …` 消费 bundle 目录的自然成品。入口仍读取 `bundle.toml`、ELF、原始内核及构建上下文，默认成品进一步按打包规则重建 HYP 前缀并比对。执行器同时核对最终镜像、Manager 与 Host 段以及独立 initrd 的计划散列。 |
| **工作机消费经验证的启动描述** | 在有匹配 bundle、配置、依赖和 initrd 的构建端先核验自然成品，保存构建回执，用 `xkmake run` 同样的 Host 参数加 `--qemu-argv0 <文件>` 导出 NUL 分隔的程序名和参数。此入口生成参数后返回。工作机通过池内启动器读取结构化参数，只允许把已声明的产物、串口/监视器等本次资源位置映射到本地。保持选项顺序、值和边界，记录原始/重定位两份参数与逐项映射，按程序与每个输入内容复验后执行。这个路径可使工作机只接收成品、启动描述和回执。 |
| **在 `xkmake run` 中使用显式镜像** | `--no-pack --xhyper-image <文件>` 分支对外层格式做检查，工作机运行 `xkmake` 仍需要合法 bundle 和 Host initrd。先取得该变体在构建端按自然成品路径核验过的最终散列，或由等价的打包验证产生同等绑定，再核对显式文件、内部 Manager 和 Host 段及外置 initrd。单个格式检查或 Host 成功回应只能证明对应环节。 |

不论采用哪条交付路径，产物先进入按内容寻址的独占/只读运行位置。传输稀疏镜像或快照时使用 `rsync --sparse`，工作机对实际文件重新验算。启动器把 `-kernel`、`-initrd`、可选 `-dtb` 及磁盘逐项关联到回执，记录解析后的文件身份和执行期间防替换的方式。通过 `/proc/<pid>/exe`、`cmdline`、启动时刻和实际工作机 Boot ID 核对该次 QEMU。必要时核对同一进程挂载命名空间内的实际路径。镜像格式工具能给出嵌入 Manager 和 Host 散列。HYP 段按打包规则有重建前缀，直接截取等长前缀做原始内核 SHA-256 会误判。 [自然与显式镜像检查](../../../xhyper/xtask/xkmake/src/image.rs#L156) · [镜像段与重建](../../../xhyper/xtask/xkmake/src/image.rs#L575) · [参数导出](../../../xhyper/xtask/xkmake/src/qemu.rs#L128) · [参数边界编码](../../../xhyper/xtask/xkmake/src/process.rs#L77)

首版选 AArch64 direct Host、与产物兼容的 `virt` 机型、CPU/GIC、`-smp`、`-m`、显式加速器和 Host 控制台。保留实际 `-append` 中的 `xhyper.mode=host console=ttyAMA0 rdinit=/sbin/init random.trust_bootloader=on`。使用 initrd 和串口的无盘用例显式选 `--no-block`，若用例使用磁盘则登记介质、控制器、缓存和 I/O 选项。记录实际网络、vsock、RNG、线程与其他设备。Manager 与 Host 的构建身份写入回执，观测本轮 `XHYPER_BOOT_PLAN mode=host`、`XHYPER_HOST_STARTED`、Host 的 /proc 和本次串口流。固定 initrd 的启动服务和用例步骤限定本场景只引导 Host。控制器无需启动 crosvm 或创建业务 Guest。 [xkmake 的 Host 参数](../../../xhyper/xtask/xkmake/src/qemu.rs#L376) · [Host 引导核对样例](../../../xhyper/scripts/host-auto-boot.sh#L36)

### 工作机资源、时间和收尾

本机为默认路径。执行前取得工作机占用，复制并复验私有输入，在新会话中创建等待授权的进程。先写入启动身份，再放行 QEMU。观察到实际可执行文件与完整参数后开始计算首次响应时间。工作机池额外登记作业身份，排队时间单列。收尾必须核实进程已经停止。

- [工作机与控制协议](../modules/qemu-worker.md)给出从命令交付到退出确认的实际端点。
- [工作机隔离](../modules/qemu.md#隔离边界)与[采样口径](../modules/environment.md)说明跨控制器占用、分区准入和观测缺口。
- [池派发契约](../modules/qemu-pool.md)说明如何恢复已经提交的作业。池内独占仍可能受到外部负载影响。

### QEMU 的一个完整计划格

`host.cpu.fixed` 每格启动独立的 Primary。工作机等待控制台激活并发送一次性算术挑战，核对 Boot ID 和在线 CPU。Host 探针准备 1 MiB 零输入，按冻结参数执行预热和计时，核验 SHA-256。工作机取得带完整性校验的输出，复核原 Host 和进程状态，结束模拟器。报告保留每轮读数、执行时间、CPU 时间和字节数。[工具定义](../modules/linux-probes.md)

## 短测与验收夹具

每条路径的首轮实测先验证读取器与正向请求，再用独立初态执行 A/A 和已知设置变化。对动态校准记录观测分辨率与可重复区间。每个反例只改变指定条件，记录是否检出与原因。下表是实现验收输入，结果中保留所有已取得的原值。

| 输入/故障注入 | 必须能从结果读出的事实 |
| --- | --- |
| PD2508 同一内核和母盘，Host 回收属性不同，两边均 `--no-balloon`。再换一个实际启用气球的配置 | 第一对可通过气球与内核一致性检查并显示属性差异。后一例指出哪台的候选 Guest 配置/实际设备不符。 |
| 相同 `--hugepages` 下改变 Host 共享大页策略，另做一对仅驻留大页数量不同的样本 | 生效策略回读能发现前一项。后一对保持正式样本，页组成随各自工作量时间点报告。 |
| 混入上轮 ready、同名 TAP、子进程“成功退出”。本轮主进程随后以 33 退出。另一次状态 0 后才显示 UI 清理 | 解析器关联正确实例与窗口，重复就绪只组成一个里程碑，按指定主进程保留 33/0 和来源。不能归属的 TAP 不产生释放时长。 |
| 先做启动短测再申请同一实例首次。合成分别耗时 20 秒/120 秒到锚点的驻留轨迹 | 标出已消耗或证据不足的首次。锚点为就绪/桌面回执时，两边各验证 600 秒完整驻留。提前终止的段保留缺失原因。 |
| 对调两份可引导 QEMU 成品。换入能启动的其他 initrd。工作机 `xkmake --no-build` 只有镜像与 initrd | 分别报最终镜像身份错配、外置 initrd 身份错配、缺少合法 bundle/构建上下文。通过经验证 argv 的仅成品交付按自己的前置条件验收。 |
| 在同一工作机只限制真实 QEMU 的子 scope、仅调整一个 vCPU 线程的亲和性、改变有效加速器 | 分别从实际进程的 cgroup 及祖先、具体线程身份和有效加速方式发现变化。`worker.qemu.accel` 核对成功启动的单选 argv 以及该版本 QEMU 能提供的后端证据，例如通过 QMP `query-kvm` 的 `enabled` 值核对 KVM。 |
| 仅在正式运行中段加入外部争用。另一组仅给候选的 Host 工作量加延迟 | 前者通过窗内样本显示外部负载、压力或限制证据及其覆盖，缺少数据时标记未确定。后者保留候选变慢的耗时。 |
| 假串口回显请求/旧摘要后断流、等待内存期间退出、Host 已响应但 QEMU 仍在运行 | 各自报告无有效响应、实际 exec 未证实、Host 已响应而模拟器仍在运行。后续被监视器终止的对象与已完成的命令分开记录。 |

本地核对的 XHyper 源码为 `39692d0eff8544b170d17df8e892e942e06b0259`。同事的 Starry 仓库在 `8edecd333e64076cf132ed7d4af20d0642a237fd` 已有从实际参数形成执行契约、固定运行器亲和性和声明基准工作机独占的实现，串口执行器也区分目标输出与子进程收尾。本适配器在此基础上把核验延伸到真实 QEMU 进程及各祖先限制，支持无盘 Host 和 PD2508 原管理入口。当前 WSL 的池配置没有工作机。本文依据本地源码、SHA-256 为 `30bf8e82b2380abb1b1f687f668f52154d4188f9f616c5aa667afa349f0f914a` 的最小 initrd 归档及历史日志，真实计时精度、控制通道和校准范围待按计划验证。 [Starry 运行回执](../../../../xkernel-workspace/starry-test-harness/scripts/vm_policy.py#L146) · [资源声明](../../../../xkernel-workspace/starry-test-harness/src/execution_plan.rs#L151) · [串口与进程收尾](../../../../xkernel-workspace/starry-test-harness/scripts/harness/vm.py#L51) · [初稿审计](../../artifacts/reviews/2026-12-09-astra-audit.md)
