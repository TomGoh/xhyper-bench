"""按角色选择 Profile，合并默认值和覆盖项并记录来源。

选择器只读取属于该角色的清单事实。每个最终设置保留值的来源和适用的 Profile 版本，供执行时应用和核验。
"""
from .inventory import role_facts
from .validation import checked_value, descriptor_digest, fail, lookup, positive_integer


def _profile_rank(profile, role, facts):
    """检查一个 Profile 的选择器，并按最具体的匹配字段给出优先级。

    Args:
        profile: 含 match 字典的已注册 Profile 描述符。
        role: 待匹配的角色名称。
        facts: 该角色可使用的平台、机型和 OS 声明。

    Returns:
        不匹配为 -1。仅角色、OS、平台族和机型的最高匹配等级依次为 0、1、2、3。所有已声明条件都须满足。

    Raises:
        PlanError: match 包含未知的选择器字段。
    """
    match = profile['match']
    if set(match) - {'role', 'model', 'platform_family', 'os'}:
        fail('profiles.match', 'unknown selector')
    if match.get('role') != role:
        return -1
    for key in ('model', 'platform_family', 'os'):
        actual = facts.get('platform_family', facts.get('platform')) if key == 'platform_family' else facts.get(key)
        if key in match and match[key] != actual:
            return -1
    return 3 if 'model' in match else 2 if 'platform_family' in match else 1 if 'os' in match else 0


def _one(entries, path):
    """从同一优先级的候选名称中取得唯一解。

    Args:
        entries: 候选 Profile 名称集合或列表。
        path: 出现歧义时标记的选择位置。

    Returns:
        唯一名称。无候选时为 None。

    Raises:
        PlanError: 同一位置有多个候选，消息按名称排序列出它们。
    """
    if len(entries) > 1:
        fail(path, 'ambiguous profiles ' + ', '.join(sorted(entries)))
    return next(iter(entries), None)


def _select(profiles, role, facts, selected):
    """在一个角色内确定基础 Profile 与本次实际选择的 Profile。

    Args:
        profiles: 所有注册 Profile 的名称映射。
        role: 当前角色，限定候选范围。
        facts: 该角色的平台事实。
        selected: auto、default 或显式指定的 Profile 名称。

    Returns:
        (base, selected) 名称二元组，任一层可能为 None。自动选择使用最高匹配级别。

    Raises:
        PlanError: 默认或自动选择出现歧义，显式名称未知或不适用于该角色。
    """
    ranks = {key: _profile_rank(p, role, facts) for key, p in profiles.items()}
    ranks = {k: v for k, v in ranks.items() if v >= 0}
    defaults = [k for k, rank in ranks.items() if rank == 0]
    base = selected if selected in defaults else _one(defaults, f'role_profiles.{role}.default')
    if selected == 'auto':
        best = max(ranks.values(), default=-1)
        selected = _one([k for k, v in ranks.items() if v == best],
                        f'role_profiles.{role}')
    elif selected == 'default' and selected not in profiles:
        selected = base
    elif selected not in ranks:
        fail(f'role_profiles.{role}', f'unknown or incompatible profile {selected!r}')
    return base, selected


ENFORCEMENTS = ('required', 'best_effort', 'record_only')


def _enforcement(spec, path):
    """校验 Profile 设置项的强弱约束策略，缺省为 required。"""
    mode = spec.get('enforcement', 'required')
    if mode not in ENFORCEMENTS:
        fail(f'{path}.enforcement', f'expected one of {ENFORCEMENTS!r}')
    return mode


def _role_settings(profiles, role, base, selected, spec_index):
    """先应用基础 Profile 再应用所选 Profile，为一个角色构造设置和来源记录。

    Args:
        profiles: 注册的 Profile 名称映射。
        role: 这些设置所属的角色。
        base: 基础 Profile 名或 None。
        selected: 本角色选中的 Profile 名或 None。
        spec_index: 跨角色共享的设置索引，本函数写入每个键的归属角色、有效约束、声明 Profile 和版本。

    Returns:
        含 id、version、settings 和按应用顺序排列的 descriptor_sha256 列表的字典。

    Raises:
        PlanError: 版本、值、约束策略或作用域不合法，设置键跨角色重名，或两层对同一设置声明不同单位。
    """
    settings = {}
    layers = [name for name in dict.fromkeys((base, selected)) if name is not None]
    for profile in layers:
        desc = profiles[profile]
        ver = positive_integer(desc['version'], f'profiles.{profile}.version')
        for key, spec in desc.get('settings', {}).items():
            inherited_enforcement = None
            if key in spec_index:
                owner, base_spec, _, _, inherited_enforcement = spec_index[key]
                if owner != role:
                    fail(f'profiles.{profile}.{key}', 'setting owned by multiple roles')
                if base_spec.get('unit') != spec.get('unit'):
                    fail(f'profiles.{profile}.{key}', 'setting unit differs from default profile')
            if spec.get('scope', role) != role:
                fail(key, 'setting scope does not match role')
            if 'enforcement' in spec:
                enforcement = _enforcement(spec, f'profiles.{profile}.{key}')
            elif inherited_enforcement is not None:
                enforcement = inherited_enforcement
            else:
                enforcement = _enforcement(spec, f'profiles.{profile}.{key}')
            spec_index[key] = (role, spec, profile, ver, enforcement)
            if 'default' in spec:
                settings[key] = dict(value=checked_value(spec['default'], spec, key),
                                     profile_id=profile, profile_version=ver,
                                     enforcement=enforcement,
                                     source='default' if profile == base else 'profile')
            elif key in settings:
                settings[key]['value'] = checked_value(settings[key]['value'], spec, key)
                settings[key]['enforcement'] = enforcement
    return dict(
        id=selected or 'default',
        version=profiles[selected]['version'] if selected else 1,
        settings=settings,
        descriptor_sha256=[descriptor_digest(profiles[p]) for p in layers],
    )


def resolve_profiles(profiles, scenario, author, target):
    """针对一个目标确定场景中所有角色的 Profile 和最终设置。

    Args:
        profiles: 插件注册的所有 Profile。
        scenario: 提供角色、默认选择器及场景设置的 Scenario。
        author: 可包含 role_profiles 和 overrides 的作者计划。
        target: 清单中的一个目标，含平台与各角色声明。

    Returns:
        角色名到解析后 Profile 的字典。每个有效设置记录 value、profile_id、profile_version、enforcement 和 source。

    Raises:
        PlanError: 角色或选择器无效，Profile 不唯一，或设置的类型、单位、范围与作用域冲突。
    """
    scene = scenario.descriptor
    selectors = {**scene.get('role_profiles', {}), **author.get('role_profiles', {})}
    roles = scenario.roles
    if not roles:
        fail('scenario.roles', 'no executable roles')
    for role in selectors.keys() - set(roles):
        fail(f'role_profiles.{role}', 'role outside scenario')
    result, spec_index = {}, {}
    for role in roles:
        facts = role_facts(target, role, roles)
        if not isinstance(facts, dict):
            fail(f'target.roles.{role}', 'expected role facts object')
        base, selected = _select(profiles, role, facts, selectors.get(role, 'auto'))
        result[role] = _role_settings(profiles, role, base, selected, spec_index)
    for source, values in ((f'scenario.{scenario.name}', scene.get('settings', {})),
                           ('overrides', author.get('overrides', {}))):
        for key, value in values.items():
            role, spec, profile, ver, enforcement = lookup(spec_index, key, source)
            result[role]['settings'][key] = dict(value=checked_value(value, spec, f'{source}.{key}'),
                                                 profile_id=profile, profile_version=ver,
                                                 enforcement=enforcement,
                                                 source=source)
    for role_data in result.values():
        for key, meta in role_data['settings'].items():
            if scenario.condition_policy.get(key) == 'record_only' and meta['enforcement'] in ('required', 'best_effort'):
                meta['enforcement'] = 'record_only'
    return result
