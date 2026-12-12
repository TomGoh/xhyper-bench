# 测量、校准与离线报告

桌面 Guest 发出就绪通知后，首次桌面操作仍可能失败。报告需要给出达到各端点的次数、已测到的耗时，以及这些耗时代表哪些尝试。Python 控制端从完整导出重算这些结果。PD2508 桌面 Guest、QEMU Host-only 和 QEMU Secondary Linux 各自声明计时端点并按拓扑分组。冻结 ISO 是选用它的物理机计划的一项输入。

## 1. 分析输入和指标描述

报告按 `snapshot.json` 读取同一修订的 `plan.json`、`slots.jsonl`、`attempts.jsonl`、`operations.jsonl`、`events.jsonl`、`metrics.jsonl`、`checks.jsonl`、`evidence.jsonl` 及其 `SHA256SUMS`。先核验快照、证据散列及关联，再从**全部计划格**向左关联尝试和观测。相同导出重复输入只算一次。同一 `plan_id` 取已核验的最新完整快照，同修订内容冲突或修订归属不明时报告歧义。源端已登记的缺失记录按指标解释。导出后文件被替换或丢失属于快照完整性错误，依赖它的数值失去资格。 [执行与导出](execution.md)

计划格由 `plan_id, block_id, slot_id, variant_id, case_id`（及可选参数化实例标识 `instance_id`，缺省或显式为 `null` 时回退 `case_id`）确定。同一格的每次执行有独立 `attempt_id`、递增的 `attempt_no`，重试有 `retry_of`，并可记录真实的 `host_boot_id`、`guest_instance_id`、`actual_artifact_components` 与回执层检出的 `identity_issues`。发请求、收回执或做清理的 `operation_id` 指向所属尝试。指标引用生成它的事件、一个或多个操作及原始证据。短测、工具预热与正式窗口各有用途。首次回执可以同时证明通道有效和提供一个正式样本。

用例注册的指标描述随解析计划冻结，报告打印 `metric_id` 和 `metric_version`。下列字段是指标定义，现场结果只填写实际发生的值。

| 声明项 | 实现必须能回答的问题 |
| --- | --- |
| 角色、对象、窗口与端点 | 由谁在何处观察哪个对象？从哪个可关联的事件量到哪个事件？计时是否包含请求传输或轮询？触发依据、去重规则、时钟域和分辨率是什么？ |
| 单位、统计量、方向 | 使用规范单位，注明是次数、持续时间、累计量差、速率还是分位数。声明 `lower`、`higher` 或 `neutral`。单位换算、零值定义和合法取值范围由描述给出。 |
| 工作量与数据约束 | 声明输入或散列、预计和已完成工作量、分子分母、预热终点、有效采样窗口、工具及解析协议版本。计数器须能识别复位、回绕和采集丢失。 |
| 证据和资格 | 列出适用能力、必须核验的条件、确定性完成回执、允许的观测形式、部分数据可回答的问题，以及运行内和独立单元内的汇总规则。 |

例如，PD2508 的“请求到首次可验证桌面操作”要求同一管理请求、VM 实例、输入动作与反馈，而“Guest 关机通知到 crosvm 正常退出”要求指定进程的退出来源。QEMU 的“实际进程启动到 Host 首次有效应答”采用工作机观测时间及新鲜请求的回执。队列等待、Host 自报的工作耗时分别有自己的指标。fio 的 IOPS 使用实际完成 I/O 数和测量时间，P99 指明是完成延迟还是总延迟，附直方图或工具原始 JSON、实际深度和请求数。改变端点、直方图口径、分母、缓存阶段或工作量需要相应描述的新版本。 [用例目录](../workload-catalog.md) · [工具与端点资料](../../artifacts/reference/industry-and-tools.md)

## 2. 从运行事实产生观测

执行器提供 `start_state`、`observation_end`、`target_state`、`target_exit`、`cleanup_state`。解析器对每个已到达的阶段独立取证，并保存退出码或信号的报告者。控制端结束观察后 QEMU 仍可运行。关机操作结束后管理应用还可清理界面。表示这些事实的事件都须绑定到对应主体。Boot ID 与进程启动时刻、设备/网卡实例和请求标识用来辨别重复、过期或交错的日志。

指标行用 `attempt_id`、指标及版本、窗口和窗口内序号定位。每条记录返回 `observation_kind`、`value`、`lower`、`upper`、适用的边界开闭、`coverage`、`reason_code` 和 `evidence_refs`，并带单位、时钟与窗口或其引用。数值字段只接受精确整数（含超大 Python `int`，不经 `float` 强转以免 `OverflowError`）或有限浮点数，布尔值和字符串由类型校验拒绝；可选 `clock_domain` 必须为 `null` 或非空字符串。未知或不适用的数值用 JSON `null`。正式指标的 `evidence_refs` 必须至少包含一条测量证据路径，控制面生命周期/清理/恢复路径（`lifecycle.json`、`/cleanup/`、`/recovery/`）不能充当 `metric_evidence`。解析器版本、原始文件和行/字节范围可从证据引用追溯。

| `observation_kind` | 需要的证据 | 数值表示 |
| --- | --- | --- |
| `point` | 对应端点、对象、数据及其时钟精度已验证。例如同一时钟上的请求与有效回执，或在完整窗口内确实计得零次。 | `value=x`，保留精度。 |
| `interval` | 最后一次确认进程存在和第一次确认同一实例消失之类的相邻观测，或有已知误差上界的跨时钟映射。 | `lower=L, upper=U, value=null`。轮询消失通常属于 `(L,U]`。 |
| `right_censored` | 确证目标从起点至记录的时刻仍在运行，且端点在该范围内一直可观察、尚未发生。 | `lower=D, upper=null, value=null`，记录最大可证时刻、截止原因与开闭。 |
| `competing_event` | 达到端点前已证实另一件事使该端点对本实例不再可能，例如首个桌面动作前 VM 已崩溃。 | 目标耗时留空，引用竞争事件、时间或时间区间、退出来源。崩溃前已完成的其他分项仍可有值。 |
| `unknown` | 无法确认开始、通道失联、采集缺失、时钟关系不明或对象归属冲突。 | 数值及界限留空，记录具体原因和最后可证事实。 |

下面是一条合成的 `metrics.jsonl`。同一 Host 单调时钟下，事件 17 记录本次关机通知，事件 18、19 分别在 100 ms 和 200 ms 观察到原 crosvm 实例存在、已消失。`event_refs` 为该计划内的事件序号，`evidence_refs` 为证据索引中可核验的相对路径。

```jsonl
{"schema_version":1,"plan_id":"p1","block_id":"round-1","slot_id":"s1","attempt_id":"a1","operation_id":"op-stop1","variant_id":"xhyper","case_id":"pd2508.desktop-cycle","metric_id":"shutdown.crosvm_absence","metric_version":1,"role":"host","window":"shutdown_notice_to_absence","observation_index":0,"unit":"ms","clock_domain":"host.monotonic@boot7","observation_kind":"interval","value":null,"lower":100,"upper":200,"lower_closed":false,"upper_closed":true,"coverage":"complete","reason_code":"polled_transition","event_refs":[17,18,19],"evidence_refs":["attempts/a1/raw/host/observer.jsonl"]}
```

若首试和该指标的必需条件均已核验，报告行显示“xhyper，s1/a1，关机通知到进程消失 **(100, 200] ms**，观测完整，资格 `eligible`，退出码未知”。资格来自该窗口对应的 `checks.jsonl`，退出码来自 `attempts.jsonl` 的目标退出事实。读者可从同一行找到三个事件和原始观测。

`coverage=complete|partial|none` 表示实际覆盖了描述所要求的观察范围到何种程度。一次进程退出的完整轮询区间可以为 `complete`。一次中断的 fio 运行可对已封闭的小窗口给出数值，同时注明窗口、工作量和 `partial`。固定全程吞吐只接纳完成全程的样本。目标消失能界定退出时刻，真实退出码仍须来自父进程或管理器。若断线前有连续可靠观察，可以另报截至最后随访的界限，断线后的状态标为未知。

每个事件保留源时钟、启动实例、原始时间、观察者、精度及证据定位。控制端同一单调时钟两次收到事件所得的是**接收间隔**。若要估算不同源上的实际操作间隔，须有覆盖该窗口的对时锚点、偏移和漂移误差界。设起点映射到 `[sL,sU]`、终点映射到 `[eL,eU]`，保守持续时间为 `[eL−sU,eU−sL]`。已证先后关系且持续时间定义非负时可将下界收紧到零。若上界仍小于下界，则报告时序冲突。未校准的 Host、Guest、工作机时钟分别展示。同一实例重复打印的 ready 只贡献一次该阶段事件。 [时间与运行事实](../experiment-framework.md#事件时间与结果格式) · [删失和竞争事件资料](../../artifacts/reference/methodology.md#失败超时与观测扰动)

## 3. 校准短测与样本资格

每项短测声明角色、受测资源与作用域、执行时点、输入、预期回执、可检出的错误、可影响的指标及副作用。独占资源、应用并回读 Profile 后才采正式校准证据。测量首次状态时可在独立等价实例上预演并证明正式实例仍具备初态，也可预先布置采集，让首次真实操作同时给出回执和测量。文件预写、缓存预热、Guest 首启和 QEMU 首次应答均按实际消耗更新状态。关机前驻留须有明确的起点。若计划要求桌面动作回执后驻留 600 秒，未达到该回执的样本保留其实际终态。

| 检查对象 | 灵敏度验收 | 正式记录用途 |
| --- | --- | --- |
| 实际配置 | 以正确设置和逐项误配置验证读取器，例如只改 QEMU 进程的子 cgroup 配额、绑核，或切换加速方式。 | `checks.jsonl` 引用真实进程、祖先有效限制、读数及其适用窗口。只验证到控制 shell 的读数属于该 shell。 |
| 候选之外的环境 | 在同一作用域和资源条件下，以同产物 A/A 和独立重复估计小工作量墙时、CPU 时间、限流及波动。冻结校准带、重复数、误差与处理规则后，用已知扰动复核，例如仅在正式窗口中段引入竞争。 | 报告前、中、后可得的证据、校准规则版本及失效时段。无已验证量程的动态量作描述性记录。 |
| 被测路径及采集 | 每次请求携带新标识和预期输出。正确目标须触发预期事件，旧日志、命令回显、无结束标记和同名旧进程均应被识别为无效。再仅给候选路径增加可控延迟。 | 归属和正确性决定该端点是否得到测量。受控延迟应体现在候选的耗时中，外部环境检查维持原判。 |

计划给条件标记 `must_match`、`allowed_to_vary` 或 `record_only`，Profile 为每项设置声明 `enforcement`（`required`、`best_effort` 或 `record_only`）。分析器按**指标、Profile 所属角色和窗口**核对实际证据（核验行显式为 `null` 的 `metric_id`/`window` 视为通配；跨阶段碰撞窗 `preflight`/`runtime`/`collect` 参与测量核验，收尾窗 `restore` 不混入测量核验）：
- 所有 Profile `required` 设置即使未列入 `condition_policy` 也会独立复核；非 `best_effort`/`record_only` 键上报 `degraded` 判为冲突。
- `best_effort` 设置默认始终核验读回：若 `condition_policy` 显式设为 `allowed_to_vary`/`record_only`，不写入 `actual_conditions`（不拆组），仅将降级/未知/漂移记录于 `degraded_conditions`；否则只要读回为唯一有效实测值，无论是否发生降级均写入 `actual_conditions`（自动拆开如 `optimal` 与 `off` 等不同实测状态），缺读回/空值/无证据引用标为 `missing`（`undetermined`），运行期漂移冲突标为 `conflicts`（`ineligible`），绝不用共享字面量将未知或漂移样本合入同组。分组摘要以与行序无关的排序去重列表聚合 `degraded_conditions`，并附按变体统计的 `degraded_conditions_by_variant`。
- 必需身份（含声明 `host_boot`/`guest_instance` 时的真实 `host_boot_id`/`guest_instance_id`、当 `slot["artifact"]["components"]` 非空时强制核验 `actual_artifact_components` 存在且逐组件匹配 64 位小写十六进制 SHA-256——省略时记 `missing: "artifact_components"` 判 `undetermined`——以及回执层的 `identity_issues`）与条件均验证时，`eligibility` 为 `eligible`；已证实违反约定时为 `ineligible`，缺证、丢失或作用域不明时为 `undetermined`。`observation_end` 为 `interrupted`/`observer_lost`（`interrupted_attempt`）及 `cleanup_state == "partial"`（`partial_cleanup`）的受污染样本同样排入 `exclusions`，只留档不计分。候选引起的频率、实际页组成或资源开销本身就可以是结果；事先规定的比较条件决定资格，变慢的合格样本照常收录。原值、资格与原因均可追查。 [Profile 与公平性检查](../platform-profiles.md) · [平台取证](adapters.md)

## 4. 配对、多版本与独立重复

1. **先按语义分组。** 签名包含场景/拓扑、执行与观察角色、用例及指标语义版本、参数和工作量、端点与时钟、预热/首次/驻留类别、正式或诊断观测配置，以及本指标的必要实际条件。允许变化的字段逐项列给读者。只有通过这些条件的合格行进入相应比较。未配对行、未知行和未测得的计划格均出现在覆盖表。
2. **确定独立单元。** 场景、计划和指标可声明四类顶层独立重复单元（`independent_unit`）：`block`（新计划默认）、`host_boot`、`guest_instance` 与 `target`（历史快照默认）。每层记录可核对的真实身份及实得数量；声明 `host_boot`/`guest_instance` 但缺失对应 `host_boot_id`/`guest_instance_id` 时记为 `undetermined` 并排除汇总，绝不以 `block_id` 或 `attempt_id` 伪造。配对模式下先按 `(block_id, actual_target_id)` 配对，再按顶层独立单元折叠；对 `host_boot`/`guest_instance`，同目标上共享任一真实启动/实例标识（含单侧复用或跨侧共享）的配对区组自动并簇，保证 `independent_units` 永不超过任一侧真实独立启动/实例数的最小值。一台机器两次 Host 启动、每次三个 Guest、每个 Guest 跑两次 fio，层级数为 1、2、6、12；推广到其他机器时独立设备数仍为 1。
3. **先汇总单元内部。** 每次工具运行按描述给出一个分项值，单元格与内层观测按 `(block_id, actual_target_id)` 与 `(observation_index, attempt_id)` 稳定排序后按声明规则汇总（默认取中位数），消除输入行序依赖。各独立单元等权。P95/P99 需声明单轮请求数、分位数算法/直方图边界、预定最低覆盖和超时数。单轮 P99 的跨轮中位数可单列。整体请求分位数须从同尺度、同负载且计数完整的原始分布重新计算。固定到达率负载还记录计划、实际发送与积压请求，防止客户端在停顿时漏记长延迟。
4. **在预定关系与作用域内比较。** `pairing=paired` 时在同一 `block_id`、同一真实目标上匹配候选和所选参考，使用每格获授权且无排除原因的首试。独立单元内如有多个区组，先求各区组内的差，再合并到独立层。`pairing=independent` 时两边各按自己的独立单元汇总；单机在非 `target` 单元且重复单元互不重叠时允许独立比较，并显式标为 `within_machine_unpaired_order_confounded`（非双机硬件混淆）。报告始终输出 `inference_scope`（`unavailable`、`within_machine`、`within_observed_devices`、`across_machines`、`within_device_pair_confounded`、`within_machine_unpaired_order_confounded`、`mixed_target_count_confounded`）与 `device_confounded` 标志：仅在按 `target` 聚合且多台机器时宣称 `across_machines`，2 台机器的 `block`/`host_boot` 汇总标为 `within_observed_devices`，两台固定安装对照标为 `within_device_pair_confounded`（`device_confounded=true`）。
5. **任选报告视角。** 单版给出原值、IQR、极差与经验噪声地板 `noise_floor`（仅在 `ratio_scale=true` 且中位数为正时输出相对噪声百分比）；配对比较同时输出 `paired_diff_noise_floor`。选择某一版作参考时产生对应差值。每一对显示共同区组、合格数、缺失数及原因；配对模式遇到任一区间观测或非正参考值时将 `relative_percent` 置空，避免有偏子集统计。

对点值，配对效应为各独立单元内 `候选−参考` 的中位数，相对变化先在单元内算 `100 × (候选/参考−1)` 再取中位数。独立组效应为两组单元中位数之差，相对变化用两组中位数之比换算。相对值限于 `ratio_scale=true` 且参考值严格大于零的尺度。报告保留绝对差值，并标出相对变化的有效分母和缺失原因。方向标记解释正负，单位保持原口径。

区间观测 `C=[cL,cU]`、`R=[rL,rU]` 的差可界定在 `[cL−rU,cU−rL]`。多对完整有限界可分别对下界和上界取中位数，注明这是**测量界限**。右删失、竞争终态、未知和部分结果各列数量、可证事实及随访界限。仅完成者的耗时明确标注条件和分母。

不确定度同时支持精确二项符号区间与三层确定性分层非参数自助法（Hierarchical Bootstrap，2000 次重采样，按 `top_unit → 成对/独立单元格 → 单元格内原始点读数` 重采样，配对模式始终保持区组配对）：
- **精确符号区间（`sign_95pct_interval`）**：将 `n` 个独立单元效应排序为 `d(1)…d(n)`，取满足 `2 × P[Binomial(n,0.5) ≤ k−1] ≤ α` 的最大正整数 `k`，双侧 95%（`α=0.05`，配对 `n ≥ 6`）的保守区间为 `[d(k), d(n−k+1)]`；独立组（每组 `≥ 7`）每组取 97.5% 符号区间再做端点相减。
- **分层自助法与小样本保护**：配对模式仅在 `n ≥ 6`、独立模式仅在双组均 `≥ 7`（与精确双侧 97.5% 符号区间门槛对齐）时输出 `bootstrap_95pct_interval` 与 `relative_bootstrap_95pct_interval`；当配对 `3 ≤ n ≤ 5` 时只输出探索性区间 `exploratory_bootstrap_interval` 与 `nominal_coverage_warning="small_sample_under_coverage"`，当独立 `3 ≤ min(nc, nr) ≤ 6` 时只输出 `exploratory_bootstrap_interval` 与 `nominal_coverage_warning="independent_small_sample_under_coverage"`，绝不将小样本自助区间误标为 `95pct` 主区间（`bootstrap_95pct_interval` 与 `median_95pct_interval` 均为 `null`）。当 `relative_bootstrap_95pct_interval` 为 `null` 时，同时透出可定位的 `relative_interval_reason`（如 `ratio_scale_not_declared`、`interval_observations_present`、`non_positive_reference_sample`、`insufficient_independent_units` 或 `no_eligible_effect`）。
- **保守主区间（`median_95pct_interval`）**：当 `sign_95pct_interval` 可用时优先采用之；若存在内层多观测方差且 `bootstrap_95pct_interval` 在任一侧宽于 `sign_95pct_interval`，则取保守并集包络 `[min(sign_lo, boot_lo), max(sign_hi, boot_hi)]`，保证主区间任一端点均不窄于精确符号区间。 [分层重复与效应大小](../../artifacts/reference/methodology.md#重复与效应大小)

## 5. 重试分母、跨计划与结果展示

用例事先给出完成条件，例如“在声明期限内首次桌面动作得到正确回执”。每次尝试对一个条件最多贡献一次。报告打印分子（`completed`）、分母（`denominator`）、比例（`fraction`）、待确认数（`pending`）、中断数（`interrupted`，如控制端崩溃或收集异常）及已知目标未完成数（`not_completed`，仅反映目标失败、超时或前置不满足）。分母为零时比例留空。进行中的快照注明修订及观察时间，已证完成比例是截至该时点、对当前分母的下界。

| 读者要回答的问题 | 分母 | 分子 |
| --- | --- | --- |
| 计划格首试完成了多少？ | 全部预定格，含尚未开始及前置检查未满足的格 | 获授权的首次尝试（`attempt_no=1`）已证满足条件的格 |
| 实际登记的尝试有多少完成？ | 全部登记尝试，含重试、未能启动、启动状态未知及未获授权的池派发 | 每个已证满足条件的尝试，附授权状态 |
| 执行计划内允许的重试后完成了多少格？ | 全部预定格 | 至少一次已获授权的尝试满足条件的格 |

同时给出计划数、已证启动/未启动/启动未知数、各阶段达到数、超时、提前退出、基础设施中断、退出码来源、清理结果、尝试数及额外成本。全部登记尝试中单列未授权派发的数量与实际效果。默认性能分布与差值使用已授权首试的合格观测。加入重试的描述须标出选择条件和分母。若需要“已证启动后完成率”，在已证启动集合内另列分子与分母。重试保留原尝试，恢复同一操作的回执只记一次。

跨计划趋势（`trend` 与 `format_trend_markdown`）先预扫全部输入计划的冻结计划格以判定多实例核心语义（凡任一计划内同一核心语义出现多个 `instance_id`，所有计划统一按 `instance_id` 拆轨，即便部分计划在某实例上采集前失败导致缺指标行也不会跨实例求差或产生重复点，确保每条序列内 `(plan_id, variant_id)` 至多一点），再按完整语义键对齐场景、分析集、观测器、实测条件、适配器、角色、用例及摘要、参数、`timeout_s`、指标定义与单位、时钟类型、独立单元、方向与尺度，并按真实 UTC `datetime` 排序（优先最新执行/回执事件，缺时间置后并标 `timestamp_missing`）。在各自 `variant_id` 轨道内分别计算较上一版差值（遇区间点、无值点重置前值，任一相邻点缺失时间戳或时间戳打平 `timestamp_tied=true` 时均不计算 `delta_vs_previous`，禁止跨变体或跨实例相减），条件拆组时不向无关组注入幽灵失败点；二阶段回收无指标计划格时严格区分待定/未启动格（`pending` / `unstarted`）与真正采集前失败（`failed_before_metrics=true`），均保留趋势点并附首试完成率、待定/未启动格数、删失/崩溃计数、`target_ids` 与 `extension_drifts`。参考校验与单计划 `report` 一致：未命中报错，同名参考指向不同产物时返回 `ambiguous_reference` 与候选列表，要求改用 `plan_id/variant_id` 或唯一产物摘要前缀消除歧义。同一产物有多个 A/A 别名时保留各自的格与尝试。

报告同时在单计划与跨计划输出中透出 `extension_drifts` 审计记录，提供覆盖表、逐尝试原值与证据、分组和排除理由、独立层级数量、每个对照的差及不确定性。每份输出注明计划/修订、数据与规则版本、分析条件、估计量、参考身份和原始记录位置。正确性回执用于判定工作是否完成，性能部分输出数值与不确定性。追查差异时用相同轻量观测的正式轮给出幅度，再用 `analysis_set=diagnostic` 的记录检查事件、丢失数与观测扰动。

两套已安装产品的差值描述整栈。指定提交对照可关联到经证实变化的组件集合，进一步定位机制需要同条件的单因素检查或对照。一个 vCPU 运行调用可能同时包含 Guest 执行和等待。`ShmemPmdMapped` 描述 Host 用户态映射。重叠回收阶段按时间并集计算，同一批页按可识别范围去重。QEMU 外层时间、模拟指令推进和实机时间各自保留原单位与范围。 [分层测量研究](../../artifacts/reference/academic.md#arm-虚拟化) · [观测扰动与页组成](../../artifacts/reference/methodology.md#失败超时与观测扰动)

## 6. 可重放的验收例

以下输入是解析器和报告器的验收条件。表内构造的数值仅用于设计夹具。

| 输入 | 必须得到的结果 |
| --- | --- |
| 区组一有 A=100、B=101，区组二有 C=11、B=10，选择 B 作参考。 | A−B 为 −1，C−B 为 +1，各用 1 对。单版仍出原值，切换参考时重新选择具备双方的区组。 |
| 5 格首试 1 次完成，另 4 格各重试一次且完成。 | 首试为 1/5，全部尝试为 5/9，最终为 5/5。首试耗时只含 1 个完成样本。 |
| A 的轮询退出在 [100,200] ms，B 在 [130,150] ms。 | B−A 的测量界限为 [−70,+50] ms，方向未定。单看 PID 消失时退出码留空。 |
| 首轮目标活到截止 60 s 且始终未就绪，第二轮 45 s 前断线，第三轮就绪前确认目标崩溃。 | 依次得到右删失、截止状态未知、竞争事件，均保留可证阶段。单独的零次错误读数仍为数值 0。 |
| 插入上一轮 ready、同名 TAP、串口命令回显，再重放同一 VM 多次 ready 后退出码 33，以及另一次正常退出码 0 后管理应用打印 force cleanup。 | 首轮只记一个对应实例的 ready，桌面完成按动作证据判定。第二轮保留目标正常退出与管理应用的后续清理。 [实际启动记录](../../../docs/artifacts/kylin100-compare-20261208-board18/first-start.log) · [实际关机记录](../../../docs/artifacts/kylin100-compare-20261208-board18/guest-poweroff-logcat.txt) |
| 第一组只采集外层 shell 配额，待测进程配额未知，另一组只改变候选工作耗时。 | 前者保留原值并令依赖有效配额的比较为 `undetermined`，未知值无法连接两个条件组。后者环境符合时照常报告耗时增加。 |
| 快速版本 20 s 就绪、慢速版本 120 s 就绪，均于进程创建后 600 s 关机。两者各做一次预演。 | 就绪后驻留分别为 580 s、480 s。需要等量就绪后驻留的对照缺条件。预演已消耗相同实例的首次机会。 |
| 单次 fio 有百万次请求，且两计划一份为正式轻量观测、一份打开诊断跟踪。 | 本轮可有 I/O 尾部分布，独立工具运行数为 1。两份样本各自展示，跨轮不确定性列出独立重复缺口。 |

Starry 在提交 `8edecd333e64076cf132ed7d4af20d0642a237fd` 的实现校验用例身份、架构和有限数值，fio 解析还核对实际选项、完成量及延迟单位。本设计沿用这些校验，并为缺样、区间、运行中断与重试保留上述结果形式。对应的 Python 报告可以单独依赖完整导出进行验收。 [结果校验源码](../../../../xkernel-workspace/starry-test-harness/src/results.rs#L220) · [fio 解析器](../../../../xkernel-workspace/starry-test-harness/tests/fio/parse_daily.py#L62) · [本仓库设计审计](../../artifacts/reviews/2026-12-09-astra-audit.md)
