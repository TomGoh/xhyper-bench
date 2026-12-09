"""Bind case selections to targets and schedule slots in the declared block order."""
from .inventory import case_capabilities, exclusive_resources, resolve_artifact, resolve_target
from .profiles import resolve_profiles
from .validation import fail, lookup


def bind_variants(author, inventory, scenario, cases, profiles):
    targets = lookup(inventory, 'targets', 'inventory')
    artifacts = lookup(inventory, 'artifact_sets', 'inventory')
    aliases = inventory.get('resource_aliases', {})
    if not isinstance(aliases, dict):
        fail('resource_aliases', 'expected mapping')
    resolved, templates = {}, {}
    for variant, binding in author['variants'].items():
        path = f'variants.{variant}'
        target_key, artifact_key = binding['target'], binding['artifact_set']
        target = resolve_target(targets, target_key, path)
        stable_id = target['stable_id']
        role_profiles = resolve_profiles(profiles, scenario, author, target)
        artifact = resolve_artifact(artifact_key, lookup(artifacts, artifact_key, f'{path}.artifact_set'))
        resolved[variant] = dict(target=target_key, target_id=stable_id, artifact_set=artifact_key, artifact=artifact)
        templates[variant] = []
        for case in cases:
            required, missing = case_capabilities(case.descriptor, target, scenario.roles)
            resources = exclusive_resources(target_key, target, scenario.descriptor, case.descriptor, aliases)
            templates[variant].append(dict(**case.record, target_id=stable_id, variant_id=variant,
                                           profiles=role_profiles, artifact=artifact, resources=resources,
                                           condition_policy=scenario.condition_policy, observers=scenario.observers,
                                           capabilities=required, missing_capabilities=missing))
    return resolved, templates


def schedule_slots(templates, block_order, pairing):
    blocks, visited, slots = set(), set(), []
    for block in block_order:
        key = block['block_id']
        if key in blocks:
            fail('blocks', f'duplicate block_id {key!r}')
        blocks.add(key)
        unit_ids = set()
        for variant in block['variant_order']:
            for slot in lookup(templates, variant, f'blocks.{key}.variant_order'):
                slots.append(dict(slot, block_id=key, slot_id=f's{len(slots) + 1:06d}'))
                unit_ids.add(slot['target_id'])
            visited.add(variant)
        if pairing == 'paired' and len(unit_ids) > 1:
            fail(f'blocks.{key}', 'paired variants require a common stable target')
    if visited != set(templates):
        fail('blocks', f'unused variants {sorted(set(templates) - visited)}')
    return slots
