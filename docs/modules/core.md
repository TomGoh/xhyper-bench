# 控制端入口与共享协议

这些模块把文件、插件和 shell 命令连接到计划、执行和分析包。下文按 Python 导入路径列出其输入输出、持久化边界和调用方。公共 API 的参数与异常还可以通过 `help()` 查看。

## `xhyper_bench`

顶层包提供导入命名空间。安装后，用户从 `xhyper_bench.planning` 导入注册表与解析器，从 `xhyper_bench.engine` 导入控制器，从 `xhyper_bench.reporting` 导入报告函数。本地子进程利用顶层包的 `__file__` 确定代码位置，因此切换到私有工作目录后仍能启动同一套实现。顶层导入本身不会创建账本或访问设备。 [包入口](../../xhyper_bench/__init__.py) · [进程启动环境](../../xhyper_bench/local/protocol.py)

## `xhyper_bench.__main__`

`python -m xhyper_bench` 执行这个模块。它调用 `cli.main()`，通过 `SystemExit` 把返回码交给 shell。安装后的 `xhyper-bench` 脚本由打包配置映射到同一个函数。两种入口共享参数语法、标准输出与错误处理；库调用者可以直接使用各子包 API。命令行测试通过新的 Python 进程覆盖这个入口。 [模块入口](../../xhyper_bench/__main__.py) · [脚本配置](../../pyproject.toml) · [命令行测试](../../tests/test_cli.py)

## `xhyper_bench.cli`

命令分派只负责组装流程。全局选项提供状态目录和有序插件列表。各命令按下表消费输入，运行态数据由引擎保存。 [分派实现](../../xhyper_bench/cli.py)

| 命令 | 输入和调用 | 输出或副作用 |
| --- | --- | --- |
| `plan` | 读取计划及 inventory，注册插件并解析描述 | 写含扩展摘要的冻结文件，打印计划标识及格数 |
| `inspect` | 校验冻结文件，经注册表定位适配器，逐格调用可选 `probe` | 列出期望身份和实际探测结果 |
| `run` | 校验冻结文件、核对插件并交给引擎 | 登记、推进计划，返回账本修订及各状态格数 |
| `resume` | 按计划标识从账本读回计划，核对插件 | 对账并继续可运行的格，返回最新摘要 |
| `export` | 按计划标识读取一致的账本快照，定位原始证据 | 归档该修订，并写出可复制的目录 |
| `report` | 读取一个或多个导出目录及可选参考版本 | 在标准输出写离线分析 JSON |

`main` 将成功结果格式化为 JSON。已处理的输入、文件或运行错误返回退出码 2；参数解析器自行处理帮助和语法错误。run 和 resume 返回状态计数与尝试总数。逐项性能数值和尝试终态可在导出数据或离线报告中查看。可用 `test_read_export_without_controller_or_publication_backend` 核查离线命令的依赖边界。 [端到端测试](../../tests/test_cli.py) · [离线测试](../../tests/test_reporting.py)

## `xhyper_bench.adapters`

`OperationAdapter` 是结构化协议。引擎向 `apply(operation)` 传递持久化载荷的副本，包括操作 UUID、尝试、计划格、超时、资源代次与摘要。接收端运行操作或返回已有回执。若控制端已经发出意图但无法确认结果，引擎随后只调用 `inspect(operation)`。返回 `None` 表示缺少确认，后端需为同一标识保留可对账的事实。 [协议](../../xhyper_bench/adapters.py) · [发送与对账](../../xhyper_bench/engine/operations.py)

CLI 的 `inspect` 在冻结后的计划格上走另一条路径。它通过 `inspect_targets` 调用可选 `probe(slot)`，输出每格期望的目标、产物摘要以及观测值。未提供 probe 的后端对应 `observed: null`。探测只能证明采样当时的状态，配置实施及其回读仍属于执行后端。 [本地适配器](../../xhyper_bench/local/adapter.py) · [运行时检查](../../tests/test_cli.py)

## `xhyper_bench.extensions`

注册协议的输入是调用方按顺序提供的可信入口文件。每个文件读取一次；加载器对读出的字节求 SHA-256，并以同一份字节编译模块。模块名包含摘要，模块执行失败时清除这次登记的 `sys.modules` 项。随后调用 `register(registry, state_root=...)`，在同一注册表中登记场景、角色配置、用例和适配器。后一个入口由此可以复用前一个入口的登记项。 [加载与注册](../../xhyper_bench/extensions.py)

冻结计划按顺序保存每个入口的文件名与摘要。再次运行时，数量、顺序、名称与内容必须匹配；绝对目录可以变化。即使只修改 docstring，入口文件字节也已变化。复现旧计划时，需要提供当时的入口文件；入口引用的工具、镜像和数据需要由适配器在现场核对。注册不是跨插件事务，异常会结束本次命令，调用方使用新注册表开始下一次加载。 [冻结文件](../../xhyper_bench/planning/frozen.py) · [扩展变更与外部扩展测试](../../tests/test_cli.py)

## `xhyper_bench.files`

本模块定义控制平面序列化和写盘所依赖的字节规则。`read_json` 拒绝重复键及非有限浮点数。`encoded` 按键排序，保留 Unicode，使用紧凑分隔符，并以一个换行结束 UTF-8 字节。`digest` 只对调用者给出的字节计算 SHA-256。比较冻结文件、原始文件和描述符的摘要时，需要明确各处实际编码的字节范围。 [文件与编码](../../xhyper_bench/files.py) · [计划描述符编码](../../xhyper_bench/planning/validation.py)

`publish` 在目标同目录写临时文件并同步文件内容。默认以硬链接发布目标名；并发写入相同字节可以复用已有文件，内容冲突会抛出异常。显式 `replace=True` 走原子替换，例如更新快照指针。发布后同步父目录并清理临时名。`mkdir_durable` 对新建的每层目录另外同步其父目录，引擎用它建立持久目录链。文件写盘和 SQLite 事务分两步，操作恢复时要能识别已有的相同证据字节。 [证据文件](../../xhyper_bench/engine/evidence.py) · [原始字节冲突测试](../../tests/test_engine.py)

## `xhyper_bench.measurements`

执行端接收回执和离线端读取历史观测时，共用 `validate_values` 核对数值形态。允许的数字为有限的 Python 整数或浮点数；布尔值不作为数值。格式错误抛出异常，执行与报告模块再按各自阶段处理。 [数值规则](../../xhyper_bench/measurements.py)

| observation_kind | value | lower | upper |
| --- | --- | --- | --- |
| `point` | 实测值 | null | null |
| `interval` | null | 有限下界 | 有限上界，且大于等于下界 |
| `right_censored` | null | 已观察到的有限下界 | null |
| `competing_event`、`unknown` | null | null | null |

实时回执显式携带三个字段；离线读取允许旧快照省略为空的字段。度量种类有效只是第一层约束。单位与定义、证据路径、目标与产物身份、条件和采样覆盖由后续环节检查。 [回执入口](../../xhyper_bench/engine/receipts.py) · [报告入口](../../xhyper_bench/reporting/observations.py) · [旧快照测试](../../tests/test_reporting.py)
