# 计划解析与冻结

作者用名称描述想比较的变体、用例和顺序。本地清单把这些名称绑定到目标和产物，扩展注册表提供可选的定义。规划器在控制端将三者合并成有序的实验计划。比如本地示例让 `reference` 和 `repeat` 共用一个目标和同一份产物，两轮交换顺序，总共生成四格。计划中的目标、配置和能力都源自声明。后续执行和报告还要结合目标回读与原始证据判断可比性。[作者输入](../../examples/local/plan.json) · [目标清单](../../examples/local/inventory.json) · [注册示例](../../examples/local/plugin.py)

## `xhyper_bench.planning`

包的公开入口为 `Registry`、`PlanError` 和 `resolve_plan`。调用方先建立注册表，按既定顺序加载所选扩展，再把作者计划与清单交给 `resolve_plan`。返回值是普通 Python 字典，可直接交给其他组件或进一步发布为冻结文件。程序化调用者可以通过捕获 `PlanError` 指出有问题的字段。文件读取、扩展导入和写盘各自还可能产生独立的异常。[包入口](../../xhyper_bench/planning/__init__.py) · [命令行调用者](../../xhyper_bench/cli.py)

## `xhyper_bench.planning.registry`

注册表把场景、Profile、用例、套件、适配器和观察器存放在六个独立的可变映射中。用例及套件按 `(名称, 版本)` 查找，其他类别按名称查找。同一键在同一映射内重复赋值会抛出带类别和键的 `PlanError`，从而在加载第二个有冲突的扩展时揭示问题。条目按引用保存，适配器可以是 Python 对象。注册表仅在控制端使用，解析器会挑选需要的字段写入计划，例如用例引用的是适配器名称。测试 `test_duplicate_registration_from_extension` 覆盖了通过 `update` 注册重复键的情形。[注册实现](../../xhyper_bench/planning/registry.py) · [规划测试](../../tests/test_planning.py)

## `xhyper_bench.planning.schema`

校验有两个入口。作者计划按完整 v1 模式检查，扩展注册的套件内容按该模式中的 `properties.cases` 检查。这样两种输入使用相同的用例选择格式。模式文件优先从随包发布的资源读取并在进程内缓存。递归校验支持当前模式使用的本地引用、类型、常量、枚举、最小值、名称模式、对象属性和列表约束。`oneOf` 在这里专门检查一组必需键，要求 `cases` 与 `suite` 恰好出现一个。

校验沿输入树构造位置，例如 `plan.blocks[0].variant_order`。它能发现重复的区组内变体或意外字段。区组名是否重复、用例是否已注册、配对目标是否一致需要结合其他数据，由后续阶段判断。维护 v1 模式时，要检查新增关键字是否已被校验器实现。测试 `test_semantic_errors` 同时包含布尔值冒充版本号以及互斥字段并存的例子。[模式校验器](../../xhyper_bench/planning/schema.py) · [v1 输入模式](../../xhyper_bench/plan-v1.schema.json) · [规划测试](../../tests/test_planning.py)

## `xhyper_bench.planning.scenario`

`resolve_scenario` 按名称取出场景，检查角色列表的元素与唯一性，再复制场景的条件策略。作者可以把已声明条件设为 `must_match`、保留当前策略，或采用场景在 `condition_choices` 中对该条件许可的取值。额外条件名和未获许可的策略会报错。场景描述符本身保留下来，后续阶段分别从中读取资源、参数和默认 Profile。

作者指定的观察器列表整体取代场景列表，显式空列表也有这种效果。每个观察器必须能按名称找到，带 `diagnostic` 标志者只能用于 `analysis_set=diagnostic`。场景与作者计划均可声明 `independent_unit`（允许 `target`、`block`、`host_boot`、`guest_instance`，默认 `block`），供离线分层估计器确定独立重复单元。输出对象 `Scenario` 同时携带角色、独立单元、策略及分析集，供各变体共享。测试 `test_pairing_unit_and_observers` 与 `test_parameterized_case_instances_and_independent_unit` 验证这些约束。[场景解析](../../xhyper_bench/planning/scenario.py) · [规划测试](../../tests/test_planning.py)

## `xhyper_bench.planning.cases`

`resolve_cases` 将指定套件的选择列表或作者的 `cases` 依次展开。每个条目按 `(case_id, case_version)` 查表，并支持可选的 `instance_id`（缺省等于 `case_id`）作为计划内唯一实例键，因此同一用例模板可在同一份计划内以不同参数组合多次实例化。规划器随后检查用例对场景的适用性、所需角色是不是场景角色的子集，以及适配器名称是否有注册。 [用例解析](../../xhyper_bench/planning/cases.py) · [规划测试](../../tests/test_planning.py)

用例参数依次取自定义默认值、场景和单项选择，后者按键覆盖前者。所有值按同一套描述符校验。缺少必填项或指定了未声明的参数会终止展开。正式观察预算 `timeout_s` 采用单项选择或用例默认值。各阶段预算 `stage_timeouts` 按用例默认值、计划顶层、单项选择的顺序合并，字段和计时责任见[时间预算](../design/adapters.md#时间预算)。

### 为每项指标冻结测量条件

指标必须声明正整数版本、单位和方向。以下字段可选。用例解析检查名称与格式，变体绑定再检查每个名称能否在该变体上解析。任一变体缺少所需定义都会阻止计划生成。

| 字段 | 约束与含义 |
| --- | --- |
| `role`、`window`、`independent_unit` | 分别限定场景角色、测量窗口和独立重复单元。 |
| `required_conditions` | 只引用场景条件策略或 Profile 已定义的键。本指标额外要求读回和分组，所有指标仍须满足全局硬约束。 |
| `required_components` | 列出本指标依赖的组件名。省略时核对全部组件，空列表只免除分项核对。目标和产物总摘要始终必验。 |
| `start_event`、`end_event` | 一起声明非空事件名，报告逐行核对实测端点。 |
| `allowed_observation_kinds` | 非空列表。可选 `point`、`interval`、`right_censored`、`competing_event`、`unknown`。允许记录的种类仍须符合对应的汇总规则。 |

[Host 和 Guest 注册示例](../extensions.md#为一次工作量定义多项指标) · [规划测试](../../tests/test_planning.py) · [报告判定](reporting.md#从原始观测到可比样本)

## `xhyper_bench.planning.inventory`

目标必须提供非空的 `stable_id`、`platform` 和 `os`。平台匹配和按角色检查能力会调用 `role_facts`。存在 `target.roles` 时直接取指定角色条目，缺项报错。外层字段不会自动补入角色条目。没有这张表时，目标明确声明的角色可以使用外层字段。目标未声明角色且场景只有一个角色时也可以使用外层字段，其余角色得到空事实集。这个规则能容纳 Android Host 中运行 Linux Guest 的清单。

产物的 `sha256` 必须包含 64 个十六进制字符。可选的 `components` 保存同长度的组件摘要，`commits` 保存含 40 或 64 个十六进制字符的提交身份，所有十六进制文本都转为小写。此处校验的是清单声明的格式。规划器选择性复制这些字段，清单里的连接参数和其他产物字段不会随整个对象进入计划。

用例可按全目标列能力，也可按角色列能力。后者输出 `role:capability`，缺项记录到 `missing_capabilities` 供后端处理。目标、场景、用例的资源列表则逐项沿别名链归并，遇到可达环就报错。最终资源集合还包含固定的 `target:<stable_id>`，使同一目标的多个别名能获得一致的独占键。测试 `test_missing_bindings_and_alias_cycle` 和 `test_suite_order_and_identity` 覆盖别名、产物身份和能力缺项。[清单绑定](../../xhyper_bench/planning/inventory.py) · [规划测试](../../tests/test_planning.py)

## `xhyper_bench.planning.profiles`

每个场景角色独立选取 Profile。作者的 `role_profiles` 按角色覆盖场景的选择器，缺省选择为 `auto`。候选必须匹配角色以及其声明的每项平台条件，优先级按候选中最具体的字段决定。即使条件数不同，两个包含机型字段的匹配项也处于相同优先级。

| 最高匹配字段 | 等级 | 清单取值 |
| --- | --- | --- |
| 仅角色 | 0 | 作为该角色的基础 Profile |
| `os` | 1 | 该角色的 OS |
| `platform_family` | 2 | 优先读取同名字段，缺字段时读取 `platform` |
| `model` | 3 | 该角色的机型 |

自动选择最高等级的唯一匹配项，同级歧义报错。显式名称仍必须匹配角色和目标。显式选中某个基础 Profile 时，它可以消除多个基础候选之间的歧义。未注册名为 `default` 的 Profile 时，选择器 `default` 采用匹配的基础项。完全没有匹配项时，自动选择会得到 ID 为 `default`、版本 1、设置为空的结果。

解析器按基础层、选中层合并设置，同一个 Profile 只应用一次。每项设置支持强弱约束策略 `enforcement`（`required` / `best_effort` / `record_only`，缺省为 `required`），并在 `spec_index` 中保存继承后的有效策略，使子 Profile 收窄范围以及后续场景 `settings`、作者 `overrides` 覆盖时不会静默把 `best_effort` 提级为 `required`；若场景条件策略将该键标为 `record_only`，则同时把 `required` 与 `best_effort` 统一降级为 `record_only`。每个键只能有一个所属角色，声明的 `scope` 必须一致，重定义同一键必须保持 `unit`。上层重新声明约束但未给默认值时，已有值按新约束复核，保留原有值的来源。最终设置记录值、约束策略、有效来源及关联 Profile 版本，Profile 记录另有按应用顺序排列的描述符摘要。 [Profile 解析](../../xhyper_bench/planning/profiles.py) · [规划测试](../../tests/test_planning.py)

## `xhyper_bench.planning.slots`

目标绑定与区组排程分两次遍历。第一次为每个变体确定目标、产物和各角色 Profile，再按用例顺序准备模板，将条件策略、观察器、能力和排他资源一起装入。模板尚未占用资源，也没有 `slot_id`。第二次完全按照作者给出的区组顺序、区组内变体顺序和用例顺序生成计划格。每格取得当前区组 ID 与一个从 `s000001` 递增的 ID。

全计划必须用到每个声明过的变体，单一区组可以只包含其中一部分。区组名重复或引用未知变体会报错。`paired` 还要求同一区组中的所有模板具有相同的 `target_id`。同型号但不同稳定身份的两台设备可选择 `independent`。运行前后等待、重试或跳过某格都属于引擎职责。测试 `test_suite_order_and_identity` 与 `test_pairing_unit_and_observers` 核对展开顺序和跨目标配对限制。[绑定及排程](../../xhyper_bench/planning/slots.py) · [规划测试](../../tests/test_planning.py)

## `xhyper_bench.planning.validation`

语义校验在错误消息中记录字段路径。`lookup` 接受字典或可变映射并要求键存在。正整数规则严格区分布尔值与整数。字符串列表保留顺序且要求每个元素非空、无重复。`checked_value` 对注册描述符声明的类型、枚举、上下界和数组元素逐层检查，返回深拷贝。枚举比较同时检查类型，`True` 不能匹配枚举项 `1`。这些规则用于用例参数和 Profile 设置。顶层作者 JSON 形状仍由 schema 模块处理。

`descriptor_digest` 把描述符编码为 UTF-8 字节，JSON 键排序，去掉分隔符旁的空格，保留 Unicode，禁止非有限浮点值。该编码末尾不含换行。所得小写 SHA-256 写入 `scenario_sha256`、`case_sha256` 或 Profile 的 `descriptor_sha256` 列表，指向注册定义的内容。测试 `test_semantic_errors` 能验证类型和范围检查。[字段校验](../../xhyper_bench/planning/validation.py) · [规划测试](../../tests/test_planning.py)

## `xhyper_bench.planning.resolver`

`resolve_plan` 按固定依赖顺序调用结构校验、场景解析、用例解析、变体绑定和区组排程，最后组装并深拷贝整个结果。只要本地清单和扩展描述符已给出，这些操作就能在控制端完成。相同输入再次展开会保留顺序和各描述符指纹，并分配新的 UUID 作为 `plan_id`。需要接续现有实验时应保留原冻结文件与状态目录。

顶层快照列出用例与变体的公共定义，每个格记录本次执行所需的数据，默认每格只授权一次尝试。即使输入以套件引用用例，执行时也直接读取展开后的 `slots`。测试 `test_suite_order_and_identity` 逐项验证 UUID 和展开后的顺序。与运行时可直接交互的适配器实例保存在本地注册表。[解析入口](../../xhyper_bench/planning/resolver.py) · [规划测试](../../tests/test_planning.py)

可选字段 `order_seed` 为非负整数，`performance_thresholds` 按指标名保存原单位的正数容忍量。解析器在调用后端校验之前先复制这两个字段，并将声明执行器摘要的适配器绑定到每个对应格的 `executor_sha256`。QEMU 后端还校验种子与实际顺序、指标方向和产物矩阵。冻结后更换种子或容忍量须另建计划。

## `xhyper_bench.planning.frozen`

发布时，调用方把 `resolve_plan` 的新结果及按加载次序排列的扩展清单交给 `write_frozen_plan`。函数对含有 `extensions` 的内容进行规范 JSON 编码，本次编码在结尾包含一个换行字节。它计算 SHA-256，将结果加入 `content_sha256`，再次编码，原子发布完整文件。已有文件内容完全相同时重复发布成功，同一路径已有不同字节时会报冲突。

读回时先严格解析 JSON，再按相同编码重算去掉 `content_sha256` 后的摘要。只改缩进或键顺序不影响摘要，修改计划格的超时会被发现。检查和运行命令还要核对入口、依赖文件及版本。Git 身份和内容漂移的处理规则见[插件加载器](core.md#重载与漂移)。产物身份由执行后端在目标上另行核实。[冻结文件](../../xhyper_bench/planning/frozen.py) · [命令行测试](../../tests/test_cli.py)

## 逐变体实验条件

场景可通过 `variant_conditions` 声明可操纵的条件名和标量描述符。作者在每个变体中提供同名取值表。键必须完整，策略必须为 `allowed_to_vary`，不能同时作为 Profile 设置或指标的 `required_conditions`。例如让两个变体运行相同 Host 工作量，分别指定 `guest.mode` 为 `absent` 和 `cpu`。冻结的变体与每格都保留其预期条件。检查行必须给出该格的实际值和证据。实际值与预期一致的两格可配对，跨计划趋势另以整套变体条件区分实验。

解析结束时，声明 `validate_plan(plan)` 的适配器可对完整计划的独立副本做无副作用的跨格校验。例如检查干扰实验使用同一份镜像。这一步不得联系设备。
