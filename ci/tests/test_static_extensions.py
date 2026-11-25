import ast
import importlib.util
from pathlib import Path
import unittest

ROOT=Path(__file__).resolve().parents[2]

def module(name):
    spec=importlib.util.spec_from_file_location(name,ROOT/'ci_checks'/('check-'+name+'.py'))
    mod=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

reward=module('reward-format')
locator=module('locator-leak')


class StaticExtensionTests(unittest.TestCase):
    def test_bad_reward_literals_in_all_supported_forms(self):
        for expression in ('-1','2','True','None','"1"','float("nan")','float("inf")','1e309'):
            for source in ('x={"functional":'+expression+'}', 'x=dict(functional='+expression+')',
                           'x["functional"]='+expression):
                with self.subTest(source=source):
                    has,bad=reward.py_functional(ast.parse(source))
                    self.assertTrue(has)
                    self.assertTrue(bad)

    def test_valid_fraction_dynamic_values_and_comments(self):
        for source in ('x={"functional":0.5}','x=dict(functional=passed/total)','x["functional"]=1'):
            self.assertEqual(reward.py_functional(ast.parse(source)),(True,[]))
        self.assertEqual(reward.py_functional(ast.parse('# {"functional":-1}\nx=1')),(False,[]))

    def test_python_heredoc_is_parsed_without_execution(self):
        code = "python3 - <<'PY_GRADE'\nraise RuntimeError('must not execute')\nx={'functional':-1}\nPY_GRADE\n"
        blocks=list(reward.python_heredocs(code))
        self.assertEqual(len(blocks),1)
        self.assertTrue(reward.py_functional(ast.parse(blocks[0]))[1])

    def test_version_locators_and_benign_versions(self):
        self.assertTrue(locator.PATTERNS['ietf-draft'].search('Follow draft-ietf-example-wire-14.'))
        self.assertTrue(locator.PATTERNS['version-host'].search('Read version 2.4.1 on docs.example.com'))
        self.assertTrue(locator.PATTERNS['version-host'].search('docs.example.com describes v2.4.1'))
        for text in ('Python version 3.12 is installed.', 'Our draft-14 is unfinished.', 'score = 0.25'):
            self.assertFalse(locator.PATTERNS['ietf-draft'].search(text))
            self.assertFalse(locator.PATTERNS['version-host'].search(text))


if __name__=='__main__':
    unittest.main()
