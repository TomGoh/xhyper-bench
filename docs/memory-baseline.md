# 公共内存负载、独立开机与证据复算

[交互判定与导入](android-evidence.md)规定四步和六步交互的证据、版本兼容和资源回收条件。

[负载目录](workload-catalog.md)规定跨平台测量目标。[Android 接入](android.md)提供传输和身份校验，[D52](profiles/d52.md)与 [OpenHarmony](profiles/openharmony.md)分别规定平台和完整系统的资格。所有新用例都走已有注册表、原生探针、执行器、导出和报告。旧版四项内存套件仍按原清单运行。计算、存储、网络与图形可以沿用计时、独立重复和分指标证据规则。

## 单端计量

[参数和复算](../xhyper_bench/workloads/probes.py)与[原生实现](../probes/linux/memory.c)使用同一参数顺序。公共用例以 `host.memory.` 为前缀，Android 侧可换成 `android.host.memory.`、`android.primary.memory.`、`android.guest.memory.`。工作集为 64 至 32768 KiB 的二次幂，默认 8192 KiB。预热 0 至 8 轮，默认 1 轮。正式重复 1 至 256 轮，默认 5 轮。每次都保留单调时钟原始纳秒数。普通页用 MADV_NOHUGEPAGE，另记系统透明大页设置。无全局缓存清理或频率控制，必须按工作集、页策略、核和负载条件分组。预热后可能命中缓存，不能直接推断外部内存带宽。

| 后缀 | 一次计时包含什么 | 核验与汇总 |
|---|---|---|
| copy | 预触两个等长缓冲区后连续 memcpy，passes 默认 4，可选 1 至 64，每样本至多复制 256 MiB | 计时外改变目的哨兵，每遍有编译器内存屏障。逐字节对比并重算加权和。单轮有效字节为 size_kib × 1024 × passes，逐轮求 B/s 后取中位数，读取和写入只计一次 |
| dependent | 固定种子打乱 64 字节间隔的节点，后一次地址依赖本次读值。默认种子 42，范围 1 至 4294967295 | 先验单环与索引和。整圈访问至少 65536 次，易失读取，游标必须回到起点。按实际访问次数归一为 ns/access |
| cow | memfd 私有视图预读后逐页写一个字节 | 核对新值、相邻字节和源视图不变，计 ns/page |
| shared | 同一 memfd 的两个共享视图，预读后逐页写一个字节 | 核对源视图可见性和相邻字节，随后还原。计 ns/page |
| refault | 局部 MADV_DONTNEED 后逐页重写一个字节 | 核对新值和相邻字节零填充。计 ns/page，不能证明全机回收或 CMA 压力 |

单次报告前验证实测页长、工作量、校验和、参数、计数和正耗时。保留原始失败和清理记录。复制的字节数是工作量检查，不能用于带宽效应检验。三种逐页负载只核验采样字节，不代表整页搬运。

## 从校准到交叉实验

下面仅生成离线计划。示例中的合成清单强制进入诊断组。原有无 baseline 参数的计划仍可探索，不满足本节的独立冷启动要求。

```sh
python -m xhyper_bench.android.campaign examples/android/inventory.example.json \
  examples/android/cold-series.json > cold-author.json
xhyper-bench --plugin builtin:android plan cold-author.json \
  --inventory examples/android/inventory.example.json --out cold-frozen.json
```

1. 先用短试跑核对两端校时与各工作量的真实覆盖。用 `python -m xhyper_bench.android.calibration` 检查逐窗口资格。每个端点各自做前后多次往返，把 500 ppm 漂移保护和时间戳精度计入偏移区间。按最坏边界要求对端驻留覆盖整个正式窗口，施压时至少两个严格落在窗口内的进度点，最大空档 20 ms。实际核、迁核读数和 vCPU 固定范围不满足时不能作物理竞争归因。进度只证明定义的采样密度，不能推定每一纳秒都在运行。
2. 单次 mapping 分开判定映射、首写和解除映射。mmap-batch 的计时只含批内连续建立映射，不触页，逐次时间另存。批次通过不能证明每个操作独立通过。按工作量、角色和平台冻结通过校准的参数。自适应选取仅在正式样本前完成。时钟区间不相交或进度不足的窗口保留原样，不能扩大阈值。
3. [排程器](../xhyper_bench/android/campaign.py)按传入版本顺序轮转 ABC、BCA、CAB。每版每区组一个独立开机，开机内按种子打乱缺席、空闲、施压三个状态，每状态重复同一组用例至少两轮。反向只允许宿主空闲与施压，按版本独立生成。不同系统和入口分别立组。冻结作者计划和展开结果。设备就绪由外部交接，排程器不负责切换镜像、启动虚拟机或重启。
4. `kind=device` 需要实际目标、带提交和全部组件摘要的清单、实测核拓扑、在线与有效核、页策略、压力、电源、亮屏、常亮设置、温度和开机时长范围。温度来自电池，单位为毫摄氏度，不能替代芯片温度。无 Guest 时也冻结后续使用的组件。完整系统还要固定前端 APK。实机运行前后重读版本、开机标识、模块、污染位、环境和两端探针。要求空模块列表、污染掩码 0x3000 为零。身份与条件不明时停止准入。
5. 私有设备连接配置另加 `cold_record`、`release_manifest` 和 `calibration` 三个公开 JSON 凭据的路径。后两者的原始字节摘要先写入策略。发布清单须完整重现 images、conditions 和 releases。校准记录须有同一 batch_id、source=device_measured、verified_cases 数组，每项包含 case_id 与展开后去掉 baseline 的 parameters。先完成探索性校准，随后冻结凭据。冷启动记录含 block_id、batch_id、kernel、boot_id、cold_boot=true、kind，须与独立电源记录和实际开机一致。launch_record.conditions 含条件读数、boot_sha256、cold_record_sha256、runtime_load_verified，双端补 guest_instance 和 vcpu_count。只放允许导出的信息。框架保存并校验凭据，冷启动和固件实际加载的真实性仍依赖独立采集方。摘要一致不能代替上电证据。
6. 使用已有 export、report 与 android.contrasts 复算。计分时从 measurement.json 重建操作令牌、身份、角色、单位、时钟域和可用窗口，并核对每项指标及清理。移走快照也能验算。缺证、错实例、同一次启动伪装多次、一个版本区组拆成多次启动、清理未确认时拒绝相应结果。

## 统计与停测

[统计函数](../xhyper_bench/reporting/replication.py)按实际宿主 boot_id 汇总开机内中位数，报告的 cold_boot_groups 只将同一协议、同一区组且双方完整的开机配对。记录候选减参考的绝对差和相对差中位数，零基数不报百分比。干扰另看同版空闲减缺席、施压减空闲和这些差值的版本间变化。区分越大越好与越小越好。失败率的分母为已执行且支持的尝试，另列未执行、跳过、缺失、超时和预期失败，不能只选成功轮给出稳定性结论。

定量尾部取最近秩，P95 至少 100 个同口径样本，P99 至少 500 个。timing_distributions 按已通过准入的单次尝试和子指标列出窗口耗时，批内分布只能描述这些批次。先对每版做同版重复，用互不重用的相邻开机对估计对数比标准差。给定目标相对变化 d，双侧 5% 和 80% 把握度的正态近似建议配对数为 ceil(((1.96+0.842) × 标准差 / log(1+d))²)，至少 6 对。少于 3 对不估计。该近似用于排期，不能保证符号检验的把握度。报告另列非零配对双侧精确符号检验，少于 6 个非零对标记样本不足。未显著不能证明等效，正式准入前另订主指标、等效界限和多重比较规则。

## 普通迁移和长期锁页诊断

四个诊断只在 host-only 的 diagnostic 分组运行。[实现](../probes/linux/pin.c)限制为自有映射和至多 256 页。普通迁移先查每页源节点，再以非空目标数组请求不同节点，逐页比对返回状态、最终节点和数据。单节点、ENOSYS、无权限等标为不可用。失败请求、迁移不全、内容错误分别保留。实际逐页位置变化能证明普通迁移，不能推断长期锁页或重试。

uring-fixed 以固定缓冲区写入本轮私有文件并比较读回数据。memfd-concurrent 两个线程各持一个环，在两个注册都返回后、任一注销之前采集 VmPin。该值为进程总量，两条记录不可相加。分别报告两个环同时持有、注册调用时间交集、内容、注册与释放耗时及残留。pin-longterm 使用全局 gup_test，必须有专属能力与独占窗口。VmPin 恢复只说明该进程的对应记账恢复。隔离页、未归还引用和其它残留仍需单独证据。

[内核追踪复核](../xhyper_bench/android/pin_trace.py)仅接受同次开机、同操作、同线程、同一注册窗口内成对的 longterm_pin 事件。迁移进入、页成功、重试次数各自判断。无事件不能证伪，系统总计数和 mlock 不能代替逐请求事件。CMA、透明大页、普通非目标原因和预期失败组独立于干净开机的性能基线。

## 外部导入与独立复算

```sh
python -m xhyper_bench.reporting.imported import records.jsonl evidence-root bundle --manifest bindings.json
python -m xhyper_bench.reporting.imported replay bundle
```

输入只读，目标必须不存在。导入封装已校验的相对路径文件、原行数据、独立清单、逐行判定和分组结果。复算重验文件摘要及判定。离线模型、历史复算、诊断模块和合成样本只留审计记录。schema 1 和接口 1.0.0 仅用于审计。schema 2 的接口 1.1.0 按项验证，缺清单的记录没有正式分数。归档摘要必须另外保管，不能从可一起改写的摘要文件建立来源信任。

- 受信清单的 operations 给出有序操作列表，tail 给出末条标识，bindings 按 operation_id 绑定批次、轮次、用例、实例、开机标识、完整提交与 boot 和内核摘要、conditions。重复、漏项、错尾、重排和同开机跨轮冒充独立重复会被拦截。仅 clean_boot 且 device_measured 的首次尝试有资格。
- 具名证据使用 evidence_map，可省略旧的单条 evidence。逐字段记录文件范围与跨轮问题，空文件保留原件，不能证明存在第一行。带日期的 archived_YYYYMMDD 只做审计。批量宿主记录核对导出分位数是否齐全且有序，正式尾部仍按原始样本数判断。诊断 CMA 锁页调用的正返回值须与请求页数一致。正式计分的补充证据同样使用 evidence_map，逐字段指向 file、sha256、从 1 起的 line 或 line_start 与 line_end。计分字段要求一行独立 JSON 事件，复现 operation_id、batch_id、round_id、attempt_index、boot_id、kernel、boot_sha256、frontend_group、instance、case、source、provenance，并携带 field、value、unit。核对前后环境、清理和分单位残留。墙钟单调时间与进程 CPU 时间分开，时间单位 ns。触页数另核写入总字节和每页采样字节数。请求路径另需 request_id、scope=per_request、evidence_tier 与对应 calls、migrated_pages 或 retries 正计数。只接收已独立采集的事件，禁止用导出声明反填。
- 启动、退出、桌面和内容分别判定。桌面要求原始 PNG、独立判定结果及其规范化 JSON 摘要 desktop_judge_sha256，并复核绑定实例、前端、帧号、时序、焦点、输入来源、返回值和 Guest 前台。缺任一步或只有辅助唤醒、Guest 注入时不能报告自然路径通过。前端校验集中在[桌面证据模块](../xhyper_bench/reporting/desktop.py)。[导入测试](../tests/android/test_memory_baseline.py)给出最小事件和清单结构。
