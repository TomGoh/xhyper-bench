"""把本地清单中的目标、产物、能力和资源名解析为可写入计划的值。

角色作用域避免把 Host 的 OS 或能力误用于 Guest。产物摘要在此只检查格式。实际运行的目标和产物由适配器核验。
"""
import re

from .validation import fail, lookup, string_list


def role_facts(target, role, roles):
    """选择指定角色可使用的平台、OS 和能力等清单声明。

    Args:
        target: 目标描述符，可以包含逐角色的 roles 字典或单个 role 名称。
        role: 当前需要匹配 Profile 或检查能力的角色。
        roles: 场景角色列表，用于判断无角色标注的目标能否唯一归属。

    Returns:
        roles 中对应的角色描述，或可明确归属该角色的目标字典。多角色且归属不明时返回空字典。

    Raises:
        PlanError: 目标显式提供 roles，但其中无法查到指定角色。
    """
    # Role-local descriptions replace outer platform facts, e.g. Linux Guest on Android.
    if 'roles' in target:
        return lookup(target['roles'], role, 'target.roles')
    if target.get('role') == role or ('role' not in target and len(roles) == 1):
        return target
    # An unqualified target OS cannot identify multiple execution environments.
    return {}


def resolve_target(targets, target_key, variant_path):
    """验证变体引用的目标具备稳定身份，以及外层平台和操作系统声明。

    Args:
        targets: 清单的 targets 映射。
        target_key: 变体引用的清单目标名。
        variant_path: 用来指出引用来源的变体路径。

    Returns:
        含非空字符串 stable_id、platform、os 的原目标字典，供后续绑定使用。

    Raises:
        PlanError: 引用无法解析，目标描述符不是字典，或必需字段为空或类型错误。
    """
    target = lookup(targets, target_key, f'{variant_path}.target')
    if not isinstance(target, dict):
        fail(f'targets.{target_key}', 'expected target descriptor object')
    for field in ('stable_id', 'platform', 'os'):
        if not isinstance(target.get(field), str) or not target[field]:
            fail(f'targets.{target_key}.{field}', 'expected nonempty string')
    return target


def resolve_artifact(name, desc):
    """从产物集描述符中取出计划需要的摘要和提交身份，统一十六进制大小写。

    Args:
        name: 清单中的产物集名称。
        desc: 含 sha256 的描述符，可附组件摘要表 components 和提交表 commits。

    Returns:
        新字典，含 name、sha256 和已声明的两张可选表。其他清单字段留在本地。

    Raises:
        PlanError: 描述符或可选表类型不符，或某个摘要不符合对应长度与十六进制要求。
    """
    path = f'artifact_sets.{name}'
    if not isinstance(desc, dict):
        fail(path, 'expected artifact descriptor object')
    def hexval(value, lengths, key):
        """校验单个完整摘要的文本形式。

        Args:
            value: 输入摘要字符串。
            lengths: 允许的字符数，如 (64,) 或 (40, 64)。
            key: 产物集内部的字段路径，用于指出哪个摘要无效。

        Returns:
            同一摘要的小写文本。

        Raises:
            PlanError: 输入类型、长度或字符集不符。
        """
        if not isinstance(value, str) or len(value) not in lengths or not re.fullmatch('[0-9a-fA-F]+', value):
            fail(f'{path}.{key}', f'expected full hexadecimal digest of length {lengths}')
        return value.lower()
    out = {'name': name, 'sha256': hexval(desc.get('sha256'), (64,), 'sha256')}
    for field, lengths in [('components', (64,)), ('commits', (40, 64))]:
        if field in desc:
            if not isinstance(desc[field], dict):
                fail(f'{path}.{field}', 'expected mapping')
            out[field] = {k: hexval(v, lengths, f'{field}.{k}') for k, v in desc[field].items()}
    return out


def _resource(key, aliases):
    """沿清单中的资源别名链找到最终资源名，供不同用例认领同一物理资源。

    Args:
        key: 目标、场景或用例声明的资源名。
        aliases: 资源别名到下一名称的映射。

    Returns:
        沿链首次遇到的未配置别名的终点名称。

    Raises:
        PlanError: 可达链中存在环，或别名映射到空名称或非字符串。
    """
    seen = set()
    while key in aliases:
        if key in seen:
            fail('resource_aliases', f'cycle involving {key!r}')
        seen.add(key)
        key = aliases[key]
        if not isinstance(key, str) or not key:
            fail('resource_aliases', 'empty or invalid resource key')
    return key


def case_capabilities(case, target, roles):
    """比较用例需求与清单所声明的能力，保留全部需求和已知缺项。

    Args:
        case: 用例描述符，其 capabilities 可为全目标能力列表或角色到列表的映射。
        target: 清单中的目标描述符，含可选的全目标或角色能力列表。
        roles: 场景允许使用的角色名。

    Returns:
        (required, missing) 二元组，两项均为排序后的列表。角色能力写作 role:cap，缺项保留至执行时处理。

    Raises:
        PlanError: 声明使用场景外角色，或能力列表含无效名称或重复项。
    """
    needs = case.get('capabilities', [])
    scoped = isinstance(needs, dict)
    required, missing = [], []
    for role, caps in (needs.items() if scoped else [(None, needs)]):
        if scoped and role not in roles:
            fail('case.capabilities', f'illegal role {role!r}')
        facts = target if role is None else role_facts(target, role, roles)
        known = set(string_list(facts.get('capabilities', []), 'target.capabilities'))
        for cap in string_list(caps, 'case.capabilities'):
            label = f'{role}:{cap}' if scoped else cap
            required.append(label)
            if cap not in known:
                missing.append(label)
    return sorted(required), sorted(missing)


def exclusive_resources(target_key, target, scene, case, aliases):
    """合并目标、场景和用例的排他资源，并为同一目标加入稳定占用键。

    Args:
        target_key: 目标在清单中的键，供错误定位。
        target: 含 stable_id 和可选 resources 的目标描述符。
        scene: 可声明 resources 的场景描述符。
        case: 可声明 resources 的用例描述符。
        aliases: 用于归并上述声明资源名的别名表。

    Returns:
        已排序并去重的资源名列表，必含 target:<stable_id>。

    Raises:
        PlanError: 任一资源列表格式错误，或其引用的别名链无效。
    """
    names = (string_list(target.get('resources', []), f'targets.{target_key}.resources') +
             string_list(scene.get('resources', []), 'scenario.resources') +
             string_list(case.get('resources', []), 'case.resources'))
    resources = {'target:' + target['stable_id']} | {_resource(k, aliases) for k in names}
    return sorted(resources)
