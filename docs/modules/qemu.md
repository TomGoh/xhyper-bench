# 在本机运行 Primary VM 实验

[实验设计](../qemu-xhyper-baseline.md) · [工作机与控制协议](qemu-worker.md) · [环境证据](environment.md) · [可选工作机池](qemu-pool.md)

控制端默认在当前 Linux 机器执行，无需固定设备、共享调度服务或内部网络。需要 Python 3.10 及以上、可用的 Linux 进程和资源接口、可写的 /run/lock、支持 AArch64 virt 的 QEMU 及兼容的 XHyper 构建产物。只做规划或运行自动化测试时无需安装模拟器。

## 先验证计划

在仓库根目录使用随包的 `builtin:qemu` 扩展。示例清单的路径与摘要是占位值，只用于验证计划结构。

```sh
uv sync --locked
run_dir=$(mktemp -d)
uv run --locked xhyper-bench --plugin builtin:qemu plan examples/qemu/host-only.json \
  --inventory examples/qemu/inventory.example.json --out "$run_dir/example.json"
```

## 准备输入

给每个变体准备一个独立的只读成品目录。先用对应版本的 XKMake 验证构建与打包，再导出无盘模式的启动参数。工具链和构建日志留在实验档案中。

| 文件 | 用途 |
| --- | --- |
| `xhyper.img`、`rootvm.gpkg`、`Image` | 正常构建的最终镜像、Manager 包和 Primary 内核。校验完整摘要及两个嵌入段的实际字节。 |
| `host-initrd.img` | 测试环境，参见[打包步骤](qemu-worker.md)。所有对照变体用完全相同的字节。 |
| `qemu.argv0` | `xkmake run` 的 `--qemu-argv0` 输出，NUL 分隔。只接收[已实现的无盘模板](../../xhyper_bench/qemu/launch.py)，程序和镜像路径在本机重定位。 |
| `PACK-LOCK.json` | 可信构建端记录 `profile="qemu"`、`hyp_commit`、`host_commit`、`xhyper_image_sha256`、`rootvm_sha256`、`host_image_sha256`。提交均用完整散列。 |
| `host-build-identity.json`、`host.config` | 锁中引用构建回执时必须一并提供。校验回执摘要、正常构建、源码提交和树、干净状态及内核和配置摘要。提供独立配置时还会逐字节核对嵌入的配置。 |
| 可选 `manager-result.json` | 读取 `manager_commit`、`abi_commit` 和 `files["rootvm.gpkg"]` 并核对包摘要。 |

内核基线要求 AArch64 Klinux，内建 `CONFIG_XHYPER=y`。构建时保留 IKCONFIG，`SOURCEVERSION` 使用与 `host_commit` 一致的完整提交号。构建系统可能保留较早的 release 后缀，不能从 `uname -r` 反推提交。生成 inventory 和工作机执行时都检查 Image 内部的 release、源码提交、配置和归档成员，启动后还要从 Primary 的 `/proc/misc` 读到唯一注册号。使用 Guest 时要求两个 Image 和两层控制程序分别逐字节一致。清单同时记录 Guest initrd、crosvm、探针和工具清单摘要，并复核清单中的程序内容。

首版选用 Cortex-A76、GICv3、virt、2 个 vCPU、2 GiB RAM、无网卡、`-nographic`。保持 `xhyper.mode=host console=ttyAMA0 rdinit=/sbin/init random.trust_bootloader=on`。缺省加速器显式补成 `tcg,thread=multi`。禁止用任意 shell 字符串拼装 QEMU 选项。摘要可以检查内容一致性，源码归属仍依赖可信构建记录。

## 运行与复核

先将 `REFERENCE_BUNDLE` 指向成品目录。省略候选时生成同版本 A/A。对照新版本时在生成清单命令中加入 `--candidate "$CANDIDATE_BUNDLE"`，每次实验使用新的输出目录。可通过 `--qemu` 指定模拟器绝对路径。

```sh
set -eu
root=$(mktemp -d)
bench() {
  uv run --locked xhyper-bench --plugin builtin:qemu --strict-plugins \
    --state-root "$root/state" "$@"
}
uv run --locked python -m xhyper_bench.qemu.artifacts \
  --reference "$REFERENCE_BUNDLE" --out "$root/inventory.json"
bench plan examples/qemu/host-only.json --inventory "$root/inventory.json" --out "$root/plan.json"
bench inspect "$root/plan.json" --inventory "$root/inventory.json"
bench run "$root/plan.json" --inventory "$root/inventory.json"
id=$(uv run --locked python -c 'import json,sys; print(json.load(open(sys.argv[1]))["plan_id"])' "$root/plan.json")
bench export "$id" --out "$root/export"
bench report "$root/export" --reference reference > "$root/report.json"
bench trend "$root/export" --format markdown > "$root/trend.md"
uv run --locked python -m xhyper_bench.qemu.regression "$root/export"
```

只有已跑完的计划才适合最后的判定。未取得资源时 Slot 会等待。中断后使用相同状态目录运行 `bench resume "$id" --inventory "$root/inventory.json"`，不要重新生成计划。每个修订使用独立导出目录。判定命令默认要求首试完成、清理确认、每项指标可采纳、每组至少一对且无失配。正式区间需要更多样本，可加 `--minimum-pairs 6`。返回结果分开给出功能完成情况 `functional`、可比性 `quality` 和性能判定 `performance`。没有提前指定界限时，性能状态为 `not_evaluated`，通过仅说明功能和数据质量满足要求。生命周期的 `functional.lifecycle` 按计划格列出授权首试、首次就绪、首次正常退出、下一次就绪及第二次正常退出。缺少端点证明时不补算，失败格的端点仅用于定位。

控制端和工作机应来自同一份固定安装或只读源码快照。内置扩展从 2.0 起将包内 Python 文件与计划模式的 SHA-256 冻结到 `slot.executor_sha256`。启动前和结束后再次检查，实际执行身份通过 `launch.json` 和 `worker.executor` 进入报告。换进程后若执行器不匹配，待启动的格停在 `executor_mismatch`。先使用原执行器恢复既有计划，换版实验另建计划。该约束独立于普通第三方插件的漂移记录。旧快照仍可离线读取。

## 隔离边界

默认模式 `exclusive` 对整台 Linux 工作机登记排他占用。多个控制器需在相同的 PID、挂载和锁命名空间中运行，并共享 /run/lock。额外的设备、电源、存储和对端用清单中的 `resources` 指定，所有相关计划共用状态根。每次启动有独立的只读输入副本、进程会话、串口管道和证据目录。

本地清单生成器可用 `--cpus 0-3` 限制模拟器。只有在已配置的 cgroup v2 隔离分区内才可选 `--isolation partitioned`。需要 CPU 集合与该分区完全一致、包含完整 SMT 同胞核、有内存上限且禁用交换。并行任务须使用不同的缓存域与 NUMA 内存节点。分区能力不足时拒绝启动。框架不以管理员身份改变机器配置。

工作机采集窗口前后的资源快照，窗口内定期检查归属、分区和线程掩码。机器条件改变时单独分组，观测期内失配会排除成绩。WSL 等环境无法确认外层状态时，正式计划保留原值并标记缺证。若只需对运行流程和量程进行试验，在作者计划中明确设置 `"analysis_set": "diagnostic"`。诊断计划仍检查已知冲突，不能通过正式判定。共享总线、后台服务和采样间隙的短时扰动可能仍然存在。

托管 CI 只加载公开示例、模拟通道和本机探针测试。真实实验在可信环境中使用自有输入。控制端只运行可信插件，导出前检查串口原始日志中是否有不应发布的信息。

## 生成重复实验

使用 `python -m xhyper_bench.qemu.experiment` 生成作者输入，随后仍通过 `plan` 冻结。省略 `--guest` 时用两个镜像做提交对照。使用相同构建的两份别名可做 A/A。指定 `--guest` 时比较同一参考镜像有无该干扰；再加 `--cross` 可同时考察候选提交。默认 8 个区组。每轮按种子打乱平衡序列的行次，双变体每两行各有一次 AB 和 BA，四组合每四行覆盖全部有向相邻关系。单区组用于冒烟。固定 `--seed` 可重放顺序。

```sh
uv run --locked python -m xhyper_bench.qemu.experiment host.cpu.fixed \
  --blocks 6 --seed 42 --out "$root/aa.json"
uv run --locked python -m xhyper_bench.qemu.experiment host.cpu.integer \
  --parameters '{"seconds":30}' --guest cpu --cross --out "$root/cross.json"
```

有事先确定的实际容忍量时，向生成器传入 `--performance-thresholds '{"host.cpu.sha256_elapsed_ns":1000000}'`。该示例允许 1 毫秒的绝对差值，仅用于说明单位。先在相同配置下用独立的 A/A 实验验证容忍量。只有正式差值区间完全落入预设范围才能判等效。超出界限按指标方向区分改善和退化，区间跨界、两种实际先后顺序的点值对数不平衡，或任一顺序的中位差值与整体判定不一致时，结论未定。交叉比较只对相对参考改变单个因素的组合做阈值判定。

干扰用例要留出 Guest 启停预算和足够长的重叠窗口。创建循环的负载必须跨越至少一次关机和重建。必要时用 `--timeout` 调整整个执行窗口的秒数。`--diagnostic` 用于工作机信息不足时的流程验证。更换协议、工作机配置和模拟器后重新做 A/A。

同一 Linux 控制机上的其他本地执行目标可以在清单中加入 `resources: ["worker:local"]` 使用相同的整机占用。第三方程序绕过工作机仲裁时，框架只能通过可见资源变化及外部进程检测提示风险。

确认模拟器停止后，执行器删除本次操作私有的两个启动文件，保留原始证据。控制器硬退出时，下次恢复根据同一操作目录完成删除。若仍有写入者、启动身份丢失或私有输入目录包含未知内容，则继续保留占用。
