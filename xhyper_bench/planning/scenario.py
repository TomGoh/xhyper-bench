"""Resolve the experiment-wide controls used by every target and case."""
import copy
from dataclasses import dataclass

from .validation import fail, lookup, string_list


@dataclass(frozen=True)
class Scenario:
    name: str
    descriptor: dict
    roles: list
    analysis_set: str
    condition_policy: dict
    observers: dict


def resolve_scenario(author, registry):
    scene_name = author['scenario']
    scene = lookup(registry.scenarios, scene_name, 'scenario')
    roles = string_list(scene['roles'], 'scenario.roles')
    policy = dict(scene.get('condition_policy', {}))
    for key, requested in author.get('condition_policy', {}).items():
        current = lookup(policy, key, 'condition_policy')
        allowed = set(scene.get('condition_choices', {}).get(key, [])) | {current, 'must_match'}
        if requested not in allowed:
            fail(f'condition_policy.{key}', 'scenario does not allow this policy')
        policy[key] = requested
    analysis = author.get('analysis_set', 'primary')
    observers = {}
    for key in author.get('observers', scene.get('observers', [])):
        desc = lookup(registry.observers, key, 'observers')
        if desc.get('diagnostic', False) and analysis != 'diagnostic':
            fail(f'observers.{key}', 'requires diagnostic analysis_set')
        observers[key] = copy.deepcopy(desc)
    return Scenario(scene_name, scene, roles, analysis, policy, observers)
