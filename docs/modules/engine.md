# 执行引擎

当测试需要独占目标或可能只执行一次时，控制端连接中断后必须查清上次发出的操作是否已经在目标上启动。引擎将“有意执行”“可能已经交付”“收到可核对的回执”分别持久化，以便恢复时选择正确的动作。下文按一格实验从登记、调度到入账的顺序说明实现。

## `xhyper_bench.engine`

包向调用方公开 `Engine`。输入是一份已展开的冻结计划，以及按名称查找后端的映射。每个计划格关联一个区组、变体、用例和目标。一格可有多个有序尝试，每次尝试对应一个操作。重试产生新的尝试和操作标识，恢复先处理原来的操作标识。这个区别让报告能够分别统计首次尝试、全部尝试和最终完成的格。[包入口](../../xhyper_bench/engine/__init__.py) · [后端契约](../../xhyper_bench/adapters.py)

控制端在同一状态目录中维护以下三类数据。

| 位置 | 所有者和用途 |
| --- | --- |
| `state.sqlite3` | 账本保存冻结计划、状态、事件、资源占用与观测索引，也是恢复进度的依据。 |
| `locks/<plan_id>.lock` | 操作系统文件锁限定同一计划同时只能由一个控制进程推进。 |
| `runs/<plan_id>/` | 从账本发布的 `plan.json` 和按尝试归档的原始证据，供导出器连同索引一起打包。 |

一个同步的后端调用可以占用本轮调度时间。超时执行和远端结果持久化由后端实现，调度器会将计划中的超时传给它。当前执行引擎协调同一控制端状态目录中的实验。[本地接收方](../../xhyper_bench/local/adapter.py) · [执行契约](../design/execution.md)

## `xhyper_bench.engine.controller`

`Engine(state_root)` 初始化目录和表结构。调用 `run(plan, adapters)` 时，控制器先校验规范 UUID，将计划确定性编码成字节，再从这份字节解码出计划格。检查项包括支持的 schema 版本、正整数尝试上限、唯一格标识、可选非空 `instance_id`、适配器和目标名称、用例版本、资源列表和超时。扩展漂移列表透传给调度器并在未关闭计划内去重入账。计划解析和校验扩展文件摘要分别由计划层及命令行负责。[控制器](../../xhyper_bench/engine/controller.py) · [命令行](../../xhyper_bench/cli.py)

控制器持锁登记计划后才调度。同一 UUID 可以再次携带相同字节调用 `run`。若内容改变，登记会失败。`resume(plan_id, adapters)` 直接读取账本中已有计划，其调度顺序与 `run` 相同。两者均在释放控制锁后调用 `snapshot`，所以返回值代表其读事务所见的最新修订。单独调用 `snapshot` 可以观察其他进程尚在执行的计划。`evidence_root` 提供原始文件路径给导出层。[同标识重放及并行读测试](../../tests/test_engine.py)

## `xhyper_bench.engine.store`

SQLite 使用 WAL 日志模式，每个连接启用 `foreign_keys=ON` 和 `synchronous=FULL`。写事务使用 `BEGIN IMMEDIATE`，读快照使用 `BEGIN`。上下文完成即提交，异常时回滚。非阻塞计划锁通过 `flock` 加在锁文件上并跨越后端调用。SQLite 写事务仅覆盖各个持久化步骤。因而另一个计划可在此期间登记和推进，其能否使用同一资源由数据库中的占用记录决定。[账本与锁](../../xhyper_bench/engine/store.py)

| 表 | 标识、顺序和约束 |
| --- | --- |
| `plans`、`slots` | 计划持有冻结字节、SHA-256、状态和修订号。格以计划和格标识作复合主键，ordinal 固定原始顺序。 |
| `attempts`、`operations` | 每格的尝试编号唯一。一个尝试只能关联一个操作。两者保留可恢复的 JSON 记录。 |
| `resources`、`claims` | 资源名称在状态目录内共享，每次取得资源递增代次。部分唯一索引保证一个名称最多有一条未释放的占用。 |
| `events`、`observations` | 事件以计划及序号标识。指标、检查和证据索引以尝试、种类及种类内标识唯一。 |

`append_event` 在同一事务中递增计划修订号，再记录这个序号和控制端 UTC 时间。状态和原因都与原先一致时，状态更新不会额外写事件。读取冻结计划会复核字节摘要。`snapshot` 通过一个读事务取得计划、格、尝试、操作、事件、检查、指标和证据索引。它保留目标报告的退出状态和未知值。实际证据字节留在文件系统，由导出器校验并复制。[快照生成](../../xhyper_bench/engine/store.py) · [快照写出](../../xhyper_bench/export/writer.py)

## `xhyper_bench.engine.scheduler`

`drive` 首先向计划目录发布已校验的冻结字节。已关闭的计划到此直接返回，不会因扩展漂移改变修订号。未关闭计划在首笔事务中先核对前任控制进程在跨格会话期间崩溃遗留的已 `recorded` 尝试占用（若会话关闭未确认，保留占用并停在 `draining`，按需记录 `session_abandoned`）、去重记录 `extension_drift`，并将新计划推进到 running。调度器先按登记顺序核对所有 issued 或 held_unknown 操作，再按冻结的格顺序推进；若适配器提供 `open_session` / `close_session`，调度器预先在 SQLite 中取得整个连续 `(block_id, variant_id)` 会话区段的固定资源并集独占占用（后续格不收缩占用），向 `open_session` 传入 `slot` 深拷贝后打开会话（写 `session_opened` 事件），跨格保持独占直到会话结束调用 `close_session` 确认完成后再释放已记录尝试的占用；若 `close_session` 失败或崩溃未确认，则记录 `session_close_error` 并保持资源占用（`held_unknown`/`draining`），同时隔离受影响区组/资源而不阻断无关格推进。[调度器](../../xhyper_bench/engine/scheduler.py)

每轮遍历维护两个临时集合，分别记录有未解决前项的区组和那些前项需要的资源。同区组的后续格，以及其资源与前项有交集的格，会等待前项。其他独立格可以在本轮继续。硬性独占由账本占用保证，临时集合只约束本轮的先后顺序。缺少后端时，尚待开始的格保存 `adapter_unavailable`；只读探测失败保存 `probe_error` 并保持 `prepared` 不耗预算；资源被占用保存 `resource_busy`；受本轮前项阻挡保存 `predecessor_unresolved`。[区组顺序与共享资源测试](../../tests/test_engine.py)

格的终态为 completed 或 exhausted。所有格都进入终态时，调度器在同一事务中把计划从 draining 推进到 closed。如果只剩 held_unknown 和终态，则停在 draining，等待后续 `resume`；若恢复后产生新的待运行格，则把计划状态从 draining 切回 running。计划关闭时仍可含用尽预算的格，调用方应查看各格状态、观测和原因。

## `xhyper_bench.engine.attempts`

`resources_for` 将显式资源与隐式的 `target:<target_id>` 合并。`prepare` 在同一写事务内检查整组名称。任何资源已被占用就让格等待。资源全部可用时，代码创建 attempt_id 和 operation_id，按资源递增代次并写入占用。操作载荷保留计划、尝试和操作标识、冻结的 `adapter_protocol`（`staged`/`legacy`）、完整计划格、超时及代次映射，另存载荷规范 JSON 字节的 SHA-256。首试编号为 1，后续授权重试通过 retry_of 指向前一次尝试。[尝试与占用](../../xhyper_bench/engine/attempts.py)

| 检查点 | 尝试与操作状态 | 恢复行为 |
| --- | --- | --- |
| `prepare` 提交 | preparing / prepared | 资源和操作标识已经确定，下一轮可用原标识首次交付。 |
| `issue` 提交 | observing / issued | 控制器已经允许调用后端，恢复只能核对原请求。 |
| `hold` 提交 | held_unknown / held_unknown | 保存原因并继续占用资源，恢复时再次查询回执。 |
| `finish` 提交 | recorded / recorded，或双方仍为 held_unknown | 清理明确时释放占用。完成的格进入 completed，未完成的格依预算进入 pending 或 exhausted。 |

清理尚未确认时可以已有有效测量和完成标记。待后端提供补充回执，引擎可在同一次尝试上更新清理状态，无需重跑负载。重复的待确认原因不会产生新的修订。[重试链与延迟清理测试](../../tests/test_engine.py)

## `xhyper_bench.engine.operations`

`exchange` 将持久化载荷复制成独立字典并附上 `payload_sha256` 交给适配器，恢复时先校验操作冻结的 `adapter_protocol`（`staged`/`legacy`），不匹配则以 `protocol_mismatch` 保持挂起。若适配器实现五阶段 `StagedAdapter` 协议：首次交付先按可选 `probe_s` 运行只读 `probe`（失败则记为 `waiting`/`probe_error` 且不提交 `issued`、不消耗重试预算），通过后再提交 `issued`；所有阶段返回均校验请求绑定（`plan_id`/`attempt_id`/`operation_id`/`payload_sha256`）、强制 `ready`/`completed` 为严格 `bool`，并跨阶段不可逆追踪及透传 `actual_target_id`/`actual_artifact_sha256`/`actual_artifact_components`。随后注入受 `pause_stage_timeout` 保护的可选 `set_checkpoint` 回调（深度合并嵌套 `applied`、保留首次记录的 `previous` 且不被终态 `{ready: True}` 抹除，`finally` 保证 `set_checkpoint(None)`；本地实现在调用 `prepare` 前即落盘 WAL，并将敏感环境变量隔离至 `0o600` 的 `receivers/<op_id>/private_env.json`，可导出账本与报告仅留 `env_keys` 与符号化恢复结果），依次执行受分阶段主线程 `SIGALRM` 超时保护的 `apply_preset → run_case → collect`；测量阶段交付的本地 `Path` 证据会在进入 `cleanup_and_restore` 之前先行落入 `raw/`，并在 `finally` 中必达执行 `cleanup_and_restore`。已产生副作用后，缺失/空/非字典清理返回规范为 `held_unknown`，且任意 `mismatch`/`fail` 恢复检查均阻止 `verified`（降级为 `held_unknown`）；`apply_preset` 异常且清理无法证实零副作用时（含后续 `resume` 恢复阶段）强制保留 `held_unknown` 直至显式 `verified`/`partial`；`collect` 异常记 `observation_end="interrupted"` 与 `reason_code="collect_error"`。跨阶段同键异内容证据按 `<stage>/<key>` 命名并改写对应 `evidence_refs`；检查行按 `(key, role, window, stage, metric_id)` 去重以保留跨阶段矛盾检查，清理检查行统一规范为 `restore` 前缀窗口（自定义窗口转为 `restore.<w>`）；省略 `evidence_refs` 的指标仅默认绑定测量阶段证据（无则为空列表 `[]`，绝不绑定 `lifecycle.json`/`cleanup/*`/`recovery/*`）。控制端中断后的 `resume` 只在 Slot 边界调用 `cleanup_and_restore`；对已有测量回执的延迟清理恢复保留原有证据引用与 `identity_issues`，允许追加新的 `restore.*` 检查行，且重复回放相同 `held_unknown` 恢复保持幂等（0 新增检查、0 修订号递增）。传统 `OperationAdapter` 仍沿用 `apply` / `inspect` 语义。 [操作交付与入账](../../xhyper_bench/engine/operations.py)

收到回执后先整体校验，再调用证据模块发布原始字节或流式拷贝本地文件 `Path`。最后在一次写事务中关联回执事件、文件索引、检查和指标，并更新尝试及格状态。观测行上的 evidence_refs 指向相对文件路径，event_refs 指向回执事件序号。重放完全相同的回执（含重复的相同 `held_unknown` 恢复回放）直接幂等返回（0 新增检查、0 修订号递增）。补充回执可以更新清理状态、增加证据与 `restore` 检查行，已存字段和已有证据散列受一致性检查保护，原始指标只登记一次。[回执重放与冲突测试](../../tests/test_engine.py)

## `xhyper_bench.engine.receipts`

`validate(request, receipt, *, previous_evidence_keys=None)` 将数据分成可 JSON 编码的回执字段与逻辑名称到原始 `bytes` 或本地文件 `Path` 的映射。回执中若出现 plan_id、attempt_id、operation_id 或 payload_sha256，值必须匹配发出的操作；延迟清理恢复可传入已发布的 `previous_evidence_keys` 供原有观测引用校验。原始文件名支持相对的子目录，禁止空路径段、点路径、反斜线、控制字符、文件与目录同名，以及占用顶层保留名称 `.conflicts`。[回执校验](../../xhyper_bench/engine/receipts.py)

状态规则区分观察终点（支持 `endpoint`、`target_exit`、`deadline`、`prerequisite`、`interrupted`、`observer_lost`）、启动状态（`confirmed`、`not_started`、`unknown`）、目标状态与清理状态（支持 `verified`、`partial`、`held_unknown`、`not_needed`），并支持透传非空非空白的 `host_boot_id`、`guest_instance_id` 与多组件摘要 `actual_artifact_components`。例如完成要求已确认启动，且观察终点为 `endpoint` 或 `target_exit`；非空退出码要求目标状态为 `exited`。 [观测分类](../../xhyper_bench/reporting/observations.py)

检查行按 `(key, role, window, stage, metric_id)` 去重，可选的 `clock_domain`/`role`/`window`/`stage`/`metric_id`/`status` 字段均须为非空 `str`。指标按 `(metric_id, metric_version, window, observation_index)` 去重，实时回执必须显式提供 value、lower、upper，值形态交给公共数值校验器，`completed` 强制严格 `bool`。行上指定的证据引用应各异且存在于映射或历史键集合中，省略引用时在五阶段协议下仅默认关联测量阶段证据（无则为空列表 `[]`，不关联 `lifecycle.json`/`cleanup/*`/`recovery/*`）。任一行不合格时调用方保留原操作待核查，本批次不会进入证据发布流程。[数值形态](../../xhyper_bench/measurements.py) · [无效回执与身份校验测试](../../tests/test_engine.py)

## `xhyper_bench.engine.evidence`

`publish_file` 持久化创建父目录，再通过共享文件接口将完整字节发布到目标路径。相同路径和内容可重放。同名异文保留原件。`publish_raw` 将每个条目写到 `attempts/<attempt_id>/raw/<name>`，对 `Path` 载荷采用固定 64 KiB 分块流式拷贝与增量 SHA-256（避免大 trace 文件全量驻留内存），计算长度及关联标识。名称已经过回执校验。[证据归档](../../xhyper_bench/engine/evidence.py) · [原子文件发布](../../xhyper_bench/files.py)

文件和 SQLite 的事务各自独立。在文件已经落盘而索引尚未提交时退出，再次收到相同回执即可复用该文件并完成索引。遇到同名异文时，替代字节写到 `raw/.conflicts/<sha256>/<name>`（流式 `Path` 冲突直接硬链接复用已同步的临时文件，不二次读取变动中的源文件），随后抛出携带证据行的 EvidenceConflict。操作层登记替代路径与 conflicts_with_path，标记 raw_evidence_conflict 并继续保留资源。中断恢复测试在 prepared、issued、接收方已启动和原始文件已发布四处实际终止控制进程，再检查操作标识、启动次数、索引及后续重复恢复的结果。[中断恢复与冲突副本测试](../../tests/test_engine.py)
