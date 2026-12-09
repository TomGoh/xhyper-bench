"""Expand suites, type-check case parameters and freeze the selected metric descriptors."""
import copy
from dataclasses import dataclass

from .schema import validate_suite_cases
from .validation import checked_value, descriptor_digest, fail, lookup, positive_integer, string_list


def _parameters(specs, values, path):
    for key in values.keys() - specs.keys():
        fail(f'{path}.{key}', 'unknown parameter')
    result = {}
    for key, spec in specs.items():
        if key in values or 'default' in spec:
            result[key] = checked_value(values.get(key, spec.get('default')), spec, f'{path}.{key}')
        elif spec.get('required', True):
            fail(f'{path}.{key}', 'required parameter')
    return result


def _metrics(specs, scenario_roles, path):
    if not isinstance(specs, dict):
        fail(path, 'expected mapping from metric names to descriptors')
    for name, desc in specs.items():
        metric_path = f'{path}.{name}'
        if not isinstance(name, str) or not name or not isinstance(desc, dict):
            fail(metric_path, 'invalid metric descriptor')
        version = positive_integer(desc.get('metric_version', desc.get('version')), f'{metric_path}.metric_version')
        if 'version' in desc and (type(desc['version']) is not int or desc['version'] != version):
            fail(metric_path, 'conflicting metric versions')
        if not isinstance(desc.get('unit'), str) or not desc['unit']:
            fail(f'{metric_path}.unit', 'expected nonempty unit')
        if desc.get('direction') not in ('higher', 'lower', 'neutral'):
            fail(f'{metric_path}.direction', 'expected higher, lower or neutral')
        if 'role' in desc and desc['role'] not in scenario_roles:
            fail(f'{metric_path}.role', 'role outside scenario')
        if 'window' in desc and (not isinstance(desc['window'], str) or not desc['window']):
            fail(f'{metric_path}.window', 'expected named window')
    return copy.deepcopy(specs)


@dataclass(frozen=True)
class ResolvedCase:
    # Keep local requirements alongside the portable fields until the case is bound to a target.
    descriptor: dict
    record: dict


def resolve_cases(author, scenario, registry):
    scene_name = scenario.name
    scene = scenario.descriptor
    roles = scenario.roles
    if 'suite' in author:
        suite = author['suite']
        cases = lookup(registry.suites, (suite['suite_id'], suite['suite_version']), 'suite')
        validate_suite_cases(cases)
    else:
        cases = author['cases']
    expanded, seen_cases = [], set()
    for i, selection in enumerate(cases):
        path = f'cases[{i}]'
        case_id, version = selection['case_id'], selection['case_version']
        if case_id in seen_cases:
            fail(path, f'duplicate case_id {case_id!r}')
        seen_cases.add(case_id)
        case = lookup(registry.cases, (case_id, version), path)
        if 'scenarios' in case and scene_name not in case['scenarios']:
            fail(path, f'{case_id!r} is incompatible with scenario {scene_name!r}')
        required_roles = string_list(case['roles'], f'{path}.roles')
        if not set(required_roles) <= set(roles):
            fail(path, f'incompatible case roles {sorted(set(required_roles) - set(roles))}')
        lookup(registry.adapters, case['adapter'], f'{path}.adapter')
        inputs = {**scene.get('parameters', {}).get(case_id, {}), **selection.get('parameters', {})}
        timeout = selection.get('timeout_s', case.get('timeout_s'))
        record = dict(
            case_id=case_id,
            case_version=version,
            parameters=_parameters(case.get('parameters', {}), inputs, f'{path}.parameters'),
            timeout_s=positive_integer(timeout, f'{path}.timeout_s'),
            adapter=case['adapter'],
            roles=required_roles,
            metrics=_metrics(case.get('metrics', {}), roles, f'{path}.metrics'),
            case_sha256=descriptor_digest(case),
        )
        expanded.append(ResolvedCase(case, record))
    return expanded
