"""将纳入计划的用例绑定到各个变体，再依作者给出的区组顺序编号。

每个计划格描述一次预定执行，携带目标、产物、设置、能力和资源。尝试次数与实际执行状态由引擎记录。
"""
from .inventory import case_capabilities, exclusive_resources, resolve_artifact, resolve_target
from .profiles import resolve_profiles
from .validation import checked_value, fail, lookup


def _check_metric_bindings(case, conditions, artifact, path):
    """指标引用须在每个变体上分别成立，避免执行后才发现计划缺项。"""
    available = {'required_conditions': conditions, 'required_components': artifact.get('components', {})}
    for name, metric in case.record['metrics'].items():
        for field, names in available.items():
            missing = sorted(set(metric.get(field, ())) - set(names))
            if missing:
                location = f"{path}.{case.record['case_id']}.metrics.{name}.{field}"
                fail(location, f'unknown names {missing}')


def _variant_conditions(binding, scenario, profiles, path):
    """场景声明被测变量，计划给出逐变体取值。它们必须有读回且允许组内变化。"""
    specs = scenario.descriptor.get('variant_conditions', {})
    requested = binding.get('variant_conditions', {})
    if requested.keys() != specs.keys():
        fail(path, f'expected conditions {sorted(specs)}')
    for key in requested:
        if scenario.condition_policy.get(key) != 'allowed_to_vary':
            fail(path, f'{key} must be allowed_to_vary')
        if any(key in profile['settings'] for profile in profiles.values()):
            fail(path, f'{key} also declared in profile')
    return {k: checked_value(v, specs[k], f'{path}.{k}') for k, v in requested.items()}


def bind_variants(author, inventory, scenario, cases, profiles):
    """把同一组有序用例分别放到各变体的目标环境中，生成区组复用的模板。

    Args:
        author: 已校验的作者计划，variants 中每项绑定一个目标和产物集。
        inventory: 本地清单，提供 targets、artifact_sets 和可选的资源别名。
        scenario: 已解析的场景、角色、观察器和条件策略。
        cases: resolve_cases 返回的有序 ResolvedCase 列表。
        profiles: 注册表中的 Profile 映射。

    Returns:
        (resolved, templates) 二元组，两项均按变体名索引。前者描述目标和产物身份。后者包含每个用例的计划格模板。

    Raises:
        PlanError: 清单、资源别名、目标引用、产物摘要或变体所需的 Profile 与能力声明无效。
    """
    targets = lookup(inventory, 'targets', 'inventory')
    artifacts = lookup(inventory, 'artifact_sets', 'inventory')
    aliases = inventory.get('resource_aliases', {})
    if not isinstance(aliases, dict):
        fail('resource_aliases', 'expected mapping')
    resolved, templates = {}, {}
    for variant, binding in author['variants'].items():
        path = f'variants.{variant}'
        target_key, artifact_key = binding['target'], binding['artifact_set']
        target = resolve_target(targets, target_key, path)
        stable_id = target['stable_id']
        role_profiles = resolve_profiles(profiles, scenario, author, target)
        artifact = resolve_artifact(artifact_key, lookup(artifacts, artifact_key, f'{path}.artifact_set'))
        resolved[variant] = dict(target=target_key, target_id=stable_id, artifact_set=artifact_key, artifact=artifact)
        factors = _variant_conditions(binding, scenario, role_profiles, f'{path}.variant_conditions')
        if factors:
            resolved[variant]['variant_conditions'] = factors
        templates[variant] = []
        conditions = set(scenario.condition_policy)
        for profile in role_profiles.values():
            conditions.update(profile.get('settings', {}))
        for case in cases:
            _check_metric_bindings(case, conditions, artifact, path)
            for metric in case.record['metrics'].values():
                if factors.keys() & set(metric.get('required_conditions', ())):
                    fail(path, 'a comparison variable cannot also be required to match')
            required, missing = case_capabilities(case.descriptor, target, scenario.roles)
            resources = exclusive_resources(target_key, target, scenario.descriptor, case.descriptor, aliases)
            templates[variant].append(dict(**case.record, target_id=stable_id, variant_id=variant,
                                           profiles=role_profiles, artifact=artifact, resources=resources,
                                           condition_policy=scenario.condition_policy, observers=scenario.observers,
                                           capabilities=required, missing_capabilities=missing))
            if factors:
                templates[variant][-1]['variant_conditions'] = factors
            if 'analysis_set' in author:
                templates[variant][-1]['analysis_set'] = author['analysis_set']
    return resolved, templates


def schedule_slots(templates, block_order, pairing):
    """按区组顺序、变体顺序、用例顺序三层展开一次完整排程。

    Args:
        templates: 按变体名索引的有序用例模板列表。
        block_order: 已通过结构检查的区组列表，各区组声明 block_id 和 variant_order。
        pairing: paired 要求同区组的所有目标 ID 一致，independent 允许不同。

    Returns:
        有序计划格列表。每格增加 block_id 和从 s000001 开始连续编号的 slot_id。

    Raises:
        PlanError: 区组重名、引用未知变体、存在从未排入的变体，或配对区组混用了不同目标。
    """
    blocks, visited, slots = set(), set(), []
    for block in block_order:
        key = block['block_id']
        if key in blocks:
            fail('blocks', f'duplicate block_id {key!r}')
        blocks.add(key)
        unit_ids = set()
        for variant in block['variant_order']:
            for slot in lookup(templates, variant, f'blocks.{key}.variant_order'):
                slots.append(dict(slot, block_id=key, slot_id=f's{len(slots) + 1:06d}'))
                unit_ids.add(slot['target_id'])
            visited.add(variant)
        if pairing == 'paired' and len(unit_ids) > 1:
            fail(f'blocks.{key}', 'paired variants require a common stable target')
    if visited != set(templates):
        fail('blocks', f'unused variants {sorted(set(templates) - visited)}')
    return slots
