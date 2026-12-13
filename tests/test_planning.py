"""用内存中的注册表、清单和作者计划验证 v1 规划器。

测试在每次展开前调整一项输入，核对输出格、来源、标识和字段定位消息。
覆盖目标别名、角色事实、配对和诊断规则，适配器对象仅用于验证注册引用。
"""
import copy
import json
import unittest
import uuid

from xhyper_bench.planning import PlanError, Registry, resolve_plan


class PlannerTests(unittest.TestCase):
    """构造可重复的双角色、双变体计划，覆盖解析成功与拒绝无效计划的路径。

    Attributes:
        registry: 测试专用注册表，含模拟适配器、场景和多个 Profile。
        cases: 保留顺序的两个用例选择条目。
        author: 可就地修改后重新解析的作者输入。
        target: 清单中的目标对象，修改角色事实将影响下一次绑定。
        inventory: 目标、产物及资源别名的清单。
    """
    def setUp(self):
        """为每个测试重新登记场景、两个版本化用例和套件，再生成共享目标与不同产物的双变体计划。"""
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
        """用测试此刻持有的三组输入重新展开计划，便于比较修改前后的结果。

        Returns:
            新计划的字典，每次成功调用都会得到新的 plan_id。

        Raises:
            PlanError: 当前测试构造了无效输入或不兼容的注册条目。
        """
        return resolve_plan(self.author, self.inventory, self.registry)

    def test_suite_order_and_identity(self):
        """按不对称区组展开套件，检查六格顺序、UUID、能力缺项、产物和归并后的资源，并确认本地凭据字段未进入计划。"""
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
        """对独立的 Host 和 Guest 角色应用基础、平台、场景与用户设置，再逐次核对有效值、来源和 Profile 版本。"""
        def settings():
            """以当前测试配置重新解析并取出首格的角色 Profile。

            Returns:
                按角色索引的 Profile 字典，可观察本轮覆盖对最终值的影响。
            """
            return self.plan()['slots'][0]['profiles']
        prof = settings()
        self.assertEqual(prof['host']['id'], 'platform')
        self.assertEqual(prof['guest']['id'], 'guest')
        self.assertEqual(prof['host']['settings']['host.readonly']['source'], 'default')
        self.assertEqual(prof['host']['settings']['host.depth']['value'], 3)
        self.author['overrides'] = {'host.depth': 5, 'guest.flags': ['y']}
        prof = settings()
        self.assertEqual(prof['host']['settings']['host.depth'],
                         dict(value=5, source='overrides', profile_version=4,
                              profile_id='platform', enforcement='required'))
        self.assertEqual(prof['guest']['settings']['guest.flags']['value'], ['y'])
        self.author['role_profiles'] = {'host': 'default'}
        self.assertEqual(settings()['host']['id'], 'generic')

    def test_profile_ambiguity_and_explicit_selection(self):
        """制造两个同级匹配的 Profile，检查自动选择报告歧义、显式选择可消歧，以及角色不兼容时的拒绝路径。"""
        self.registry.profiles['other'] = self.registry.profiles['platform']
        with self.assertRaisesRegex(PlanError, 'ambiguous.*other.*platform'):
            self.plan()
        self.author['role_profiles'] = {'host': 'other'}
        self.assertEqual(self.plan()['slots'][0]['profiles']['host']['id'], 'other')
        self.author['role_profiles'] = {'host': 'other', 'guest': 'other'}
        with self.assertRaisesRegex(PlanError, 'incompatible profile'):
            self.plan()

    def test_semantic_errors(self):
        """逐项替换作者输入中的版本、条件、角色、覆盖项或区组，确认每个无效计划都抛出指明原因的 PlanError。"""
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
        """通过显式用例列表构造重复 ID、未知版本及无效参数，再替换所需角色，核对各项规划错误。"""
        del self.author['suite']
        for desc, error in [(self.cases * 2, 'duplicate instance_id'),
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
        """移除逐角色事实并只标注 Host，确认 Guest 自动回退，同时拒绝显式选择缺少目标事实支持的 Guest Profile。"""
        self.target.pop('roles')
        self.target['role'] = 'host'
        self.registry.profiles['linux-guest'] = {'version': 1, 'match': {'role': 'guest', 'os': 'linux'}}
        self.assertEqual(self.plan()['slots'][0]['profiles']['guest']['id'], 'default')
        self.author['role_profiles'] = {'guest': 'linux-guest'}
        with self.assertRaisesRegex(PlanError, 'incompatible profile'):
            self.plan()

    def test_explicit_generic_profile_and_unit_compatibility(self):
        """检验显式指定基础 Profile 可以消除歧义，再令上一层重定义设置单位，确认不兼容的单位在展开时被拒绝。"""
        self.registry.profiles['alternate'] = self.registry.profiles['generic']
        self.author['role_profiles'] = {'host': 'alternate'}
        self.assertEqual(self.plan()['slots'][0]['profiles']['host']['id'], 'alternate')
        del self.registry.profiles['alternate']
        self.author.pop('role_profiles')
        self.registry.profiles['platform']['settings']['host.depth']['unit'] = 'KiB'
        with self.assertRaisesRegex(PlanError, 'setting unit differs'):
            self.plan()

    def test_metric_descriptor_must_resolve_before_execution(self):
        """依次注册非法版本、单位、方向和作用域，确认规划会拒绝。最后检查完整的合法指标定义随格保留。"""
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
        """通过映射的 update 方法注册已有用例键，检查统一的重复注册保护也覆盖这种写法。"""
        with self.assertRaisesRegex(PlanError, 'duplicate cases'):
            self.registry.cases.update({('one', 2): {}})

    def test_missing_bindings_and_alias_cycle(self):
        """依次构造资源别名环、错误摘要和缺失产物，核对规划异常是否指出具体的来源或字段。"""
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
        """把一个变体切到另一稳定目标以触发配对失败，然后切换独立模式，检查诊断观察器只在诊断分析集中可用。"""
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

    def test_parameterized_case_instances_and_independent_unit(self):
        """同一计划内可用不同 instance_id 实例化同一用例模板并扫描不同参数，同时透传独立单元声明。"""
        del self.author['suite']
        self.author['cases'] = [
            {'instance_id': 'one-small', 'case_id': 'one', 'case_version': 2, 'parameters': {'n': 1}},
            {'instance_id': 'one-large', 'case_id': 'one', 'case_version': 2, 'parameters': {'n': 16}},
        ]
        self.author['independent_unit'] = 'host_boot'
        p = self.plan()
        self.assertEqual(p['independent_unit'], 'host_boot')
        first_two = p['slots'][:2]
        self.assertEqual([s['instance_id'] for s in first_two], ['one-small', 'one-large'])
        self.assertEqual([s['case_id'] for s in first_two], ['one', 'one'])
        self.assertEqual([s['parameters'] for s in first_two], [{'n': 1}, {'n': 16}])
        self.author['independent_unit'] = 'invalid_unit'
        with self.assertRaisesRegex(PlanError, 'independent_unit'):
            self.plan()

    def test_profile_enforcement_modes(self):
        """校验 Profile 的 required / best_effort / record_only 策略及条件策略自动降级。"""
        self.registry.profiles['platform']['settings']['host.soft'] = {
            'type': 'string', 'default': 'auto', 'enforcement': 'best_effort',
        }
        self.registry.profiles['platform']['settings']['host.obs'] = {
            'type': 'string', 'default': 'any', 'enforcement': 'required',
        }
        self.registry.scenarios['test']['condition_policy']['host.obs'] = 'record_only'
        prof = self.plan()['slots'][0]['profiles']['host']['settings']
        self.assertEqual(prof['host.depth']['enforcement'], 'required')
        self.assertEqual(prof['host.soft']['enforcement'], 'best_effort')
        self.assertEqual(prof['host.obs']['enforcement'], 'record_only')
        self.registry.profiles['platform']['settings']['host.bad'] = {
            'type': 'string', 'default': 'x', 'enforcement': 'loose',
        }
        with self.assertRaisesRegex(PlanError, 'enforcement'):
            self.plan()

    def test_profile_best_effort_inheritance_across_subprofile_overrides_and_record_only(self):
        """子 Profile 省略 enforcement、叠加场景设置与 overrides 时须继承 best_effort，且 record_only 同等降级。"""
        self.registry.profiles['generic']['settings']['host.soft'] = {
            'type': 'enum', 'values': ['optimal', 'balanced', 'fallback'],
            'default': 'optimal', 'enforcement': 'best_effort',
        }
        # Sub-profile narrows allowed values without repeating enforcement.
        self.registry.profiles['platform']['settings']['host.soft'] = {
            'type': 'enum', 'values': ['optimal', 'fallback'],
        }
        self.registry.scenarios['test']['settings']['host.soft'] = 'fallback'
        self.author['overrides'] = {'host.soft': 'optimal'}
        prof = self.plan()['slots'][0]['profiles']['host']['settings']
        self.assertEqual(prof['host.soft']['enforcement'], 'best_effort')
        self.assertEqual(prof['host.soft']['value'], 'optimal')
        self.assertEqual(prof['host.soft']['source'], 'overrides')

        # condition_policy=record_only downgrades best_effort as well as required.
        self.registry.scenarios['test']['condition_policy']['host.soft'] = 'record_only'
        prof_rec = self.plan()['slots'][0]['profiles']['host']['settings']
        self.assertEqual(prof_rec['host.soft']['enforcement'], 'record_only')

    def test_float_overrides_metric_independent_unit_and_stage_timeouts(self):
        """校验 overrides 支持有限浮点数、指标级 independent_unit 合法性以及分阶段超时合并。"""
        self.registry.profiles['platform']['settings']['host.ratio'] = {
            'type': 'number', 'minimum': 0.0, 'maximum': 2.0, 'default': 1.0,
        }
        self.author['overrides'] = {'host.ratio': 1.25}
        self.author['stage_timeouts'] = {'probe_s': 15, 'preset_s': 45}
        self.registry.cases['two', 2]['stage_timeouts'] = {'probe_s': 10, 'cleanup_s': 30}
        self.registry.cases['two', 2]['metrics'] = {
            'lat': {'metric_version': 1, 'unit': 'ms', 'direction': 'lower', 'independent_unit': 'host_boot'},
        }
        p = self.plan()
        slot0 = p['slots'][0]
        self.assertEqual(slot0['profiles']['host']['settings']['host.ratio']['value'], 1.25)
        self.assertEqual(slot0['stage_timeouts'], {'probe_s': 15, 'preset_s': 45, 'cleanup_s': 30})
        self.assertEqual(slot0['metrics']['lat']['independent_unit'], 'host_boot')

        # Bool must still be rejected for number overrides.
        self.author['overrides'] = {'host.ratio': True}
        with self.assertRaisesRegex(PlanError, 'expected finite number'):
            self.plan()
        self.author.pop('overrides')

        # Invalid metric independent_unit rejected.
        self.registry.cases['two', 2]['metrics']['lat']['independent_unit'] = 'bogus'
        with self.assertRaisesRegex(PlanError, 'independent_unit'):
            self.plan()

    def test_job_and_session_budgets(self):
        budgets = {"queue_s": 7, "open_session_s": 8, "boot_s": 9, "stop_s": 4, "close_session_s": 10}
        self.author["stage_timeouts"] = budgets
        self.assertEqual(self.plan()["slots"][0]["stage_timeouts"], budgets)
        for key in (*budgets, "invalid_s"):
            self.author["stage_timeouts"] = {key: 0 if key in budgets else 2}
            with self.subTest(key=key), self.assertRaises(PlanError):
                self.plan()

    def test_metric_contract_is_bound_per_variant(self):
        descriptor = dict(metric_version=1, unit="ns", direction="lower",
                          required_conditions=["host.mode", "guest.ready"],
                          required_components=["kernel"], allowed_observation_kinds=["point", "interval"],
                          start_event="launch", end_event="ready")
        case = self.registry.cases["two", 2]
        case["metrics"] = {"startup": descriptor}
        self.registry.scenarios["test"]["condition_policy"]["guest.ready"] = "allowed_to_vary"
        for artifact in self.inventory["artifact_sets"].values():
            artifact["components"] = {"kernel": "c" * 64}
        original = self.plan()["slots"][0]["metrics"]["startup"]
        self.assertEqual(original, descriptor)
        for field, value in (("required_conditions", ["unknown"]),
                             ("required_components", ["missing"]),
                             ("allowed_observation_kinds", []),
                             ("allowed_observation_kinds", ["invalid"]),
                             ("start_event", "  "), ("end_event", None)):
            with self.subTest(field=field), self.assertRaisesRegex(PlanError, field):
                case["metrics"]["startup"] = {**descriptor, field: value}
                self.plan()
        case["metrics"]["startup"] = descriptor
        del self.inventory["artifact_sets"]["b"]["components"]
        with self.assertRaisesRegex(PlanError, "variants.b.*required_components"):
            self.plan()

    def test_freeze_variant_conditions(self):
        scene = self.registry.scenarios['test']
        scene['condition_policy']['guest.mode'] = 'allowed_to_vary'
        scene['variant_conditions'] = {'guest.mode': {'type': 'enum', 'values': ['cpu', 'idle']}}
        with self.assertRaises(PlanError):
            self.plan()
        for name, mode in [('a', 'cpu'), ('b', 'idle')]:
            self.author['variants'][name]['variant_conditions'] = {'guest.mode': mode}
        plan = self.plan()
        self.assertEqual(plan['slots'][0]['variant_conditions'], {'guest.mode': 'idle'})
        self.assertEqual(plan['variants']['a']['variant_conditions'], {'guest.mode': 'cpu'})
        for value in ['invalid', False]:
            self.author['variants']['b']['variant_conditions']['guest.mode'] = value
            with self.assertRaises(PlanError):
                self.plan()
        self.author['variants']['b']['variant_conditions']['guest.mode'] = 'idle'
        self.author['condition_policy'] = {'guest.mode': 'must_match'}
        with self.assertRaises(PlanError):
            self.plan()
