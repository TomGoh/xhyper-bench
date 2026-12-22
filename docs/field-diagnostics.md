# 已驻留双端诊断

公共负载服务于跨平台比较。平台只负责设备选择、时限、执行通道、放核条件及软件身份。同一个工作量在不同的运行状态、渲染后端或页策略下必须分组。单次开机内的多次重复只描述该实例，不能替代跨启动抽样。

## 已部署工具

`builtin:installed` 使用现有 Android 的准备、发令、收集、释放和导出机制，运行已核验的单份工具。当前入口限定 android.n80 和 guest.v10，使用现有 Linux 工具登记、参数、单位和解析器。示例中的身份、能力和摘要仅供离线规划。

```sh
xhyper-bench --plugin builtin:installed plan examples/android/installed-tools.json \
  --inventory examples/android/installed-tools.inventory.example.json --out tools-plan.json
```

正式运行先按 [N80](profiles/n80.md) 核对授权、实例和部署材料。私有设备项需提供未来的 stop_epoch，单位为协调机的 Unix 秒。预留清理时间。每端普通用户探针同目录放置经 [构建脚本](../tools/benchmarks/build.sh) 核对的二进制。将启动记录、计划组件及目标能力同时更新为真实值。工具名中的连字符在 tool_ 组件名内替换为下划线。角色的 suite- 能力后接原二进制名。不要从示例覆写启动证据。

1. 在发令前核对工具摘要、启动标识、PID、创建时刻及操作标识，保存接收者后才发送 GO。仅运行工具定义产生的固定参数。单次远端最长 60 秒，超出剩余授权或收到未知终态则停止。需要更长时长的参数组合应单独规划。权限不足的调度工具保留退出原因。
2. 输出来自工具自身的计时，Dhrystone 另用目标机进程区间。Guest 的一次授权可能进入该区间，故当前拒绝其整数成绩。Dhrystone、Whetstone 仅为分项。STREAM 结果标为 based on a variant of STREAM。多线程调度工具使用候选核心掩码，不能推断每个工作线程的切入核。
3. 公开报告从原始回执重建参数、工具身份、线程差、观察量、操作及退出证据。只允许诊断集。扩展版本变化后重新冻结新计划，历史快照保持原执行摘要。

## 常驻工作进程

```sh
make -C probes/linux xhb-field CC=aarch64-linux-gnu-gcc
python -m xhyper_bench.reporting.field session.json
```

该入口可单独复算现场记录。新采集通过下文的套件进入原有调度器。调用方负责独占、验证设备和二进制摘要、临时目录、进程看护、事后清理。配置不写入公共负载。当前实现要求 4 KiB 页、逻辑 CPU 0–7 范围内的有效核心，具体选择由 Profile 确定。普通 xhb-node 的参数与回执不变。

- 使用已认证的双端标准流启动 `XHB_ARMED=1 ./xhb-field --field SECONDS`。另设传输和作业硬超时。两个进程各自在独立临时目录中运行，先验 FIELD1、启动标识、PID、创建时间。未授权网络测量时不提供数据端点。
- `field_session.number` 为每侧递增编号，`exchange` 在准备和放行前调用持久化回调。准备、校时后才放行。同跑目标时刻设在控制端未来 200 ms。使用最短往返估计目标，判定只看前后全部校时记录和实际工作进度。若断线，先按已保存身份核对退出，保留不完整批次，不能重发已发出的工作。
- session.json 包含 schema 1、binary、before/after、environment_before/after、receivers、plan、receipts、start、end、budget_s、stop_epoch、barrier。每阶段包含 name、requests、observe、simultaneous。请求参数为 id、op、cpu、a、b。额外观测记录同一组 vCPU 的 threads_before/after 和 deltas，支持逐线程 placement_before/after。每侧释放受控映射后发送 END，核对进程退出及消失。保存原始摘要，禁止只分发统计值。
- 进程固定预算为 1–1800 秒，每侧最多 4096 个动作。单块映射最多 128 MiB。map 的 a 为偶数 MiB，b 为默认匿名、普通匿名、内存文件、独立临时文件四档 0–3。用 touch、drop、refault、release 覆盖逐页写入、丢弃一半、重触和释放。copy 以 1 MiB 为单位，prepare 后用 walk 分开依赖链准备与计时。别名测试验证同一进程的私有与共享视图。
- compute 的 a 是 1–4 个连续核心，b 取整数或浮点。thread、fork、syscall 记录完成量。pipe、futex 和 timer 保存逐次数据，调度事件的 a 为响应核，b 为次数，定时周期 1 ms。额外线程会改变竞争，不能替代深空闲开关。
- io 仅使用临时目录下独占创建并立即解除链接的文件，每次写入 32 MiB 加 128 KiB。network 只在授权的私有链路运行，XHB_LOCAL_ADDR 和 XHB_REMOTE_ADDR 必须互为指定的数据端点。双方使用相同的高端口 a，先服务器 b=1 再客户端 b=0。每方向 256 次 64 字节往返及 8 MiB 节流传输，不能推导峰值。
- 独立的 render.c 按 XHB_RENDER 构建，Android 链接 EGL 和 GLESv2，Linux 另需 X11。离屏只证明完成读回。可见窗口、Guest 定向事件、宿主图层推进分开报告。媒体使用已安装工具的合成数据，需保留参考内容摘要、帧记录和真实进程退出。

## 分析门限

使用校时偏移上下界和漂移余量构造两侧肯定重叠区间。每侧至少有两个完整工作单位落入该区间才报告共同进度。各自速率下界等于该区间内确认的工作量除以区间长度。只有复制对复制才给合计下界。另报放行至双方结束、预约至双方结束、单侧尾段上界。整段工作量和共同工作量不能互换。

名称以 -solo-host、-solo-guest 和 -dual 结尾的组按角色匹配独跑与同跑，比较单位、CPU、操作和参数。旧记录缺少独跑环境时标为 unobserved，只保留探索性比值。process_only 表示只有进程分组控制。vcpu_matched 表示目标 vCPU 的观测在两段一致，仍不保证系统其余线程不迁核。无法核实匹配时保留原始时间，拒绝对应的归一化结果。

前后台按实际调度组分层。应用焦点、crosvm 主线程与 vCPU 线程可能不同。只有亲和性固定、前后运行 CPU 一致且迁核计数不增加时，才记录对应宿主逻辑 CPU。vCPU 等待与 Guest 内任务等待分列。采样区间覆盖控制开销，内核态时间不等于虚拟化层开销。

对短路径保留各轮分布、均值、中位数和尾部，避免按最小值判定。P95 和 P99 至少需要 100 和 500 次。记录 CPU 周期、指令及启用与实际运行时长，缺失或复用时不推算速率。缺少频率、深空闲、片上互联与内存控制器证据时不能将差异归因于某一硬件路径。

## 通过公开套件执行

`builtin:suite` 已包含 installed，使用原有账本及执行协议。现场程序可以按下列步骤选项和生成冻结计划。公开示例只有虚构摘要，仅供规划。目标真实身份、绝对截止、工具路径、数据端点和认证只进入私有清单。仅在有授权的设备上用真实清单重新生成计划。

```sh
xhyper-bench suite list
xhyper-bench suite compose field.host.copy field.guest.futex-memory --placement same --placement across --out chosen.json
xhyper-bench --plugin builtin:suite plan chosen.json --inventory examples/android/suite.inventory.example.json --out frozen.json
```

运行时依次使用同一 --state-root 的 inspect、run、resume、export，再用 report 和 suite analyze 读取独立导出。诊断计划每格最多尝试一次。套件为 field、installed、external、mixed、memory、compute、concurrent、network、storage、scheduling、graphics 或 media，另可单独选择第三方工具。通过 suite list 查看具体成员。新现场协议从已部署的 xhb-field 接收参与线程及每个唤醒的进度，仍可通过原复算器读取历史收据。

### 实机入口与故障恢复

`builtin:suite` 同时注册 `resident.<套件名>` 的第 1 版套件。[resident.mixed 示例](../examples/android/resident.mixed.json)直接使用原有 suite 字段。[installed.all](../examples/android/installed.all.json) 也可与 `builtin:installed` 单独使用。命令行 compose 用于跨套件去重、挑选单项和指定顺序。套件名与具体成员以 `suite list` 为准。

| 选择 | 用途 |
|---|---|
| installed、lmbench、unixbench、stream、hackbench、schbench、cyclictest | 既有 22 格及各工具分组。实际运行需分别具备能力。 |
| memory、concurrent、bracket | 占用与流量、触页生命周期、依赖访问、同时工作及独跑前后对照。 |
| compute、scheduling、storage、network | 原生计算与创建、通信与唤醒、私有文件与别名、双向回显与节流传输。 |
| mixed | 固定计算、短唤醒、文件读与内存竞争，双向恢复和有界重复。 |
| fio、fs-mark、coremark、iperf3、netperf | 使用独立产物和上游输出。服务端仅限已核实的私有链路。 |
| graphics、glmark2、media | 合成 EGL 离屏、独立场景校验和自有音视频素材的无损往返。 |

下列例子使用已安装的命令，环境变量 INVENTORY 指向经核实的本地设备记录，STATE_DIR 在该控制器内共享。应按实际授权准备私有输入。PLAN_ID 取 plan 打印的值。run 若异常退出，先保留原账本，用下面的 resume 命令对账。勿将重试当作独立重复。

```sh
xhyper-bench suite compose field.host.bracket field.guest.futex-memory --placement same --placement across --repeats 2 --out author.json
xhyper-bench --plugin builtin:suite plan author.json --inventory "$INVENTORY" --out plan.json
xhyper-bench --state-root "$STATE_DIR" --plugin builtin:suite --strict-plugins inspect plan.json --inventory "$INVENTORY"
xhyper-bench --state-root "$STATE_DIR" --plugin builtin:suite --strict-plugins run plan.json --inventory "$INVENTORY"
xhyper-bench --state-root "$STATE_DIR" --plugin builtin:suite --strict-plugins resume "$PLAN_ID" --inventory "$INVENTORY"
xhyper-bench --state-root "$STATE_DIR" export "$PLAN_ID" --out export
xhyper-bench report export > report.json
xhyper-bench suite analyze export > details.json
```

不要把私有清单或连接参数复制到公开仓库。所有命令使用真实工具、入口、期限和底层镜像摘要。选择 same、within、across、reverse 时参考 N80 宿主逻辑 CPU 的预定组合 2/2、2/1、2/5、5/2。实际放核以线程回执为准，其他平台需配置自己的布局。四线程组在上簇从 4 开始，避免越过在线范围。通过 --pages default 或 base 选择原始策略或当前匿名映射禁止大页。每个块只在同一开机内重复，独立实验单位仍为宿主开机。

`field.<role>.bracket` 对比整数与复制，bookend 对比复制与复制。独跑前后顺序相反，中间插入一次同跑。两个独跑速率较大者除以较小者再减一，超过 0.10 时拒绝该侧的归一化保留率。此阈值用作诊断敏感性控制，不是产品性能验收线。实际探针调度条件或目标 vCPU 绑定不匹配也拒绝。合格时共同窗速率下界除以两次独跑速率均值。观察量缺失必须连同失败原因一起分析。无时钟保证的重叠、失联的接收者或未清理的资源不能计分。启动回执丢失需等远端时限过后核对同一开机与同一路径的进程。

新 field 探针需与 xhb-node 位于同一私有目录，声明 field_probe 组件和双侧 field-v2 能力。部署方应在分配资源前冻结结束时刻 stop_epoch。文件类使用仅本次创建的目录，网络类还需在设备配置声明 host_data_ip、guest_data_ip、host_data_if 和 guest_data_if，并将两端以角色为键的地址字典与接口字典按此顺序组成数组，其规范编码摘要作为 data_link。执行检查每一侧的直连路由、接口及源地址。不得改用默认路由，不能用控制通道带宽计分。网络和图形执行前另核验实际可用性。

[附加工具输入](../tools/benchmarks/resident.lock) 与 [其他锁定源码](../tools/benchmarks/additional.lock) 不含二进制。fio 使用 psync、深度 1、8 MiB、4 KiB 和末尾同步。无系统共享内存的 Android 需启用上游 --disable-shm，选择单线程作业，两侧使用同一构建。fs_mark 逐次同步 32 个 4 KiB 文件。iperf3 为两秒单流 TCP，每秒 16000000 比特。netperf 测量 2048 对 64 字节请求响应，必须给 netserver 链接 [地址约束](../tools/benchmarks/netserver_pair.c)，使用 -Wl,--wrap=bind,--wrap=accept 并将该产物命名为 netserver-pair。常规 netserver 的数据端口可能监听全部地址，不能直接替换。所需摘要分别为 tool_netperf 与 tool_netserver_pair。CoreMark 使用固定 2K 工作集、自动校准、至少 10 秒和参考校验，仅在内部诊断中按原运行规则解释。

glmark2 仅适用已授权的 Linux 图形会话。需具备受信的 glmark2 可执行文件、同目录 glmark2-data 及其 SHA256SUMS 清单，组件为 tool_glmark2 与 gl_assets。若工作机只具备两个场景的原始输出，可执行 `xhyper-bench suite check-gl validation.log measurement.log` 复核，结果仅代表本机输出。两个场景是 build:duration=1:use-vbo=true 与 shading:duration=1:shading=gouraud，使用 --off-screen --size 640x360 --frame-end finish，验证组另加 --validate。保留驱动和渲染器警告。V10 自带 FFmpeg 使用 tool_ffmpeg。单独的渲染探针在两侧都命名为 render，分别校验 tool_render_host 和 tool_render_guest。

### 响应线程与施压核心

`suite compose wake-placement` 为两侧分别生成一个固定请求线程和响应线程的实验。先独立执行 2048 个 futex 往返，再让另一端每次复制 4096 MiB，循环复用 16 MiB 工作集。顺序为响应核、同簇邻核、同簇邻核、响应核，最后释放并复测。指定 across 时，Android 请求者与响应者固定在 2、5，复制在 5、6 之间切换。反向固定在 5、2，复制在 2、1 之间切换。投放完成后仍要查看 vCPU 的实际宿主核和迁核记录。

所有事件的 median、p99 取完整正式序列。joint_count、joint_median、joint_p99 只取确定双端共同时间内完整的往返或定时唤醒。suite analyze 还为有进度证据的旧混合组重建 joint 分布。相邻时刻不构成完整交集，未验证的步骤不计数，P99 至少 500 个事件。应同时报告共同窗口时长、计数、前后独跑、主线程和响应线程各自的等待。整批内压力可能已经结束，整批分布与共同区间分布应分列。

可用 `tools/benchmarks/build-resident.sh 输入缓存 新输出目录 aarch64` 从本机锁定源码构建附加程序。最后一个参数也可为 native。需要相应工具链、静态运行库、Autoconf、Automake 和标准构建工具。脚本只验证并使用本地缓存，不自动下载、安装或部署。每次按真实二进制摘要新建产物清单。具体编译器、配置与路径可能影响输出字节。
