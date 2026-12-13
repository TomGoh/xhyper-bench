# Linux 本地执行后端

[LocalAdapter](../../xhyper_bench/local/adapter.py) 在控制机上运行一个前台用例。每次尝试使用独立的工作目录和 Linux 会话。控制器负责取得资源、保存检查点和决定是否重试，本地适配器负责核对目标、还原设置和证明工作会话已经停止。

本地后端依赖 Linux 的 `/proc`、`pidfd`、信号、管道及支持原子发布的本地文件系统。插件及其后代须留在工作会话内。会自行建立新会话或向外部服务派发任务的程序应由专用适配器管理。

## 一次尝试怎样执行

| 阶段 | 控制器与本地适配器的约定 |
| --- | --- |
| `probe` | 插件只读探测身份、组件、能力和环境。适配器只公开声明过的身份字段、能力，以及 Profile 或 `condition_policy` 选中的事实。 |
| `apply_preset` | 适配器在进入 `prepare` 前同步保存进入标志。插件逐项登记外部设置再写入。适配器重新探测、核对软硬约束并调用可选的 `calibrate`。这三项共享 `stage_timeouts.preset_s`，默认使用 `prepare_timeout_s`。 |
| `run_case` | 监督进程先记录工作进程身份，再放行工作进程。工作进程核验注册时固定的插件和依赖清单，写入启动时刻后执行 `exercise(operation)`。 |
| `collect` | 引擎从运行回执读取指标与检查。适配器以文件路径交付 `receipt.json`，并在确认工作会话停止后交付 `stdout`、`stderr`。 |
| `cleanup_and_restore` | 适配器核实停止结果，恢复当前控制进程的环境，再核对目标并恢复外部设置。控制器中断时，`resume` 从持久记录继续清理，不接续上一次测量。 |

## 外部设置的写前登记

无需预设时可以省略 `prepare`。如果提供此钩子，加载器检查它是否显式声明必需的仅限关键字参数 `checkpoint`。钩子成功时返回 `None`。返回其他值会使预设失败，适配器跳过工作负载并按已登记的记录清理。

[PresetJournal](../../xhyper_bench/local/presets.py) 按操作隔离恢复记录。每次写入设备或文件之前，先调用 `checkpoint` 登记原值和拟写值，等待调用成功返回后再写入。重复登记同一键时，适配器保留首次前值并更新拟写值。

下面以一个独占的文件设置为例。插件须按实际平台实现 `read_mode` 和 `write_mode`，并在读回和写入间排除其他写入者。

```python
def prepare(slot, *, checkpoint):
    previous = read_mode()
    desired = slot["profiles"]["host"]["settings"]["host.mode"]["value"]
    checkpoint({"applied": {"host.mode": {"previous": previous, "applied": desired}}})
    write_mode(desired)


def restore(slot, applied):
    item = applied.get("host.mode")
    if item is None:
        return {"cleanup_state": "held_unknown"}
    current = read_mode()
    if current == item["applied"]:
        write_mode(item["previous"])
    elif current != item["previous"]:
        return {"cleanup_state": "partial", "checks": [
            {"key": "restore.host.mode", "status": "mismatch", "value": "third_party_modified"}
        ]}
    if read_mode() != item["previous"]:
        return {"cleanup_state": "held_unknown"}
    return {"cleanup_state": "verified", "checks": [
        {"key": "restore.host.mode", "status": "verified", "value": True}
    ]}
```

恢复器必须支持在写入前、写入后以及已恢复后再次调用。每个写前登记的键都需要一条 `restore.<键>` 检查，明确声明 `status="verified"` 并给出有效的核验结果。示例用布尔值表示回读成功，避免公开原值。复杂的关联设置还需要由插件按依赖顺序恢复。

恢复证明覆盖全部已登记的键。缺少私有记录、必要的恢复器、明确的清理状态或任一键的读回证明时，适配器保持 `held_unknown`。若在第一次登记前中断，恢复器也必须独立核实现场才能确认清理完成。

## 数据边界

每个操作使用 `receivers/<operation_id>/`。表中的私有文件由同目录临时文件原子发布，权限为 `0600`。恢复未结束前需要保留整个状态目录。

| 记录 | 用途 | 公开范围 |
| --- | --- | --- |
| `private_preset.json` | 保存操作标识以及每个已登记设置的前值和拟写入值。 | 仅本机恢复器可用。 |
| `private_env.json` | 保存 `prepare` 修改的进程环境变量前值和生效值。 | 仅本机工作进程启动与当前控制进程恢复使用。 |
| `preset_state.json` | 保存进入与完成标志、设置键名占位、私有恢复记录摘要、环境变量键名、身份和公开检查。 | 同步到 SQLite 检查点，正常完成预设后发布为 `preflight.json`。 |
| `restore_env.json` | 保存环境恢复检查的符号结果，延迟清理时沿用。 | 检查行公开 `restored`、`third_party_modified` 或 `missing_restore_record`。 |
| `worker.json` | 保存内核启动标识、工作进程号、进程组和启动刻度。 | 仅本机监督与恢复使用。 |

工作进程默认继承 `PATH`、`LANG`、`LC_ALL`、`LC_CTYPE`、`TZ`、`TMPDIR` 和预设修改的变量。监督进程指定框架自身的模块搜索路径。若程序依赖其他已有变量，在构造适配器时用 `worker_env_keys` 逐项声明。请求只记录额外变量名。

环境变量由适配器自动恢复，插件无需重复登记。当前值若已被第三方改变，适配器保留该值并记录差异。重启后的控制器不会将旧进程环境写入自己的环境。插件应只在已声明的事实、校准结果、检查、指标及标准流中输出允许公开的内容。原始日志会随结果包导出。

## 进程监督和恢复

[监督进程](../../xhyper_bench/local/supervisor.py) 为每次尝试建立独立会话。[工作进程](../../xhyper_bench/local/worker.py) 在启动管道上等待。监督进程只有在取得实际启动刻度且同步写入 `worker.json` 后才发送启动字节。无法确认身份时，用例不会启动。

`LocalAdapter.manages_case_timeout` 为真，启动、执行和停止使用各自的预算。

| 预算 | 起止边界 | 默认值 |
| --- | --- | --- |
| `stage_timeouts.boot_s` | 从放行工作进程到收到启动通知。 | `prepare_timeout_s`，默认 60 秒 |
| `timeout_s` | 从 `started.json` 记录的单调时刻到工作负载返回。 | 冻结计划格的用例时限 |
| `stage_timeouts.stop_s` | 直接子进程的退出等待和同会话成员的清理共享剩余时间。 | 2 秒 |

停止时，监督进程扫描同一进程组或会话中的存活成员，包括组长先退出和子进程另建进程组的情况。它先取得成员的 `pidfd`，再复核会话归属和启动刻度，通过 `pidfd` 发送信号并重新扫描。原内核已重启时，旧进程已退出，持久设置仍需单独核验。

无法读取进程状态、启动刻度缺失或停止超期时，适配器返回 `held_unknown`，即使目录中已有运行回执也保持占用。控制器确认原写入者停止后，适配器再核对目标身份、已登记的 `host_boot_id` 和私有记录摘要。核验失败时推迟设备还原，避免把旧设置写入另一台设备。清理结果以 `cleanup/<摘要前缀>.json` 保存，后续恢复可追加证据。

[本地故障回归](../../tests/test_local.py) · [命令行测试](../../tests/test_cli.py) · [扩展开发指南](../extensions.md) · [执行引擎](engine.md)

## 与其他目标共享工作机

本地程序测量当前工作机的 CPU 或内存时，在目标、场景或用例的 `resources` 中声明 `worker:local`。调度先检查容量，适配器在预设前登记整机占用，确认程序退出及设备恢复后释放。这样即使使用不同状态目录，本机 QEMU 与这类目标也不能重叠。外部板卡仅将控制机用于发送命令时，按实际共享的设备、链路和电源声明资源。自定义适配器可复用[工作机占用接口](../../xhyper_bench/isolation.py)。
