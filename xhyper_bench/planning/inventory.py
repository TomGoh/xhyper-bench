"""Bind artifact identities, role capabilities and exclusive resources from local inventory."""
import re

from .validation import fail, lookup, string_list


def role_facts(target, role, roles):
    # Role-local descriptions replace outer platform facts, e.g. Linux Guest on Android.
    if 'roles' in target:
        return lookup(target['roles'], role, 'target.roles')
    if target.get('role') == role or ('role' not in target and len(roles) == 1):
        return target
    # An unqualified target OS cannot identify multiple execution environments.
    return {}


def resolve_target(targets, target_key, variant_path):
    target = lookup(targets, target_key, f'{variant_path}.target')
    if not isinstance(target, dict):
        fail(f'targets.{target_key}', 'expected target descriptor object')
    for field in ('stable_id', 'platform', 'os'):
        if not isinstance(target.get(field), str) or not target[field]:
            fail(f'targets.{target_key}.{field}', 'expected nonempty string')
    return target


def resolve_artifact(name, desc):
    path = f'artifact_sets.{name}'
    if not isinstance(desc, dict):
        fail(path, 'expected artifact descriptor object')
    def hexval(value, lengths, key):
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
    names = (string_list(target.get('resources', []), f'targets.{target_key}.resources') +
             string_list(scene.get('resources', []), 'scenario.resources') +
             string_list(case.get('resources', []), 'case.resources'))
    resources = {'target:' + target['stable_id']} | {_resource(k, aliases) for k in names}
    return sorted(resources)
