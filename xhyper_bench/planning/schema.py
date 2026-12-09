"""Validation of author plans and suite selections against the packaged v1 schema."""
import json
import re
from functools import lru_cache
from pathlib import Path

from .validation import JSON_TYPES, fail


@lru_cache(maxsize=1)
def _schema():
    local = Path(__file__).resolve().parents[1] / 'plan-v1.schema.json'
    path = local if local.is_file() else local.parent.parent / 'docs/design/plan-v1.schema.json'
    return json.loads(path.read_text(encoding='utf-8'))


def _validate(value, rule, path):
    """Evaluate exactly the validation vocabulary used in the shipped v1 schema."""
    if '$ref' in rule:
        return _validate(value, _schema()['$defs'][rule['$ref'].split('/')[-1]], path)
    if 'const' in rule and (type(value) is not type(rule['const']) or value != rule['const']):
        fail(path, f"unsupported value {value!r}, expected {rule['const']!r}")
    if 'enum' in rule and value not in rule['enum']:
        fail(path, f"expected one of {rule['enum']!r}")
    if 'type' in rule:
        types = rule['type'] if isinstance(rule['type'], list) else [rule['type']]
        if type(value) not in [JSON_TYPES[t] for t in types]:
            fail(path, f"expected {' or '.join(types)}")
    if 'oneOf' in rule and sum(all(k in value for k in branch['required'])
                               for branch in rule['oneOf']) != 1:
        fail(path, 'choose exactly one of cases and suite')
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
    _validate(author, _schema(), 'plan')


def validate_suite_cases(cases):
    _validate(cases, _schema()['properties']['cases'], 'suite.cases')
