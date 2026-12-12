# 离线报告的可比性判定与统计口径

一次尝试可能到达 Host 就绪端点，却没有取得 Guest 的完整证据。报告分开回答三个问题。哪些计划格完成了工作？哪些指标具有可比较的测量证据？可比较的结果来自多少次独立重复？

[`reporting` 包](../../xhyper_bench/reporting/__init__.py) 的输入是已导出的快照，读取时无需加载执行器或现场插件。`report(directories, reference=None)` 在每个计划内独立比较变体，`trend(directories, reference=None)` 跨计划对齐序列，`format_trend_markdown(report_data)` 将趋势结果渲染成表格。两种分析共用资格判定、覆盖率和估计器。[测量设计](../design/measurement.md) 解释适用范围和数学依据，[报告测试](../../tests/test_reporting.py) 给出可重放的输入。

## 快照与参考

[分析入口](../../xhyper_bench/reporting/analysis.py) 调用[快照读端](../../xhyper_bench/export/reader.py) 逐目录验证内容与引用关系，每个计划只保留最高修订。重复输入同一份快照不会增加样本数。同一修订内容冲突会报错。

可用变体名、`plan_id/variant_id` 或至少 7 位的产物 SHA-256 前缀选择参考。未命中时报错。同一计划命中多个别名，即使摘要相同也无法确定应使用哪组尝试。跨计划沿用同一参考时，每个命中计划须唯一命中一个变体，且产物摘要一致。出现歧义时返回 `ambiguous_reference` 和候选列表，可以用完整的计划名与变体名消除歧义。

分析规则版本为 `analysis_rules_version=3`。每个计划和趋势点都带有修订号 `revision`、执行状态 `state`、待清理标识 `cleanup_pending` 及数量 `cleanup_pending_attempts`。仅在计划已关闭且没有待清理尝试时标记 `finalized=true`。其余修订标记 `provisional=true`，保留已核实样本的描述统计，趋势中不参与差值计算。扩展漂移按事件顺序列在 `extension_drifts`。

## 从原始观测到可比样本

[观测分类器](../../xhyper_bench/reporting/observations.py) 按快照的指标行顺序输出 `observations`。读数须符合[数值和时钟规则](../../xhyper_bench/measurements.py)。身份、测量定义和条件证据都成立时为 `eligible`，有明确矛盾时为 `ineligible`，只有缺证时为 `undetermined`。

| 核验项 | 处理规则 |
| --- | --- |
| 测量来源 | 指标至少引用一份无冲突的测量证据。`preflight`、`lifecycle`、`cleanup`、`recovery` 目录和同名 JSON 文件属于控制面。任一证据路径涉及内容冲突时记录缺证。 |
| 实际身份 | 核对目标和总产物摘要，保留所有 `identity_issues`。组件默认逐一核验，指标指定 `required_components` 时只要求列出的组件与计划摘要匹配。 |
| 测量定义 | 对照冻结的版本、单位、角色、窗口和 `allowed_observation_kinds`。若声明 `start_event` 与 `end_event`，逐项核对行内同名字段，缺失待定，错误冲突。 |
| 核验范围 | 核验行须与实际角色、条件名、指标和窗口相符。未指定指标或窗口时适用于全部。`preflight`、`runtime`、`collect` 阶段的条件读回参与核验，清理及恢复阶段的读回另计。 |
| 硬性条件 | `must_match` 与指标的 `required_conditions` 均须有唯一的实测值及证据引用，实测值进入分组签名。所有 Profile `required` 设置还须达到预设值，无法通过条件策略放宽。 |
| 软性条件 | Profile `best_effort` 默认核验并按实际值拆组。允许变化或仅记录的项默认不拆组，若被指标列为必需则重新核验并拆组。只有软设置接受 `degraded`。降级、未知和漂移保存在 `degraded_conditions`，按变体计数见 `degraded_conditions_by_variant`。 |

`eligibility` 说明证据是否成立，汇总只采用 `exclusions` 为空的行。非授权首试、中断、待清理、部分还原、聚合方式不支持、覆盖不完整、右删失、竞争事件或未知读数都会列出排除原因。待清理的观测标记 `cleanup_pending=true`，后续快照按新回执重算。

签名包括场景、分析集、观测器、适配器、角色、用例及其版本和摘要、实例、工作量参数、超时、指标定义、独立单元、实测条件及窗口。`clock_domain` 中第一个 `@` 前的部分表示时钟类型。真实目标和启动身份用于分组后的配对与独立单元归并。

## 覆盖率与缺测

[覆盖率模块](../../xhyper_bench/reporting/coverage.py) 分别生成全计划的 `coverage` 和按变体的 `variant_coverage`。每种口径给出完成数、分母、比例、待定数、中断数及其余未完成数，分母为零时比例留空。

| 口径 | 分母 | 分子 |
| --- | --- | --- |
| `first_attempt` | 全部计划格 | 获授权的第一次尝试完成的格数 |
| `all_attempts` | 全部登记尝试，包括重试和未授权派发 | 记录完成的尝试数 |
| `after_retries` | 全部计划格 | 至少一次获授权的尝试完成的格数 |

`unstarted_slots` 统计尚无尝试的格。还可执行的空格计入首试待定。未完成且尚无观测末端或观测者失联的尝试属于 `pending`，已确认中断的尝试归入 `interrupted`。每格的 `expected_metrics` 分别列出每项指标所有已记录行数和可采纳的首试行数。执行完成、获得读数和读数可计分可以分别追溯。

## 效应与不确定度

[估计器](../../xhyper_bench/reporting/estimators.py) 用实际目标加原始独立单元标识进行分组。`block`、`host_boot`、`guest_instance`、`target` 分别代表区组、Host 启动、Guest 实例和实际设备。声明启动或实例时必须提供真实标识。配对比较先在同一目标和区组内取差，再将共享启动或实例的区组传递归并。`unit_members` 列出每个独立单元的目标、区组及适用的 `host_boot_ids` 或 `guest_instance_ids`。

各变体给出独立单元数、实际目标数、中位数、极值、四分位距与 `noise_floor`。比较另列 `inference_scope` 和 `device_confounded`。配对差值的经验噪声见 `paired_diff_noise_floor`。测量区间按端点汇总，右删失和竞争事件单列。仅比例尺度且参考为正时才计算相对变化。相对自助区间不可用时以 `relative_interval_reason` 说明原因。

| 独立单元数 | 配对模式 | 独立模式（取较小组的数量） |
| --- | --- | --- |
| 少于 3 | 仅作描述 | 仅作描述 |
| 3 至 5 | 探索性区间 | 探索性区间 |
| 6 | 正式 95% 区间 | 探索性区间 |
| 至少 7 | 正式 95% 区间 | 正式 95% 区间 |

分层自助法依次重采样独立单元、区组内的成对或独立单元格、格内点读数。小样本区间列入 `exploratory_bootstrap_interval` 并给出覆盖警告。正式主区间 `median_95pct_interval` 采用精确符号区间，存在内层变异时取它与自助区间的并集包络。

[数值运算](../../xhyper_bench/reporting/numeric.py) 对整数计数先做精确差值、求和和分位数插值，结果为整数时保留整数。相对百分比先求差再相除。百分比及含浮点读数的统计量使用有限浮点数。若分数计数输出时会舍入为整数，或统计量超出可表示的浮点范围，报告抛出 `ValueError`。

## 跨计划趋势

[趋势模块](../../xhyper_bench/reporting/trends.py) 先依据冻结格建立计划与变体的顺序，再按实测条件、时钟类型、窗口与角色分组。任一计划在同一测量口径下有多个实例时，全部计划都按 `instance_id` 分组。每条序列中同一计划的每个变体至多有一个点。

- `plans` 保留各计划所有格的首试覆盖。点内的 `first_attempt_denominator` 只统计该条件组的格。缺失首试指标时，若不能唯一确定条件组，单独列入 `no_metrics` 组。重试读数不能替代首试。
- `missing_metric_slots` 统计缺测格。用 `pending`、`unstarted`、`failed_before_metrics`、`completed_without_metric` 区分仍待确认、未启动、采集前失败及已完成但缺指标。中断数、右删失数和竞争事件数另列。
- 按执行事件时间换算到 UTC 排序。相同变体的相邻计划均已定稿、时间明确且不相同、条件一致、估计均为点值时才计算 `delta_vs_previous`。缺测、条件切换和暂定修订都会断开相邻比较。显式参考独立计算，`reference_point` 标明所选计划、变体及修订。
- Markdown 先列全部计划的修订、状态与首试覆盖，再按组展示产物、提交、目标、独立单元、噪声、完成率与差值。跨计划切换目标时提示设备差异。
