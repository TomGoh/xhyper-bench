# 控制端、执行记录与恢复

一次 PD2508 启动请求可能已经打开了桌面 Guest，ADB 连接却在回执到达前断开。一次 QEMU Host 用例可能已经取得有效应答，QEMU 进程仍在运行。控制端保存每个请求和现场证据，以便重连后确认执行到哪一步、还能接回哪些数据、哪些资源需要收尾。[初稿](../experiment-framework.md) · [审计第 2、4、7 项](../../artifacts/reviews/2026-12-09-astra-audit.md)

## 控制端接口

[控制器](../../xhyper_bench/engine/controller.py) 在一个共享状态目录内协调多份实验。每个计划只允许一个写控制器。另一个计划可以并行取得无冲突资源。不同状态目录和不同控制机需要外部仲裁。

| 接口 | 行为 |
| --- | --- |
| `Engine.run(plan, adapters, *, extension_drifts=None)` | 在计划锁内登记输入并推进一次调度。同一标识与内容可重入，内容发生变化则拒绝。 |
| `Engine.resume(plan_id, adapters, *, extension_drifts=None)` | 按已登记的计划恢复。已关闭计划不再递增修订。 |
| `Engine.snapshot(plan_id)` | 读取一致修订，不触发后端。 |
| `Engine.evidence_root(plan_id)` | 返回对应的原始证据目录。 |

五阶段后端的参数、回执与时间预算见[适配器边界](adapters.md#适配器边界)。本章描述实际持久化边界。具体的远端派发和设备操作由平台后端实现。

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
| `attempts` | 尝试标识、格内序号、重试关系、授权、观察终点、实际身份和清理状态。 |
| `operations` | 操作标识、所属尝试、冻结请求及 SHA-256、交付协议、恢复检查点和已确认回执。 |
| `resources`、`claims` | 规范资源名、代次、占用者和释放状态。每个资源最多有一条未释放占用。 |
| `sessions` | 会话标识、当前尝试、适配器、区组、变体、资源并集、上下文和可持久化句柄。 |
| `pending_evidence` | 文件接管前登记的尝试、逻辑文件名和预期摘要。 |
| `events`、`observations` | 修订事件与按尝试归属的检查、指标、证据索引。 |

第一次外部操作前，引擎从冻结字节发布 `plan.json`。测量证据先登记预期摘要，再将 `bytes` 或 `Path` 原子发布到尝试目录。回执提交同时登记正式引用并移除待核对项。若中途崩溃，恢复按预期摘要接回已发布文件，缺失或不匹配的文件列入恢复事件。已归档的中断日志可用于诊断，不能据此补造观测。文件冲突、分块拷贝和引用重写见[执行引擎](../modules/engine.md)。

导出器从同一个 SQLite 读事务取该 `revision` 的全部行，只收其引用的不可变原始文件。它在同一文件系统的临时目录内写 JSONL、复制或硬链接原始字节。`snapshot.json` 记录 `schema_version, plan_id, plan_sha256, revision` 和各文件行数，`SHA256SUMS` 覆盖元数据、数据行与原始文件。校验大小和散列、刷新文件和目录后，将目录原子更名并刷新父目录。`CURRENT` 由单写者原子前移到已完成的版本。证据路径均相对快照目录，复制一整个 `exports/<revision>/` 即可离线报告。控制端断电或磁盘写满时可读取最近一次发布，事务存储恢复后再签发新的操作请求。

## 获取所有权与发送操作

若后端支持只读排队，引擎先等待可用容量，再在事务中取得全部占用并创建 `prepared` 操作。启用跨格会话时，先登记整段打开意图再调用后端。只读排队和探测失败不会发出正式操作。探测完成后，控制端先提交 `issued` 和协议类型，再允许应用预设或执行旧式 `apply`。

进程退出会释放本机计划锁，账本中的资源占用继续生效。恢复方先核对未关闭会话，再处理未决操作。只有当前持有人已完成尝试清理，且没有未关闭会话，资源才可移交给其他计划。跨格转移占用与变更持有人在同一事务内完成。

| 账本中的事实 | 恢复动作 |
| --- | --- |
| 只有 `prepared` | 重新验证前提，继续同一操作。打开结果未知的会话必须先核对。 |
| 五阶段 `issued`，缺有效测量回执 | 只调用清理和恢复，归档已核实日志，将尝试记为 `interrupted`。需要重跑时另建尝试。 |
| 已收到测量回执，清理为 `held_unknown` | 保留测量与原引用，只补齐清理。未确认前不进入正式统计。 |
| 尝试已记录，会话未关闭 | 继续核实原会话，禁止竞争者取得资源。 |
| 旧式 `issued` 或待定操作 | 由 `OperationAdapter.inspect` 查询原操作。不能确认时继续保留占用。 |
| 协议改变、目标不可核实或回执绑定冲突 | 保留原操作与占用，等待兼容后端完成核验。 |

新后端若支持跨控制机恢复，还需在目标端隔离旧代次、记录唯一作业并证明旧请求无法再次生效。裸设备操作缺少接收端去重保证时，不得自动重发。

## 观察截止、真实退出与收尾

计划的可变执行状态为 `frozen`、`running`、`draining`、`closed`。全部格进入终态（`completed` 或 `exhausted`）且所有会话已关闭时，经 `draining` 推进到 `closed`。只剩待核实的操作或会话时，计划停在 `draining`。恢复后如有新的重试格，计划切回 `running`。尝试从 `preparing` 经 `observing` 进入 `recorded` 或 `held_unknown`。五阶段适配器在控制端中断后的恢复发生在 Slot 边界：调用 `cleanup_and_restore` 清理残留并还原预设，将受污染尝试记为 `observation_end="interrupted"`（不计分）并释放资源；若首次尝试已含测量回执但清理为 `held_unknown`，延迟恢复保留既有证据引用与 `identity_issues` 并允许追加 `restore.*` 检查行与内容散列命名的清理证据，重复回放相同的 `held_unknown` 恢复保持幂等（0 新增检查、0 修订号递增）；若失败原因为 `apply_preset_error`，恢复时仅接受显式 `verified`/`partial` 才放锁。

| 事实字段 | 记法 |
| --- | --- |
| `start_state`、`observation_end` | 启动为 `confirmed`、`not_started` 或 `unknown`。观测结束保存 `endpoint`、`target_exit`、`deadline`、`prerequisite`、`interrupted` 或 `observer_lost`。进行中为 `null`。 |
| `target_state`、`target_exit` | 分主体记录 `running`、`exited`、`absent`、`unknown` 或 `not_started`。`target_exit` 为已知整数退出码（要求 `target_state="exited"`），未知值为 `null`。 |
| `cleanup_state` | `not_needed`、`pending`、`verified`、`partial`、`held_unknown`。`held_unknown` 强制保留资源占用；`partial` 在报告层显式记为 `partial_cleanup` 排除计分。 |

框架按[分阶段预算](adapters.md#时间预算)限制同步调用。本地监督进程以单调时钟分别限制启动、观察和停止。未来远端后端还应记录执行者、截止时刻和该时钟所属 Boot ID。重连时只允许核对状态和执行清理。只剩断线前最后一次反馈时，将中间时段记为未知。到截止先封存观察边界和已知的局部输出，再执行有界的取证与收尾。证实目标在截止仍未到达端点才可提供右删失下界。外部进程结束、采集器先退出、Guest 提前退出 33 和控制端发信号是四件可独立发生的事。QEMU Host 收到有效应答即可完成对应观测，之后监视器退出由另一操作记录。

本地后端先记录工作进程的启动标识、进程组和启动刻度，再通过就绪管道允许其执行。启动身份不可核实时拒绝放行。清理时按会话和进程组枚举后代，并通过进程文件描述符再次核实身份。缺失可信身份时，单独的回执文件不能证明进程树已经退出。远端作业也须有等价的独占范围与停止证明。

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
