# 离线报告的可比性判定与统计口径

输入是一份或多份导出快照，输出是包含原值、核验依据、覆盖率、扩展漂移记录及分项效果的字典。报告分别给出计划的实际执行量，列出具有可比条件的读数，并估算合格独立单元上的差异。一次重试成功可以提高计划格最终完成率，同时保留原首试的数据及原因。

## `xhyper_bench.reporting`

公开入口提供 `report(directories, reference=None)`、`trend(directories, reference=None)` 与 `format_trend_markdown(report_data)`，只接收快照路径（或趋势字典）和可选的参考标识。单变体计划可以独立归档。要比较多个变体，先在同一计划中声明它们，采集后再指定参考。在同一计划内有多个候选时，每个候选分别与参考比较；传入不同计划时，`report` 按计划分别呈现，`trend` 按语义签名对齐跨计划序列。包也兼容导入 `read_snapshot` 和 `export_snapshot`；离线读报告只依赖读端及计算模块。[包入口](../../xhyper_bench/reporting/__init__.py) · [离线依赖隔离测试](../../tests/test_reporting.py)

## `xhyper_bench.reporting.analysis`

入口先逐目录做完整性校验，并按计划选择最新修订。参考可写成变体名或 `plan_id/variant_id`。未找到指定参考时会报告错误。同名参考跨计划匹配时，只有各参考绑定都提供相同产物摘要才能沿用该名字；否则返回 `ambiguous_reference`、候选及空的计划列表，用户可用全限定名消除歧义。多个计划通过这一检查后，各自内部计算效果，彼此的区组和观测仍分别统计。[报告组织](../../xhyper_bench/reporting/analysis.py) · [快照选择](../../xhyper_bench/export/reader.py)

单个计划的合法比较方式为 `paired` 和 `independent`。分析层按指标表顺序收集观测，把签名编码为规范 JSON 字节作为分组键，再按签名排序输出。`coverage`、`variant_coverage`、`extension_drifts`、`observations`、`checks`、`attempts` 和 `groups` 共存于结果中，读者可以由估计值追查原始测量、未纳入原因、运行期扩展漂移及使用的修订。外层的 `analysis_rules_version`、`selection`、`independent_unit`、`uncertainty_method` 和估计器名称明确解释当前报告按什么口径生成。[参考歧义与重复修订测试](../../tests/test_reporting.py)

## `xhyper_bench.reporting.observations`

分类器先索引计划格和尝试，按尝试组织核验行，并从 `conflicts_with_path` 收集发生冲突的两端路径。它逐行校验点值、测量区间、右删失、竞争事件和未知五种数值形态（支持任意精度 Python `int` 如 `10**400` 而不触发 `OverflowError`），并校验 `clock_domain` 必须为 `None` 或非空字符串。历史快照的空上下界可省略。无效数值形态或非法 `clock_domain` 会使报告抛 `ValueError`；具有合法形态的删失、冲突和缺失样本仍出现在观测表中。[数值规则](../../xhyper_bench/measurements.py) · [分类实现](../../xhyper_bench/reporting/observations.py)

对于 `must_match` 条件与计划格的 Profile 设置，核验行须与条件名、Profile 所属角色（未声明于 Profile 时回退键名前缀）、指标和窗口相符；核验行中显式为 `null` 的 `metric_id`/`window` 视为全局通配，测量阶段冲突拆分窗（`preflight` / `runtime` / `collect`）参与测量核验，收尾窗 `restore` 不混入测量核验。可用的行要有可解析的实测值及无冲突证据引用，状态须为 `verified`、`match`、`pass`（缺省按 `verified`）；仅当该键在 Profile 中声明为 `best_effort` 或 `record_only` 时才允许 `degraded` 状态，否则 `degraded` 归入冲突。对于 Profile `best_effort` 设置：若 `condition_policy` 显式设为 `allowed_to_vary` 或 `record_only`，则不写入 `actual_conditions`（不拆组），仅将降级/未知/漂移记入 `degraded_conditions`；否则默认始终核验读回，唯一有效实测值无论是否降级一律写入 `signature["actual_conditions"]`（自动拆开如 `optimal` 与 `off` 等不同实测状态），缺读回/空值/无证据引用记入 `missing`（`undetermined`），运行期漂移冲突记入 `conflicts`（`ineligible`），绝不用共享字面量连接无关样本。所有 Profile `required` 设置即使未列入 `condition_policy` 也会独立核验。

接下来核对指标自身的证据引用（控制面路径 `lifecycle.json`、`/cleanup/`、`/recovery/` 不能充当 `metric_evidence`）、实际目标与计划绑定、实际产物摘要与预期摘要（当 `slot["artifact"]["components"]` 非空时强制核验 `actual_artifact_components` 存在且逐组件匹配 64 位小写十六进制 SHA-256；省略时记 `missing: "artifact_components"` 判 `undetermined`，格式不符或摘要不匹配判 `ineligible`）、回执层记录的 `attempt["identity_issues"]`（如被清洗置空的 `invalid_actual_artifact_components` 等一律记入冲突）、指标定义及单位、角色、窗口，以及声明为 `host_boot` / `guest_instance` 时对应的真实 `host_boot_id` / `guest_instance_id`（缺失时标为 `undetermined` 而绝不回退伪造）。已知矛盾得到 `ineligible`，无矛盾但证据不足得到 `undetermined`，其余得到 `eligible`。`exclusions` 在这些原因之外，还记录非授权首试、受污染中断（`observation_end` 为 `interrupted` 或 `observer_lost`）、部分清理（`cleanup_state == "partial"`）、独立单元或聚合方式不受支持、覆盖不完整，以及删失等不参加差值估计的原因。估计器判断是否纳入的条件是 `exclusions` 为空。

签名含场景、分析集、观测器、条件实测值、指标定义、声明的独立单元、实例标识 `instance_id`（缺省或显式为 `null` 时回退 `case_id`）、适配器、用例及版本、参数、角色、用例摘要、时限、指标名及版本、窗口、角色、单位、时钟类型。`clock_domain` 中第一个 `@` 之前的部分定义时钟类型。实际目标身份及启动/实例标识参与后续配对或分组折叠。[条件缺失、证据冲突和身份不符测试](../../tests/test_reporting.py)

## `xhyper_bench.reporting.coverage`

覆盖率回答运行结果是否完整。每个口径同时给出完成数 `completed`、分母 `denominator`、比例 `fraction`、待定数 `pending`、中断数 `interrupted` 和已知未完成数 `not_completed`，分母为零时比例是 `null`。全计划和各变体都采用同样的口径。[覆盖率实现](../../xhyper_bench/reporting/coverage.py)

| 报告项 | 分母 | 计入完成的条件 |
| --- | --- | --- |
| `first_attempt` | 所有计划格 | 该格获得授权的第 1 次尝试记录了完成。 |
| `all_attempts` | 所有已登记尝试 | 该尝试记录了完成。额外和未授权尝试同样计入本分母，并单列未授权数量。 |
| `after_retries` | 所有计划格 | 该格至少一次获得授权的尝试已完成。 |

尝试尚未完成且观测末端缺失或为 `observer_lost` 时属于 `pending`；观测末端为 `interrupted`（如控制端崩溃或收集异常）时单列于 `interrupted`，不与目标侧真实失败/超时/前置不满足（`not_completed`）混为一谈。首试口径还将尚无尝试、仍可运行的格列为待定；重试后口径会检查格能否继续执行以及已有授权尝试是否仍待定或以中断告终。`unstarted_slots` 统计没有尝试记录的格。每格的 `expected_metrics` 以指标名列出所有已记录观测行的数量，以及可以纳入授权首试集合的行数。[重试、未启动格及中断覆盖率测试](../../tests/test_reporting.py)

## `xhyper_bench.reporting.estimators` 与 `trends`

估计器支持四种顶层独立重复单元（`independent_unit`）：`block`（新计划默认）、`host_boot`、`guest_instance` 与 `target`（兼容未声明该字段的历史快照）。在配对模式下，先按 `(block_id, actual_target_id)` 做差，再折叠到声明的顶层独立单元；对 `host_boot` / `guest_instance`，同目标上共享任一真实启动/实例标识的配对区组会合并到同一独立簇，保证 `independent_units` 永不超过任一侧真实独立启动/实例数的最小值。各变体汇总同时报告中位数、`iqr`、极差、实际目标数 `distinct_targets`、独立单元数 `independent_units` 与经验噪声地板 `noise_floor`（仅在 `ratio_scale=True` 且中位数为正时报告相对噪声百分比）；配对比较同时输出 `paired_diff_noise_floor`，并在存在任一区间或非正参考值时将 `relative_percent` 置空以保持口径一致。 [估计器实现](../../xhyper_bench/reporting/estimators.py)

**多层分层自助法、小样本保护与作用域标注。** 参考 Kalibera & Jones，自助法按 `top_unit → 成对/独立单元格 → 单元格内原始点读数` 三层执行确定性重采样（单元格与内层读数按键与 `observation_index` 稳定排序，消除输入行序依赖）。分组摘要以排序去重列表聚合 `degraded_conditions`（与行序无关）并附按变体计数的 `degraded_conditions_by_variant`。为避免小样本严重欠覆盖：
- 当配对独立单元数在 `3..5` 时，仅输出 `exploratory_bootstrap_interval` 与 `nominal_coverage_warning="small_sample_under_coverage"`；当独立模式 `3 <= min(nc, nr) <= 6` 时，仅输出 `exploratory_bootstrap_interval` 与 `nominal_coverage_warning="independent_small_sample_under_coverage"`，两者的 `bootstrap_95pct_interval` 与 `median_95pct_interval` 均保持 `null`；
- 当配对 `n >= 6` 或独立双组均 `>= 7` 时输出 `bootstrap_95pct_interval` 与精确二项符号区间 `sign_95pct_interval`；`median_95pct_interval` 优先选用保守的 `sign_95pct_interval`，若内层多观测离散令 `bootstrap_95pct_interval` 在任一侧更宽，则取保守并集包络 `[min(sign_lo, boot_lo), max(sign_hi, boot_hi)]` 绝不截断精确符号区间。当 `relative_bootstrap_95pct_interval` 为 `null` 时，同时透出 `relative_interval_reason` 说明原因。
- 报告显式标注 `inference_scope`（`unavailable`、`within_machine`、`within_observed_devices`、`across_machines`、`within_device_pair_confounded`、`within_machine_unpaired_order_confounded`、`mixed_target_count_confounded`）与 `device_confounded` 标志；单机独立模式在非 `target` 单元且重复单元互不重叠时允许计算并标为 `within_machine_unpaired_order_confounded`。

**跨计划趋势（`xhyper_bench.reporting.trends`）。** `trend(directories, reference=None)` 先预扫所有输入计划的冻结计划格：凡任一计划内同一核心语义出现多个 `instance_id`，所有计划统一按 `instance_id` 拆轨，即使某些计划在部分实例上采集前失败也不会跨实例求差或产生重复点（严格保证每条序列内 `(plan_id, variant_id)` 至多一点）。随后按完整语义键（含 `adapter`、`roles`、`case_sha256`、`parameters`、`timeout_s`、`independent_unit`、`direction`、`ratio_scale` 等）对齐快照，按真实 UTC `datetime` 排序（优先取最新执行/回执事件，缺时间者置后并标 `timestamp_missing`），在各 `variant_id` 轨道内分别计算较上一版变化（遇区间或无值点重置前值；任一相邻点缺失时间戳或出现时间戳打平 `timestamp_tied=True` 时均不计算 `delta_vs_previous`）。条件拆组时仅对在当前组有观测的变体出点（不注入幽灵失败点）；二阶段扫描回收无指标计划格并严格区分待定/未启动格（`pending` / `unstarted`）与真正采集前失败（`failed_before_metrics=True`），保留 `median=null` 趋势点并附带首试完成率、待定/未启动格数、删失/崩溃计数、`target_ids` 与 `extension_drifts`。`--reference` 校验与 `analysis.py` 对齐：未命中抛 `ValueError`，同名跨多产物返回 `ambiguous_reference`。`format_trend_markdown` 使用自适应定点格式输出含目标、提交、噪声地板、独立单元与完成率（含 `pending`/`unstarted`/`no_metrics` 标记）的 CI/Gerrit 表格，空序列显式提示，跨计划切换目标时输出板间差异提醒。 [趋势实现](../../xhyper_bench/reporting/trends.py) · [单机自助法与跨计划趋势测试](../../tests/test_reporting.py)
