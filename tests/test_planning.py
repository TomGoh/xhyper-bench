import copy
import json
import unittest
import uuid

from xhyper_bench.planning import PlanError, Registry, resolve_plan


class PlannerTests(unittest.TestCase):
    def setUp(self):
        r = self.registry = Registry()
        r.adapters['synthetic'] = object()
        r.scenarios['test'] = {'roles': ['host', 'guest'], 'condition_policy': {'host.mode': 'must_match'},
                               'settings': {'host.depth': 3}}
        base = {'version': 1, 'match': {'role': 'host'}, 'settings': {
            'host.depth': {'type': 'integer', 'minimum': 1, 'maximum': 8, 'default': 1},
            'host.readonly': {'type': 'boolean', 'default': True}}}
        r.profiles['generic'] = base
        r.profiles['platform'] = {'version': 4, 'match': {'role': 'host', 'platform_family': 'sim', 'os': 'linux'},
                                  'settings': {'host.depth': {**base['settings']['host.depth'], 'default': 2}}}
        r.profiles['guest'] = {'version': 1, 'match': {'role': 'guest', 'os': 'other'},
                               'settings': {'guest.flags': {'type': 'array', 'items': {'type': 'string'},
                                                            'default': ['x']}}}
        case = {'adapter': 'synthetic', 'roles': ['host'], 'timeout_s': 3, 'capabilities': {'guest': ['marker']},
                'resources': ['second'], 'parameters': {'n': {'type': 'integer', 'minimum': 1, 'default': 7}}}
        self.cases = [{'case_id': k, 'case_version': 2} for k in ['two', 'one']]
        for k in ['one', 'two']:
            r.cases[k, 2] = case.copy()
        r.suites['both', 1] = self.cases
        self.author = {'schema_version': 1, 'scenario': 'test', 'variants': {
            k: {'target': 'unit', 'artifact_set': k} for k in ['a', 'b']},
            'suite': {'suite_id': 'both', 'suite_version': 1}, 'pairing': 'paired',
            'blocks': [{'block_id': 'first', 'variant_order': ['b', 'a']},
                       {'block_id': 'second', 'variant_order': ['a']}]}
        self.target = {'stable_id': 'unit.3', 'platform': 'sim', 'os': 'linux', 'password': 'SECRET',
                       'roles': {'host': {'platform': 'sim', 'os': 'linux'}, 'guest': {'os': 'other'}},
                       'resources': ['main']}
        self.inventory = {'targets': {'unit': self.target}, 'artifact_sets': {
            k: {'sha256': k * 64, 'password': 'SECRET'} for k in ['a', 'b']},
            'resource_aliases': {'main': 'serial', 'second': 'main'}}

    def plan(self):
        return resolve_plan(self.author, self.inventory, self.registry)

    def test_suite_order_and_identity(self):
        p = self.plan()
        self.assertEqual(str(uuid.UUID(p['plan_id'])), p['plan_id'])
        self.assertNotEqual(p['plan_id'], self.plan()['plan_id'])
        self.assertEqual([(s['block_id'], s['variant_id'], s['case_id']) for s in p['slots']],
                         [(b, v, c) for b, v in [('first', 'b'), ('first', 'a'), ('second', 'a')]
                          for c in ['two', 'one']])
        self.assertEqual(len(set(s['slot_id'] for s in p['slots'])), 6)
        self.assertEqual(p['slots'][0]['parameters'], {'n': 7})
        self.assertEqual(p['slots'][0]['artifact']['sha256'], 'b' * 64)
        self.assertEqual(p['slots'][0]['resources'], ['serial', 'target:unit.3'])
        self.assertNotIn('SECRET', json.dumps(p))
        self.assertEqual(p['slots'][0]['missing_capabilities'], ['guest:marker'])
        self.target['roles']['guest']['capabilities'] = ['marker']
        self.assertEqual(self.plan()['slots'][0]['missing_capabilities'], [])

    def test_profile_layers_and_role_facts(self):
        def settings():
            return self.plan()['slots'][0]['profiles']
        prof = settings()
        self.assertEqual(prof['host']['id'], 'platform')
        self.assertEqual(prof['guest']['id'], 'guest')
        self.assertEqual(prof['host']['settings']['host.readonly']['source'], 'default')
        self.assertEqual(prof['host']['settings']['host.depth']['value'], 3)
        self.author['overrides'] = {'host.depth': 5, 'guest.flags': ['y']}
        prof = settings()
        self.assertEqual(prof['host']['settings']['host.depth'],
                         dict(value=5, source='overrides', profile_version=4, profile_id='platform'))
        self.assertEqual(prof['guest']['settings']['guest.flags']['value'], ['y'])
        self.author['role_profiles'] = {'host': 'default'}
        self.assertEqual(settings()['host']['id'], 'generic')

    def test_profile_ambiguity_and_explicit_selection(self):
        self.registry.profiles['other'] = self.registry.profiles['platform']
        with self.assertRaisesRegex(PlanError, 'ambiguous.*other.*platform'):
            self.plan()
        self.author['role_profiles'] = {'host': 'other'}
        self.assertEqual(self.plan()['slots'][0]['profiles']['host']['id'], 'other')
        self.author['role_profiles'] = {'host': 'other', 'guest': 'other'}
        with self.assertRaisesRegex(PlanError, 'incompatible profile'):
            self.plan()

    def test_semantic_errors(self):
        for label, patch, error in [
                ('version', {'schema_version': True}, 'schema_version'),
                ('unknown', {'unknown': 'x'}, 'unknown field'),
                ('simultaneous', {'cases': self.cases}, 'exactly one'),
                ('role', {'role_profiles': {'worker': 'auto'}}, 'role outside'),
                ('override', {'overrides': {'host.unknown': True}}, 'host.unknown'),
                ('value', {'overrides': {'host.depth': False}}, 'expected integer'),
                ('range', {'overrides': {'host.depth': 9}}, 'maximum'),
                ('weaken', {'condition_policy': {'host.mode': 'record_only'}}, 'does not allow'),
                ('order', {'blocks': [{'block_id': 'x', 'variant_order': ['b', 'b']}]}, 'duplicate'),
                ('variant', {'blocks': [{'block_id': 'x', 'variant_order': ['c']}]}, 'unknown'),
                ('unused', {'blocks': [{'block_id': 'x', 'variant_order': ['b']}]}, 'unused'),
                ('repeated', {'blocks': self.author['blocks'] * 2}, 'duplicate block_id'),
        ]:
            with self.subTest(label), self.assertRaisesRegex(PlanError, error):
                resolve_plan({**self.author, **patch}, self.inventory, self.registry)

    def test_cases_rejected(self):
        del self.author['suite']
        for desc, error in [(self.cases * 2, 'duplicate case_id'),
                            ([{**self.cases[0], 'case_version': 7}], 'unknown'),
                            ([{**self.cases[0], 'parameters': {'n': False}}], 'expected integer'),
                            ([{**self.cases[0], 'parameters': {'new': 1}}], 'unknown parameter')]:
            self.author['cases'] = desc
            with self.assertRaisesRegex(PlanError, error):
                self.plan()
        self.author['cases'] = self.cases
        self.registry.cases['two', 2]['roles'] = ['worker']
        with self.assertRaisesRegex(PlanError, 'incompatible case roles'):
            self.plan()

    def test_unqualified_os_is_not_evidence_for_another_role(self):
        self.target.pop('roles')
        self.target['role'] = 'host'
        self.registry.profiles['linux-guest'] = {'version': 1, 'match': {'role': 'guest', 'os': 'linux'}}
        self.assertEqual(self.plan()['slots'][0]['profiles']['guest']['id'], 'default')
        self.author['role_profiles'] = {'guest': 'linux-guest'}
        with self.assertRaisesRegex(PlanError, 'incompatible profile'):
            self.plan()

    def test_explicit_generic_profile_and_unit_compatibility(self):
        self.registry.profiles['alternate'] = self.registry.profiles['generic']
        self.author['role_profiles'] = {'host': 'alternate'}
        self.assertEqual(self.plan()['slots'][0]['profiles']['host']['id'], 'alternate')
        del self.registry.profiles['alternate']
        self.author.pop('role_profiles')
        self.registry.profiles['platform']['settings']['host.depth']['unit'] = 'KiB'
        with self.assertRaisesRegex(PlanError, 'setting unit differs'):
            self.plan()

    def test_metric_descriptor_must_resolve_before_execution(self):
        case = self.registry.cases['two', 2]
        definition = {'metric_version': 1, 'unit': 'ms', 'direction': 'lower', 'role': 'host'}
        for specs, error in [([], 'mapping'), ({'latency': {}}, 'metric_version'),
                             ({'latency': {**definition, 'metric_version': True}}, 'positive integer'),
                             ({'latency': {**definition, 'unit': ''}}, 'unit'),
                             ({'latency': {**definition, 'direction': 'fast'}}, 'direction'),
                             ({'latency': {**definition, 'role': 'worker'}}, 'role outside')]:
            case['metrics'] = specs
            with self.subTest(specs), self.assertRaisesRegex(PlanError, error):
                self.plan()
        case['metrics'] = {'latency': definition}
        self.assertEqual(self.plan()['slots'][0]['metrics']['latency'], definition)

    def test_duplicate_registration_from_extension(self):
        with self.assertRaisesRegex(PlanError, 'duplicate cases'):
            self.registry.cases.update({('one', 2): {}})

    def test_missing_bindings_and_alias_cycle(self):
        self.inventory['resource_aliases']['serial'] = 'main'
        with self.assertRaisesRegex(PlanError, 'cycle'):
            self.plan()
        self.inventory['resource_aliases'] = {}
        self.inventory['artifact_sets']['b']['sha256'] = 'bad'
        with self.assertRaisesRegex(PlanError, 'artifact_sets.b.sha256'):
            self.plan()
        self.inventory['artifact_sets'].pop('b')
        with self.assertRaisesRegex(PlanError, 'variants.b.artifact_set'):
            self.plan()

    def test_pairing_unit_and_observers(self):
        self.inventory['targets']['other'] = {**copy.deepcopy(self.target), 'stable_id': 'unit.4'}
        self.author['variants']['b']['target'] = 'other'
        with self.assertRaisesRegex(PlanError, 'paired'):
            self.plan()
        self.author['pairing'] = 'independent'
        self.author['observers'] = ['trace']
        self.registry.observers['trace'] = {'version': 2, 'diagnostic': True}
        with self.assertRaisesRegex(PlanError, 'diagnostic'):
            self.plan()
        self.author['analysis_set'] = 'diagnostic'
        self.assertEqual(self.plan()['observers']['trace']['version'], 2)
