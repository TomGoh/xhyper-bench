"""Validation primitives shared by plan fields and registered descriptors."""
import copy
import hashlib
import json
import math
from collections.abc import MutableMapping


JSON_TYPES = {'object': dict, 'array': list, 'string': str, 'integer': int, 'boolean': bool}


class PlanError(ValueError):
    """Invalid author input, local binding, or extension descriptor."""


def fail(path, message):
    raise PlanError(f"{path}: {message}")


def lookup(mapping, key, path):
    if not isinstance(mapping, (dict, MutableMapping)):
        fail(path, 'expected mapping')
    if key not in mapping:
        fail(path, f'unknown or missing {key!r}')
    return mapping[key]


def positive_integer(value, path):
    if type(value) is not int or value < 1:
        fail(path, 'expected positive integer')
    return value


def string_list(values, path):
    if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
        fail(path, 'expected list of non-empty strings')
    if len(values) != len(set(values)):
        fail(path, 'duplicate item')
    return values


def checked_value(value, spec, path):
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
    data = json.dumps(desc, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(data.encode('utf-8')).hexdigest()
