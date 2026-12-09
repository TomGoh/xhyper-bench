"""Orchestrate plan validation, descriptor resolution and slot scheduling."""
import copy
import uuid

from .cases import resolve_cases
from .registry import Registry
from .scenario import resolve_scenario
from .schema import validate_author_plan
from .slots import bind_variants, schedule_slots
from .validation import descriptor_digest, fail


def resolve_plan(author: dict, inventory: dict, registry: Registry) -> dict:
    """Freeze a fresh experiment. Order is determined solely by blocks, orders and cases."""
    if not isinstance(author, dict) or not isinstance(inventory, dict):
        fail('plan/inventory', 'expected JSON objects')
    validate_author_plan(author)
    scenario = resolve_scenario(author, registry)
    cases = resolve_cases(author, scenario, registry)
    variants, templates = bind_variants(author, inventory, scenario, cases, registry.profiles)
    slots = schedule_slots(templates, author['blocks'], author['pairing'])
    return copy.deepcopy(dict(
        schema_version=1, plan_id=str(uuid.uuid4()), scenario=scenario.name,
        scenario_sha256=descriptor_digest(scenario.descriptor), analysis_set=scenario.analysis_set,
        pairing=author['pairing'], condition_policy=scenario.condition_policy, observers=scenario.observers,
        variants=variants, cases=[case.record for case in cases],
        max_attempts_per_slot=author.get('max_attempts_per_slot', 1), slots=slots,
    ))
