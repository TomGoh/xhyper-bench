# 控制端、执行记录与恢复

一次 PD2508 启动请求可能已经打开了桌面 Guest，ADB 连接却在回执到达前断开。一次 QEMU Host 用例可能已经取得有效应答，QEMU 进程仍在运行。控制端保存每个请求和现场证据，以便重连后确认执行到哪一步、还能接回哪些数据、哪些资源需要收尾。[初稿](../experiment-framework.md) · [审计第 2、4、7 项](../../artifacts/reviews/2026-12-09-astra-audit.md)

## 控制端接口

控制端使用 Python 标准库 `sqlite3`、`subprocess`、`hashlib` 和 `json`。目标端可以是 Android 管理入口、Linux 工具或已有的池调度器。PD2508 按用例操作实际桌面 Guest。QEMU Host-only 在 Primary Linux Host 执行所选负载。Secondary 计划由该 Host 的 crosvm 建立并回收独立 Guest，账本分别记录外层 QEMU、Primary、crosvm 和 Guest 的身份及终态。

| 接口（Python 伪签名） | 行为与返回值 |
| --- | --- |
| `Engine.run(plan, adapters, *, extension_drifts=None)` | 校验规范 UUID 与冻结计划格（含可选非空 `instance_id`），在计划独占 `flock` 内按原 `plan_id` 原子登记原始字节、散列和全部计划格，再调用调度器。同 ID 同内容复用既有执行状态，同 ID 异内容报错。 |
| `Engine.resume(plan_id, adapters, *, extension_drifts=None)` | 与 `run` 共用 `scheduler.drive` 循环。已关闭计划直接返回不递增修订号；未关闭计划先清理前任崩溃遗留的会话占用、去重记录 `extension_drift`、恢复所有未决操作，再按冻结顺序推进。 |
| `StagedAdapter.probe(slot) -> dict` | 推荐的五阶段协议起点。在提交 `issued` 之前以只读方式探测实际目标、产物/组件摘要、能力与环境事实；探测异常保持 `prepared`/`waiting`（`probe_error`）而不消耗重试预算。 |
| `StagedAdapter.apply_preset(operation, before) -> dict` | 按 `required` / `best_effort` / `record_only` 应用预设并回读验证。通过引擎注入的 `set_checkpoint(fn)` 回调（深度合并嵌套 `applied`、保留首次记录的 `previous` 且不被终态 `{ready: True}` 抹除，`finally` 保证 `set_checkpoint(None)`）与调用 `prepare` 前即落盘的本地 WAL 原子持久化前值；敏感本地环境变量隔离存放于 `0o600` 的 `receivers/<op_id>/private_env.json`，可导出账本与报告仅记录 `env_keys` 与符号化恢复结果。中途异常且清理无法证实零副作用时强制保持 `held_unknown`。 |
| `StagedAdapter.run_case(operation, preset_state) -> dict` | 在受控超时与进程/环境隔离下运行正式负载，返回启动状态、观察终点、退出信息与运行期检查行。 |
| `StagedAdapter.collect(operation, run_result, preset_state) -> dict` | 无论成功或超时均采集指标、检查行与原始证据（支持 `bytes` 或本地文件 `Path` 分块流式发布，测量阶段的 `Path` 证据在 `cleanup_and_restore` 之前即落入 `raw/`）；采集异常记 `observation_end="interrupted"` 与 `reason_code="collect_error"`。 |
| `StagedAdapter.cleanup_and_restore(operation, preset_state, run_result) -> dict` | 在正常/异常路径的 `finally` 以及崩溃后的 Slot 边界恢复中必达执行，清理残留进程/VM 并还原预设；已产生副作用时，缺失/空/非字典清理返回规范为 `held_unknown`，且任意 `mismatch`/`fail` 恢复检查均阻止 `verified`（降级为 `held_unknown`）。支持 `held_unknown` 经 `resume` 追加清理证据与 `restore.*` 检查行完成闭环，重复回放相同 `held_unknown` 恢复保持幂等（0 新增检查、不递增修订号）。 |
| 可选会话与超时扩展（`open_session` / `close_session`、`stage_timeouts`） | 声明会话钩子的适配器在取得整个连续会话的固定资源并集独占 `claims`（后续格不收缩、向 `open_session` 传入 `slot` 深拷贝）后按 `(block_id, variant_id)` 复用会话并跨格保锁直至 `close_session` 确认完成，若 `close_session` 失败或崩溃未确认则保持占用（`held_unknown`/`draining`），记录 `session_opened`/`session_closed`/`session_close_error`/`session_abandoned` 事件；有限 `stage_timeouts` 依赖主线程 `SIGALRM`（非主线程抛出 `StageTimeoutUnsupportedError`），返回后复核 `deadline_ns` 防止吞掉 `TimeoutError`，并保留/恢复外层 `ITIMER_REAL` 间隔。 |
| 兼容 `OperationAdapter.apply` / `inspect` | 保留传统单步接收端协议，供自定义远端去重服务直接返回或查询完整回执。 |
| `export_snapshot(snapshot, evidence_root, out_dir)` | 在一致的 SQLite 读事务修订上导出 JSONL、清单与原始证据，运行中亦可调用。[测量与报告](measurement.md) |

回执与阶段返回均校验请求绑定（`plan_id`/`attempt_id`/`operation_id`/`payload_sha256`）并对 `ready`/`completed` 强制严格 `bool`。回执至少含 `operation_id`、`completed`、`start_state`、`observation_end`、`target_state`、`target_exit`、`cleanup_state`、`checks`、`metrics` 与逻辑证据映射 `evidence`（支持 `bytes` 或本地文件 `Path`），另可携带 `reason_code`、`actual_target_id`、`actual_artifact_sha256`、`actual_artifact_components`、`host_boot_id` 与 `guest_instance_id`（拒绝纯空白标识；跨阶段不可逆追踪并透传 `actual_target_id`/`actual_artifact_sha256`/`actual_artifact_components`），且可选字段 `clock_domain`/`role`/`window`/`stage`/`metric_id`/`status` 均须为非空 `str`。跨阶段同键异内容证据按 `<stage>/<key>` 命名并改写对应 `evidence_refs`；检查行按 `(key, role, window, stage, metric_id)` 去重以保留跨阶段矛盾检查，清理检查行统一规范为 `restore` 前缀窗口；省略 `evidence_refs` 的指标仅默认绑定测量阶段证据（无则为空列表 `[]`，绝不绑定 `lifecycle.json`/`cleanup/*`/`recovery/*`）。

## 事务总账与可携带的结果

首期在同一台 Linux 控制机上使用一个 `state_root`。所有能调度同一资源的控制进程共用其中的 SQLite 总账。总账存于支持本地文件锁及 `fsync` 的磁盘文件系统，启用 `foreign_keys`、WAL 和 `synchronous=FULL`。短写事务用 `BEGIN IMMEDIATE`，带前序状态和资源代次条件更新。网络调用、采集和散列计算均在事务外。一次事务同时追加事件、更新当前状态和该计划的 `revision`。

```text
<state_root>/
  state.sqlite3
  locks/<plan_id>.lock
  runs/<plan_id>/
    plan.json
    attempts/<attempt_id>/raw/<source>/<chunk-or-file>
    exports/<revision>/
      plan.json  snapshot.json  SHA256SUMS
      slots.jsonl  attempts.jsonl  operations.jsonl  events.jsonl
      checks.jsonl  metrics.jsonl  evidence.jsonl
      attempts/<attempt_id>/raw/...
    CURRENT
```

| 记录 | 主键、关联与必须持久化的内容 |
| --- | --- |
| `plans`、`slots` | `plan_id`、已冻结的 `plan.json` 原字节及 SHA-256、模式版本、执行状态。每个 `slot_id` 关联 `plan_id, block_id, variant_id, case_id`、用例版本、轮转顺序、角色、所需资源和重试/超时预算。展开时即登记未派发的格。 |
| `attempts` | `attempt_id`、`slot_id`、`attempt_no`（从 1 起，格内唯一）、`retry_of`（首试为 `null`）、原因和实际绑定。另存阶段、启动证据、观察结束、各主体最后状态、退出、清理、证据归档情况及时间。池任务附池实例、作业 ID、派发序号和工作机。 |
| `operations` | `operation_id`、`attempt_id`、种类、冻结的 `adapter_protocol`（`staged`/`legacy`，恢复时若不匹配以 `protocol_mismatch` 保持挂起）、顺序/依赖、具体资源及代次、请求载荷与散列、命令前的读取、预期效果、恢复条件、状态和回执。`undo_of` 指回需要补偿的操作。同一操作的多次投递和回执作为事件追加。 |
| `resources`、`claims` | 资源规范键、单调递增代次、当前持有人、获取时的硬件/进程身份、占用/待对账状态与释放证据。规范键跨计划唯一占用，保留已释放的历史。 |
| `events`、`evidence`、`checks`、`metrics` | 事件保留计划内递增序号、所属尝试/操作、角色、源实例、源序号、原始时钟与证据。证据索引记录相对路径、字节数、SHA-256、完整范围或缺口。校验及指标行引用证据并带规则/解析器版本。 |

在第一次外部操作前，必须已经写出并核验 `runs/<plan_id>/plan.json`。若进程在写文件前崩溃，从总账原字节补写。原始证据支持内存 `bytes` 或本地文件 `Path`（64 KiB 分块流式拷贝与增量 SHA-256），写同目录临时文件、刷新文件后以硬链接无覆盖方式发布，再刷新父目录，最后在一笔事务内登记索引。已有键且内容相同可复用；同键异内容直接复用已同步的临时文件发布到 `raw/.conflicts/<sha256>/<name>` 作为证据冲突副本（避免二次读取变动中的源文件），并继续保留资源占用。断在文件发布与索引提交之间时，重放相同内容即可接回索引。

导出器从同一个 SQLite 读事务取该 `revision` 的全部行，只收其引用的不可变原始文件。它在同一文件系统的临时目录内写 JSONL、复制或硬链接原始字节。`snapshot.json` 记录 `schema_version, plan_id, plan_sha256, revision` 和各文件行数，`SHA256SUMS` 覆盖元数据、数据行与原始文件。校验大小和散列、刷新文件和目录后，将目录原子更名并刷新父目录。`CURRENT` 由单写者原子前移到已完成的版本。证据路径均相对快照目录，复制一整个 `exports/<revision>/` 即可离线报告。控制端断电或磁盘写满时可读取最近一次发布，事务存储恢复后再签发新的操作请求。

## 获取所有权与发送操作

1. `run` 与 `resume` 都持有该计划独占的 `flock`。准备一格时创建 `attempt_id`。每个新尝试取得独立的 `attempt_no`。等待资源或恢复同一执行循环可重入原尝试。调度器把设备别名展开为物理设备的稳定键，把共享显示、写盘、工作机、独占网络对端等展开为实际冲突键。在一笔事务内按规范键申请整组资源，任一冲突则全部等待。开始准备、校准、正式观察、恢复期间都持有相应资源。跨格必须保持的同一启动或首次机会可由计划中的 `block_id` 持有，由该块逐格授权操作。
2. 在独占范围内只读核对设备指纹、Boot ID、运行角色和初始状态。记录与当前操作有关的原值、存在的进程/文件/连接、观测起点以及实际使用的输入散列。建立观察通道后再触发会消耗首次机会的动作。生成 `operation_id`，把这些前置证据和预期变化写入 `prepared`。每一项可独立改变或恢复的设置各有记录。
3. 把 `prepared` 条件更新为 `issued` **并提交**，然后才调用 `apply`。`issued` 覆盖提交完成后到收到有效回执前的整个窗口，即使还没有发出第一个字节。接收端能去重时，须保证同一 `operation_id` 和载荷只能接受一次、同键异载荷报冲突，并能查到既有执行或结果。若接收登记与底层真实动作之间也会崩溃，适配器必须能按对象查询该窗口，否则返回 `unknown`。旧代次请求由支持代次的接收端在真正执行前拒绝。
4. 回执入账时同时写原始来源、事件和操作状态。以 `(operation_id, receiver_instance, receipt_seq)` 去重。合法多段回执可依次表示排队、对象创建、动作生效。回执重复到达或在 `resume` 后到达，同样指向原操作。采集游标按源偏移去重，保留目标实际打印的多条就绪消息。

进程退出会释放本机 `flock`。SQLite 里的资源占用跨进程、跨控制端重启保留。心跳只触发查询。接手者先获取计划锁，读取旧意图并查询已有对象。若需要更换所有者代次，接收端要能隔离旧请求，或取得旧队列已排空、旧操作已结束的证据。裸 ADB/UI 入口不提供接收端幂等与隔离，适配器对这类操作只发一次。无法确认归属时，将涉及的资源保留为 `held_unknown`，其他不冲突的格仍可运行。

| 恢复时的证据 | 控制端动作 |
| --- | --- |
| 只有 `prepared`，总账没有 `issued` | 遵守先提交后发送的约束，重新验证前置条件后可派发原操作。 |
| `issued`，接收端确认原请求已接受、对象存活或动作已完成 | 核对载荷、设备与对象，将既有排队、进程或完成回执接回原尝试。从已提交游标继续采集。 |
| `issued`，接收端支持原子去重且去重记录仍在有效期内 | 可以携带同一键、同一载荷重传。报键冲突时保留两边内容和资源，停止该动作。 |
| 已证实只有部分效果，例如目标目录只收到本次数据文件的前两块 | 原始操作记 `partial` 并列出可证部分。逐项重读，为确属本次的变更单独建恢复操作。 |
| 权威记录证实拒绝/撤销，而且旧请求未来也不能生效 | 记 `not_applied`。若用例确定尚未启动，记 `not_started`。需要重新开始时按冻结策略新建尝试。 |
| 目标不可达、单发入口缺回执、相同 PID 已属另一实例或旧队列可能迟到 | 记 `unknown`、查询依据及最后可证时点。保留涉及的资源，只读对账。PID 消失与查询不到操作均不足以证明操作从未发生。 |

## 观察截止、真实退出与收尾

计划的可变执行状态为 `frozen`、`running`、`draining`、`closed`。全部格进入终态（`completed`/`exhausted`）时经 `draining` 推进到 `closed`；仅余 `held_unknown` 与终态时停在 `draining` 等待后续 `resume`；若 `held_unknown` 恢复后产生新的待运行重试格，计划状态自动从 `draining` 切回 `running`。尝试从 `preparing` 经 `observing` 进入 `recorded` 或 `held_unknown`。五阶段适配器在控制端中断后的恢复发生在 Slot 边界：调用 `cleanup_and_restore` 清理残留并还原预设，将受污染尝试记为 `observation_end="interrupted"`（不计分）并释放资源；若首次尝试已含测量回执但清理为 `held_unknown`，延迟恢复保留既有证据引用与 `identity_issues` 并允许追加 `restore.*` 检查行与内容散列命名的清理证据，重复回放相同的 `held_unknown` 恢复保持幂等（0 新增检查、0 修订号递增）；若失败原因为 `apply_preset_error`，恢复时仅接受显式 `verified`/`partial` 才放锁。

| 事实字段 | 记法 |
| --- | --- |
| `start_state`、`observation_end` | 启动为 `confirmed`、`not_started` 或 `unknown`。观测结束保存 `endpoint`、`target_exit`、`deadline`、`prerequisite`、`interrupted` 或 `observer_lost`。进行中为 `null`。 |
| `target_state`、`target_exit` | 分主体记录 `running`、`exited`、`absent`、`unknown` 或 `not_started`。`target_exit` 为已知整数退出码（要求 `target_state="exited"`），未知值为 `null`。 |
| `cleanup_state` | `not_needed`、`pending`、`verified`、`partial`、`held_unknown`。`held_unknown` 强制保留资源占用；`partial` 在报告层显式记为 `partial_cleanup` 排除计分。 |

计划分别规定入队、启动/就绪、工作负载、取证与收尾预算，以及允许的进展源。绝对截止记录执行者、单调时钟与该时钟所属 Boot ID。重连同次启动可从该截止点继续，同一时钟失效则用目标保存的时间与证据恢复。只剩断线前最后一次反馈时，将中间时段记为未知。到截止先封存观察边界和已知的局部输出，再执行有界的取证与收尾。证实目标在截止仍未到达端点才可提供右删失下界。外部进程结束、采集器先退出、Guest 提前退出 33 和控制端发信号是四件可独立发生的事。QEMU Host 收到有效应答即可完成对应观测，之后监视器退出由另一操作记录。

收尾从总账读取本次创建或修改过的对象，按依赖逆序逐项处理。先由产品接口对确属本次的对象正常停止，再等待计划中的宽限期。仍存活且实例可确认时才升级到该用例允许的终止方式。本地进程监督通过启动就绪管道确保含 `(pid, pgid, start_ticks)`（保留僵尸态有效启动刻度）的 `worker.json` 落盘后再放行子进程，使用 `pidfd` 与全整数纳秒截止时刻监控退出；恢复清理时若 `start_ticks` 缺失则拒绝按裸 PID 发信号（无 `receipt.json` 返回 `held_unknown`），有效时扫描 `/proc/*/stat` 清除含孤儿孙进程在内的全部 PGID/SID 存活成员并等待进程组彻底清空。工作机与远端后端遵循同样原则：跨重连发信号必须锚定已核实的进程/cgroup 实例身份，不能把裸数字 PID 或进程组号当作授权。

恢复预设时，检查资源和作用域、当前代次、设置的当前值/修订以及本次确认写入的值。通过目标提供的条件更新或覆盖所有写者的独占机制把它还原为原值，再回读。原先已符合的设置无需写回。第三方已改值、启动代次不符或不能排除其他写者时保留差异，在该项记 `partial` 或 `held_unknown`。一轮重启只证明上次启动中的进程已消失，持久化设置和文件还要逐项核验。释放资源须有适用于该资源的证据，例如专属进程域已空、对应 TAP 实例已消失、预设已恢复。已证安全的资源可以先释放。

## 池内派发与重试

首期给池分配与提交操作稳定对应的作业 ID，记录原始作业描述及散列、指定工作机、`alone=true` 和 `max_attempts=1`。提交回执丢失时按同一作业 ID 查询 spool、已接收描述和逐次派发结果，核验双方约定的请求字段。池后来生成的 `submitted_at` 等元数据另外保存。首次派发由已登记的 `attempt_id` 授权。worker 在正式预设和启动前核对作业、`QP_HOST`、`QP_ATTEMPT` 与该次授权。worker 包装器在受控持久目录中按 `operation_id` 原子认领一次启动，记录预定的专属进程域。即使池用同一派发序号重复启动包装器，也只能接回已有作用域或报告未知。此记录应存于会被池重新创建的作业目录之外。池凭 `QP_ID`、`QP_ATTEMPT` 建立不同的工作目录，包装进程写自己的 `pid`、`boot_id` 和 `rc`。实际 QEMU 进程、模拟机内的 Host 命令另有身份与退出来源。[池派发](../../../tools/qemu-pool/qpd.py#L758) · [工作机包装](../../../tools/qemu-pool/worker/job.sh) · [池轮询](../../../tools/qemu-pool/worker/poll.sh)

`HOST-LOST` 后先对账旧工作机。重试资格取决于旧请求能否继续生效、旧资源是否仍占用、首次机会和配对条件是否仍成立。计划允许切换工作机且重试涉及的资源已证明相互独立时，可用新的作业 ID 和 `attempt_id` 重试，在报告标明变化的条件。原尝试继续持有有疑义的资源。`max_attempts_per_slot` 约束控制端授权总数，含首试。事务内登记新授权并扣减预算，`resume`、回执重传和重复取证均不消耗授权名额。

现有池还会记录并重排 `VOID`。导入按 `(pool_instance, job_id, dispatch_no)` 唯一关联，逐次保存工作机、实际派发序号、原因与可得证据。首次派发复用已登记的尝试。额外派发各获独立 `attempt_id`、`attempt_no` 和 `retry_of`，同一条池记录重读只计一次。未经授权的派发记 `authorized=false`，包装器在工作负载前返回并留下回执。缺少这份证明时保留启动未知。即使实际派发数量超过计划上限也照实入账，分别列出授权数与额外派发数。若回收的是曾经启用自动重排的历史作业，旧工作机与新工作机各自的样本、启动资格、清理义务分别入账。[池的计数与重排](../../../tools/qemu-pool/qpd.py#L450)

目前池在同一次开机的工作机重连时会回收失联作业，`do_kill` 读取旧目录中的 PID 后向该进程组发信号。接入可恢复的正式运行时，池的取消与自动孤儿回收两条路径都必须使用上节的实例核对和受控终止，回读受控作用域已空。仅调整作业的重试次数无法提供这项保证。当前 WSL 配置的工作机列表为空，以上是接口和接入验收条件。[重连处理](../../../tools/qemu-pool/qpd.py#L523) · [当前取消实现](../../../tools/qemu-pool/qpd.py#L259) · [池配置](../../../tools/qemu-pool/config.json)

## 同事实现与离线验收

核对的 `starry-test-harness` 提交为 `8edecd333e64076cf132ed7d4af20d0642a237fd`。`load_suite_plan` 检查模式版本、套件与架构。本设计沿用一次展开、多端消费。`step_resources` 汇总并去重步骤资源，调度器将 `BenchmarkHost` 等设为串行屏障。实际设备与共享对端还需要跨进程持久占用。[计划读取](../../../../xkernel-workspace/starry-test-harness/scripts/harness/plan.py#L12) · [资源展开](../../../../xkernel-workspace/starry-test-harness/src/execution_plan.rs#L87) · [调度屏障](../../../../xkernel-workspace/starry-test-harness/src/scheduler.rs#L120)

`VmSession` 为子进程建独立会话并在结束时清理后代。Rust 执行器在组长退出、超时和输出写失败时也清理进程组，并独立保留 `status` 和 `timed_out`。其已有测试用真实子进程模拟“忽略 TERM 并持有输出管道”。这里复用该验证方法，另测控制端自身被杀和恢复后的所有权。[会话清理](../../../../xkernel-workspace/starry-test-harness/scripts/harness/vm.py#L13) · [进程组执行器](../../../../xkernel-workspace/starry-test-harness/src/process_utils.rs#L111) · [同事的测试](../../../../xkernel-workspace/starry-test-harness/framework-tests/python/test_vm_session.py#L26)

首个本地验收夹具使用两个独立进程。控制端操作临时目录中的 SQLite 数据库和证据文件，目标替身持久记录收到的键、实际启动次数、对象身份和设置值。用同步屏障停在指定边界，独立测试进程对控制端发送 `SIGKILL`，用同一个 `state_root` 启动新控制端。由测试驱动控制回执丢失、重连和第三方变化。

| 注入点或输入 | 应核对的可见结果 |
| --- | --- |
| 在 `prepared` 已提交、`issued` 已提交但未发送、目标已启动但回执丢失、已收回执但未提交这四处分次杀控制端 | 各次实际启动最多一次。可去重的目标返回既有对象。单发且结果不明的入口保留占用。原始和迟到的回执属于同一 `operation_id`，同一端点只计一次。 |
| 两个进程运行不同计划，以两个设备别名申请同一硬件，同时申请共享对端。再由首个进程修改一项预设后崩溃，第三方将该值改为第三个值 | 只有一个计划得到完整资源组。另一计划持有零项。新控制端读到第三个值后不回写。独立目标仍能继续测量。 |
| 各重放一次就绪后保持存活、就绪后退出 33、采集中途断线和端点到期。另插入来自其他 Boot ID 的同名 PID/TAP | 端点完成、真实退出、观察中断和截止有各自的记录。PID 消失时状态码留空，失联时只保存最后可证的随访时间。同名新对象仍存活。 |
| 本地子进程创建忽略 TERM 并持有管道的后代。分别让组长正常结束、执行超时、证据输出写失败 | 收尾在预算内结束。原始组长状态、收尾信号和输出缺口分别可见。受控作用域中无活后代，另一个同名进程仍存活。 |
| 模拟池返回工作机 A 失联、B 重派、两次重复投递结果。A 在同一 Boot ID 回来，旧 PID 现在属于旁人 | 账中有两个派发和两个尝试，同一回执只入一次，旧 PID 未收到信号。A 的实际清理依据与 B 的数值都保留。B 缺授权时工作负载启动数为零。 |
| 正式端点已记录，在原始文件发布前后、入账前后和导出中途分别终止控制端，再连续两次 `resume` 和 `export` | 导出保留全部计划格。每份被引用的证据存在且散列相符。断续流有范围/缺口。每条源事件只入一次，无新增测量调用。复制单个完整快照可重算同一报告。 |
