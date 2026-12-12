# 执行引擎

引擎把一个计划格（Slot）落实为一次或多次有序尝试（Attempt）。每次尝试只登记一个操作。重试创建新操作，恢复使用原操作标识。操作、资源占用、原始证据和计分资格各有自己的生命周期。

## 从计划进入调度

[Engine](../../xhyper_bench/engine/controller.py) 接收已展开的计划和按名称索引的适配器。`run` 校验计划版本、标识、预算、目标和资源，登记规范 JSON 字节及摘要。同一计划标识只能复用内容完全相同的输入。`resume` 从账本读取原计划，两者都在计划独占锁内调用 [scheduler.drive](../../xhyper_bench/engine/scheduler.py)。只读的 `snapshot` 在单个读事务内取得一致修订，`evidence_root` 返回该计划的原始文件根目录。

调度器先发布冻结计划。已关闭计划直接返回，其他计划先核对会话、登记插件漂移、恢复未决操作，再按冻结顺序遍历。未解决的格会阻挡同区组后项及占用相交资源的后项。其他格仍可推进。

| 格的状态或原因 | 下一轮如何处理 |
| --- | --- |
| `waiting / resource_busy` | 等待资源全部可用，再创建尝试。 |
| `waiting / capacity_unavailable` | 首次等待不占资源，也不创建尝试。若已有 `prepared`，沿用原操作。 |
| `waiting / probe_error` | 保留原 `prepared`，再次只读探测。 |
| `waiting / session_open_error` | 先按持久会话标识查清上次打开的结果。 |
| `held_unknown` | 保留占用，按已登记的协议核对原操作。 |
| `pending` | 上次尝试已记录但未完成，尚有预算时创建新尝试。 |
| `completed`、`exhausted` | 本格结束，分别表示已完成和预算耗尽。 |

所有格结束且无未决会话时，计划由 `running` 经 `draining` 进入 `closed`。只剩待核实的尝试或会话时，计划停留在 `draining`。恢复后若有新工作则回到 `running`。关闭只表明调度结束，实际完成率见[报告模块](reporting.md)。

## 账本与资源归属

[store.py](../../xhyper_bench/engine/store.py) 在共享的 `state_root` 管理 SQLite 和 `locks/<plan_id>.lock`。同一计划由 `flock` 互斥，不同计划通过同一数据库的资源名称协调。SQLite 使用 WAL、外键和 `synchronous=FULL`。写事务以 `BEGIN IMMEDIATE` 开始。后端调用、文件拷贝与散列均在短事务之外完成。

| 表 | 持久化事实 |
| --- | --- |
| `plans`、`slots` | 冻结字节、摘要、修订号、格的顺序和状态。 |
| `attempts`、`operations` | 格内唯一的尝试序号、重试关系、请求、摘要、协议、检查点和回执。 |
| `resources`、`claims` | 资源代次与持有人。部分唯一索引保证一个资源只有一条未释放的占用。 |
| `sessions` | 会话标识、资源并集、当前持有人、打开上下文、可序列化句柄和关闭状态。 |
| `pending_evidence` | 回执提交前需要核对的证据名称和预期摘要。 |
| `events`、`observations` | 按计划排序的事件，以及按尝试归属的检查、指标和原始文件索引。 |

[attempts.py](../../xhyper_bench/engine/attempts.py) 将显式资源与隐式的 `target:<target_id>` 合并，原子取得整组资源、递增代次并生成尝试和操作。[sessions.py](../../xhyper_bench/engine/sessions.py) 对连续的同适配器、区组和变体取完整资源并集。跨格交接在同一事务内转移全部占用和会话持有人。

**对外释放只有一个判据。** 当前持有人的尝试必须已到 `recorded`，且该持有人没有任何未关闭会话。`release_claims_if_recorded` 在写事务内同时检查这两项。无论单格清理和会话关闭谁先成功，另一项未确认时，竞争计划都必须等待。会话回收协议见[适配器设计](../design/adapters.md)。

## 五阶段交付

[operations.py](../../xhyper_bench/engine/operations.py) 负责调用次序、异常处理、恢复和回执提交。[stages.py](../../xhyper_bench/engine/stages.py) 负责身份、检查点和清理判据。

1. 引擎把计划格副本交给 `probe`。探测成功后先提交 `issued` 和 `adapter_protocol`。实际目标不符时，记录前提失败，跳过预设和负载。
2. 引擎向支持 `set_checkpoint` 的后端注入同步回调。回调递归合并恢复记录，保留每项第一次登记的 `previous`。适配器接收各自独立的参数副本，修改副本不会改变冻结请求和后续恢复依据。
3. `apply_preset` 确认可执行且目标一致后才调用 `run_case`。负载异常或超时后仍尝试 `collect`。每个阶段显式提供的绑定必须与操作原件一致。身份追踪保留各阶段发现的冲突。
4. 引擎接管测量证据，随后使检查点失效、解绑回调并调用 `cleanup_and_restore`。即使证据处理或解绑失败，清理仍会执行。进程被强制终止时由下一次 `resume` 接手。
5. [receipts.py](../../xhyper_bench/engine/receipts.py) 校验执行结局、字段类型、观测唯一性和原始证据引用。回执事务同时更新操作、尝试、索引、事件与资源占用。非法回执保留占用并标记原因。

旧式 `OperationAdapter` 首次调用 `apply`，恢复只调用 `inspect`。操作发出后若适配器协议发生变化，引擎以 `protocol_mismatch` 保持挂起。五阶段协议的恢复路径只做清理和取证，绝不重放同一次测量。

## 证据交接与故障恢复

[stage_evidence.py](../../xhyper_bench/engine/stage_evidence.py) 记录每份证据来自哪个阶段。同名异文使用阶段目录区分并重写引用。引擎保存清理证据的名称映射，在恢复时沿用原路径。同键同窗但值或引用不同的检查按 `observation_index` 区分。引擎只将负载和采集阶段的测量来源分配给指标。预设、清理、恢复与生命周期记录可以解释执行过程，无法独立证明指标值。

[evidence.py](../../xhyper_bench/engine/evidence.py) 将 `bytes` 或本地 `Path` 发布到 `runs/<plan_id>/attempts/<attempt_id>/raw/`。流式文件按 64 KiB 分块处理。文件及目录同步后才对外确认。已有路径同文可以重放，异文存入 `.conflicts/<sha256>/`，保留冲突记录和资源占用。

| 中断位置 | 可恢复的数据和处理方式 |
| --- | --- |
| 已登记预期摘要，部分原始文件已发布 | 恢复按名称和摘要核实完整文件，登记 `evidence_recovered` 事件及缺失项。 |
| 测量文件已发布，清理或回执事务尚未完成 | 归档已核实日志，尝试记为 `interrupted`，不从日志补造成绩。 |
| 已有有效测量回执，清理待定 | 保留原测量，只追加恢复检查和证据。重复返回完全相同的清理回执不会增加修订。 |
| 尝试已记录，会话关闭失败 | 只恢复会话。确认关闭后重新检查释放条件。 |

[组合故障测试](../../tests/test_recovery.py) 验证两种恢复顺序、不可读文件、控制端硬退出、错误目标、请求突变和检查冲突。[执行测试](../../tests/test_engine.py) 覆盖重试、并发、快照和旧协议兼容。
