"""提供作者输入、清单和扩展描述符共用的类型检查及指纹算法。

路径参数保留字段来源，便于调用方定位无效配置。描述符摘要用于追溯定义，和冻结计划文件的内容校验分开计算。
"""
import copy
import hashlib
import json
import math
from collections.abc import MutableMapping


JSON_TYPES = {'object': dict, 'array': list, 'string': str, 'integer': int, 'boolean': bool}


class PlanError(ValueError):
    """规划器报告输入结构、描述符、目标绑定或排程问题的异常。

    调用方可按 ValueError 处理这类错误。通过 fail 抛出时，消息同时包含字段路径和原因。
    """


def fail(path, message):
    """把输入位置和原因组合成一个规划异常并立即抛出。

    Args:
        path: 点分字段路径或含列表下标的输入位置。
        message: 失败原因，原样进入异常消息。

    Raises:
        PlanError: 每次调用均抛出该异常。
    """
    raise PlanError(f"{path}: {message}")


def lookup(mapping, key, path):
    """查找必需的映射项，将缺项与错误的容器类型定位到输入路径。

    Args:
        mapping: 字典或 MutableMapping 实例。
        key: 待查键，可为名称或版本二元组。
        path: 映射所在的输入路径。

    Returns:
        键对应的原对象。

    Raises:
        PlanError: 容器类型不符或映射缺少该键。
    """
    if not isinstance(mapping, (dict, MutableMapping)):
        fail(path, 'expected mapping')
    if key not in mapping:
        fail(path, f'unknown or missing {key!r}')
    return mapping[key]


def positive_integer(value, path):
    """验证版本号、超时等字段是严格大于零的 Python 整数。

    Args:
        value: 待验证的输入值。
        path: 报错时指出的字段。

    Returns:
        经检查的原整数。

    Raises:
        PlanError: 输入为布尔值、非 int 类型、零或负数。
    """
    if type(value) is not int or value < 1:
        fail(path, 'expected positive integer')
    return value


def string_list(values, path):
    """检查列表包含互不重复的非空字符串，保留元素顺序。

    Args:
        values: 用于角色名、资源名或能力名等的列表。
        path: 诊断使用的字段路径。

    Returns:
        经检查的原列表，可以为空。

    Raises:
        PlanError: 容器或元素类型不符，或存在重复元素。
    """
    if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
        fail(path, 'expected list of non-empty strings')
    if len(values) != len(set(values)):
        fail(path, 'duplicate item')
    return values


def checked_value(value, spec, path):
    """按注册描述符检查一个设置值或用例参数，并复制其内容。

    Args:
        value: 从默认值、场景或作者输入得到的值。
        spec: 包含 type 的描述符，可附 values、minimum、maximum 或数组 items 规则。
        path: 诊断位置，数组元素错误会追加下标。

    Returns:
        经类型、枚举、范围及元素规则检查后的深拷贝。

    Raises:
        PlanError: 指定类型、有限数值要求、枚举或范围约束不满足。
    """
    kind = spec.get('type')
    if kind == 'enum':
        if not spec.get('values'):
            fail(path, 'enum descriptor requires values')
    elif kind == 'number':
        if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
            fail(path, 'expected finite number')
    elif kind not in JSON_TYPES or type(value) is not JSON_TYPES[kind]:
        fail(path, f'expected {kind}')
    if 'values' in spec and not any(type(value) is type(v) and value == v for v in spec['values']):
        fail(path, f"expected one of {spec['values']!r}")
    if 'minimum' in spec and value < spec['minimum']:
        fail(path, f"minimum is {spec['minimum']}")
    if 'maximum' in spec and value > spec['maximum']:
        fail(path, f"maximum is {spec['maximum']}")
    if kind == 'array' and 'items' in spec:
        for n, item in enumerate(value):
            checked_value(item, spec['items'], f'{path}[{n}]')
    return copy.deepcopy(value)


def descriptor_digest(desc):
    """生成注册描述符的稳定 SHA-256，用于辨认场景、用例和 Profile 定义。

    Args:
        desc: 仅含可 JSON 编码内容的描述符。

    Returns:
        小写十六进制摘要。输入字节为按键排序的紧凑 UTF-8 JSON，保留 Unicode 字符，末尾无换行。

    Raises:
        ValueError: 描述符含非有限浮点数等非法 JSON 值。
        TypeError: 描述符含无法 JSON 序列化的对象。
    """
    data = json.dumps(desc, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(data.encode('utf-8')).hexdigest()
