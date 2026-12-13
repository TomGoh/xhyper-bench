"""用随包发布的 v1 模式检查作者计划和套件中的用例选择。

验证器实现现行模式用到的结构关键字。新增模式约束时需要同步核对递归检查器，再扩展相应的输入测试。
"""
import json
import math
import re
from functools import lru_cache
from pathlib import Path

from .validation import JSON_TYPES, fail


def _matches_type(value, kind):
    """检查单个 JSON 值是否满足模式声明的类型（含 finite number，且严格排除 bool 冒充数值）。"""
    if kind == 'number':
        return type(value) in (int, float) and (type(value) is int or math.isfinite(value))
    return type(value) is JSON_TYPES[kind]


@lru_cache(maxsize=1)
def _schema():
    """读取并缓存本进程使用的 v1 计划模式。

    Returns:
        从包根目录 plan-v1.schema.json 加载的 JSON 字典。若该路径缺失，则尝试源码树的 docs/design 路径。

    Raises:
        OSError: 无法读取模式文件。
        ValueError: 模式文件中的 JSON 无法解析。
    """
    local = Path(__file__).resolve().parents[1] / 'plan-v1.schema.json'
    path = local if local.is_file() else local.parent.parent / 'docs/design/plan-v1.schema.json'
    return json.loads(path.read_text(encoding='utf-8'))


def _validate(value, rule, path):
    """递归应用随包模式所用的类型、引用、枚举、数组和对象约束。

    Args:
        value: 当前正在验证的 JSON 值。
        rule: 当前值对应的 v1 模式片段。本地引用从顶层 $defs 解析。
        path: 字段位置，递归时追加键或数组下标。

    Raises:
        PlanError: 值违反模式中的结构或字段约束。
    """
    if '$ref' in rule:
        return _validate(value, _schema()['$defs'][rule['$ref'].split('/')[-1]], path)
    if 'const' in rule and (type(value) is not type(rule['const']) or value != rule['const']):
        fail(path, f"unsupported value {value!r}, expected {rule['const']!r}")
    if 'enum' in rule and value not in rule['enum']:
        fail(path, f"expected one of {rule['enum']!r}")
    if 'type' in rule:
        types = rule['type'] if isinstance(rule['type'], list) else [rule['type']]
        if not any(_matches_type(value, t) for t in types):
            fail(path, f"expected {' or '.join(types)}")
    if 'oneOf' in rule and sum(all(k in value for k in branch['required'])
                               for branch in rule['oneOf']) != 1:
        fail(path, 'choose exactly one of cases and suite')
    if 'exclusiveMinimum' in rule and value <= rule['exclusiveMinimum']:
        fail(path, f"must exceed {rule['exclusiveMinimum']}")
    if 'minimum' in rule and value < rule['minimum']:
        fail(path, f"minimum is {rule['minimum']}")
    if 'pattern' in rule and not re.fullmatch(rule['pattern'], value):
        fail(path, f'invalid name {value!r}')
    if isinstance(value, list):
        if len(value) < rule.get('minItems', 0):
            fail(path, 'empty list')
        if 'items' in rule:
            for i, item in enumerate(value):
                _validate(item, rule['items'], f'{path}[{i}]')
        if rule.get('uniqueItems') and len(set(value)) != len(value):
            fail(path, 'duplicate item')
    if isinstance(value, dict):
        for key in rule.get('required', []):
            if key not in value:
                fail(f'{path}.{key}', 'required')
        if len(value) < rule.get('minProperties', 0):
            fail(path, 'empty mapping')
        for key, item in value.items():
            if 'propertyNames' in rule:
                _validate(key, rule['propertyNames'], f'{path}.{key}')
            sub = rule.get('properties', {}).get(key, rule.get('additionalProperties', True))
            if sub is False:
                fail(f'{path}.{key}', 'unknown field')
            if sub is not True:
                _validate(item, sub, f'{path}.{key}')


def validate_author_plan(author):
    """用 v1 顶层模式检查字段、版本及用例或套件选择的互斥关系。

    Args:
        author: 待解析的作者计划 JSON 对象。

    Raises:
        PlanError: 计划未满足顶层或嵌套规则，异常路径以 plan 开头。
    """
    _validate(author, _schema(), 'plan')


def validate_suite_cases(cases):
    """用作者计划的 cases 规则检查扩展所注册套件的内容。

    Args:
        cases: 某个已选套件的有序用例选择列表。

    Raises:
        PlanError: 列表或其中的元素未满足结构约束，异常路径以 suite.cases 开头。
    """
    _validate(cases, _schema()['properties']['cases'], 'suite.cases')
