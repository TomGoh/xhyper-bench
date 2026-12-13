"""编排计划解析，将作者输入、注册描述符和本地目标清单组合为实验快照。

各阶段依次处理结构、场景、用例、目标绑定和区组顺序。这里分配计划标识并复制
最终数据。变更阶段顺序时需同步核对计划格顺序、输入错误的定位和快照字段。
"""
import copy
import uuid

from ..measurements import is_sha256_hex
from .cases import resolve_cases
from .registry import Registry
from .scenario import resolve_scenario
from .schema import validate_author_plan
from .slots import bind_variants, schedule_slots
from .validation import descriptor_digest, fail


def resolve_plan(author: dict, inventory: dict, registry: Registry) -> dict:
    """解析一份可交付执行的实验计划，并为这次展开分配新的 UUID。

    Args:
        author: 符合 v1 输入模式的字典，声明场景、用例或套件、变体、区组及配对方式。
        inventory: 含 targets 和 artifact_sets 的本地清单，可包含资源别名。
        registry: 已由调用方填充的描述符及适配器注册表。

    Returns:
        含 plan_id、变体、用例和有序 slots 的深拷贝。调用方可继续用 frozen 模块绑定扩展清单并写盘。

    Raises:
        PlanError: 输入结构、引用、Profile、产物标识或调度约束未通过规划校验。
    """
    if not isinstance(author, dict) or not isinstance(inventory, dict):
        fail('plan/inventory', 'expected JSON objects')
    validate_author_plan(author)
    scenario = resolve_scenario(author, registry)
    cases = resolve_cases(author, scenario, registry)
    variants, templates = bind_variants(author, inventory, scenario, cases, registry.profiles)
    slots = schedule_slots(templates, author['blocks'], author['pairing'])
    plan = copy.deepcopy(dict(
        schema_version=1, plan_id=str(uuid.uuid4()), scenario=scenario.name,
        scenario_sha256=descriptor_digest(scenario.descriptor), analysis_set=scenario.analysis_set,
        pairing=author['pairing'], independent_unit=scenario.independent_unit,
        condition_policy=scenario.condition_policy, observers=scenario.observers,
        variants=variants, cases=[case.record for case in cases],
        max_attempts_per_slot=author.get('max_attempts_per_slot', 1), slots=slots,
    ))
    for key in ('order_seed', 'performance_thresholds'):
        if key in author:
            plan[key] = copy.deepcopy(author[key])
    for slot in plan['slots']:
        executor = getattr(registry.adapters[slot['adapter']], 'executor_sha256', None)
        if executor is not None:
            if not is_sha256_hex(executor):
                fail('executor_sha256', 'expected SHA-256')
            slot['executor_sha256'] = executor
    # 允许后端在取得资源前校验跨格约束，禁止依赖实际设备或修改冻结输入。
    for name in dict.fromkeys(slot['adapter'] for slot in slots):
        validate = getattr(registry.adapters[name], 'validate_plan', None)
        if callable(validate):
            validate(copy.deepcopy(plan))
    return plan
