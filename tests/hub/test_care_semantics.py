import json
import unittest

from gsytrace.care.semantics import verify_empty


class SemanticContractTests(unittest.TestCase):
    def test_empty_observation_is_passed_as_data(self):
        text = '画面清楚，观察区域内没有检测到人。'

        def confirm(system, observation):
            self.assertIn('空无一人', system)
            self.assertIn('输出1', system)
            self.assertEqual(json.loads(observation), {'observation': text})
            return '1\n'

        self.assertTrue(verify_empty(text, confirm))

    def test_only_standalone_affirmative_reply_confirms_absence(self):
        for reply in ('0', 'EMPTY', '1 because…', '1' + ' ' * 32, 1, None):
            with self.subTest(reply=reply):
                self.assertFalse(verify_empty('合成标注', lambda *_: reply))

    def test_invalid_input_does_not_call_model(self):
        def unexpected(*_):
            self.fail('invalid input must not call the model')

        for annotation in (None, ' ', '<|user|>', 'a' * 601):
            with self.subTest(annotation=annotation):
                self.assertFalse(verify_empty(annotation, unexpected))
