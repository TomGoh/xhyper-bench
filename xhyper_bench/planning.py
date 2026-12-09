"""Resolve local author plans into portable snapshots without connecting to targets."""
import copy
import hashlib
import json
import math
import re
import uuid
from collections.abc import MutableMapping
from functools import lru_cache
from pathlib import Path


class PlanError(ValueError):
    """Invalid author input, local binding, or extension descriptor."""


class _Entries(MutableMapping):
    def __init__(self, kind):
        self.kind = kind
        self.entries = {}

    def __setitem__(self, key, value):
        if key in self.entries:
            raise PlanError(f"duplicate {self.kind} registration {key!r}")
        self.entries[key] = value

    def __getitem__(self, key):
        return self.entries[key]

    def __delitem__(self, key):
        del self.entries[key]

    def __iter__(self):
        return iter(self.entries)

    def __len__(self):
        return len(self.entries)


class Registry:
    """Local extensions register descriptors by key and adapters by name."""
    def __init__(self):
        for kind in ('scenarios', 'profiles', 'cases', 'suites', 'adapters', 'observers'):
            setattr(self, kind, _Entries(kind))


def _fail(path, message):
    raise PlanError(f"{path}: {message}")


@lru_cache(maxsize=1)
def _schema():
    local = Path(__file__).with_name('plan-v1.schema.json')
    path = local if local.is_file() else local.parent.parent / 'docs/design/plan-v1.schema.json'
    return json.loads(path.read_text(encoding='utf-8'))


_TYPES = {'object': dict, 'array': list, 'string': str, 'integer': int, 'boolean': bool}


def _validate(value, rule, path):
    """Evaluate exactly the validation vocabulary used in the shipped v1 schema."""
    if '$ref' in rule:
        return _validate(value, _schema()['$defs'][rule['$ref'].split('/')[-1]], path)
    if 'const' in rule and (type(value) is not type(rule['const']) or value != rule['const']):
        _fail(path, f"unsupported value {value!r}, expected {rule['const']!r}")
    if 'enum' in rule and value not in rule['enum']:
        _fail(path, f"expected one of {rule['enum']!r}")
    if 'type' in rule:
        types = rule['type'] if isinstance(rule['type'], list) else [rule['type']]
        if type(value) not in [_TYPES[t] for t in types]:
            _fail(path, f"expected {' or '.join(types)}")
    if 'oneOf' in rule and sum(all(k in value for k in branch['required'])
                               for branch in rule['oneOf']) != 1:
        _fail(path, 'choose exactly one of cases and suite')
    if 'minimum' in rule and value < rule['minimum']:
        _fail(path, f"minimum is {rule['minimum']}")
    if 'pattern' in rule and not re.fullmatch(rule['pattern'], value):
        _fail(path, f'invalid name {value!r}')
    if isinstance(value, list):
        if len(value) < rule.get('minItems', 0):
            _fail(path, 'empty list')
        if 'items' in rule:
            for i, item in enumerate(value):
                _validate(item, rule['items'], f'{path}[{i}]')
        if rule.get('uniqueItems') and len(set(value)) != len(value):
            _fail(path, 'duplicate item')
    if isinstance(value, dict):
        for key in rule.get('required', []):
            if key not in value:
                _fail(f'{path}.{key}', 'required')
        if len(value) < rule.get('minProperties', 0):
            _fail(path, 'empty mapping')
        for key, item in value.items():
            if 'propertyNames' in rule:
                _validate(key, rule['propertyNames'], f'{path}.{key}')
            sub = rule.get('properties', {}).get(key, rule.get('additionalProperties', True))
            if sub is False:
                _fail(f'{path}.{key}', 'unknown field')
            if sub is not True:
                _validate(item, sub, f'{path}.{key}')


def _lookup(mapping, key, path):
    if not isinstance(mapping, (dict, MutableMapping)):
        _fail(path, 'expected mapping')
    if key not in mapping:
        _fail(path, f'unknown or missing {key!r}')
    return mapping[key]


def _positive(value, path):
    if type(value) is not int or value < 1:
        _fail(path, 'expected positive integer')
    return value


def _strings(values, path):
    if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
        _fail(path, 'expected list of non-empty strings')
    if len(values) != len(set(values)):
        _fail(path, 'duplicate item')
    return values


def _checked(value, spec, path):
    kind = spec.get('type')
    if kind == 'enum':
        if not spec.get('values'):
            _fail(path, 'enum descriptor requires values')
    elif kind == 'number':
        if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
            _fail(path, 'expected finite number')
    elif kind not in _TYPES or type(value) is not _TYPES[kind]:
        _fail(path, f'expected {kind}')
    if 'values' in spec and not any(type(value) is type(v) and value == v for v in spec['values']):
        _fail(path, f"expected one of {spec['values']!r}")
    if 'minimum' in spec and value < spec['minimum']:
        _fail(path, f"minimum is {spec['minimum']}")
    if 'maximum' in spec and value > spec['maximum']:
        _fail(path, f"maximum is {spec['maximum']}")
    if kind == 'array' and 'items' in spec:
        for n, item in enumerate(value):
            _checked(item, spec['items'], f'{path}[{n}]')
    return copy.deepcopy(value)


def _parameters(specs, values, path):
    for key in values.keys() - specs.keys():
        _fail(f'{path}.{key}', 'unknown parameter')
    result = {}
    for key, spec in specs.items():
        if key in values or 'default' in spec:
            result[key] = _checked(values.get(key, spec.get('default')), spec, f'{path}.{key}')
        elif spec.get('required', True):
            _fail(f'{path}.{key}', 'required parameter')
    return result


def _digest(desc):
    data = json.dumps(desc, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(data.encode('utf-8')).hexdigest()


def _profile_rank(profile, role, facts):
    match = profile['match']
    if set(match) - {'role', 'model', 'platform_family', 'os'}:
        _fail('profiles.match', 'unknown selector')
    if match.get('role') != role:
        return -1
    for key in ('model', 'platform_family', 'os'):
        actual = facts.get('platform_family', facts.get('platform')) if key == 'platform_family' else facts.get(key)
        if key in match and match[key] != actual:
            return -1
    return 3 if 'model' in match else 2 if 'platform_family' in match else 1 if 'os' in match else 0


def _one(entries, path):
    if len(entries) > 1:
        _fail(path, 'ambiguous profiles ' + ', '.join(sorted(entries)))
    return next(iter(entries), None)


def _profiles(reg, scene_name, scene, author, target):
    selectors = {**scene.get('role_profiles', {}), **author.get('role_profiles', {})}
    roles = _strings(scene['roles'], 'scenario.roles')
    if not roles:
        _fail('scenario.roles', 'no executable roles')
    for role in selectors.keys() - set(roles):
        _fail(f'role_profiles.{role}', 'role outside scenario')
    result, spec_index = {}, {}
    for role in roles:
        facts = _role_facts(target, role, roles)
        if not isinstance(facts, dict):
            _fail(f'target.roles.{role}', 'expected role facts object')
        ranks = {key: _profile_rank(p, role, facts) for key, p in reg.profiles.items()}
        ranks = {k: v for k, v in ranks.items() if v >= 0}
        selected = selectors.get(role, 'auto')
        defaults = [k for k, rank in ranks.items() if rank == 0]
        base = selected if selected in defaults else _one(defaults, f'role_profiles.{role}.default')
        if selected == 'auto':
            selected = _one([k for k, v in ranks.items() if v == max(ranks.values())],
                            f'role_profiles.{role}')
        elif selected == 'default' and selected not in reg.profiles:
            selected = base
        elif selected not in ranks:
            _fail(f'role_profiles.{role}', f'unknown or incompatible profile {selected!r}')
        settings = {}
        for profile in dict.fromkeys((base, selected)):
            if profile is None:
                continue
            desc = reg.profiles[profile]
            ver = _positive(desc['version'], f'profiles.{profile}.version')
            for key, spec in desc.get('settings', {}).items():
                if key in spec_index:
                    owner, base_spec, _, _ = spec_index[key]
                    if owner != role:
                        _fail(f'profiles.{profile}.{key}', 'setting owned by multiple roles')
                    if base_spec.get('unit') != spec.get('unit'):
                        _fail(f'profiles.{profile}.{key}', 'setting unit differs from default profile')
                if spec.get('scope', role) != role:
                    _fail(key, 'setting scope does not match role')
                spec_index[key] = (role, spec, profile, ver)
                if 'default' in spec:
                    settings[key] = dict(value=_checked(spec['default'], spec, key),
                                         profile_id=profile, profile_version=ver,
                                         source='default' if profile == base else 'profile')
                elif key in settings:
                    settings[key]['value'] = _checked(settings[key]['value'], spec, key)
        result[role] = dict(id=selected or 'default', version=reg.profiles[selected]['version'] if selected else 1,
                            settings=settings, descriptor_sha256=[_digest(reg.profiles[p])
                            for p in dict.fromkeys((base, selected)) if p is not None])
    for source, values in ((f'scenario.{scene_name}', scene.get('settings', {})),
                           ('overrides', author.get('overrides', {}))):
        for key, value in values.items():
            role, spec, profile, ver = _lookup(spec_index, key, source)
            result[role]['settings'][key] = dict(value=_checked(value, spec, f'{source}.{key}'),
                                                 profile_id=profile, profile_version=ver, source=source)
    return result


def _role_facts(target, role, roles):
    # Role-local descriptions replace outer platform facts, e.g. Linux Guest on Android.
    if 'roles' in target:
        return _lookup(target['roles'], role, 'target.roles')
    if target.get('role') == role or ('role' not in target and len(roles) == 1):
        return target
    # An unqualified target OS cannot identify multiple execution environments.
    return {}


def _metrics(specs, scenario_roles, path):
    if not isinstance(specs, dict):
        _fail(path, 'expected mapping from metric names to descriptors')
    for name, desc in specs.items():
        metric_path = f'{path}.{name}'
        if not isinstance(name, str) or not name or not isinstance(desc, dict):
            _fail(metric_path, 'invalid metric descriptor')
        version = _positive(desc.get('metric_version', desc.get('version')), f'{metric_path}.metric_version')
        if 'version' in desc and (type(desc['version']) is not int or desc['version'] != version):
            _fail(metric_path, 'conflicting metric versions')
        if not isinstance(desc.get('unit'), str) or not desc['unit']:
            _fail(f'{metric_path}.unit', 'expected nonempty unit')
        if desc.get('direction') not in ('higher', 'lower', 'neutral'):
            _fail(f'{metric_path}.direction', 'expected higher, lower or neutral')
        if 'role' in desc and desc['role'] not in scenario_roles:
            _fail(f'{metric_path}.role', 'role outside scenario')
        if 'window' in desc and (not isinstance(desc['window'], str) or not desc['window']):
            _fail(f'{metric_path}.window', 'expected named window')
    return copy.deepcopy(specs)


def _artifact(name, desc):
    path = f'artifact_sets.{name}'
    if not isinstance(desc, dict):
        _fail(path, 'expected artifact descriptor object')
    def hexval(value, lengths, key):
        if not isinstance(value, str) or len(value) not in lengths or not re.fullmatch('[0-9a-fA-F]+', value):
            _fail(f'{path}.{key}', f'expected full hexadecimal digest of length {lengths}')
        return value.lower()
    out = {'name': name, 'sha256': hexval(desc.get('sha256'), (64,), 'sha256')}
    for field, lengths in [('components', (64,)), ('commits', (40, 64))]:
        if field in desc:
            if not isinstance(desc[field], dict):
                _fail(f'{path}.{field}', 'expected mapping')
            out[field] = {k: hexval(v, lengths, f'{field}.{k}') for k, v in desc[field].items()}
    return out


def _resource(key, aliases):
    seen = set()
    while key in aliases:
        if key in seen:
            _fail('resource_aliases', f'cycle involving {key!r}')
        seen.add(key)
        key = aliases[key]
        if not isinstance(key, str) or not key:
            _fail('resource_aliases', 'empty or invalid resource key')
    return key


def _capabilities(case, target, roles):
    needs = case.get('capabilities', [])
    scoped = isinstance(needs, dict)
    required, missing = [], []
    for role, caps in (needs.items() if scoped else [(None, needs)]):
        if scoped and role not in roles:
            _fail('case.capabilities', f'illegal role {role!r}')
        facts = target if role is None else _role_facts(target, role, roles)
        known = set(_strings(facts.get('capabilities', []), 'target.capabilities'))
        for cap in _strings(caps, 'case.capabilities'):
            label = f'{role}:{cap}' if scoped else cap
            required.append(label)
            if cap not in known:
                missing.append(label)
    return sorted(required), sorted(missing)


def resolve_plan(author: dict, inventory: dict, registry: Registry) -> dict:
    """Freeze a fresh experiment. Order is determined solely by blocks, orders and cases."""
    if not isinstance(author, dict) or not isinstance(inventory, dict):
        _fail('plan/inventory', 'expected JSON objects')
    _validate(author, _schema(), 'plan')
    scene_name = author['scenario']
    scene = _lookup(registry.scenarios, scene_name, 'scenario')
    variants = author['variants']
    roles = _strings(scene['roles'], 'scenario.roles')
    policy = dict(scene.get('condition_policy', {}))
    for key, requested in author.get('condition_policy', {}).items():
        current = _lookup(policy, key, 'condition_policy')
        allowed = set(scene.get('condition_choices', {}).get(key, [])) | {current, 'must_match'}
        if requested not in allowed:
            _fail(f'condition_policy.{key}', 'scenario does not allow this policy')
        policy[key] = requested
    analysis = author.get('analysis_set', 'primary')
    observers = {}
    for key in author.get('observers', scene.get('observers', [])):
        desc = _lookup(registry.observers, key, 'observers')
        if desc.get('diagnostic', False) and analysis != 'diagnostic':
            _fail(f'observers.{key}', 'requires diagnostic analysis_set')
        observers[key] = copy.deepcopy(desc)

    if 'suite' in author:
        suite = author['suite']
        cases = _lookup(registry.suites, (suite['suite_id'], suite['suite_version']), 'suite')
        _validate(cases, _schema()['properties']['cases'], 'suite.cases')
    else:
        cases = author['cases']
    expanded, specs, seen_cases = [], [], set()
    for i, selection in enumerate(cases):
        path = f'cases[{i}]'
        case_id, version = selection['case_id'], selection['case_version']
        if case_id in seen_cases:
            _fail(path, f'duplicate case_id {case_id!r}')
        seen_cases.add(case_id)
        case = _lookup(registry.cases, (case_id, version), path)
        if 'scenarios' in case and scene_name not in case['scenarios']:
            _fail(path, f'{case_id!r} is incompatible with scenario {scene_name!r}')
        required_roles = _strings(case['roles'], f'{path}.roles')
        if not set(required_roles) <= set(roles):
            _fail(path, f'incompatible case roles {sorted(set(required_roles) - set(roles))}')
        _lookup(registry.adapters, case['adapter'], f'{path}.adapter')
        inputs = {**scene.get('parameters', {}).get(case_id, {}), **selection.get('parameters', {})}
        expanded.append(dict(case_id=case_id, case_version=version,
                             parameters=_parameters(case.get('parameters', {}), inputs, f'{path}.parameters'),
                             timeout_s=_positive(selection.get('timeout_s', case.get('timeout_s')), f'{path}.timeout_s'),
                             adapter=case['adapter'], roles=required_roles,
                             metrics=_metrics(case.get('metrics', {}), roles, f'{path}.metrics'),
                             case_sha256=_digest(case)))
        specs.append(case)

    targets = _lookup(inventory, 'targets', 'inventory')
    artifacts = _lookup(inventory, 'artifact_sets', 'inventory')
    aliases = inventory.get('resource_aliases', {})
    if not isinstance(aliases, dict):
        _fail('resource_aliases', 'expected mapping')
    resolved, templates = {}, {}
    for variant, binding in variants.items():
        path = f'variants.{variant}'
        target_key, artifact_key = binding['target'], binding['artifact_set']
        target = _lookup(targets, target_key, f'{path}.target')
        if not isinstance(target, dict):
            _fail(f'targets.{target_key}', 'expected target descriptor object')
        stable_id = target.get('stable_id')
        for field in ('stable_id', 'platform', 'os'):
            if not isinstance(target.get(field), str) or not target[field]:
                _fail(f'targets.{target_key}.{field}', 'expected nonempty string')
        profiles = _profiles(registry, scene_name, scene, author, target)
        artifact = _artifact(artifact_key, _lookup(artifacts, artifact_key, f'{path}.artifact_set'))
        resolved[variant] = dict(target=target_key, target_id=stable_id, artifact_set=artifact_key, artifact=artifact)
        templates[variant] = []
        for item, case in zip(expanded, specs):
            required, missing = _capabilities(case, target, roles)
            resource_names = (_strings(target.get('resources', []), f'targets.{target_key}.resources') +
                              _strings(scene.get('resources', []), 'scenario.resources') +
                              _strings(case.get('resources', []), 'case.resources'))
            resources = {'target:' + stable_id} | {_resource(k, aliases) for k in resource_names}
            templates[variant].append(dict(**item, target_id=stable_id, variant_id=variant,
                                           profiles=profiles, artifact=artifact, resources=sorted(resources),
                                           condition_policy=policy, observers=observers,
                                           capabilities=required, missing_capabilities=missing))

    blocks, visited, slots = set(), set(), []
    for block in author['blocks']:
        key = block['block_id']
        if key in blocks:
            _fail('blocks', f'duplicate block_id {key!r}')
        blocks.add(key)
        unit_ids = set()
        for variant in block['variant_order']:
            for slot in _lookup(templates, variant, f'blocks.{key}.variant_order'):
                slots.append(dict(slot, block_id=key, slot_id=f's{len(slots) + 1:06d}'))
                unit_ids.add(slot['target_id'])
            visited.add(variant)
        if author['pairing'] == 'paired' and len(unit_ids) > 1:
            _fail(f'blocks.{key}', 'paired variants require a common stable target')
    if visited != set(variants):
        _fail('blocks', f'unused variants {sorted(set(variants) - visited)}')
    return copy.deepcopy(dict(schema_version=1, plan_id=str(uuid.uuid4()), scenario=scene_name,
                              scenario_sha256=_digest(scene), analysis_set=analysis, pairing=author['pairing'],
                              condition_policy=policy, observers=observers, variants=resolved, cases=expanded,
                              max_attempts_per_slot=author.get('max_attempts_per_slot', 1), slots=slots))
