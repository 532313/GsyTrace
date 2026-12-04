import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from care_semantics import FALL_CONDITION, Label, classify


class SemanticContractTests(unittest.TestCase):
    def test_observation_is_passed_as_data_and_label_is_whitelisted(self):
        text = '那个人侧倒在地，保持低位。'

        def runner(system, observation):
            self.assertIn('UNKNOWN', system)
            self.assertEqual(json.loads(observation), {'observation': text})
            return ' FALL\n'

        self.assertEqual(classify(text, runner), Label.FALL)

    def test_malformed_model_replies_are_unknown(self):
        for reply in (None, '', 'FALL and EMPTY', 'FALL: notify', '{"label":"FALL"}'):
            with self.subTest(reply=reply):
                self.assertEqual(classify('画面看不清', lambda *_: reply), Label.UNKNOWN)

    def test_empty_input_does_not_call_model(self):
        def unexpected(*_):
            self.fail('must not call the model on an empty annotation')

        self.assertEqual(classify(' ', unexpected), Label.UNKNOWN)

    def test_candidate_can_only_be_confirmed_or_rejected(self):
        for label in (Label.FALL, Label.EMPTY):
            with self.subTest(label=label):
                def confirm(system, observation):
                    self.assertIn('输出1', system)
                    if label is Label.FALL:
                        self.assertIn(FALL_CONDITION, observation)
                        self.assertIn('记录：合成标注', observation)
                    else:
                        self.assertIn('空无一人', system)
                        self.assertEqual(json.loads(observation), {'observation': '合成标注'})
                    return '1\n'

                self.assertIs(classify('合成标注', confirm, expected=label), label)
                for reply in ('0', 'FALL', 'EMPTY', '1 because…', 1, None):
                    decline = lambda *_: reply
                    self.assertIs(classify('合成标注', decline, expected=label), Label.UNKNOWN)

    def test_fall_condition_checks_near_ground_evidence_independently_of_recovery(self):
        caption = '一人站立时突然失去平衡，迅速摔到地面附近。'

        def accept(_system, observation):
            condition, _, record = observation.partition('记录：')
            self.assertIn('失去平衡', condition)
            self.assertIn('地面附近', condition)
            self.assertNotIn('持续没有起来', condition)
            self.assertTrue(record.startswith(caption))
            return '1'

        self.assertIs(classify(caption, accept, expected=Label.FALL), Label.FALL)

        def decline(_system, observation):
            self.assertIn('记录：一人已经躺在地面附近，之前的动作不可见。', observation)
            return '0'

        static = '一人已经躺在地面附近，之前的动作不可见。'
        self.assertIs(classify(static, decline, expected=Label.FALL), Label.UNKNOWN)
