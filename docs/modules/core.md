# 控制端入口与共享协议

这些模块把文件、插件和 shell 命令连接到计划、执行和分析包。下文按 Python 导入路径列出其输入输出、持久化边界和调用方。公共 API 的参数与异常还可以通过 `help()` 查看。

## `xhyper_bench`

顶层包提供导入命名空间。安装后，用户从 `xhyper_bench.planning` 导入注册表与解析器，从 `xhyper_bench.engine` 导入控制器，从 `xhyper_bench.reporting` 导入报告函数。本地子进程利用顶层包的 `__file__` 确定代码位置，因此切换到私有工作目录后仍能启动同一套实现。顶层导入本身不会创建账本或访问设备。 [包入口](../../xhyper_bench/__init__.py) · [进程启动环境](../../xhyper_bench/local/protocol.py)

## `xhyper_bench.__main__`

`python -m xhyper_bench` 执行这个模块。它调用 `cli.main()`，通过 `SystemExit` 把返回码交给 shell。安装后的 `xhyper-bench` 脚本由打包配置映射到同一个函数。两种入口共享参数语法、标准输出与错误处理。库调用者可以直接使用各子包 API。命令行测试通过新的 Python 进程覆盖这个入口。 [模块入口](../../xhyper_bench/__main__.py) · [脚本配置](../../pyproject.toml) · [命令行测试](../../tests/test_cli.py)

## `xhyper_bench.cli`

命令分派只负责组装流程。全局选项提供状态目录和有序插件列表。各命令按下表消费输入，运行态数据由引擎保存。 [分派实现](../../xhyper_bench/cli.py)

| 命令 | 输入和调用 | 输出或副作用 |
| --- | --- | --- |
| `plan` | 读取计划及 inventory，注册插件并解析描述 | 写含扩展摘要的冻结文件，打印计划标识及格数 |
| `inspect` | 校验冻结文件（可选 `--inventory`），经注册表定位适配器，调用可选的只读探测方法 `probe` | 列出期望身份和实际探测结果 |
| `run` | 校验冻结文件、核对插件（可选 `--inventory`）并交给引擎 | 登记、推进计划，返回账本修订及各状态格数 |
| `resume` | 按计划标识从账本读回计划，核对插件（可选 `--inventory`） | 对账并继续可运行的格，返回最新摘要 |
| `export` | 按计划标识读取一致的账本快照，定位原始证据 | 归档该修订，并写出可复制的目录 |
| `report` | 读取一个或多个导出目录及可选参考版本 | 在标准输出写离线分析 JSON |
| `trend` | 读取多份导出目录、可选参考版本与 `--format` | 按语义签名输出跨计划/跨提交趋势 JSON 或 Markdown 表格 |

全局选项 `--strict-plugins` 启用扩展内容的严格校验。`main` 将成功结果格式化为 JSON 或 Markdown。参数语法错误、已处理的输入错误、文件错误和运行错误均返回退出码 2。`run` 和 `resume` 提供状态计数与尝试总数。导出数据和离线报告保留逐项数值及尝试终态。[端到端测试](../../tests/test_cli.py) · [离线测试](../../tests/test_reporting.py)

## `xhyper_bench.adapters`

`StagedAdapter` 依次提供 `probe`、`apply_preset`、`run_case`、`collect` 和 `cleanup_and_restore`。引擎通过 `set_checkpoint` 向支持写前登记的后端交付持久化回调。声明会话钩子的后端可在相邻计划格之间复用资源。单步接收端继续使用 `OperationAdapter` 的 `apply` 和 `inspect`。[适配器契约](../design/adapters.md) · [发送与恢复](../../xhyper_bench/engine/operations.py)

`call_with_timeout` 对有限超时要求主线程支持 `SIGALRM`，不具备条件时抛出 `StageTimeoutUnsupportedError`。回调返回后再次核对单调时钟截止时刻。`pause_stage_timeout` 保护持久化临界区，退出时复核用时并恢复外层计时器。各阶段预算及控制端与后端的职责见[时间预算](../design/adapters.md#时间预算)。

命令行 `inspect` 通过 `inspect_targets` 复用相同条件下的探测结果。探测键涵盖适配器、目标、变体、产物及组件摘要、用例及版本、Profile 和用例参数。每格输出期望身份、实例名和实测值。缺少探测方法时结果为 `observed: null`。执行阶段仍需独立确认身份与配置。[协议实现](../../xhyper_bench/adapters.py)

## `xhyper_bench.extensions`

加载器按命令行顺序执行可信入口，校验可选的 `EXTENSION_NAME` 与 `EXTENSION_VERSION`，再调用 `register(registry, state_root=...)`。签名接受 `inventory` 或 `**kwargs` 时，加载器将本机清单一并传给注册函数。[加载与注册](../../xhyper_bench/extensions.py)

### 冻结与依赖范围

每个清单条目记录入口文件名、入口字节的 SHA-256、已声明的名称和版本、`dependencies`，以及可取得的 Git 提交与目录修改状态。`dependencies` 是按相对路径排序的文件摘要表。默认范围为入口所在目录中其他 `.py` 常规文件，排除符号链接，目录遍历限于一层。

插件可以用 `EXTENSION_DEPENDENCIES` 列出全部需要核对的本地文件，以覆盖默认范围。下例包括子目录模块和测量定义文件。空列表表示只检查入口。

```python
EXTENSION_DEPENDENCIES = ["probes/reader.py", "definitions/metrics.json"]
```

每个条目须为入口目录下规范、唯一的相对文件路径。加载器拒绝缺失文件、目录、符号链接、入口自身和父目录分量。清单不会推断动态导入和外部库的完整依赖关系。另行安装的软件包和运行环境需要其他来源证明。[冻结文件](../../xhyper_bench/planning/frozen.py)

### 重载与漂移

| 变更 | 默认加载 | `--strict-plugins` |
| --- | --- | --- |
| 入口数量、次序或文件名不符，已声明的名称变更，版本非法、移除或主版本不兼容 | 拒绝 | 拒绝 |
| 入口摘要、已登记依赖的文件集合或摘要、兼容版本变化 | 记录漂移 | 拒绝 |
| 只有 Git 提交或目录修改状态变化 | 记录漂移 | 记录漂移 |

确认存在漂移时，加载器返回原计划值与本次值。调度器在未关闭计划中去重写入 `extension_drift` 事件。即使 Git 状态始终显示有修改，依赖再次变化时仍可按内容区分。旧清单未登记依赖时按已有内容字段核对。

模块属性 `__xhyper_bench_manifest__` 保存本次核实的清单。适配器可以随本地请求传给工作进程，在不查询 Git 的情况下严格核对入口及已知依赖，再执行扩展并复核声明。此检查描述加载时的源文件身份，运行期间应保持扩展目录稳定。[扩展身份测试](../../tests/test_extensions.py)

## `xhyper_bench.files`

本模块定义控制平面序列化和写盘所依赖的字节规则。`read_json` 拒绝重复键及非有限浮点数。`encoded` 按键排序，保留 Unicode，使用紧凑分隔符，并以一个换行结束 UTF-8 字节。`digest` 只对调用者给出的字节计算 SHA-256。比较冻结文件、原始文件和描述符的摘要时，需要明确各处实际编码的字节范围。 [文件与编码](../../xhyper_bench/files.py) · [计划描述符编码](../../xhyper_bench/planning/validation.py)

`publish` 在目标同目录写临时文件并同步文件内容。默认以硬链接发布目标名。并发写入相同字节可以复用已有文件，内容冲突会抛出异常。显式 `replace=True` 走原子替换，例如更新快照指针。发布后同步父目录并清理临时名。`mkdir_durable` 对新建的每层目录另外同步其父目录，引擎用它建立持久目录链。文件写盘和 SQLite 事务分两步，操作恢复时要能识别已有的相同证据字节。 [证据文件](../../xhyper_bench/engine/evidence.py) · [原始字节冲突测试](../../tests/test_engine.py)

## `xhyper_bench.measurements`

执行端接收回执和离线端读取历史观测时，共用 `observation_key` 核对字段类型与尝试内的唯一键。检查行的键包括条件名、角色、窗口、阶段、适用指标及观测序号。指标行的键包括指标名、版本、窗口及观测序号。`observation_index` 默认为 0，显式序号须为非负整数。时钟域、角色、窗口、阶段、检查状态和指标的 `start_event` 与 `end_event` 均可省略或置为 `null`，提供内容时须为非空白字符串。

`validate_values` 核对下表中的数值组合。整数和有限浮点数可以用作观测值。布尔值会触发格式错误。 [数值规则](../../xhyper_bench/measurements.py)

| observation_kind | value | lower | upper |
| --- | --- | --- | --- |
| `point` | 实测值 | null | null |
| `interval` | null | 有限下界 | 有限上界，且大于等于下界 |
| `right_censored` | null | 已观察到的有限下界 | null |
| `competing_event`、`unknown` | null | null | null |

实时回执显式携带三个字段。离线读取允许旧快照省略为空的字段。度量种类有效只是第一层约束。单位与定义、证据路径、目标与产物身份、条件和采样覆盖由后续环节检查。 [回执入口](../../xhyper_bench/engine/receipts.py) · [报告入口](../../xhyper_bench/reporting/observations.py) · [旧快照测试](../../tests/test_reporting.py)
