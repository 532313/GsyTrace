import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from care_semantics import Label, classify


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
                        self.assertIn('突然倒在地上', observation)
                        self.assertIn('记录：合成标注', observation)
                    else:
                        self.assertIn('空无一人', system)
                        self.assertEqual(json.loads(observation), {'observation': '合成标注'})
                    return '1\n'

                self.assertIs(classify('合成标注', confirm, expected=label), label)
                for reply in ('0', 'FALL', 'EMPTY', '1 because…', 1, None):
                    decline = lambda *_: reply
                    self.assertIs(classify('合成标注', decline, expected=label), Label.UNKNOWN)
