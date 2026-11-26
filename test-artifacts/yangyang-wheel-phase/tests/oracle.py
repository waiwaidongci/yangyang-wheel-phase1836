"""盲测编排领域规则的独立校验，仅依赖 Python 3.11+ 标准库。

从仓库根目录运行：
    python3 test-artifacts/yangyang-wheel-phase/tests/oracle.py -v
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'backend'))

from src.domain.blindtest import (  # noqa: E402
    WheelRegistry,
    disqualify_training_wheels,
    lock_roster,
    publish_blind_result,
    reconcile_merged_wheels,
)


def build_registry(codes, trained=(), merges=()):
    registry = WheelRegistry()
    for code in codes:
        registry.register(code, trained=code in trained)
    for left, right, at in merges:
        registry.merge(left, right, confirmed_at=at)
    return registry


class WheelRegistryTests(unittest.TestCase):
    def test_late_merge_connects_rotated_codes_of_same_wheel(self):
        registry = build_registry(['W-1', 'W-1R', 'W-2'], merges=[('W-1', 'W-1R', 30)])
        self.assertEqual(registry.wheel_id('W-1'), registry.wheel_id('W-1R'))
        self.assertNotEqual(registry.wheel_id('W-2'), registry.wheel_id('W-1'))
        self.assertEqual(registry.aliases('W-1R'), ['W-1', 'W-1R'])

    def test_transitive_merge_chain_keeps_one_physical_identity(self):
        registry = build_registry(['A', 'B', 'C'], merges=[('A', 'B', 1), ('B', 'C', 2)])
        self.assertEqual(len({registry.wheel_id(code) for code in ('A', 'B', 'C')}), 1)

    def test_train_exposure_propagates_through_merge_in_either_direction(self):
        registry = build_registry(['T1', 'R1', 'X1', 'X2'], trained={'T1', 'X2'})
        registry.merge('T1', 'R1', confirmed_at=5)
        registry.merge('X1', 'X2', confirmed_at=6)
        self.assertTrue(registry.is_train_wheel('R1'))
        self.assertTrue(registry.is_train_wheel('X1'))

    def test_merge_must_be_confirmed_in_non_decreasing_time_order(self):
        registry = build_registry(['A', 'B', 'C'], merges=[('A', 'B', 10)])
        with self.assertRaises(ValueError):
            registry.merge('B', 'C', confirmed_at=9)

    def test_snapshot_only_contains_merges_confirmed_before_cutoff(self):
        registry = build_registry(['A', 'B', 'C'], merges=[('A', 'B', 10), ('B', 'C', 20)])
        early = registry.snapshot(confirmed_before=15)
        self.assertNotEqual(early.wheel_id('A'), early.wheel_id('C'))
        late = registry.snapshot(confirmed_before=20)
        self.assertEqual(late.wheel_id('A'), late.wheel_id('C'))
        # 快照独立于原台账：原台账继续追加并号不影响已取快照。
        registry.merge('A', 'C', confirmed_at=30)
        self.assertNotEqual(early.wheel_id('A'), early.wheel_id('C'))

    def test_code_validation(self):
        registry = WheelRegistry()
        for bad in ('', ' leading', '中文字号', 'A' * 65):
            with self.assertRaises(ValueError):
                registry.register(bad)


class RosterLockTests(unittest.TestCase):
    def test_locks_selected_and_substitutes_before_readings_are_seen(self):
        registry = build_registry([f'W{i}' for i in range(1, 7)])
        roster = lock_roster(registry, [f'W{i}' for i in range(1, 7)], target_size=4)
        self.assertEqual([item['code'] for item in roster['selected']], ['W1', 'W2', 'W3', 'W4'])
        self.assertEqual([item['code'] for item in roster['substitutes']], ['W5', 'W6'])
        self.assertTrue(roster['is_complete'])
        self.assertEqual(roster['shortfall'], 0)

    def test_training_wheels_are_excluded_from_roster_and_substitutes(self):
        registry = build_registry(['T1', 'W2', 'T3', 'W4', 'W5'], trained={'T1', 'T3'})
        roster = lock_roster(registry, ['T1', 'W2', 'T3', 'W4', 'W5'], target_size=2)
        self.assertEqual([item['code'] for item in roster['selected']], ['W2', 'W4'])
        self.assertEqual([item['code'] for item in roster['substitutes']], ['W5'])
        self.assertEqual({item['code'] for item in roster['excluded']}, {'T1', 'T3'})
        self.assertTrue(all('训练轮' in item['reason'] for item in roster['excluded']))

    def test_duplicate_codes_of_one_wheel_keep_first_selection_only(self):
        registry = build_registry(['A', 'A-R', 'B', 'C'], merges=[('A', 'A-R', 5)])
        roster = lock_roster(registry, ['A', 'A-R', 'B', 'C'], target_size=3)
        selected = [item['code'] for item in roster['selected']]
        self.assertEqual(selected, ['A', 'B', 'C'])
        duplicate = next(item for item in roster['excluded'] if item['code'] == 'A-R')
        self.assertIn('先入选', duplicate['reason'])

    def test_lock_is_immutable_when_a_merge_arrives_later(self):
        registry = build_registry(['A', 'B', 'C', 'D'])
        roster = lock_roster(registry, ['A', 'B', 'C', 'D'], target_size=3)
        registry.merge('A', 'B', confirmed_at=99)  # 锁定之后才确认的并号
        self.assertEqual([item['code'] for item in roster['selected']], ['A', 'B', 'C'])
        self.assertEqual(roster['selected'][1]['wheel_id'], 'B')  # 锁定快照不被改写


class DisqualifyAndReconcileTests(unittest.TestCase):
    def test_recognized_training_wheel_is_removed_and_substitute_promotes_in_order(self):
        registry = build_registry(['A', 'B', 'C', 'S1', 'S2'])
        roster = lock_roster(registry, ['A', 'B', 'C', 'S1', 'S2'], target_size=3)
        # 盲测中确认 B 其实是训练轮（新证据到达）。
        registry.register('B', trained=True)
        updated = disqualify_training_wheels(registry, roster)
        self.assertEqual([item['code'] for item in updated['selected']], ['A', 'C', 'S1'])
        promoted = next(item for item in updated['selected'] if item['code'] == 'S1')
        self.assertEqual(promoted['promoted_from_substitute'], 1)
        self.assertEqual([item['code'] for item in updated['substitutes']], ['S2'])
        self.assertTrue(updated['is_complete'])

    def test_substitute_skips_wheels_already_selected_through_merge(self):
        registry = build_registry(['A', 'B', 'C', 'S1', 'S2'])
        roster = lock_roster(registry, ['A', 'B', 'C', 'S1', 'S2'], target_size=3)
        # 迟到并号：S1 与已入选的 A 是同一只轮；B 被认出是训练轮。
        registry.merge('A', 'S1', confirmed_at=40)
        registry.register('B', trained=True)
        updated = reconcile_merged_wheels(registry, roster)
        updated = disqualify_training_wheels(registry, updated)
        codes = [item['code'] for item in updated['selected']]
        self.assertEqual(codes, ['A', 'C', 'S2'])  # S1 同轮跳过，由 S2 补位
        self.assertTrue(updated['is_complete'])

    def test_late_merge_collapses_duplicate_wheel_and_keeps_earlier_code(self):
        registry = build_registry(['A', 'B', 'C', 'S1'], merges=[('A', 'B', 1)])
        # 先在并号到达前锁定（台账尚无并号），随后并号迟到。
        registry_no_merge = build_registry(['A', 'B', 'C', 'S1'])
        roster = lock_roster(registry_no_merge, ['A', 'B', 'C', 'S1'], target_size=3)
        registry_no_merge.merge('A', 'B', confirmed_at=50)
        updated = reconcile_merged_wheels(registry_no_merge, roster)
        self.assertEqual([item['code'] for item in updated['selected']], ['A', 'C', 'S1'])
        merged_out = next(item for item in updated['merged_out'] if item['code'] == 'B')
        self.assertIn('先入选', merged_out['reason'])

    def test_shortfall_remains_when_not_enough_substitutes(self):
        registry = build_registry(['A', 'B'])
        roster = lock_roster(registry, ['A', 'B'], target_size=2)
        registry.register('A', trained=True)
        updated = disqualify_training_wheels(registry, roster)
        self.assertFalse(updated['is_complete'])
        self.assertEqual(updated['shortfall'], 1)
        with self.assertRaises(ValueError):
            publish_blind_result(registry, updated, {'B': 0.1}, published_at=10)

    def test_late_merge_exposing_training_wheel_removes_whole_group(self):
        # 锁定时 B 的训练身份未知；随后并号把 B 连到已知训练轮 T9，整组须剔除。
        registry = build_registry(['A', 'B', 'C', 'S1'])
        roster = lock_roster(registry, ['A', 'B', 'C', 'S1'], target_size=3)
        registry.register('T9', trained=True)
        registry.merge('B', 'T9', confirmed_at=70)
        self.assertTrue(registry.is_train_wheel('B'))
        updated = reconcile_merged_wheels(registry, roster)
        self.assertNotIn('B', [item['code'] for item in updated['selected']])
        self.assertEqual([item['code'] for item in updated['selected']], ['A', 'C', 'S1'])


class PublicationTests(unittest.TestCase):
    def _complete_roster(self):
        registry = build_registry(['A', 'B', 'C', 'S1'])
        return registry, lock_roster(registry, ['A', 'B', 'C', 'S1'], target_size=3)

    def test_publish_requires_every_selected_reading(self):
        registry, roster = self._complete_roster()
        with self.assertRaises(ValueError):
            publish_blind_result(registry, roster, {'A': 0.1, 'B': 0.2}, published_at=10)

    def test_first_publication_scores_by_wheel_identity_at_publish_time(self):
        registry, roster = self._complete_roster()
        result = publish_blind_result(registry, roster, {'A': 0.11, 'B': 0.22, 'C': 0.33},
                                      published_at=100)
        self.assertEqual(result['active_publication_id'], 'P001')
        self.assertEqual(result['publication']['merge_cutoff_at'], 100)
        self.assertEqual([item['wheel_id'] for item in result['publication']['scores']],
                         ['A', 'B', 'C'])

    def test_late_merge_supersedes_old_scores_but_keeps_them_queryable(self):
        registry, roster = self._complete_roster()
        first = publish_blind_result(registry, roster, {'A': 0.11, 'B': 0.22, 'C': 0.33},
                                     published_at=100)
        publications = first['publications']
        # 并号在首次发布之后确认：A 与 B 实为同一只物理轮。
        registry.merge('A', 'B', confirmed_at=150)
        updated = reconcile_merged_wheels(registry, roster)
        readings = {item['code']: 0.5 for item in updated['selected']}
        second = publish_blind_result(registry, updated, readings, published_at=200,
                                      previous=publications)
        old, new = second['publications'][0], second['publications'][1]
        self.assertEqual(old['status'], 'superseded')
        self.assertEqual(old['superseded_at'], 200)
        self.assertEqual(new['status'], 'active')
        # 旧分数仍保留可查。
        self.assertEqual(old['scores'][0]['score_mm'], 0.11)
        self.assertEqual(second['active_publication_id'], 'P002')

    def test_merge_confirmed_after_publish_does_not_change_that_publication(self):
        registry, roster = self._complete_roster()
        first = publish_blind_result(registry, roster, {'A': 0.11, 'B': 0.22, 'C': 0.33},
                                     published_at=100)
        registry.merge('A', 'B', confirmed_at=250)  # 晚于发布
        republished = publish_blind_result(registry, roster,
                                           {'A': 0.11, 'B': 0.22, 'C': 0.33},
                                           published_at=200, previous=first['publications'])
        # 发布时刻 200 的快照不含 250 才确认的并号，旧发布不失效。
        self.assertEqual(republished['publications'][0]['status'], 'active')
        self.assertEqual(republished['publication']['confirmed_merges'], [])

    def test_concurrent_merge_and_publish_use_identities_confirmed_at_publish(self):
        registry = build_registry(['A', 'B', 'C', 'S1'], merges=[('A', 'B', 90)])
        # 锁定在并号确认前完成（用无并号台账锁定，模拟名单先锁、并号迟到）。
        lock_registry = build_registry(['A', 'B', 'C', 'S1'])
        roster = lock_roster(lock_registry, ['A', 'B', 'C', 'S1'], target_size=3)
        # 发布时把已确认并号并入工作台账，再重算名单。
        lock_registry.merge('A', 'B', confirmed_at=90)
        roster = reconcile_merged_wheels(lock_registry, roster)
        result = publish_blind_result(lock_registry, roster,
                                      {item['code']: 0.4 for item in roster['selected']},
                                      published_at=100)
        wheels = {item['wheel_id'] for item in result['publication']['scores']}
        self.assertEqual(wheels, {'A', 'C', 'S1'})  # B 与 A 同轮，发布口径只算一只

    def test_training_identity_change_marks_previous_publication_superseded(self):
        registry, roster = self._complete_roster()
        first = publish_blind_result(registry, roster, {'A': 0.11, 'B': 0.22, 'C': 0.33},
                                     published_at=100)
        registry.register('B', trained=True)
        updated = disqualify_training_wheels(registry, roster)
        second = publish_blind_result(registry, updated,
                                      {item['code']: 0.6 for item in updated['selected']},
                                      published_at=120, previous=first['publications'])
        self.assertEqual(second['publications'][0]['status'], 'superseded')
        self.assertIn('训练轮', second['publications'][0]['superseded_reason'])

    def test_already_superseded_publication_is_not_re_marked(self):
        registry, roster = self._complete_roster()
        first = publish_blind_result(registry, roster, {'A': 0.11, 'B': 0.22, 'C': 0.33},
                                     published_at=100)
        registry.merge('A', 'B', confirmed_at=110)
        updated = reconcile_merged_wheels(registry, roster)
        second = publish_blind_result(registry, updated,
                                      {item['code']: 0.7 for item in updated['selected']},
                                      published_at=120, previous=first['publications'])
        third = publish_blind_result(registry, updated,
                                     {item['code']: 0.8 for item in updated['selected']},
                                     published_at=130, previous=second['publications'])
        self.assertEqual(third['publications'][0]['superseded_at'], 120)
        self.assertEqual(third['publications'][1]['status'], 'active')
        self.assertEqual(third['publications'][2]['status'], 'active')


class EndToEndTests(unittest.TestCase):
    def test_full_blind_workflow_with_rework_rotation_and_late_merges(self):
        # 返修轮换号：W-7 返修后叫 W-7R，再返修叫 W-7R2；并号分两次迟到。
        registry = build_registry(['W-1', 'W-2', 'W-3', 'W-4', 'W-5', 'W-6',
                                   'W-7', 'W-7R', 'W-7R2', 'W-8'],
                                  trained={'W-3'})
        candidates = ['W-1', 'W-2', 'W-3', 'W-4', 'W-5', 'W-6', 'W-7', 'W-7R', 'W-7R2', 'W-8']
        roster = lock_roster(registry, candidates, target_size=5)
        # 训练轮 W-3 在锁定时即被剔除；同轮返修号在并号前各自独立。
        self.assertEqual([item['code'] for item in roster['selected']],
                         ['W-1', 'W-2', 'W-4', 'W-5', 'W-6'])
        self.assertEqual([item['code'] for item in roster['substitutes']],
                         ['W-7', 'W-7R', 'W-7R2', 'W-8'])

        # 复测读数开看前锁定完成；随后并号陆续到达。
        registry.merge('W-7', 'W-7R', confirmed_at=200)
        registry.merge('W-7R', 'W-7R2', confirmed_at=210)
        roster = reconcile_merged_wheels(registry, roster)
        # 替补里同一只轮的多个号只保留最先的 W-7，其余被排除，W-8 顺位前移。
        sub_codes = [item['code'] for item in roster['substitutes']]
        self.assertEqual(sub_codes, ['W-7', 'W-8'])

        # 盲测中认出 W-2 是训练轮 → 剔除并由 W-7 补位。
        registry.register('W-2', trained=True)
        roster = disqualify_training_wheels(registry, roster)
        self.assertEqual([item['code'] for item in roster['selected']],
                         ['W-1', 'W-4', 'W-5', 'W-6', 'W-7'])
        self.assertTrue(roster['is_complete'])

        readings = {item['code']: 0.01 * item['roster_position']
                    for item in roster['selected']}
        result = publish_blind_result(registry, roster, readings, published_at=300)
        self.assertEqual(result['publication']['status'], 'active')
        self.assertEqual(len(result['publication']['scores']), 5)
        # 计分身份按发布时已确认的并号归并：W-7 轮组带三个别名。
        w7 = next(item for item in result['publication']['scores'] if item['code'] == 'W-7')
        self.assertEqual(w7['aliases'], ['W-7', 'W-7R', 'W-7R2'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
