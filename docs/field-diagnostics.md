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

这是独立的现场采集协议与离线复算入口，尚未纳入常规调度器的自动部署。调用方负责独占、验证设备和二进制摘要、临时目录、进程看护、事后清理。配置不写入公共负载。当前实现要求 4 KiB 页、逻辑 CPU 0–7 范围内的有效核心，具体选择由 Profile 确定。普通 xhb-node 的参数与回执不变。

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
