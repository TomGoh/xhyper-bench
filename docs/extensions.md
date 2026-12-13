# 扩展 xhyper-bench

一个插件通过 `register(registry, *, state_root, inventory=None)` 注册场景、Profile、用例、套件和执行后端。`inventory` 是可选参数，只有接受该参数或 `**kwargs` 的注册函数才会收到清单。运行时需要连接信息时，给 `inspect`、`run` 或 `resume` 同样传入 `--inventory`。

## 从可运行的例子开始

[本地插件](../examples/local/plugin.py) 与[作者计划](../examples/local/plan.json)展示了完整的注册过程。[快速开始](../README.md#用-uv-跑一次可核对的实验)给出了展开、运行、恢复和导出命令。

| 注册位置 | 扩展需要决定的内容 |
| --- | --- |
| `registry.scenarios[id]` | 声明参与角色、独立重复单元和条件策略。清单用稳定目标标识和资源别名绑定实际设备。 |
| `registry.profiles[id]` | 按角色、平台和系统匹配，定义设置类型、范围、默认值和约束强度。 |
| `registry.cases[case_id, version]` | 定义适用场景、参数、能力、独占资源、执行后端、超时和指标。 |
| `registry.suites[suite_id, version]` | 按顺序选择用例和参数。同一模板出现多次时，给每个实例指定唯一的 `instance_id`。 |
| `registry.adapters[name]` | 注册 [StagedAdapter](design/adapters.md) 实例或下文的本地后端。 |

## 为一次工作量定义多项指标

假设实验先确认 Host 就绪，再启动 Guest。场景将共同条件声明为 `must_match`，把只在 Guest 出现后可验证的 `guest.ready` 登记为 `allowed_to_vary`。Guest 指标可以单独要求该条件。以下是用例注册项的 `metrics` 字段示例。

```python
metrics = {
    "host.ready_ms": {
        "metric_version": 1, "unit": "ms", "direction": "lower",
        "required_components": ["host_kernel"],
        "start_event": "host_start", "end_event": "host_ready",
        "allowed_observation_kinds": ["point"],
    },
    "guest.reclaimed_pages": {
        "metric_version": 1, "unit": "pages", "direction": "neutral",
        "required_conditions": ["guest.ready"],
        "required_components": ["host_kernel", "guest_kernel"],
        "allowed_observation_kinds": ["point", "unknown"],
    },
}
```

每个变体都须在清单中登记引用的组件摘要。实际指标行给出对应的事件名和证据引用。条件检查行可用 `metric_id` 限定作用范围。若 Guest 没有启动，Host 已经完成且有证据的测量仍有独立的资格判断。整次尝试中断或清理待定时，两项都不能进入正式统计。详见[规划约束](modules/planning.md)和[测量规则](design/measurement.md)。

## 接入本地程序

注册 `LocalAdapter(state_root, __file__)` 后，插件实现只读的 `probe(slot)` 和在工作进程中运行的 `exercise(operation)`。探测返回目标身份、产物摘要、能力和公开事实。负载返回布尔值 `completed`、指标列表 `metrics`，以及必要的检查、原因和启动身份。准备和正式观察分别计时。可选的 `calibrate(slot)` 在正式观察前验证测量条件。

本地插件可省略预设钩子。需要预设时统一实现 `prepare(slot, *, checkpoint)`，成功后返回 `None`。加载插件时会检查签名。涉及持久设置时，每次写入前必须同步调用 `checkpoint` 登记原值和拟写值，并实现 `restore(slot, applied)` 逐项还原和读回。发现第三方改写时保留现场值。[逐项写入与还原示例](modules/local.md#外部设置的写前登记)

本地后端将环境变量和设置前值存入私有文件。工作进程只继承基础环境和预设修改的变量。如果负载还需要控制进程的其他变量，注册时用 `LocalAdapter(state_root, __file__, worker_env_keys=["BENCH_DATA"])` 显式指定。插件需要自行保证公开事实、检查值、标准输出、标准错误和原始日志不含凭据。框架无法识别任意业务字段内的私密文本。[本地后端](modules/local.md)说明了文件权限、进程监督和恢复责任。

## 编写设备或 QEMU 适配器

已实现的 QEMU 后端参见[本机运行](modules/qemu.md)。开发其他执行后端时，按[五阶段协议和预算](design/adapters.md)实现后端。适配器收到的参数是副本。需要跨阶段传递的数据通过返回值或 `set_checkpoint` 保存，检查点只能携带可公开的 JSON 数据，私有恢复材料在本机按操作标识保存。

负载或采集阶段用逻辑名称映射到 `bytes` 或本地 `Path`。文件必须保持完整、可读且内容稳定，直至引擎接管。用 `evidence_refs` 指明指标或检查依赖的逻辑名称。同名异文由引擎分开存储。清理要能接受 `run_result=None`，用原操作身份重查外部作业。[执行引擎](modules/engine.md)说明了正常执行与断线恢复。

## 扩展身份与升级

插件可声明 `EXTENSION_NAME`、`EXTENSION_VERSION` 和 `EXTENSION_DEPENDENCIES`。默认跟踪同目录的其他 Python 文件。显式依赖列表使用相对路径，替代默认发现范围。外部工具、镜像和输入数据仍由部署清单标识并在现场核实。

默认情况下，兼容改动会产生去重的 `extension_drift` 事件。名称或主版本不兼容时拒绝加载。严格校验使用全局参数 `--strict-plugins`。具体校验范围和旧清单兼容规则见[共享协议](modules/core.md)。运行中的工作进程还会核对控制端本次实际加载的插件身份。

## 验证扩展

使用 `uv run --locked python -W error -m unittest discover -s tests` 运行完整回归。为新后端补充一次成功对照、一次身份错误、一次中途中断和一次清理失败。核实原始文件、资源占用和最终统计。维护框架各层时可从[包架构索引](../xhyper_bench/README.md)进入。
