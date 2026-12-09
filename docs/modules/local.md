# Linux 本地执行后端设计

本地后端适用于一次工作进程所拥有的设置与前台用例。控制端、监督进程和工作进程可以分别退出；持久请求和最终回执把它们关联到同一个操作。该实现要求 Linux 提供 pidfd、进程组、管道和支持原子发布的本地文件系统。 [端到端测试](../../tests/test_cli.py)

## `xhyper_bench.local`

外部插件从本包导入 `LocalAdapter`，在 `register` 中以本次的状态目录和入口文件路径构造它。扩展实现 `probe`、`exercise` 和可选的 `prepare`、`calibrate`。环境设置若会持续影响设备、内核或外部服务，其所有权和恢复步骤应放入相应的专用后端。 [包入口](../../xhyper_bench/local/__init__.py) · [可运行的插件](../../examples/local/plugin.py)

## `xhyper_bench.local.adapter`

适配器记录入口的字节摘要，并将操作 UUID 映射为 `receivers/<operation_id>/`。`apply` 先发布 `request.json`，含操作、扩展绝对路径、摘要及准备时限，再检查最终回执。若需要执行，它会启动独立会话中的监督进程并等待。接收端靠原子认领保证一个目录只有一个执行者；重复交付遇到正在运行的监督进程时，可以暂时得不到确认。 [适配器](../../xhyper_bench/local/adapter.py)

`probe(slot)` 在调用者进程中加载同一扩展作只读探测。`inspect(operation)` 仅查询接收目录。它在最终回执存在时验证原请求及扩展摘要，再把 stdout、stderr、receipt.json 作为原始字节交给引擎。缺少最终回执时返回 None；引擎会保留对应状态供后续查询。 [后端协议](../../xhyper_bench/adapters.py) · [终止控制端的恢复测试](../../tests/test_cli.py)

## `xhyper_bench.local.__main__`

监督进程与工作进程复用安装好的解释器和同一模块入口。`supervise <目录>` 负责认领并监督，`execute <目录> <描述符>` 负责运行插件并通过已继承的描述符发送启动通知。它将接收目录解析为绝对路径，即使工作进程在私有的 `work/` 中运行，也能准确定位请求。无效模式、参数或描述符会使进程以异常结束。 [入口分派](../../xhyper_bench/local/__main__.py)

## `xhyper_bench.local.protocol`

本模块构造子进程参数、环境和回执基础字段。环境从父进程复制，在 PYTHONPATH 首位加入实际包根目录，以兼容本地检出和安装后的 wheel。`receipt` 根据是否已启动正式测量，填充 `start_state`、`target_state`、`cleanup_state` 等默认字段。调用方显式传入观察终点和退出码，再补充已知证据。 [进程协议](../../xhyper_bench/local/protocol.py)

| 操作目录内的产物 | 所有者及用途 |
| --- | --- |
| `request.json` | 适配器先发布请求，供接收端执行并在日后核对来源。 |
| `claimed/`、`work/`、`stdout`、`stderr` | 监督进程争取唯一执行权，建立工作目录和输出文件。 |
| `started.json` | 工作进程保存单调时钟起点、实际身份、产物摘要及检查证据，再通知监督进程。 |
| `outcome.json` | 工作进程记录用例结果或先决条件不满足的事实。 |
| `receipt.json` | 监督进程结合退出码和时限发布最终结果；控制端用它对账。 |

## `xhyper_bench.local.supervisor`

`supervise` 通过创建 `claimed/` 认领操作，创建成功后才启动工作进程。工作进程使用新会话，输出落在独占文件。监督进程在准备预算内轮询 pidfd 与管道；读到启动字节后，从 `started.json` 的 `start_ns` 加上操作预算计算正式观察的截止点。工作进程若已退出，监督进程还会比较 `finished_ns` 与截止点，处理退出通知和计时到期相邻的情况。 [进程监督](../../xhyper_bench/local/supervisor.py)

收尾时监督进程向原进程组发信号、等待组长退出，并同步标准输出和错误输出。已确认起点的超时会保留身份和检查值；准备阶段失败可以记录为未启动。若监督进程自身在发布回执前消失，原子认领仍然存在，后续查询可能持续返回未知。该后端适合能够随进程组清理的工作负载。 [超时与恢复测试](../../tests/test_cli.py)

## `xhyper_bench.local.worker`

工作进程从请求加载并核对插件，先 probe 目标身份，身份一致才进入准备阶段。可选 prepare 完成后再次 probe，使用规范化的 JSON 字节比较期望设置和实际值，并核对能力、目标标识和产物摘要。先决条件不符会保存原因和已有的预检证据。 [工作进程](../../xhyper_bench/local/worker.py)

若具备执行条件，可选 calibrate 产生独立的短测证据。工作进程校验键的唯一性、值与状态的存在；合法的 mismatch 或 unknown 行仍会进入回执，报告器依据该计划的条件策略决定可比性。随后工作进程发布启动标记、通知监督端并调用 exercise。指标端点和单位由用例定义，用例返回后记录的 `finished_ns` 用于监督端核对时限。 [校准、错误产物与两类超时测试](../../tests/test_cli.py) · [报告的资格审查](../../xhyper_bench/reporting/observations.py)
