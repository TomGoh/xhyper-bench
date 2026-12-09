# xhyper-bench

xhyper-bench 为一个或多个变体准备并核验可比较的环境，再运行测试套件，采集数值与原始证据。既可以独立测量一版，也可以查看多版趋势，或选择其中一版作为参考进行比较。

- **物理机对照**的目标是在麒麟 100 的 pKVM 和 XHyper 上测量同配置的桌面 Guest。双入口冻结镜像是这次实验的输入。
- **QEMU 提交对照**计划在相同工作机上测两条路径，分别是启动 XHyper 和 Primary Linux Host，以及从这个 Host 启动并关停一个 Secondary Linux Guest，测量虚拟机生命周期与内存回收。可选择已合入版本与待测提交，也可同时采集多个版本。

平台和操作系统通过 Profile 设定并通过短测核验实际环境。框架记录数值、退出和超时事实，性能回归规则可在基线稳定后作为独立报告策略加入。详细跟踪用于解释已观察到的差异。

## 在本地运行框架

控制端使用 Linux 和 Python，项目使用 uv 管理解释器、环境和锁文件。`.python-version` 选择 Python 3.14。首次检出后，在仓库根目录运行：

```sh
uv sync --locked
uv run --locked python -m unittest discover -s tests
```

下面的 A/A 示例用两个名字测同一段已知内容，两轮交换顺序。预期每轮实际读到 21 个字节，两个变体的差值为零。它用于验证框架机制。每次新实验使用新的目录；同一次运行中断后可以通过原计划 ID 恢复。

```sh
run_dir=$(mktemp -d)
bench() {
  uv run --locked xhyper-bench --state-root "$run_dir/state" --plugin examples/local/plugin.py "$@"
}
bench plan examples/local/plan.json --inventory examples/local/inventory.json --out "$run_dir/plan.json"
bench inspect "$run_dir/plan.json"
bench run "$run_dir/plan.json"
plan_id=$(uv run --locked python -c 'import json,sys; print(json.load(open(sys.argv[1]))["plan_id"])' "$run_dir/plan.json")
bench resume "$plan_id"
bench export "$plan_id" --out "$run_dir/export"
uv run --locked xhyper-bench report "$run_dir/export" --reference reference
```

`run` 和 `resume` 返回实际计划状态；`closed` 表示计划已结束，完成数、超时和未启动数分别查报告。复制整个导出目录即可在另一台控制机离线报告。报告保留计划格、首次/全部尝试及最终完成比例、逐项原值、未进入比较的原因和参考差值。正式接入 QEMU、ADB 或外部设备时，适配器需要提供相应的目标身份、回执和恢复能力。 [扩展接口与当前支持范围](docs/extensions.md)

[详细设计与计划示例](docs/design/README.md) · [实验框架](docs/experiment-framework.md) · [平台 Profile](docs/platform-profiles.md) · [负载目录](docs/workload-catalog.md) · [麒麟 100](docs/pd2508-baseline.md) · [QEMU 提交对照](docs/qemu-xhyper-baseline.md) · [审计记录](docs/framework-audit.md) · [参考资料](artifacts/reference/README.md)
