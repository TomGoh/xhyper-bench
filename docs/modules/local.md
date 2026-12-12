# Linux 本地执行后端设计

本地后端实现了五阶段 `StagedAdapter` 生命周期协议：探测目标、按强弱约束应用预设并预写持久化前值、在独立进程组（`pidfd` 监督）内隔离运行负载、以本地文件 `Path` 流式采集证据、以及必达的残留进程树清理与预设还原。该实现要求 Linux 提供 `pidfd`、`/proc/<pid>/stat`、进程组、管道和支持原子发布的本地文件系统。 [端到端测试](../../tests/test_cli.py)

## `xhyper_bench.local`

外部插件从本包导入 `LocalAdapter`，在 `register` 中以状态目录和入口文件路径构造它。扩展实现 `probe`、`exercise` 和可选的 `prepare`、`calibrate`、`restore`。注册完成后 `extensions.register_extensions` 会通过 `_pin_extension` 固定已校验的插件模块与 SHA-256，避免阶段间反复重载插件或绕过 `--strict-plugins`。 [包入口](../../xhyper_bench/local/__init__.py) · [可运行的插件](../../examples/local/plugin.py)

## `xhyper_bench.local.adapter`

`LocalAdapter` 将操作 UUID 映射为 `receivers/<operation_id>/`，按五阶段契约执行：
1. `probe(slot)`：复用已固定的插件模块只读探测目标身份、产物摘要、能力、环境事实及可选 `host_boot_id` / `guest_instance_id` / `actual_artifact_components`。
2. `apply_preset(operation, before)`：在共享的 `prepare_timeout_s`（或 `stage_timeouts.preset_s`）统一截止预算内依次运行 `prepare(slot)`、回读 `probe(slot)` 与可选 `calibrate(slot)`。**在调用 `module.prepare(slot)` 之前**，适配器先在 `pause_stage_timeout()` 保护下将 `{"prepare_entered": True, "prepare_completed": False, "applied": {}, ...}` 原子写入 `receivers/<op_id>/preset_state.json` 并经引擎 `set_checkpoint` 落盘到 SQLite，因此即使 `prepare` 写入设备或文件后直接 `os._exit` / `SIGKILL` 绕过 `finally`，`resume` 仍能识别未完成的准备并执行还原或保持 `held_unknown`，绝不返回 `not_needed` 放锁。`prepare` 结束后（含异常/超时路径的 `finally`），进程环境变量的变化（`{key: {"previous": ..., "applied": ...}}`）**仅**原子写入本机 `0o600` 权限的 `receivers/<op_id>/private_env.json`；公开的 `preset_state`、SQLite 检查点与 `preflight.json` 仅保留键名列表 `env_keys`，不包含任何环境变量原始值。随后按 Profile 的 `required` / `best_effort` / `record_only` 规则评估（运行时 `capabilities` 覆盖静态缺项，未声明且值为 `None` 的事实标 `unknown`）并更新 `preset_state.json`。
3. `run_case(operation, preset_state)`：从本机私有 `private_env.json` 读取 `env_overrides`（不从公开状态读取，不进入导出），调用 `run_isolated_case` 在新会话与私有工作目录内运行 `exercise`，严格执行 `timeout_s`，准备阶段耗时不占用用例超时。
4. `collect(operation, run_result, preset_state)`：无论成功、超时或错误均以 `Path` 流式交付 `stdout`、`stderr`、`receipt.json`，并透传指标、检查行与非空单元标识（不以 `None` 遮蔽 `preset_state`）。
5. `cleanup_and_restore(operation, preset_state, run_result)`：调用 `kill_recorded_worker` 核对 `worker.json` 的 PID 与启动刻度并清理进程组/会话内全部存活后代，并显式记录 `worker_exited = proc_cleanup in ("verified", "not_needed")`；若本进程在 `apply_preset` 期间修改过环境变量，则从本机 `private_env.json` 读取前值，仅在当前值仍等于已应用值时将其还原（被第三方改写时记 `partial` 而不盲目覆盖），公开的 `restore.env.<key>` 检查行仅输出符号值（`"restored"` / `"third_party_modified"` / `"missing_restore_record"`），绝不泄漏任何环境变量原值；若 `applied` 非空而插件未定义 `restore` 钩子，必须返回 `cleanup_state="held_unknown"`（进程退出不能证明设备或文件预设已还原）；当 `prepare` 中途崩溃、异常或超时未完成（`prepare_incomplete`）时仍会调用插件 `restore(slot, applied)`，且插件未返回 `verified` 或任意恢复检查行状态为 `mismatch` / `fail` 时不得返回 `verified`（`prepare_incomplete` 下保持 `held_unknown`，其余路径降为 `partial`）。清理结果写入内容散列命名的 `cleanup/<sha>.json`，且仅在 `worker_exited` 为真后才附带 `stdout`/`stderr`，支持 `held_unknown` 经 `resume` 无冲突闭环。 [适配器](../../xhyper_bench/local/adapter.py) · [五阶段与崩溃恢复测试](../../tests/test_cli.py)

## `xhyper_bench.local.supervisor` 与 `worker`

`supervisor` 在新会话拉起工作子进程后，通过启动就绪管道让子进程等待，直到含 PID、PGID 和 `/proc/<pid>/stat` 启动刻度（保留僵尸态有效刻度）的 `worker.json` 落盘后再放行，消除 `Popen` 与记录发布间的崩溃窗口。观察阶段通过 `pidfd`、启动通知管道与全整数纳秒截止时刻监督退出；结束或恢复时，`proc_identity`、`_pgid_live_members` 与 `kill_recorded_worker` 严格区分“内核确认不存在（`FileNotFoundError` / `ProcessLookupError` / `ENOENT` / `ESRCH`）”与“无法观察（`PermissionError`、其他非 `ENOENT`/`ESRCH` 的 `OSError` 或 `stat` 格式异常，抛出 `ProcUnobservableError`）”，一旦 `/proc` 枚举或读取受限一律返回 `held_unknown` 而绝不误判为 `verified`；`start_ticks` 缺失时拒绝按裸 PID 发信号（无 `receipt.json` 则返回 `held_unknown`），有效时扫描 `/proc/*/stat` 清除含孤儿孙进程在内的全部存活成员并等待进程组彻底清空。`worker` 收到就绪信号后以 `strict=True` 核验 `extension_sha256` 再加载插件，发布 `started.json`、执行 `exercise(operation)` 并写出 `outcome.json`。 [进程监督](../../xhyper_bench/local/supervisor.py) · [工作进程](../../xhyper_bench/local/worker.py)
