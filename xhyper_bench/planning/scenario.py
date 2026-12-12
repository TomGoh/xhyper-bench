"""解析所有变体共用的角色、比较条件和观察器。

场景负责规定可调整的条件和可用角色。解析结果提供给用例选择、Profile 解析及计划格生成。
"""
import copy
from dataclasses import dataclass

from .validation import fail, lookup, string_list


@dataclass(frozen=True)
class Scenario:
    """保存一次场景解析的中间数据。冻结数据类限制字段重新绑定，内部容器仍是普通列表和字典。

    Attributes:
        name: 作者计划选择的注册场景名称。
        descriptor: 对注册场景描述符的引用，供后续读取场景设置等默认值。
        roles: 已检查唯一性的角色名列表。
        analysis_set: 本次分析集，默认 primary。
        condition_policy: 已合并作者选择的条件策略字典。
        observers: 按名称保存的观察器描述符深拷贝。
    """
    name: str
    descriptor: dict
    roles: list
    analysis_set: str
    condition_policy: dict
    observers: dict
    independent_unit: str = 'block'


INDEPENDENT_UNITS = ('target', 'block', 'host_boot', 'guest_instance')


def resolve_scenario(author, registry):
    """查找场景，合并已授权的条件选择，并检查观察器、独立单元与分析集的兼容性。

    Args:
        author: 已通过结构检查的计划，可声明 condition_policy、analysis_set、observers 与 independent_unit。
        registry: 提供 scenarios 与 observers 的注册表。

    Returns:
        携带有效条件策略、独立单元与观察器的 Scenario 对象。显式 observers 列表整体取代场景默认列表。

    Raises:
        PlanError: 场景或观察器未知，角色列表无效，独立单元非法，条件键或取值不被允许，或诊断观察器被用于主分析集。
    """
    scene_name = author['scenario']
    scene = lookup(registry.scenarios, scene_name, 'scenario')
    roles = string_list(scene['roles'], 'scenario.roles')
    policy = dict(scene.get('condition_policy', {}))
    for key, requested in author.get('condition_policy', {}).items():
        current = lookup(policy, key, 'condition_policy')
        allowed = set(scene.get('condition_choices', {}).get(key, [])) | {current, 'must_match'}
        if requested not in allowed:
            fail(f'condition_policy.{key}', 'scenario does not allow this policy')
        policy[key] = requested
    analysis = author.get('analysis_set', 'primary')
    independent_unit = author.get('independent_unit', scene.get('independent_unit', 'block'))
    if independent_unit not in INDEPENDENT_UNITS:
        fail('independent_unit', f'expected one of {INDEPENDENT_UNITS!r}')
    observers = {}
    for key in author.get('observers', scene.get('observers', [])):
        desc = lookup(registry.observers, key, 'observers')
        if desc.get('diagnostic', False) and analysis != 'diagnostic':
            fail(f'observers.{key}', 'requires diagnostic analysis_set')
        observers[key] = copy.deepcopy(desc)
    return Scenario(scene_name, scene, roles, analysis, policy, observers, independent_unit)
