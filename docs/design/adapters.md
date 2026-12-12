# PD2508 与 QEMU 平台适配器

两条路径使用同一套操作账本、能力检查和采集协议。PD2508 的负载运行在普通 Linux 桌面 Guest 中，由现有 Android 管理软件启动，关机从用例指定的 Guest 终端或同一管理入口发起。QEMU Host-only 计划在 XHyper 引导的 Linux Host 中运行工作量，启动链包含 Manager。完整 QEMU CI 同时调度[Secondary Linux 生命周期与内存回收](../qemu-xhyper-baseline.md#secondary-linux-生命周期与内存回收)。三项用例为 `pd2508.desktop-cycle`、`qemu.host-cycle` 和 `qemu.secondary-reclaim`。每个计划格安排一次启动周期，尝试记录其实际到达的阶段。以下接口供首版实现，现场资格由实际尝试的证据确定。 [计划和 Profile](README.md) · [运行账本](execution.md) · [测量与比较](measurement.md)

## 适配器边界

推荐平台适配器实现五阶段 `StagedAdapter` 协议，并可通过插件入口 `register(registry, *, state_root, inventory=None)` 接收运行期 `--inventory` 本地连接绑定；传统单步后端仍兼容 `OperationAdapter`（`apply` / `inspect`）。

| 接口 | 输入、动作与返回 |
| --- | --- |
| `probe(slot)` | 只读探测已解析角色、目标身份、产物与多组件摘要（`actual_artifact_components`，跨阶段不可逆追踪并透传）、当前能力、`host_boot_id` / `guest_instance_id` 与环境事实。CLI `inspect` 按 `(adapter, target_id, variant_id, artifact_sha256, case_id, case_version, profiles, components)` 去重调用；执行引擎在提交 `issued` 前先探测，失败保持 `prepared`/`waiting` 不耗预算。 |
| `apply_preset(operation, before)` | 按 Profile 的 `required` / `best_effort` / `record_only` 规则应用预设、回读验证并执行可选校准短测；调用 `prepare` 前即落盘本地 WAL，并通过引擎注入的 `set_checkpoint(fn)` 深度合并嵌套 `applied`、保留首次记录的 `previous` 且不被终态 `{ready: True}` 抹除（`finally` 保证 `set_checkpoint(None)`），敏感本地环境变量隔离存放于 `0o600` 的 `receivers/<op_id>/private_env.json`（账本与报告仅留 `env_keys` 与符号化恢复结果）；受主线程 `SIGALRM` 的 `stage_timeouts.preset_s` 约束。 |
| `run_case(operation, preset_state)` | 消费已落盘的操作意图、载荷散列、资源代次与 `timeout_s`，在隔离作用域内运行正式负载，校验请求绑定（`plan_id`/`attempt_id`/`operation_id`/`payload_sha256`）及严格 `bool` 的 `ready`/`completed`，返回启动状态、观察终点、退出状态与运行期检查行。 |
| `collect(operation, run_result, preset_state)` | 无论成功、超时或错误均采集指标、检查行与原始证据；支持直接交付本地文件 `Path` 由引擎在 `cleanup_and_restore` 之前即分块流式落入 `raw/`（避免大 trace、串口日志常驻内存或被清理删除），跨阶段同键异内容证据按 `<stage>/<key>` 命名并改写 `evidence_refs`，省略 `evidence_refs` 的指标仅默认绑定测量阶段证据（无则为空列表 `[]`）；受 `stage_timeouts.collect_s` 约束。 |
| `cleanup_and_restore(operation, preset_state, run_result)` | 在每次尝试的 `finally` 与控制端崩溃后的 Slot 边界恢复中必达执行：清理残留进程/VM/TAP、按前值还原预设并检测第三方改写；已产生副作用时，缺失/空/非字典清理返回规范为 `held_unknown`，任意 `mismatch`/`fail` 恢复检查阻止 `verified`（降级为 `held_unknown`），重复回放相同 `held_unknown` 恢复保持幂等；受 `stage_timeouts.cleanup_s` 约束。 |
| 可选 `open_session` / `close_session` | 由调度器在取得整个连续会话的固定资源并集独占 `claims`（后续格不收缩，向 `open_session` 传入 `slot` 深拷贝）后按 `(block_id, variant_id)` 打开并在同区组变体的连续格间复用启动/设备会话，跨格保持资源占用直至 `close_session` 确认完成；若 `close_session` 失败或崩溃未确认，保持占用（`held_unknown`/`draining`）。 |

控制端持有 `plan_id → block_id → slot_id → attempt_id`，每格还带 `variant_id`、`instance_id`、`case_id` 及用例版本。每个逻辑动作有唯一 `operation_id` 并冻结其 `adapter_protocol`（`staged`/`legacy`，恢复时协议不匹配则以 `protocol_mismatch` 保持挂起），查询或恢复同一动作沿用原标识。源日志如果没有这些字段，适配器保存**怎样把原生标识关联到操作**，例如管理器持有的 VM 名称/CID、子进程 PID 与启动时刻、同一串口流的偏移或本轮挑战值。记录观察者、事件主体、资源和时钟域。有限 `stage_timeouts` 要求主线程 `SIGALRM`（非主线程抛出 `StageTimeoutUnsupportedError`），返回后复核 `deadline_ns` 防止吞掉 `TimeoutError` 并保留/恢复外层 `ITIMER_REAL` 间隔。接收端无法区分两个启动请求或清理未确认时，账本保留 `held_unknown` 并继续占用相应资源。 [执行协议](execution.md)

首版将条件写入 `checks.jsonl`，按用例、角色、目标、阶段、时间窗口和受影响指标引用。以下示例使用 `must_match`、`allowed_to_vary` 和 `record_only`。适配器提供原值和证据，报告器根据指标定义确定比较资格。校准只验证环境与采集能力，候选路径变慢时仍记录原始时延。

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

计划按变体记录解析后的 XHyper 源码提交、工作树状态、构建配置、ABI/依赖、工具链、打包工具、目标平台与产物。若计划只掌握成品，可用散列标识该成品。要将数值归因到某个上游或候选提交，须取得构建端生成的回执，内容覆盖源提交与补丁、配置/工具链身份、`bundle.toml`、HYP `kernel.elf` 和 `kernel.bin` 的散列与 build ID、Manager 包、Host Image、外置 Host initrd，以及最终 `xhyper.img` 的散列和长度。对 Manager、Host、initrd 及多组件改动分别声明固定或允许变化。 [构建元数据](../../../xhyper/xtask/xkmake/src/image_metadata.rs#L76) · [bundle 实际核验](../../../xhyper/xtask/xkmake/src/build.rs#L1289)

| 交付路径 | 适配器必须取得的证据 |
| --- | --- |
| **工作机消费完整 bundle** | 准备匹配的 XHyper 工作树/配置、按变体隔离的 target 目录和合法 bundle。用 `xkmake run --no-build --no-pack --xhyper-mode host --host-initrd …` 消费 bundle 目录的自然成品。入口仍读取 `bundle.toml`、ELF、原始内核及构建上下文，默认成品进一步按打包规则重建 HYP 前缀并比对。执行器同时核对最终镜像、Manager 与 Host 段以及独立 initrd 的计划散列。 |
| **工作机消费经验证的启动描述** | 在有匹配 bundle、配置、依赖和 initrd 的构建端先核验自然成品，保存构建回执，用 `xkmake run` 同样的 Host 参数加 `--qemu-argv0 <文件>` 导出 NUL 分隔的程序名和参数。此入口生成参数后返回。工作机通过池内启动器读取结构化参数，只允许把已声明的产物、串口/监视器等本次资源位置映射到本地。保持选项顺序、值和边界，记录原始/重定位两份参数与逐项映射，按程序与每个输入内容复验后执行。这个路径可使工作机只接收成品、启动描述和回执。 |
| **在 `xkmake run` 中使用显式镜像** | `--no-pack --xhyper-image <文件>` 分支对外层格式做检查，工作机运行 `xkmake` 仍需要合法 bundle 和 Host initrd。先取得该变体在构建端按自然成品路径核验过的最终散列，或由等价的打包验证产生同等绑定，再核对显式文件、内部 Manager 和 Host 段及外置 initrd。单个格式检查或 Host 成功回应只能证明对应环节。 |

不论采用哪条交付路径，产物先进入按内容寻址的独占/只读运行位置。传输稀疏镜像或快照时使用 `rsync --sparse`，工作机对实际文件重新验算。启动器把 `-kernel`、`-initrd`、可选 `-dtb` 及磁盘逐项关联到回执，记录解析后的文件身份和执行期间防替换的方式。通过 `/proc/<pid>/exe`、`cmdline`、启动时刻和实际工作机 Boot ID 核对该次 QEMU。必要时核对同一进程挂载命名空间内的实际路径。镜像格式工具能给出嵌入 Manager 和 Host 散列。HYP 段按打包规则有重建前缀，直接截取等长前缀做原始内核 SHA-256 会误判。 [自然与显式镜像检查](../../../xhyper/xtask/xkmake/src/image.rs#L156) · [镜像段与重建](../../../xhyper/xtask/xkmake/src/image.rs#L575) · [参数导出](../../../xhyper/xtask/xkmake/src/qemu.rs#L128) · [参数边界编码](../../../xhyper/xtask/xkmake/src/process.rs#L77)

首版选 AArch64 direct Host、与产物兼容的 `virt` 机型、CPU/GIC、`-smp`、`-m`、显式加速器和 Host 控制台。保留实际 `-append` 中的 `xhyper.mode=host console=ttyAMA0 rdinit=/sbin/init random.trust_bootloader=on`。使用 initrd 和串口的无盘用例显式选 `--no-block`，若用例使用磁盘则登记介质、控制器、缓存和 I/O 选项。记录实际网络、vsock、RNG、线程与其他设备。Manager 与 Host 的构建身份写入回执，观测本轮 `XHYPER_BOOT_PLAN mode=host`、`XHYPER_HOST_STARTED`、Host 的 /proc 和本次串口流。固定 initrd 的启动服务和用例步骤限定本场景只引导 Host。控制器无需启动 crosvm 或创建业务 Guest。 [xkmake 的 Host 参数](../../../xhyper/xtask/xkmake/src/qemu.rs#L376) · [Host 引导核对样例](../../../xhyper/scripts/host-auto-boot.sh#L36)

### 工作机资源、时间和收尾

1. **认领本轮。** 解析池标识和已确认的工作机，申请 `hosts`、`alone=true`、本轮内存和独占资源。首期作业使用 `max_attempts=1`，由运行账本决定重试。使用 `(pool_instance, job_id, dispatch_no)` 关联池派发，其中编号从 `QP_ATTEMPT` 取得。另记实际工作机、Boot ID、实际槽位、包装进程与目标 QEMU 实例，资源输出按实际派发独立存放。池内独占覆盖本调度器的作业。外部用户、容器或同机负载需要单独观察。工作机列表为空时，记录对应计划格未启动及缺少的工作机绑定。 [池配置](../../../tools/qemu-pool/config.json) · [派发与实际尝试号](../../../tools/qemu-pool/qpd.py#L757)
2. **分开排队、准备和启动。** 调度端记录入队/派发及其时钟，调度端用自身同一时钟计算排队时长。工作机以自己的单调时钟记录包装进程开始、取得槽、等待内存、scope 生效、实际 QEMU exec、有效 XHyper 引导标记、Host 就绪或首次响应。工作机上的资源校准/等待结束后再取模拟器启动起点。现有 `t_start/t_slot/t_run` 是秒级墙时。shim 可以等内存，把自身移入独立 scope，写空文件 `qemu-started` 后才 `exec` 实际程序。正式计时可由同一工作机观察实际 exec（匹配 PID、程序身份及同域时钟），或用即将 exec 的下界和首次验证 `/proc/<pid>/exe` 的上界夹住。标记缺失、exec 失败、过短进程或调度与工作机时钟未对齐时保留可证区间。 [槽内准备](../../../tools/qemu-pool/worker/inslot.sh#L35) · [真实 exec 边界](../../../tools/qemu-pool/worker/shim/qemu-system-aarch64#L38)
3. **在实际限制下校准和采样。** 从 QEMU 自身 `/proc/<pid>/cgroup`、`mountinfo` 和 `status` 解析资源控制器及可见祖先。读取各级 `cpu.max`（配额/周期）、`cpuset.cpus.effective`、`cpuset.mems.effective`以及 v2 的 `memory.max`、`memory.high`、`memory.swap.max` 和实时用量。记录 vCPU 线程实际 TID、`/proc/<pid>/task/<tid>/status` 中的 `Cpus_allowed_list`，和采样窗口内可观察到的运行位置。若使用 QMP，可用对应的 vCPU 线程记录辅助归属。容器内碰到被隐藏的祖先时，向工作机侧采集器取有效限制。只有 v1 时按控制器映射读取等价项，无法取得的条件留有原因。名义配额和当前 PCPU 核心编号都不能单独代表整个窗口。
4. **验证校准及窗口。** 在同一资源 scope、有效亲和性与配额内执行候选外的固定校验负载，记录完成字节、摘要、墙时、进程 CPU 时间和 `cpu.stat` 限流增量。一个实现位置是由池启动的本轮 exec 包装器，在 shim 完成 cgroup 放置后、实际 exec 前运行校准并记录身份，然后由固定绝对路径 exec 已验证的真实 QEMU。同一场景在所有版本以相同方式执行，校准污染冷态时改在独立同配置实例做，并在实际 QEMU 上再次核对限制。校准和正式样本采用相同的缓存准备顺序。shim 可能记录 `cgroup=none` 并继续。技术上即使 scope 创建成功也要复核实际进程及祖先。正式窗口定期采集 cgroup/工作机限流、内存事件、CPU/内存/I/O 压力、进程/线程调度等待及观察覆盖。动因可能是候选本身时保留原数据，只有可归属的外部干扰才影响对应环境指标。 [shim 的 scope 与失败分支](../../../tools/qemu-pool/worker/shim/qemu-system-aarch64#L44)
5. **获取真实 Host 应答并退出。** 工作机在启动前准备独立串口输入、输出和原始字节游标。本地最小 initrd 的 `etc/inittab` 使用 `::askfirst:-/bin/sh`。收到本轮控制台激活提示后，先记录并发送换行激活 shell，再发送带本次操作标识与一次性挑战的请求，要求完整响应帧、挑战计算值、期望字节数、Host Boot ID 和命令原始状态。预期摘要不出现在发送的命令文本中，收包时核对完整行、方向、流身份与请求窗口。旧记录、命令回显、shell 提示符和仅有开始帧各自不足以结束该操作。正式测首次时，第一条合格请求兼作通道验证，固定工作量放到其后。从 exec 到首次有效应答的指标包括等待激活、发出挑战和返回正确响应，激活动作也保留独立时间。工作机标记串口收到字节的时刻。Host 进程 CPU 时间、Host 单调时钟和 QEMU 虚拟时钟各自记录。另行启用 `icount` 时保留独立计划和时间含义。用例完成后可由 Host 发起关机并观察其终点，或由控制器通过本次 QMP/监视器结束 QEMU。后者记录为模拟器收尾，分别保存 Host 最后状态、QMP 回执、实际 QEMU 子进程退出状态、包装器和池的退出事实。 [既有 Host 验证的串口与收尾](../../../xhyper/scripts/host-auto-boot.sh#L178)

工作机失联后从原作业和实际尝试只读恢复。`HOST-LOST`、未启动的资源等待重派、用例提前退出和采集截止各留自己的原因。若池自动重派，则追加新的 bench 尝试，保留旧工作机上的未知状态。同一格可追溯到所有实际派发。现有调度器在同一 Boot ID 重新连上时会按作业目录里的 PID 向旧进程组发送信号，收据还需要证明操作对象的身份和实际终止。验收应覆盖池端自动收尾与 PID 复用。 [池的恢复语义](../../../tools/qemu-pool/qpd.py#L530) · [现有进程组清理](../../../tools/qemu-pool/qpd.py#L258) · [账本的资源恢复](execution.md)

### QEMU 的一个完整计划格

示例在同一工作机上轮换已合入版、候选版和历史版，三个区组共九格。以第二轮候选格为例，配对单元是 `round-2` 与实际工作机，另一个 worker 上重派的样本须重新评估。构建端提供 `candidate-bundle` 与固定 Manager、Host、initrd 的散列。池内启动器在槽中验证输入、校准实际 scope 并启动 QEMU。控制端取得实际 argv、exec 起点区间、引导标记与首条有效串口回执。一个可直接重放的固定工作量是让 Host 对预备好的 1,048,576 字节全零文件完整计算 SHA-256，期望值为 `30e14955ebf1352266dc2ff8067e68104607e750abb9d3b36582b8af909fcb58`。该例同时记录输入长度、实际完成量、输出摘要、原始退出和耗时。准备文件、要求的缓存状态与正式操作计时分开。可用的最小 initrd 已包含 BusyBox、`sha256sum`、`/sbin/init` 和串口 shell。只用这些工具即可先实现功能回执和工作机观测时延。需要更细精度的测项，在各变体相同的 initrd 中预置同一带版本探针，记录二进制散列、单位和采样开销。最后分别记录 Host 端与 QEMU 端收尾，在另一台机器离线按该区组回放比较。计划仅含一个变体时沿用相同回执。 [QEMU 计划](examples/qemu.json) · [首轮 QEMU 场景](../qemu-xhyper-baseline.md)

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
