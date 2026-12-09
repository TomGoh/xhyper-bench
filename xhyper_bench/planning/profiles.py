"""Select profiles per role and merge settings with their provenance."""
from .inventory import role_facts
from .validation import checked_value, descriptor_digest, fail, lookup, positive_integer


def _profile_rank(profile, role, facts):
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
    if len(entries) > 1:
        fail(path, 'ambiguous profiles ' + ', '.join(sorted(entries)))
    return next(iter(entries), None)


def _select(profiles, role, facts, selected):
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


def _role_settings(profiles, role, base, selected, spec_index):
    settings = {}
    layers = [name for name in dict.fromkeys((base, selected)) if name is not None]
    for profile in layers:
        desc = profiles[profile]
        ver = positive_integer(desc['version'], f'profiles.{profile}.version')
        for key, spec in desc.get('settings', {}).items():
            if key in spec_index:
                owner, base_spec, _, _ = spec_index[key]
                if owner != role:
                    fail(f'profiles.{profile}.{key}', 'setting owned by multiple roles')
                if base_spec.get('unit') != spec.get('unit'):
                    fail(f'profiles.{profile}.{key}', 'setting unit differs from default profile')
            if spec.get('scope', role) != role:
                fail(key, 'setting scope does not match role')
            spec_index[key] = (role, spec, profile, ver)
            if 'default' in spec:
                settings[key] = dict(value=checked_value(spec['default'], spec, key),
                                     profile_id=profile, profile_version=ver,
                                     source='default' if profile == base else 'profile')
            elif key in settings:
                settings[key]['value'] = checked_value(settings[key]['value'], spec, key)
    return dict(
        id=selected or 'default',
        version=profiles[selected]['version'] if selected else 1,
        settings=settings,
        descriptor_sha256=[descriptor_digest(profiles[p]) for p in layers],
    )


def resolve_profiles(profiles, scenario, author, target):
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
            role, spec, profile, ver = lookup(spec_index, key, source)
            result[role]['settings'][key] = dict(value=checked_value(value, spec, f'{source}.{key}'),
                                                 profile_id=profile, profile_version=ver, source=source)
    return result
