"""从有序的用例选择或套件展开用例，冻结参数、指标定义和执行要求。

此阶段只校验注册信息。能力与资源需要等目标确定后再绑定，因此中间结果同时保存原描述符和可导出的用例字段。
"""
import copy
from dataclasses import dataclass

from .scenario import INDEPENDENT_UNITS
from .schema import validate_suite_cases
from .validation import checked_value, descriptor_digest, fail, lookup, positive_integer, string_list

OBSERVATION_KINDS = frozenset(('point', 'interval', 'right_censored', 'competing_event', 'unknown'))
STAGE_TIMEOUT_KEYS = (
    'queue_s', 'open_session_s', 'probe_s', 'preset_s', 'boot_s',
    'collect_s', 'stop_s', 'cleanup_s', 'close_session_s',
)


def _stage_timeouts(sources, path):
    """合并并校验可选的分阶段超时配置，单位为正整数秒。"""
    merged = {}
    for raw in sources:
        if raw is None:
            continue
        if not isinstance(raw, dict):
            fail(path, 'expected stage_timeouts mapping')
        for key, val in raw.items():
            if key not in STAGE_TIMEOUT_KEYS:
                fail(f'{path}.{key}', f'expected one of {STAGE_TIMEOUT_KEYS!r}')
            merged[key] = positive_integer(val, f'{path}.{key}')
    return merged


def _parameters(specs, values, path):
    """为一个用例应用参数输入和描述符默认值，并校验最终类型。

    Args:
        specs: 参数名到类型与默认值描述符的映射。
        values: 已合并场景与用例选择的显式参数值。
        path: 用于报告参数错误的字段前缀。

    Returns:
        经检查的参数字典。没有输入及默认值的可选参数省略。

    Raises:
        PlanError: 参数未声明、必填值缺失或参数值违反类型、范围等约束。
    """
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
    """校验用例对各项指标的定义，使报告可以解释后续的实际读数。

    Args:
        specs: 指标名到描述符的字典，可为空。
        scenario_roles: 场景中允许作为指标来源的角色。
        path: 指标组的字段路径，错误消息会附指标名及无效字段。

    Returns:
        保留原字段的深拷贝。支持用 version 表示指标版本。若同时给出 metric_version，两者必须一致。

    Raises:
        PlanError: 指标名、版本、单位、方向、可选角色或窗口无效。
    """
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
        if 'independent_unit' in desc and desc['independent_unit'] not in INDEPENDENT_UNITS:
            fail(f'{metric_path}.independent_unit', f'expected one of {INDEPENDENT_UNITS!r}')
        for field in ('required_conditions', 'required_components', 'allowed_observation_kinds'):
            if field in desc:
                items = string_list(desc[field], f'{metric_path}.{field}')
                if any(not item.strip() for item in items):
                    fail(f'{metric_path}.{field}', 'expected nonblank names')
                if field == 'allowed_observation_kinds' and (not items or set(items) - OBSERVATION_KINDS):
                    fail(f'{metric_path}.{field}', 'expected one or more supported observation kinds')
        if 'start_event' in desc or 'end_event' in desc:
            for field in ('start_event', 'end_event'):
                if not isinstance(desc.get(field), str) or not desc[field].strip():
                    fail(f'{metric_path}.{field}', 'start_event and end_event must be named together')
    return copy.deepcopy(specs)


@dataclass(frozen=True)
class ResolvedCase:
    """把后续绑定目标所需的本地用例定义与可写入计划的字段放在一起。

    Attributes:
        descriptor: 注册时的原始用例描述符，供目标绑定读取能力和排他资源。
        record: 含选定版本、有效参数、超时、适配器名称、角色、指标和 case_sha256 的字典。
    """
    # Keep local requirements alongside the portable fields until the case is bound to a target.
    descriptor: dict
    record: dict


def resolve_cases(author, scenario, registry):
    """按声明顺序解析直接选择的用例或指定版本的套件。

    Args:
        author: 已通过结构检查的计划，含 cases 或 suite。
        scenario: 提供角色列表、用例参数默认输入与场景名的 Scenario。
        registry: 登记了套件、用例和适配器的 Registry。

    Returns:
        有序的 ResolvedCase 列表，各项供后续目标绑定和结果计划中的 cases 使用。

    Raises:
        PlanError: 用例 ID 重复、版本或适配器未知，场景或角色不兼容，或套件、参数、指标、超时无效。
    """
    scene_name = scenario.name
    scene = scenario.descriptor
    roles = scenario.roles
    if 'suite' in author:
        suite = author['suite']
        cases = lookup(registry.suites, (suite['suite_id'], suite['suite_version']), 'suite')
        validate_suite_cases(cases)
    else:
        cases = author['cases']
    expanded, seen_instances = [], set()
    for i, selection in enumerate(cases):
        path = f'cases[{i}]'
        case_id, version = selection['case_id'], selection['case_version']
        instance_id = selection.get('instance_id', case_id)
        if instance_id in seen_instances:
            fail(path, f'duplicate instance_id {instance_id!r}')
        seen_instances.add(instance_id)
        case = lookup(registry.cases, (case_id, version), path)
        if 'scenarios' in case and scene_name not in case['scenarios']:
            fail(path, f'{case_id!r} is incompatible with scenario {scene_name!r}')
        required_roles = string_list(case['roles'], f'{path}.roles')
        if not set(required_roles) <= set(roles):
            fail(path, f'incompatible case roles {sorted(set(required_roles) - set(roles))}')
        lookup(registry.adapters, case['adapter'], f'{path}.adapter')
        inputs = {**scene.get('parameters', {}).get(case_id, {}),
                  **scene.get('parameters', {}).get(instance_id, {}),
                  **selection.get('parameters', {})}
        timeout = selection.get('timeout_s', case.get('timeout_s'))
        stage_timeouts = _stage_timeouts(
            (case.get('stage_timeouts'), author.get('stage_timeouts'), selection.get('stage_timeouts')),
            f'{path}.stage_timeouts',
        )
        record = dict(
            instance_id=instance_id,
            case_id=case_id,
            case_version=version,
            parameters=_parameters(case.get('parameters', {}), inputs, f'{path}.parameters'),
            timeout_s=positive_integer(timeout, f'{path}.timeout_s'),
            adapter=case['adapter'],
            roles=required_roles,
            metrics=_metrics(case.get('metrics', {}), roles, f'{path}.metrics'),
            case_sha256=descriptor_digest(case),
        )
        if stage_timeouts:
            record['stage_timeouts'] = stage_timeouts
        expanded.append(ResolvedCase(case, record))
    return expanded
