# 通过工作机池执行 Primary 实验

[PoolRunner](../../xhyper_bench/qemu/pool.py) 是可选的 QEMU 作业后端。使用本地 `qp` 命令提交和核对作业。选择本地后端时无需安装或配置工作机池。

## 现场准备

在可信工作机上预置与控制端相同的 Python 包、QEMU 程序和构建产物。用该工作机上的产物和程序生成清单，保持 `artifact_sets.*.directory` 和 `qemu.executable` 为工作机上的绝对路径。控制端使用生成的稳定目标身份。工作机池配置中的 `hosts[].name` 必须与之相同，其形式为 `worker-` 加 24 位小写十六进制摘要。工作机须启用池的 `cgroup` 支持。

在本机清单中将 `qemu` 配置改成以下形式。路径和可用 CPU 编号应按实际环境填写。

```json
{
  "runner": "pool",
  "workspace": "/srv/bench-control",
  "pool_state": "/srv/bench-control/.qemu-pool-wsl",
  "executable": "/usr/bin/qemu-system-aarch64",
  "cpus": [2, 3],
  "isolation": "exclusive"
}
```

`workspace` 指向控制端的工作区，其中应存在 `tools/qemu-pool/qp` 和相邻的 `config.json`。`pool_state` 省略时使用该目录下的 `.qemu-pool-wsl`。控制端和调度服务必须使用同一个工作区、配置和状态目录。工作机的 `python3` 须能导入已安装的 `xhyper_bench`。本后端不会启动调度服务、修改工作机配置、安装依赖或传送镜像。

## 派发与归属

1. 只读查询 `qp status --json`。控制端状态和最近一次工作机成功探测均须在 60 秒内。机器须健康、已授权、无隔离标记且没有活动作业或模拟器。无容量时保持等待。
2. 在工作区的 `.xhyper-bench-jobs/bench-<operation_id>/` 内持久化请求和作业描述。引擎同步记录作业名、池身份摘要、工作机、载荷及作业摘要后，才调用 `qp submit`。只传本次请求文件，固定一台工作机和 2048 MiB 模拟机内存，启用 `alone=true`、`max_attempts=1`。
3. 工作机在自己的同名目录建立持久的 `claim` 目录，防止重复启动。验算请求 SHA-256 后调用 `python3 -m xhyper_bench.qemu.dispatch`。只接纳相同作业在指定工作机上的第一次派发。多个派发、身份不符和缺失的控制端回执均不能补造成绩。保留两端作业目录直至完成核对。
4. 控制端以单调时钟分别限制入队和派发后的等待。后者包括启动、用例、停止和回传预算。正式测量采用工作机或 Primary 的实际观察窗口。接回时使用 `qp result --json`，只忽略调度器生成的 `submitted_at`，核对其余全部作业字段。检查调度和工作机两份回执、作业目录、文件类型及逐文件摘要。

同一计划恢复期间只查询和清理既有尝试。未确认入队、派发超时或 `HOST-LOST` 均保持占用。只有拥有同一作业时才请求取消，`qp cancel` 成功只代表已发出请求。取消得到终态且从未派发，或取得同一派发的明确停止证明后，才允许释放。作业记录丢失、未知的再次派发和缺少停止证明的作业需现场核实。新操作必须使用新的操作标识。

[模拟调度测试](../../tests/qemu/test_pool.py)覆盖提交顺序、回执归属、文件冲突、超时、失联和取消确认。真实工作机的授权、内存限制和资源隔离另需现场验收。
