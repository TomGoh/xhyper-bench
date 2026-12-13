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
| 可选 `manager-result.json` | 读取 `manager_commit`、`abi_commit` 和 `files["rootvm.gpkg"]` 并核对包摘要。 |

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

只有已跑完的计划才适合最后的判定。未取得资源时 Slot 会等待。中断后使用相同状态目录运行 `bench resume "$id" --inventory "$root/inventory.json"`，不要重新生成计划。每个修订使用独立导出目录。判定命令默认要求首试完成、清理确认、每项指标可采纳、每组至少一对且无失配。正式区间需要更多样本，可加 `--minimum-pairs 6`。命令只判定能否比较，没有内置性能退化阈值。

## 隔离边界

默认模式 `exclusive` 对整台 Linux 工作机登记排他占用。多个控制器需在相同的 PID、挂载和锁命名空间中运行，并共享 /run/lock。额外的设备、电源、存储和对端用清单中的 `resources` 指定，所有相关计划共用状态根。每次启动有独立的只读输入副本、进程会话、串口管道和证据目录。

本地清单生成器可用 `--cpus 0-3` 限制模拟器。只有在已配置的 cgroup v2 隔离分区内才可选 `--isolation partitioned`。需要 CPU 集合与该分区完全一致、包含完整 SMT 同胞核、有内存上限且禁用交换。并行任务须使用不同的缓存域与 NUMA 内存节点。分区能力不足时拒绝启动。框架不以管理员身份改变机器配置。

工作机采集窗口前后的资源快照，窗口内定期检查归属、分区和线程掩码。机器条件改变时单独分组，观测期内失配会排除成绩。WSL 等环境无法确认外层状态时，正式计划保留原值并标记缺证。若只需对运行流程和量程进行试验，在作者计划中明确设置 `"analysis_set": "diagnostic"`。诊断计划仍检查已知冲突，不能通过正式判定。共享总线、后台服务和采样间隙的短时扰动可能仍然存在。

托管 CI 只加载公开示例、模拟通道和本机探针测试。真实实验在可信环境中使用自有输入。控制端只运行可信插件，导出前检查串口原始日志中是否有不应发布的信息。

## 生成重复实验

使用 `python -m xhyper_bench.qemu.experiment` 生成作者输入，随后仍通过 `plan` 冻结。省略 `--guest` 时用两个镜像做提交对照。使用相同构建的两份别名可做 A/A。指定 `--guest` 时比较同一参考镜像有无该干扰；再加 `--cross` 可同时考察候选提交。默认 8 个区组，单因素采用 AB、BA 轮换，四组合按四行平衡顺序轮转。

```sh
uv run --locked python -m xhyper_bench.qemu.experiment host.cpu.fixed \
  --blocks 6 --out "$root/aa.json"
uv run --locked python -m xhyper_bench.qemu.experiment host.cpu.integer \
  --parameters '{"seconds":30}' --guest cpu --cross --out "$root/cross.json"
```

干扰用例要留出 Guest 启停预算和足够长的重叠窗口。创建循环的负载必须跨越至少一次关机和重建。必要时用 `--timeout` 调整整个执行窗口的秒数。`--diagnostic` 用于工作机信息不足时的流程验证。更换协议、工作机配置和模拟器后重新做 A/A。

同一 Linux 控制机上的其他本地执行目标可以在清单中加入 `resources: ["worker:local"]` 使用相同的整机占用。第三方程序绕过工作机仲裁时，框架只能通过可见资源变化及外部进程检测提示风险。

确认模拟器停止后，执行器删除本次操作私有的两个启动文件，保留原始证据。控制器硬退出时，下次恢复根据同一操作目录完成删除。若仍有写入者、启动身份丢失或私有输入目录包含未知内容，则继续保留占用。
